"""SSH backup engine: MikroTik (/export -> .rsc) and Linux/FreeBSD/BSDRP hosts.

Host backups collect network + system configuration over SSH into ONE plain-text
bundle per run, reusing the same .rsc filename scheme (and therefore the same
daily/weekly/monthly retention, listing, diff and download paths) as router
backups. The extension is historical; the bundle content is plain text.
Linux/FreeBSD bundles are command outputs (ip/ifconfig/routes/files); BSDRP
bundles are FILE CONTENTS ONLY — /etc/rc.conf, rc.local, rc.*, /etc/local/*
(esp. bird.conf + its symlinks), /cfg, Titian startup-config/bird/frr.conf
and checkpoint files. No netstat or other command output for BSDRP.
Restore is intentionally NOT part of this: applying a bundle would overwrite
/etc files and restart networking, which needs its own design.

Folder layout: BACKUP_DIR/{ip} - {sanitized_name}/{YYYY-MM-DD.daily.rsc}
"""

import os
import re
import time
from datetime import datetime
from pathlib import Path
from cryptography.fernet import Fernet
import paramiko

from .time_utils import local_fromtimestamp, local_now

# Host (non-MikroTik) device types. 'router'/'switch' keep the /export flow.
HOST_TYPES = ("linux", "freebsd", "bsdrp")

# Per-section output cap: one runaway command must not blow up the bundle.
_SECTION_MAX_CHARS = 100_000
_BUNDLE_MAX_CHARS = 2_000_000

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


def _collect_host_bundle(client, device_type: str, timeout: int = 20) -> tuple[str, str]:
    """Run the section commands for a host type, assemble one text bundle.

    Returns (bundle_text, hostname). A section that errors or is empty is
    recorded as such in the bundle — never silently dropped.
    """
    parts = [
        f"# mt-backup host config bundle",
        f"# type: {device_type}",
        f"# collected: {local_now().isoformat()}",
        "",
    ]
    hostname = ""
    for title, cmd in HOST_COLLECT_COMMANDS[device_type]:
        out = _run_ssh(client, cmd, timeout)
        if title == "hostname":
            hostname = out.strip().splitlines()[0] if out.strip() else ""
        if len(out) >= _SECTION_MAX_CHARS:
            out = out + "\n# ... (truncated, section too large)\n"
        parts.append(f"===== {title} =====")
        parts.append(out.strip() if out.strip() else "# (empty / not present)")
        parts.append("")
    bundle = "\n".join(parts)
    if len(bundle) > _BUNDLE_MAX_CHARS:
        bundle = bundle[:_BUNDLE_MAX_CHARS] + "\n# ... (truncated, bundle too large)\n"
    return bundle, hostname


def _collect_bsdrp_bundle(client, timeout: int = 20) -> tuple[str, str]:
    """BSDRP bundle: FILE CONTENTS ONLY (no command outputs).

    Fixed files + discovered files (find, capped at 100 per section), each
    catted individually so symlinks are followed and subdirectories (bird.d/)
    are covered. A file that is missing/empty is recorded as such.
    Returns (bundle_text, hostname).
    """
    parts = [
        "# mt-backup BSDRP config bundle (file contents only)",
        "# type: bsdrp",
        f"# collected: {local_now().isoformat()}",
        "",
    ]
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
        parts.append(f"===== file: {path} =====")
        parts.append(out.strip() if out.strip() else "# (empty / not present)")
        parts.append("")

    for path in _BSDRP_FIXED_FILES:
        _add_file(path)
    # Symlink targets (bird.conf is commonly a link — record where it points).
    out = _run_ssh(client, "ls -la /etc/local/", timeout)
    parts.append("===== symlinks in /etc/local =====")
    parts.append(out.strip() if out.strip() else "# (empty / not present)")
    parts.append("")
    for title, find_cmd in _BSDRP_FIND_SECTIONS:
        listing = _run_ssh(client, find_cmd, timeout)
        files = sorted(line.strip() for line in listing.splitlines() if line.strip())[:_BSDRP_FIND_CAP]
        parts.append(f"===== {title} ({len(files)} files) =====")
        parts.append("")
        for path in files:
            _add_file(path)
    bundle = "\n".join(parts)
    if len(bundle) > _BUNDLE_MAX_CHARS:
        bundle = bundle[:_BUNDLE_MAX_CHARS] + "\n# ... (truncated, bundle too large)\n"
    return bundle, hostname


