"""USB discovery and key-only SSH using a device-specific host-key identity."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess

from . import settings
from .runtime import PATHS

SSH_PORT = settings.DEFAULT_SSH_PORT  # Each recorded connection carries the port it actually uses.
PEER = "mobile@127.0.0.1"


def run(args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True,
                          timeout=kwargs.pop("timeout", 15), **kwargs).stdout.strip()


def identifiers(paths=PATHS):
    output = run([paths.tool("idevice_id"), "-l"])
    ids = sorted(set(line.strip() for line in output.splitlines() if line.strip()))
    if len(ids) > 32 or any(not settings.UDID_PATTERN.fullmatch(item) for item in ids):
        raise RuntimeError("USB discovery returned an invalid device list")
    return ids


def together(*calls):
    """Run independent local tools at once; results keep their order and the first error is raised."""
    with ThreadPoolExecutor(len(calls)) as pool:
        return [future.result() for future in [pool.submit(call) for call in calls]]


def devices(paths=PATHS):
    config = settings.load(paths)
    entries = []
    ids = identifiers(paths)
    for udid in ids:
        try:
            name, ios = together(*(lambda key=key: run([paths.tool("ideviceinfo"), "-u", udid, "-k", key], timeout=5)
                                   for key in ("DeviceName", "ProductVersion")))
            entries.append({"udid": udid, "name": name, "ios": ios, "compatible": ios == settings.SUPPORTED_IOS})
        except (OSError, subprocess.SubprocessError):
            entries.append({"udid": udid, "name": "iPhone", "ios": None, "compatible": False,
                            "error": "Unlock the phone and trust this Mac to read device details"})
    selected = config["udid"] if config["udid"] in ids else (ids[0] if not config["udid"] and len(ids) == 1 else None)
    return {"devices": entries, "selected_udid": selected,
            "selection_required": len(ids) > 1 and selected is None, "settings": config}


def connection_snapshot(config, udid, paths=PATHS):
    values = settings.validate(config, check_identity=True)
    settings.select_device([udid], udid)
    return {"udid": udid, "identity": values["identity"], "ssh_port": settings.ssh_port(values),
            "known_hosts": str(paths.data / "known_hosts")}


def ssh_args(connection):
    if not isinstance(connection, dict):
        raise RuntimeError("Missing saved USB connection identity")
    udid = connection.get("udid")
    if not isinstance(udid, str) or not settings.UDID_PATTERN.fullmatch(udid):
        raise RuntimeError("Invalid saved device identity")
    port = connection.get("ssh_port")
    if not settings.valid_ssh_port(port):
        raise RuntimeError("Saved connection does not record a valid bridge-owned USB SSH port")
    hosts = Path(connection.get("known_hosts", ""))
    if not hosts.is_absolute() or any(value in str(hosts) for value in ("\x00", "\n", "\r")):
        raise RuntimeError("Invalid saved host-key path")
    # OpenSSH accepts several known-hosts paths; quote spaces inside its -o syntax.
    hosts_option = str(hosts).replace("\\", "\\\\").replace('"', '\\"')
    args = ["/usr/bin/ssh", "-T", "-F", "/dev/null", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
            "-o", "StrictHostKeyChecking=accept-new", "-o", f'UserKnownHostsFile="{hosts_option}"',
            "-o", f"HostKeyAlias=iphonebridge-{udid}", "-p", str(port)]
    identity = connection.get("identity")
    if identity:
        settings.validate({"identity": identity})
        args += ["-i", identity, "-o", "IdentitiesOnly=yes"]
    return args


def remote(command, connection, **kwargs):
    return run([*ssh_args(connection), PEER, command], **kwargs)


def verify_phone(connection, paths=PATHS):
    """Pairing and iOS version, read over USB without opening an SSH session."""
    udid = connection["udid"]
    if udid not in identifiers(paths):
        raise RuntimeError("The selected iPhone is no longer connected over USB")
    _, version = together(
        lambda: run([paths.tool("idevicepair"), "-u", udid, "validate"]),
        lambda: run([paths.tool("ideviceinfo"), "-u", udid, "-k", "ProductVersion"]))
    if version != settings.SUPPORTED_IOS:
        raise RuntimeError(f"iOS {version} is not supported by this build; this release is verified for iOS {settings.SUPPORTED_IOS}")
    return version
