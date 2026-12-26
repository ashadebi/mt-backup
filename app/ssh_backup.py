"""SSH backup engine: MikroTik (/export -> .rsc) and Linux/FreeBSD/BSDRP hosts.

MikroTik backups are ONE .rsc file per run. Host backups are ONE DIRECTORY
per run — {Identity}.YYYY-MM-DD[.1800].daily|weekly|monthly — holding one
file per collected item, so a huge BSDRP backup is browsable file by file
instead of one 18.000-line blob:
- BSDRP: real config paths (etc/rc.conf, etc/local/bird.conf, cfg/...,
  opt/titian/etc/checkpoints/<name>/...) + _meta.txt + _symlinks.txt.
- Linux/FreeBSD: one .txt file per section (hostname.txt, ip-addr.txt, ...).
Both reuse the same daily/weekly/monthly retention, listing, diff and
download paths as router backups. Restore is intentionally NOT part of
this: applying a bundle would overwrite /etc files and restart networking,
which needs its own design.

Folder layout: BACKUP_DIR/{ip} - {sanitized_name}/{backup file or dir}
"""

import base64
import hashlib
import io
import os
import re
import shutil
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path
from cryptography.fernet import Fernet
import paramiko

from .time_utils import local_fromtimestamp, local_now

# Host (non-MikroTik) device types. 'router'/'switch' keep the /export flow.
HOST_TYPES = ("linux", "freebsd", "bsdrp")

# Per-section output cap: one runaway command must not blow up a backup.
_SECTION_MAX_CHARS = 100_000

# (section title, shell command). Each command must be ONE simple command:
# no redirects (2>/dev/null), no pipes, no ||/&&, no if/for/$()/backticks.
# Reason (verified 2026-11-28 on prod 10.3.0.26): FreeBSD root's default shell
# is csh, where `2>/dev/null` redirects stdout to /dev/null and `if` is a
# syntax error — every section came back empty. Missing files/commands
# simply produce an empty section (stderr is discarded), never a failure.
_LINUX_COMMANDS = [
    ("hostname", "hostname"),
    ("os-release", "cat /etc/os-release"),
    ("kernel", "uname -a"),
    ("ip addr", "ip addr show"),
    ("ifconfig", "ifconfig -a"),
    ("ip route", "ip route show"),
    ("ip rule", "ip rule show"),
    ("network interfaces", "cat /etc/network/interfaces"),
    ("netplan", "cat /etc/netplan/*.yaml"),
    ("hostname file", "cat /etc/hostname"),
    ("hosts", "cat /etc/hosts"),
    ("resolv.conf", "cat /etc/resolv.conf"),
    ("sysctl.conf", "cat /etc/sysctl.conf"),
    ("sysctl.d", "cat /etc/sysctl.d/*.conf"),
    ("fstab", "cat /etc/fstab"),
    ("iptables", "iptables-save"),
    ("nftables", "nft list ruleset"),
    ("ufw", "ufw status"),
    ("crontab", "crontab -l"),
    ("cron.d", "cat /etc/cron.d/*"),
    ("enabled services", "systemctl list-unit-files --state=enabled"),
    ("packages dpkg", "dpkg -l"),
    ("packages rpm", "rpm -qa"),
]

_FREEBSD_COMMANDS = [
    ("hostname", "hostname"),
    ("version", "freebsd-version"),
    ("kernel", "uname -a"),
    ("ifconfig", "ifconfig"),
    ("routes", "netstat -rn"),
    ("rc.conf", "cat /etc/rc.conf"),
    ("rc.conf.local", "cat /etc/rc.conf.local"),
    ("loader.conf", "cat /boot/loader.conf"),
    ("sysctl.conf", "cat /etc/sysctl.conf"),
    ("pf.conf", "cat /etc/pf.conf"),
    ("pf rules", "pfctl -sr"),
    ("resolv.conf", "cat /etc/resolv.conf"),
    ("hosts", "cat /etc/hosts"),
    ("packages", "pkg info"),
    ("crontab", "crontab -l"),
    ("enabled services", "service -e"),
]