def _run_host_backup(router: dict, now: datetime) -> dict:
    """Back up a Linux/FreeBSD/BSDRP host: collect config bundle over SSH."""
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
            bundle, hostname = _collect_bsdrp_bundle(client)
        else:
            bundle, hostname = _collect_host_bundle(client, device_type)
        client.close()
        # Re-detect identity from the bundle's hostname section (best-effort)
        identity = hostname or router.get("identity", "") or router.get("name", "")
        filename = filename_for(now, identity)
        out_path = out_dir / filename
        out_path.write_text(bundle, encoding="utf-8")
        return {
            "success": True,
            "filename": filename,
            "size": len(bundle.encode("utf-8")),
            "error": None,
            "identity": identity,
            "path": str(out_path),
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
    """Delete old .rsc files. retention: {daily, weekly, monthly} days."""
    retention = retention or {"daily": 7, "weekly": 30, "monthly": 365}
    now = time.time()
    deleted = 0
    if not BACKUP_DIR.exists():
        return 0
    for router_dir in BACKUP_DIR.iterdir():
        if not router_dir.is_dir():
            continue
        for f in router_dir.glob("*.rsc"):
            try:
                age_days = (now - f.stat().st_mtime) / 86400
                name = f.name
                if ".monthly." in name and age_days > retention["monthly"]:
                    f.unlink(); deleted += 1
                elif ".weekly." in name and age_days > retention["weekly"]:
                    f.unlink(); deleted += 1
                elif ".daily." in name and age_days > retention["daily"]:
                    f.unlink(); deleted += 1
            except Exception:
                pass
    return deleted


def cleanup_promoted_backups(router: dict, promoted_filename: str) -> int:
    """Delete lower-tier backups after a successful weekly/monthly snapshot."""
    if ".weekly." in promoted_filename:
        obsolete_marker = ".daily."
    elif ".monthly." in promoted_filename:
        obsolete_marker = ".weekly."
    else:
        return 0

    deleted = 0
    d = router_dir(router)
    if not d.exists():
        return 0
    for f in d.glob("*.rsc"):
        if f.name == promoted_filename or obsolete_marker not in f.name:
            continue
        try:
            f.unlink()
            deleted += 1
        except Exception:
            pass
    return deleted


def _file_info(d: Path, f: Path, ip: str, name: str) -> dict:
    stat = f.stat()
    return {
        "ip": ip,
        "name": name,
        "dir_name": d.name,
        "filename": f.name,
        "size": stat.st_size,
        "mtime": local_fromtimestamp(stat.st_mtime).isoformat(),
        "type": "monthly" if ".monthly." in f.name else (
            "weekly" if ".weekly." in f.name else "daily"
        ),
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
        for f in sorted(d.glob("*.rsc"), reverse=True):
            try:
                results.append(_file_info(d, f, ip, name))
            except Exception:
                pass
    results.sort(key=lambda x: x["mtime"], reverse=True)
    return results


def list_router_files(router: dict) -> list[dict]:
    """List .rsc files for a specific router."""
    d = router_dir(router)
    if not d.exists():
        return []
    results = []
    for f in sorted(d.glob("*.rsc"), reverse=True):
        try:
            results.append(_file_info(d, f, router["ip"], router["name"]))
        except Exception:
            pass
    return results


def get_backup_path(router: dict, filename: str) -> Path | None:
    """Resolve a backup file path. Returns None if not found or unsafe."""
    if "/" in filename or ".." in filename or filename.startswith("."):
        return None
    d = router_dir(router)
    path = (d / filename).resolve()
    if not str(path).startswith(str(d.resolve())):
        return None
    if not path.exists() or not path.is_file():
        return None
    return path


def find_backup_path_by_ip(ip: str, filename: str) -> Path | None:
    """Search any router dir matching the IP for the file. Handles folder rename gracefully."""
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
        if candidate.exists() and candidate.is_file():
            return candidate
    return None
