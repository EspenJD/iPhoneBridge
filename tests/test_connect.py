"""The one-session connect path, run through a stand-in for ssh so the real shell commands execute."""
import json
import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from iphonebridge import deployment, lifecycle, transport
from iphonebridge.listeners import listeners
from iphonebridge.runtime import Paths

CONNECTION = {"udid": "a" * 24}


class ConnectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.phone = self.root / "phone's dir"
        self.phone.mkdir()
        self.remote = str(self.root / "remote")
        artifacts = self.root / "device"
        artifacts.mkdir()
        self.binary, self.script = artifacts / "daemon", artifacts / "device-session.sh"
        self.binary.write_bytes(b"\x00daemon\n" * 4096)
        self.script.write_text('#!/bin/sh\necho "$@"\n')
        manifest = {"binary": {"sha256": deployment.digest(self.binary)},
                    "script_sha256": deployment.digest(self.script), "source": {"commit": "c" * 40}}
        ssh = self.root / "ssh"
        ssh.write_text('#!/bin/sh\nshift\nexec /bin/sh -c "$1"\n')
        ssh.chmod(0o755)
        tools = self.root / "tools"
        tools.mkdir()
        # The phone has the coreutils tool; the Mac's own sha256sum takes other options.
        (tools / "sha256sum").write_text('#!/bin/sh\nexec shasum -a 256 "$@"\n')
        (tools / "sha256sum").chmod(0o755)
        for target in (patch.object(deployment, "REMOTE", self.remote),
                       patch.object(deployment, "artifacts",
                                    return_value=(self.binary, self.script, manifest)),
                       patch.object(transport, "ssh_args", return_value=[str(ssh)]),
                       patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"})):
            target.start()
            self.addCleanup(target.stop)

    def start(self):
        info = {**deployment.expected(CONNECTION), "token": "b" * 32}
        command = deployment.start_command(info)
        self.assertTrue(command.startswith("test -d /var/jb || exit 61; "))
        return info, subprocess.run(["/bin/sh", "-c", command.replace("/var/jb", str(self.root))],
                                    capture_output=True, text=True)

    def test_session_starts_only_from_verified_files(self):
        self.assertEqual(self.start()[1].returncode, deployment.NEEDS_DEPLOY)
        deployment.deploy(CONNECTION)
        info, result = self.start()
        self.assertEqual((result.returncode, result.stdout),
                         (0, f"run {'b' * 32} {info['binary']}\n"), result.stderr)
        self.assertEqual(Path(info["binary"]).read_bytes(), self.binary.read_bytes())
        self.assertEqual(Path(info["binary"]).stat().st_mode & 0o777, 0o700)
        self.assertEqual(sorted(path.name for path in Path(self.remote).iterdir()),
                         ["device-session.sh", Path(info["binary"]).name])
        for changed in (Path(info["binary"]), Path(self.remote) / "device-session.sh"):
            with self.subTest(changed=changed.name):
                original = changed.read_bytes()
                changed.write_bytes(original + b"x")
                self.assertEqual(self.start()[1].returncode, deployment.NEEDS_DEPLOY)
                changed.write_bytes(original)
        self.assertEqual(self.start()[1].returncode, 0)

    def test_phone_without_a_jailbreak_is_refused_before_anything_runs(self):
        command = deployment.start_command({**deployment.expected(CONNECTION), "token": "b" * 32})
        result = subprocess.run(["/bin/sh", "-c", command.replace("/var/jb", str(self.root / "absent"))])
        self.assertEqual(result.returncode, 61)
        self.assertIn(61, deployment.NOT_STARTED)

    def test_deploy_never_touches_files_a_live_session_owns(self):
        (Path(self.remote) / "active").mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "Another bridge session"):
            deployment.deploy(CONNECTION)
        self.assertEqual([path.name for path in Path(self.remote).iterdir()], ["active"])

    def test_damaged_transfer_is_never_moved_into_place(self):
        with patch.object(deployment, "expected",
                          return_value={**deployment.expected(CONNECTION), "sha256": "0" * 64}), \
             self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            deployment.deploy(CONNECTION)
        self.assertEqual([path.suffix for path in Path(self.remote).iterdir()], [".new"])


class StartDeviceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.info = {"schema_version": 2, "token": "b" * 32, "remote_started": False, "connection": CONNECTION,
                     "binary": "/x/trollvncserver-0", "sha256": "0" * 64, "script_sha256": "1" * 64,
                     "source_commit": "c" * 40, "udid": "a" * 24}
        self.recorded = []
        for target in (patch.object(lifecycle, "WORK", self.data),
                       patch.object(lifecycle, "STATE", self.data / "state.json"),
                       patch.object(lifecycle, "PATHS", Paths(self.data, None, self.data, self.data)),
                       patch.object(lifecycle, "ssh_args", return_value=["ssh"]),
                       patch.object(lifecycle, "spawn", side_effect=self.spawn)):
            target.start()
            self.addCleanup(target.stop)

    def spawn(self, *args, **kwargs):
        # What is on disk at this moment decides whether a crash leaves the daemon recoverable.
        self.recorded.append(json.loads((self.data / "state.json").read_text())["remote_started"])
        return MagicMock(poll=MagicMock(return_value=self.codes.pop(0)))

    def test_ready_daemon_needs_no_deployment(self):
        self.codes = [None]
        with patch.object(lifecycle, "handshake", side_effect=[ConnectionRefusedError(), "IPBM/1"]):
            self.assertTrue(lifecycle._start_device(self.info))
        self.assertEqual(self.recorded, [True])
        self.assertTrue(lifecycle.state()["remote_started"])

    def test_exit_before_launch_leaves_no_remote_cleanup(self):
        for code, message in deployment.NOT_STARTED.items():
            self.codes = [code]
            with self.subTest(code=code), patch.object(lifecycle, "handshake", side_effect=ConnectionRefusedError()):
                if code == deployment.NEEDS_DEPLOY:
                    self.assertFalse(lifecycle._start_device(self.info))
                else:
                    with self.assertRaisesRegex(RuntimeError, message.split(";")[0]):
                        lifecycle._start_device(self.info)
                self.assertFalse(lifecycle.state()["remote_started"])

    def test_unexplained_exit_keeps_remote_cleanup_pending(self):
        self.codes = [255]
        with patch.object(lifecycle, "handshake", side_effect=ConnectionRefusedError()), \
             self.assertRaisesRegex(RuntimeError, "Device daemon exited"):
            lifecycle._start_device(self.info)
        self.assertTrue(lifecycle.state()["remote_started"])

    def test_connect_sends_a_missing_build_once(self):
        with patch.object(lifecycle.deployment, "artifacts"), patch.object(lifecycle, "available"), \
             patch.object(lifecycle, "_new_session", return_value=self.info), \
             patch.object(lifecycle.deployment, "expected", return_value={}), \
             patch.object(lifecycle.deployment, "deploy") as deploy, \
             patch.object(lifecycle, "status", return_value={"connected": True}), \
             patch.object(lifecycle, "_cleanup_failed_start") as cleanup, \
             patch.object(lifecycle, "_start_device", side_effect=[False, True]):
            self.assertEqual(lifecycle.connect()["deployment"]["sha256"], "0" * 64)
            deploy.assert_called_once()
            cleanup.assert_not_called()
            self.assertEqual(json.loads((self.data / "deployment.json").read_text())["udid"], "a" * 24)
        with patch.object(lifecycle.deployment, "artifacts"), patch.object(lifecycle, "available"), \
             patch.object(lifecycle, "_new_session", return_value=self.info), \
             patch.object(lifecycle.deployment, "expected", return_value={}), \
             patch.object(lifecycle.deployment, "deploy"), \
             patch.object(lifecycle, "_cleanup_failed_start") as cleanup, \
             patch.object(lifecycle, "_start_device", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "did not keep"):
                lifecycle.connect()
            cleanup.assert_called_once()


class ListenerTests(unittest.TestCase):
    def test_kernel_lookup_names_exactly_this_listener(self):
        with socket.socket() as four, socket.socket(socket.AF_INET6) as six, socket.socket() as bound:
            four.bind(("127.0.0.1", 0))
            four.listen(1)
            six.bind(("::1", 0))
            six.listen(1)
            bound.bind(("127.0.0.1", 0))  # Bound but not listening.
            port4, port6 = four.getsockname()[1], six.getsockname()[1]
            self.assertEqual(listeners(port4), {os.getpid(): {f"127.0.0.1:{port4}"}})
            self.assertEqual(listeners(port6), {os.getpid(): {f"[::1]:{port6}"}})
            self.assertEqual(listeners(bound.getsockname()[1]), {})
        self.assertEqual(listeners(port4), {})

    def test_kernel_lookup_agrees_with_lsof(self):
        with socket.socket() as sock:
            sock.bind(("", 0))
            sock.listen(1)
            port = sock.getsockname()[1]
            output = subprocess.run(["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"],
                                    check=True, capture_output=True, text=True).stdout.splitlines()
            found = {int(output[0][1:]): {line[1:] for line in output if line.startswith("n")}}
            self.assertEqual(listeners(port), found)


if __name__ == "__main__":
    unittest.main()