# BSDRP backup = FILE CONTENTS ONLY (operator spec 2026-11-28): no command
# outputs (no netstat/ifconfig/pkg/etc.), just the config files themselves:
#   /etc/rc.conf, /etc/rc.local, /etc/rc.* (+ /etc/rc.conf.d/*)
#   /etc/local/* — especially bird.conf and its symlinks (cat follows links;
#   the "symlinks" section records the link targets)
# Plus the persistent /cfg tree and Titian files, which are config files too:
#   /cfg/*, /etc/titian/startup-config (+ /cfg mirror), bird.conf, frr.conf,
#   and every file under /opt/titian/etc/checkpoints/<name>/.
# Checkpoint storage (verified against Titian docs): /opt/titian/etc/checkpoints/<name>/
# startup-config: /etc/titian/startup-config, mirrored at /cfg/titian/startup-config.
_BSDRP_FIXED_FILES = [
    "/etc/rc.conf",
    "/etc/rc.local",
    "/etc/rc.conf.local",
    "/etc/titian/startup-config",
    "/cfg/titian/startup-config",
    "/etc/titian/bird.conf",
    "/etc/titian/frr.conf",
    "/cfg/titian/frr.conf",
]

# (section title, find command) — discovered file lists, capped at 300 each.
# /etc/local excludes *.sample (package defaults, not live config — on a
# BSDRP box strongswan.d alone ships ~50 of them) and is sorted in Python
# so the files that matter (bird.conf, frr.conf, ...) come before the tail.
_BSDRP_FIND_SECTIONS = [
    ("rc.* files", "find /etc -maxdepth 1 -name 'rc.*' -type f"),
    ("rc.conf.d files", "find /etc/rc.conf.d -type f"),
    ("local files", "find /etc/local -type f -name '*.sample' -prune -o -type f -print"),
    ("cfg files", "find /cfg -type f"),
    ("titian checkpoint files", "find /opt/titian/etc/checkpoints -type f"),
]
_BSDRP_FIND_CAP = 300

HOST_COLLECT_COMMANDS = {
    "linux": _LINUX_COMMANDS,
    "freebsd": _FREEBSD_COMMANDS,
}

BACKUP_DIR = Path(os.environ.get("MT_BACKUP_DIR", "/app/backups"))
KNOWN_HOSTS = Path(os.environ.get("MT_DATA_DIR", "/app/data")) / "ssh_known_hosts"


def _ssh_client() -> paramiko.SSHClient:
    client = paramiko.SSHClient()
    KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
    if KNOWN_HOSTS.exists():
        client.load_host_keys(str(KNOWN_HOSTS))
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    return client


def _save_known_hosts(client: paramiko.SSHClient):
    try:
        KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
        client.save_host_keys(str(KNOWN_HOSTS))
    except Exception:
        pass


def _fernet() -> Fernet:
    key = os.environ.get("MT_FERNET_KEY", "").encode()
    if not key:
        raise RuntimeError("MT_FERNET_KEY not set in environment")
    return Fernet(key)


def decrypt_password(encrypted_b64: str) -> str:
    return _fernet().decrypt(encrypted_b64.encode()).decode()


