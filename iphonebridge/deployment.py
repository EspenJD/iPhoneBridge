"""Deploy only the bundled verified daemon into its private mobile directory."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shlex
import subprocess

from .runtime import PATHS
from . import transport

REMOTE = "/var/mobile/Media/iPhoneBridge"
# Exit codes of the start command that mean no daemon was launched.
NEEDS_DEPLOY = 60
NOT_STARTED = {
    40: "The phone rejected the session token",
    46: "The phone rejected the daemon path",
    47: "Another bridge session still owns the daemon on this phone; stop it where it was started",
    NEEDS_DEPLOY: "The phone did not keep the daemon it was sent",
    61: "This iPhone has no /var/jb; a rootless jailbreak is required",
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def artifacts(paths=PATHS):
    manifest_path = paths.device / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text())
        binary = paths.device / "trollvncserver"
        script = paths.device / "device-session.sh"
    elif not paths.contents:
        # Source developer workflow may use its pre-existing setup manifest.
        manifest = json.loads((paths.root / "work/build-manifest.json").read_text())
        binary = Path(manifest["binary"]["path"])
        script = paths.root / "iphonebridge/device-session.sh"
        manifest = {**manifest, "script_sha256": digest(script)}
    else:
        raise RuntimeError("App is missing its verified device artifact; rebuild or reinstall it")
    if manifest.get("schema_version") != 1:
        raise RuntimeError("Unsupported device-artifact manifest version")
    if not binary.is_file() or digest(binary) != manifest["binary"]["sha256"]:
        raise RuntimeError("Device artifact does not match its build manifest")
    if not script.is_file() or digest(script) != manifest["script_sha256"]:
        raise RuntimeError("Device session script does not match its build manifest")
    if not manifest.get("source", {}).get("commit"):
        raise RuntimeError("Device artifact has no source provenance")
    return binary, script, manifest


def _matches(files):
    """Shell test that every (sha256, path) on the phone has exactly those contents."""
    lines = shlex.join(f"{sha}  {path}" for sha, path in files)
    return f"printf '%s\\n' {lines} | sha256sum -c --status 2>/dev/null"


def _transfer(source, sha, target, connection):
    # SSH stdin avoids scp's separate configuration and preserves all SSH checks. The phone hashes the
    # file it wrote, and only a match is moved into place.
    new = target + ".new"
    command = (f"umask 077 && mkdir -p {REMOTE} && test ! -d {REMOTE}/active || exit 47; "
               f"cat > {shlex.quote(new)} && {{ {_matches([(sha, new)])} || exit {NEEDS_DEPLOY}; }} && "
               f"chmod 700 {shlex.quote(new)} && mv {shlex.quote(new)} {shlex.quote(target)}")
    with source.open("rb") as data:
        result = subprocess.run([*transport.ssh_args(connection), transport.PEER, command], stdin=data,
                                capture_output=True, timeout=30)
    if result.returncode == NEEDS_DEPLOY:
        raise RuntimeError("Transferred device file checksum mismatch")
    if result.returncode in NOT_STARTED:
        raise RuntimeError(NOT_STARTED[result.returncode])
    result.check_returncode()


def expected(connection, paths=PATHS):
    """The build this instance runs, and where it belongs on the phone."""
    _, _, manifest = artifacts(paths)
    sha = manifest["binary"]["sha256"]
    return {"binary": f"{REMOTE}/trollvncserver-{sha[:16]}", "sha256": sha,
            "script_sha256": manifest["script_sha256"], "source_commit": manifest["source"]["commit"],
            "udid": connection["udid"]}


def start_command(info):
    """Verify the files already on the phone and become the session, all in one SSH command."""
    script = f"{REMOTE}/device-session.sh"
    return (f"test -d /var/jb || exit 61; "
            f"{_matches([(info['sha256'], info['binary']), (info['script_sha256'], script)])} "
            f"|| exit {NEEDS_DEPLOY}; exec {shlex.join([script, 'run', info['token'], info['binary']])}")


def deploy(connection, paths=PATHS):
    binary, script, _ = artifacts(paths)
    info = expected(connection, paths)
    _transfer(binary, info["sha256"], info["binary"], connection)
    _transfer(script, info["script_sha256"], f"{REMOTE}/device-session.sh", connection)
    return info


def record(info, paths=PATHS):
    """Keep the identity of the build the phone was last verified to hold."""
    info = {key: info[key] for key in ("binary", "sha256", "script_sha256", "source_commit", "udid")}
    paths.ensure_data()
    path = paths.data / "deployment.json"
    temporary = path.with_suffix(".new")
    temporary.write_text(json.dumps(info, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)
    return info