def encrypt_password(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def sanitize_name(name: str) -> str:
    """Sanitize router name for filesystem use. Keep alphanumeric, dot, dash, underscore.
    Replace anything else with single underscore. Strip leading/trailing dots/dashes/underscores."""
    s = re.sub(r'[^A-Za-z0-9._-]+', '_', (name or '').strip())
    s = s.strip('._-')
    return s or 'router'


def router_dir(router: dict) -> Path:
    """Per-router backup directory: {BACKUP_DIR}/{ip} - {sanitized_name}"""
    ip = router["ip"]
    name = sanitize_name(router.get("name", "router"))
    return BACKUP_DIR / f"{ip} - {name}"


def parse_dir_name(dir_name: str) -> dict:
    """Parse '{ip} - {name}' or legacy '{ip}' into dict with ip and name."""
    parts = dir_name.split(" - ", 1)
    return {"ip": parts[0], "name": parts[1] if len(parts) > 1 else ""}


def filename_for(now: datetime, router_name: str = "") -> str:
    """Return basename (no path) for backup at given time.

    Naming matches Bos's bash script convention:
    - {Identity}.YYYY-MM-DD.monthly.rsc       (day 1 of month)
    - {Identity}.YYYY-MM-DD.weekly.rsc        (Sunday)
    - {Identity}.YYYY-MM-DD.1800.daily.rsc    (afternoon/evening)
    - {Identity}.YYYY-MM-DD.daily.rsc         (morning)

    Host (Linux/FreeBSD/BSDRP) bundles reuse the same .rsc names on purpose:
    retention, listing, diff and download all key off this scheme. The bundle
    content is plain text; only the extension is historical.

    router_name is sanitized for filesystem use; empty means no prefix.
    """
    dow = now.weekday()
    dom = now.day
    hour = now.hour
    date = now.strftime("%Y-%m-%d")
    if dom == 1:
        suffix = "monthly"
    elif dow == 6:
        suffix = "weekly"
    elif hour >= 12:
        suffix = "1800.daily"
    else:
        suffix = "daily"
    prefix = sanitize_name(router_name) if router_name else ""
    if prefix and prefix != "router":
        return f"{prefix}.{date}.{suffix}.rsc"
    return f"{date}.{suffix}.rsc"


def dirname_for(now: datetime, router_name: str = "") -> str:
    """Directory name for a host backup run: same tiers as filename_for,
    without the .rsc extension (hosts store a directory, not a file)."""
    name = filename_for(now, router_name)
    return name[:-4] if name.endswith(".rsc") else name


def test_connection(ip: str, port: int, username: str, password: str, timeout: int = 10) -> dict:
    """SSH connectivity test. Returns success, version, identity, output."""
    client = _ssh_client()
    try:
        client.connect(
            ip, port=port, username=username, password=password,
            timeout=timeout, look_for_keys=False, allow_agent=False,
            banner_timeout=timeout, auth_timeout=timeout,
        )
        _save_known_hosts(client)
        # Unix-like host? (Linux / FreeBSD / BSDRP — no RouterOS commands)
        os_info = _detect_os(client, timeout)
        if os_info["device_type"]:
            client.close()
            return {
                "success": True, "version": os_info["version"],
                "identity": os_info["identity"],
                "device_type": os_info["device_type"],
                "output": f"{os_info['device_type']} host: {os_info['identity']}",
            }
        # /system resource print → version
        stdin, stdout, stderr = client.exec_command("/system resource print", timeout=timeout)
        out_res = stdout.read().decode("utf-8", errors="replace")
        # /system identity print → name
        stdin, stdout, stderr = client.exec_command("/system identity print", timeout=timeout)
        out_id = stdout.read().decode("utf-8", errors="replace")
        client.close()

        version = ""
        for line in out_res.splitlines():
            if line.strip().startswith("version:"):
                version = line.split(":", 1)[1].strip()
                break
        identity = ""
        for line in out_id.splitlines():
            if line.strip().startswith("name:"):
                identity = line.split(":", 1)[1].strip()
                break
        return {
            "success": True, "version": version, "identity": identity,
            "output": out_res[:500],
        }
    except Exception as e:
        return {"success": False, "error": str(e), "version": "", "identity": ""}


def add_known_host(ip: str, port: int) -> bool:
    """Add host key to known_hosts (one-time per host)."""
    try:
        transport = paramiko.Transport((ip, port))
        transport.connect()
        key = transport.get_remote_server_key()
        transport.close()
        KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
        line = f"[{ip}]:{port} {key.get_name()} {key.get_base64()}\n"
        with KNOWN_HOSTS.open("a") as f:
            f.write(line)
        return True
    except Exception:
        return False


def _key_fingerprint(key) -> str:
    """OpenSSH-style SHA256 fingerprint of a Paramiko host key."""
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def _known_host_names(ip: str, port: int) -> set:
    return {ip, f"[{ip}]:{port}"}


def pinned_host_key(ip: str, port: int) -> dict | None:
    """Host key currently pinned for ip:port, or None if not pinned yet.

    Returns {key_type, fingerprint, count}. count > 1 means duplicate
    lines exist (add_known_host appends blindly); Paramiko effectively
    uses the last matching entry, so that is the one reported.
    """
    if not KNOWN_HOSTS.exists():
        return None
    names = _known_host_names(ip, port)
    found = []
    try:
        lines = KNOWN_HOSTS.read_text(errors="replace").splitlines()
    except Exception:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) < 3 or line.startswith("#"):
            continue
        if names.intersection(parts[0].split(",")):
            found.append((parts[1], parts[2]))
    if not found:
        return None
    key_type, key_b64 = found[-1]
    try:
        raw = base64.b64decode(key_b64)
        fingerprint = "SHA256:" + base64.b64encode(
            hashlib.sha256(raw).digest()).decode().rstrip("=")
    except Exception:
        fingerprint = ""
    return {"key_type": key_type, "fingerprint": fingerprint, "count": len(found)}


def _replace_known_host(ip: str, port: int, key) -> None:
    """Replace every pinned entry for ip:port with key, atomically.

    Other lines are preserved byte-identical (a line listing several hosts
    keeps its other hosts). The write goes to a temp file in the same
    directory, is fsynced, then os.replace()d over the original, so a
    crash mid-write cannot truncate the existing known_hosts.
    """
    KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
    names = _known_host_names(ip, port)
    kept = []
    if KNOWN_HOSTS.exists():
        for line in KNOWN_HOSTS.read_text(errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 3 and not line.startswith("#"):
                hosts = parts[0].split(",")
                remaining = [h for h in hosts if h not in names]
                if not remaining:
                    continue  # line was only for this host: drop it
                if len(remaining) != len(hosts):
                    line = ",".join(remaining) + " " + " ".join(parts[1:])
            kept.append(line)
    kept.append(f"[{ip}]:{port} {key.get_name()} {key.get_base64()}")
    fd, tmp = tempfile.mkstemp(dir=str(KNOWN_HOSTS.parent),
                                prefix=".ssh_known_hosts.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(kept) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, KNOWN_HOSTS)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def _connect_capture_key(ip: str, port: int, username: str, password: str,
                         timeout: int, load_pins: bool):
    """SSH login exactly like the backup path; return the server host key."""
    client = paramiko.SSHClient()
    if load_pins and KNOWN_HOSTS.exists():
        client.load_host_keys(str(KNOWN_HOSTS))
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            ip, port=port, username=username, password=password,
            timeout=timeout, look_for_keys=False, allow_agent=False,
            banner_timeout=timeout, auth_timeout=timeout,
        )
        return client.get_transport().get_remote_server_key()
    finally:
        client.close()


def update_host_key(ip: str, port: int, username: str, password: str,
                    timeout: int = 10) -> dict:
    """Re-pin the SSH host key after a device is replaced/reset.

    The pin is only replaced after a successful SSH login with the stored
    credentials against the NEW key, so a wrong/unreachable device or bad
    credentials leave the old pin untouched. Returns {success, changed,
    old_fingerprint, new_fingerprint, key_type, error?}.
    """
    old = pinned_host_key(ip, port)
    old_fp = old["fingerprint"] if old else ""
    try:
        try:
            key = _connect_capture_key(ip, port, username, password,
                                       timeout, load_pins=True)
        except paramiko.BadHostKeyException as e:
            # Key changed: verify login against the new key before re-pinning.
            key = _connect_capture_key(ip, port, username, password,
                                       timeout, load_pins=False)
            if _key_fingerprint(key) != _key_fingerprint(e.key):
                return {"success": False, "changed": False,
                        "old_fingerprint": old_fp, "new_fingerprint": "",
                        "key_type": "",
                        "error": "host key berubah lagi saat verifikasi; pin lama tidak diubah"}
        new_fp = _key_fingerprint(key)
        if old and old_fp == new_fp and old["count"] == 1:
            return {"success": True, "changed": False,
                    "old_fingerprint": old_fp, "new_fingerprint": new_fp,
                    "key_type": key.get_name()}
        _replace_known_host(ip, port, key)
        return {"success": True, "changed": True,
                "old_fingerprint": old_fp, "new_fingerprint": new_fp,
                "key_type": key.get_name()}
    except Exception as e:
        return {"success": False, "changed": False,
                "old_fingerprint": old_fp, "new_fingerprint": "",
                "key_type": "", "error": str(e)}


def _run_ssh(client, cmd: str, timeout: int = 10, max_chars: int = _SECTION_MAX_CHARS) -> str:
    """Run one command, return stdout (empty string on any failure).

    Reads at most max_chars+1 bytes: a command that dumps megabytes (verified
    2026-11-28 — `netstat -rn` on a full-table BGP router returns ~80 MB)
    is cut off early instead of stalling the whole backup. The caller notes
    the truncation. The remote command is killed when its channel closes.
    """
    try:
        _, stdout, _ = client.exec_command(cmd, timeout=timeout)
        raw = stdout.read(max_chars + 1)
        return raw.decode("utf-8", errors="replace")[:max_chars]
    except Exception:
        return ""


def _detect_os(client, timeout: int = 10) -> dict:
    """Detect a Linux/FreeBSD/BSDRP host over an already-connected SSH client.

    Returns dict with device_type ('linux'|'freebsd'|'bsdrp'|''), identity
    (hostname), version and model (arch). Empty device_type means "not a
    Unix-like host" — caller falls back to RouterOS detection.
    """
    out = {"device_type": "", "identity": "", "version": "", "model": ""}
    uname = _run_ssh(client, "uname -s", timeout).strip()
    if uname == "Linux":
        out["device_type"] = "linux"
        out["identity"] = _run_ssh(client, "hostname", timeout).strip()
        osrel = _run_ssh(client, "grep PRETTY_NAME /etc/os-release", timeout)
        out["version"] = (
            osrel.split("=", 1)[1].strip().strip('"') if "=" in osrel
            else _run_ssh(client, "uname -r", timeout).strip()
        )
        out["model"] = _run_ssh(client, "uname -m", timeout).strip()
        return out
    if uname == "FreeBSD":
        out["identity"] = _run_ssh(client, "hostname", timeout).strip()
        out["version"] = (
            _run_ssh(client, "freebsd-version", timeout).strip()
            or _run_ssh(client, "uname -r", timeout).strip()
        )
        out["model"] = _run_ssh(client, "uname -m", timeout).strip()
        # BSDRP marker: Titian install or persistent /cfg/titian tree.
        # Plain `ls -d` (no if/test/redirects): csh-safe, prints a path if any
        # marker exists, empty output otherwise.
        bsdrp = _run_ssh(
            client,
            "ls -d /opt/titian/etc /etc/titian/startup-config /cfg/titian",
            timeout,
        ).strip()
        out["device_type"] = "bsdrp" if bsdrp else "freebsd"
        return out
    return out


def _section_filename(title: str) -> str:
    """'ip addr' -> 'ip-addr.txt'. Safe for filesystem + URL query params."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "section"
    return f"{slug}.txt"


def _collect_host_files(client, device_type: str, timeout: int = 20) -> tuple[dict, str]:
    """Run the section commands for a host type.

    Returns ({relative_path: content}, hostname). One .txt file per section;
    a section that errors or is empty is recorded as such — never dropped.
    """
    files: dict[str, str] = {
        "_meta.txt": (
            f"# mt-backup host config\n# type: {device_type}\n"
            f"# collected: {local_now().isoformat()}\n"
        ),
    }
    hostname = ""
    for title, cmd in HOST_COLLECT_COMMANDS[device_type]:
        out = _run_ssh(client, cmd, timeout)
        if title == "hostname":
            hostname = out.strip().splitlines()[0] if out.strip() else ""
        if len(out) >= _SECTION_MAX_CHARS:
            out = out + "\n# ... (truncated, section too large)\n"
        files[_section_filename(title)] = out.strip() if out.strip() else "# (empty / not present)"
    return files, hostname


def _collect_bsdrp_files(client, timeout: int = 20) -> tuple[dict, str]:
    """BSDRP backup: FILE CONTENTS ONLY (no command outputs).

    Fixed files + discovered files (find, capped at 300 per section), each
    catted individually so symlinks are followed and subdirectories (bird.d/)
    are covered. Keys are paths relative to the host root (no leading /).
    A file that is missing/empty is recorded as such.
    Returns ({relative_path: content}, hostname).
    """
    files: dict[str, str] = {
        "_meta.txt": (
            "# mt-backup BSDRP config (file contents only)\n# type: bsdrp\n"
            f"# collected: {local_now().isoformat()}\n"
        ),
    }
    hostname = _run_ssh(client, "hostname", timeout).strip().splitlines()
    hostname = hostname[0] if hostname else ""
    seen: set[str] = set()

    def _add_file(path: str) -> None:
        if path in seen:
            return
        seen.add(path)
        out = _run_ssh(client, "cat " + path, timeout)
        if "\x00" in out:
            out = "# (binary file, content not included)"
        elif len(out) >= _SECTION_MAX_CHARS:
            out = out + "\n# ... (truncated, file too large)\n"
        files[path.lstrip("/")] = out.strip() if out.strip() else "# (empty / not present)"

    for path in _BSDRP_FIXED_FILES:
        _add_file(path)
    # Symlink targets (bird.conf is commonly a link — record where it points).
    out = _run_ssh(client, "ls -la /etc/local/", timeout)
    files["_symlinks.txt"] = out.strip() if out.strip() else "# (empty / not present)"
    for title, find_cmd in _BSDRP_FIND_SECTIONS:
        listing = _run_ssh(client, find_cmd, timeout)
        found = sorted(line.strip() for line in listing.splitlines() if line.strip())[:_BSDRP_FIND_CAP]
        for path in found:
            _add_file(path)
    return files, hostname


def _run_host_backup(router: dict, now: datetime) -> dict:
    """Back up a Linux/FreeBSD/BSDRP host: one directory of files per run."""
    device_type = router.get("device_type") or "linux"
    host = router["ip"]
    port = int(router["port"])
    username = router["username"]
    try:
        password = decrypt_password(router["password_encrypted"])
    except Exception as e:
        return {"success": False, "filename": "", "size": 0, "error": f"decrypt failed: {e}", "identity": ""}

    out_dir = router_dir(router)
    out_dir.mkdir(parents=True, exist_ok=True)
    client = _ssh_client()
    try:
        client.connect(
            host, port=port, username=username, password=password,
            timeout=15, look_for_keys=False, allow_agent=False,
            banner_timeout=15, auth_timeout=15,
        )
        _save_known_hosts(client)
        if device_type == "bsdrp":
            files, hostname = _collect_bsdrp_files(client)
        else:
            files, hostname = _collect_host_files(client, device_type)
        client.close()
        # Re-detect identity from the hostname (best-effort)
        identity = hostname or router.get("identity", "") or router.get("name", "")
        dirname = dirname_for(now, identity)
        target = out_dir / dirname
        # Same-day re-run replaces the whole directory (no stale files).
        if target.exists():
            shutil.rmtree(target)
        total = 0
        for rel, content in files.items():
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = content.encode("utf-8")
            dest.write_bytes(data)
            total += len(data)
        return {
            "success": True,
            "filename": dirname,
            "size": total,
            "error": None,
            "identity": identity,
            "is_dir": True,
            "path": str(target),
        }
    except Exception as e:
        return {"success": False, "filename": "", "size": 0, "error": str(e)[:500], "identity": ""}


def _extract_identity(output: str) -> str:
    """Parse /system identity print output for `name: <identity>`."""
    for line in output.splitlines():
        if line.strip().startswith("name:"):
            return line.split(":", 1)[1].strip()
    return ""


def _extract_field(output: str, key: str) -> str:
    """Extract field value from MikroTik print output: 'key: value' -> 'value'."""
    for line in output.splitlines():
        s = line.strip()
        if s.startswith(key):
            return s.split(":", 1)[1].strip()
    return ""


def detect_device_info(ip: str, port: int, username: str, password: str, timeout: int = 10) -> dict:
    """SSH connect, fetch identity, snmp location, routerboard model, version.

    Unix-like hosts are detected first (uname -s): Linux, FreeBSD, and BSDRP
    (Titian install or /cfg/titian tree). RouterOS detection runs only when
    the host is not Unix-like.

    Returns dict:
        success: bool
        error: str (if fail)
        identity: str    # /system identity print -> name, or hostname
        location: str    # /system snmp print -> location (RouterOS only)
        contact: str     # /system snmp print -> contact (RouterOS only)
        model: str       # /system routerboard print -> model (fallback: resource platform)
        version: str     # /system resource print -> version, or OS release
        device_type: str # 'router'/'switch' (CRS* = switch), or 'linux'/'freebsd'/'bsdrp'
    """
    result = {
        "success": False, "error": "", "identity": "", "location": "",
        "contact": "", "model": "", "version": "", "device_type": "router",
    }
    client = _ssh_client()
    try:
        client.connect(
            ip, port=port, username=username, password=password,
            timeout=timeout, look_for_keys=False, allow_agent=False,
            banner_timeout=timeout, auth_timeout=timeout,
        )
        _save_known_hosts(client)
    except Exception as e:
        result["error"] = f"SSH connect failed: {e}"
        return result

    def _run(cmd: str) -> str:
        try:
            _, stdout, _ = client.exec_command(cmd, timeout=timeout)
            return stdout.read().decode("utf-8", errors="replace")
        except Exception:
            return ""

    try:
        # Unix-like host first: Linux / FreeBSD / BSDRP (Titian).
        os_info = _detect_os(client, timeout)
        if os_info["device_type"]:
            result.update({
                "success": True,
                "identity": os_info["identity"],
                "version": os_info["version"],
                "model": os_info["model"],
                "device_type": os_info["device_type"],
            })
            return result
        result["identity"] = _extract_field(_run("/system identity print"), "name:")
        snmp_out = _run("/system snmp print")
        result["location"] = _extract_field(snmp_out, "location:")
        result["contact"] = _extract_field(snmp_out, "contact:")
        res_out = _run("/system resource print")
        result["version"] = _extract_field(res_out, "version:")
        rb_out = _run("/system routerboard print")
        model_rb = _extract_field(rb_out, "model:")
        model_plat = _extract_field(res_out, "platform:")
        result["model"] = model_rb or model_plat
        # CRS* = switch
        if (result["model"] or "").upper().startswith("CRS"):
            result["device_type"] = "switch"
        result["success"] = True
    except Exception as e:
        result["error"] = f"Command failed: {e}"
    finally:
        try:
            client.close()
        except Exception:
            pass
    return result



def run_backup(router: dict, now: datetime | None = None) -> dict:
    """Run /export on a router, save to router_dir(router)/{filename}.

    Linux/FreeBSD/BSDRP hosts take the config-bundle flow instead
    (_run_host_backup). Returns: success, filename, size, error, identity
    (auto-detected from /system identity print, or hostname for hosts)
    """
    now = now or local_now()
    if (router.get("device_type") or "router") in HOST_TYPES:
        return _run_host_backup(router, now)
    host = router["ip"]
    port = int(router["port"])
    username = router["username"]
    try:
        password = decrypt_password(router["password_encrypted"])
    except Exception as e:
        return {"success": False, "filename": "", "size": 0, "error": f"decrypt failed: {e}", "identity": ""}

    filename = filename_for(now)
    out_dir = router_dir(router)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / filename

    client = _ssh_client()
    try:
        client.connect(
            host, port=port, username=username, password=password,
            timeout=15, look_for_keys=False, allow_agent=False,
            banner_timeout=15, auth_timeout=15,
        )
        _save_known_hosts(client)
        # /system identity print — get identity (best-effort, may fail on some setups)
        identity = ""
        try:
            stdin, stdout, stderr = client.exec_command("/system identity print", timeout=10)
            out_id = stdout.read().decode("utf-8", errors="replace")
            identity = _extract_identity(out_id)
        except Exception:
            pass

        # Re-compute filename with identity prefix now that we have it
        filename = filename_for(now, identity)

        # /export — main backup
        stdin, stdout, stderr = client.exec_command("/export", timeout=60)
        content = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        client.close()
        if err.strip() and not content.strip():
            return {"success": False, "filename": filename, "size": 0, "error": err.strip()[:500], "identity": identity}
        out_path = out_dir / filename
        out_path.write_text(content, encoding="utf-8")
        return {
            "success": True,
            "filename": filename,
            "size": len(content.encode("utf-8")),
            "error": None,
            "identity": identity,
            "path": str(out_path),
        }
    except Exception as e:
        return {"success": False, "filename": filename, "size": 0, "error": str(e)[:500], "identity": ""}


def cleanup_old_backups(retention: dict | None = None) -> int:
    """Delete old .rsc files and old host backup directories.
    retention: {daily, weekly, monthly} days."""
    retention = retention or {"daily": 7, "weekly": 30, "monthly": 365}
    now = time.time()
    deleted = 0
    if not BACKUP_DIR.exists():
        return 0
    for router_dir in BACKUP_DIR.iterdir():
        if not router_dir.is_dir():
            continue
        for f in _iter_backup_entries(router_dir):
            try:
                age_days = (now - f.stat().st_mtime) / 86400
                name = f.name
                obsolete = (
                    (_tier_marker(name, "monthly") and age_days > retention["monthly"])
                    or (_tier_marker(name, "weekly") and age_days > retention["weekly"])
                    or (_tier_marker(name, "daily") and age_days > retention["daily"])
                )
                if obsolete:
                    if f.is_dir():
                        shutil.rmtree(f)
                    else:
                        f.unlink()
                    deleted += 1
            except Exception:
                pass
    return deleted


def cleanup_promoted_backups(router: dict, promoted_filename: str) -> int:
    """Delete lower-tier backups after a successful weekly/monthly snapshot."""
    if _tier_marker(promoted_filename, "weekly"):
        obsolete_tier = "daily"
    elif _tier_marker(promoted_filename, "monthly"):
        obsolete_tier = "weekly"
    else:
        return 0

    deleted = 0
    d = router_dir(router)
    if not d.exists():
        return 0
    for f in _iter_backup_entries(d):
        if f.name == promoted_filename or not _tier_marker(f.name, obsolete_tier):
            continue
        try:
            if f.is_dir():
                shutil.rmtree(f)
            else:
                f.unlink()
            deleted += 1
        except Exception:
            pass
    return deleted


def _tier_marker(name: str, tier: str) -> bool:
    """True if a backup file/dir name carries the tier marker.

    Files end with .rsc ("x.daily.rsc" -> ".daily." inside); host backup
    directories end with the tier itself ("x.1800.daily" -> ends with ".daily").
    """
    return f".{tier}." in name or name.endswith(f".{tier}")


def _tier_of(name: str) -> str:
    if _tier_marker(name, "monthly"):
        return "monthly"
    if _tier_marker(name, "weekly"):
        return "weekly"
    return "daily"


def _is_backup_dir(path: Path) -> bool:
    """A host backup directory: a directory whose name carries a tier marker."""
    return path.is_dir() and any(
        _tier_marker(path.name, t) for t in ("daily", "weekly", "monthly")
    )


def _iter_backup_entries(d: Path):
    """Yield backup entries in a router folder: *.rsc files + host dirs."""
    if not d.exists():
        return
    for f in sorted(d.iterdir(), reverse=True):
        if f.is_file() and f.name.endswith(".rsc"):
            yield f
        elif _is_backup_dir(f):
            yield f


def _file_info(d: Path, f: Path, ip: str, name: str) -> dict:
    if f.is_dir():
        members = [p for p in f.rglob("*") if p.is_file()]
        size = sum(p.stat().st_size for p in members)
        mtime = max((p.stat().st_mtime for p in members), default=f.stat().st_mtime)
        return {
            "ip": ip,
            "name": name,
            "dir_name": d.name,
            "filename": f.name,
            "size": size,
            "mtime": local_fromtimestamp(mtime).isoformat(),
            "type": _tier_of(f.name),
            "is_dir": True,
            "file_count": len(members),
        }
    stat = f.stat()
    return {
        "ip": ip,
        "name": name,
        "dir_name": d.name,
        "filename": f.name,
        "size": stat.st_size,
        "mtime": local_fromtimestamp(stat.st_mtime).isoformat(),
        "type": _tier_of(f.name),
        "is_dir": False,
        "file_count": 0,
    }


def list_all_backup_files(filter_ip: str | None = None) -> list[dict]:
    """Walk all router dirs. Returns list with ip, name, dir_name, filename, size, mtime, type."""
    results = []
    if not BACKUP_DIR.exists():
        return results
    for d in sorted(BACKUP_DIR.iterdir()):
        if not d.is_dir():
            continue
        parsed = parse_dir_name(d.name)
        ip = parsed["ip"]
        name = parsed["name"]
        if filter_ip and ip != filter_ip:
            continue
        for f in _iter_backup_entries(d):
            try:
                results.append(_file_info(d, f, ip, name))
            except Exception:
                pass
    results.sort(key=lambda x: x["mtime"], reverse=True)
    return results


def list_router_files(router: dict) -> list[dict]:
    """List .rsc files and host backup directories for a specific router."""
    d = router_dir(router)
    if not d.exists():
        return []
    results = []
    for f in _iter_backup_entries(d):
        try:
            results.append(_file_info(d, f, router["ip"], router["name"]))
        except Exception:
            pass
    return results


def get_backup_path(router: dict, filename: str) -> Path | None:
    """Resolve a backup file OR directory path. Returns None if not found or unsafe."""
    if "/" in filename or ".." in filename or filename.startswith("."):
        return None
    d = router_dir(router)
    path = (d / filename).resolve()
    if not str(path).startswith(str(d.resolve())):
        return None
    if not path.exists():
        return None
    return path


def find_backup_path_by_ip(ip: str, filename: str) -> Path | None:
    """Search any router dir matching the IP for the backup (file or dir).
    Handles folder rename gracefully."""
    if "/" in filename or ".." in filename or filename.startswith("."):
        return None
    if not BACKUP_DIR.exists():
        return None
    for d in sorted(BACKUP_DIR.iterdir()):
        if not d.is_dir():
            continue
        parsed = parse_dir_name(d.name)
        if parsed["ip"] != ip:
            continue
        candidate = (d / filename).resolve()
        if not str(candidate).startswith(str(d.resolve())):
            continue
        if candidate.exists():
            return candidate
    return None


def list_backup_dir_files(router: dict, dirname: str) -> list[dict]:
    """List files inside a host backup directory (recursive, relative paths).

    Sorted alphabetically, with _meta.txt/_symlinks.txt last (they are
    bookkeeping, not config). Each entry: {relpath, size, mtime}.
    """
    d = get_backup_path(router, dirname)
    if not d or not d.is_dir():
        return []
    out = []
    for p in sorted(d.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(d).as_posix()
        st = p.stat()
        out.append({"relpath": rel, "size": st.st_size,
                    "mtime": local_fromtimestamp(st.st_mtime).isoformat()})
    out.sort(key=lambda x: (x["relpath"].startswith("_"), x["relpath"]))
    return out


def read_backup_dir_file(router: dict, dirname: str, relpath: str) -> str | None:
    """Read one file from a host backup directory (traversal-guarded)."""
    if not relpath or relpath.startswith("/") or ".." in relpath.split("/"):
        return None
    d = get_backup_path(router, dirname)
    if not d or not d.is_dir():
        return None
    try:
        target = (d / relpath).resolve()
        if not str(target).startswith(str(d.resolve())):
            return None
        if not target.is_file():
            return None
        return target.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None


def make_backup_tarball(router: dict, dirname: str) -> tuple[bytes, str] | None:
    """Pack a host backup directory as .tar.gz bytes. Returns (data, filename)."""
    d = get_backup_path(router, dirname)
    if not d or not d.is_dir():
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in sorted(d.rglob("*")):
            if p.is_file():
                tar.add(p, arcname=str(p.relative_to(d)))
    return buf.getvalue(), f"{dirname}.tar.gz"
