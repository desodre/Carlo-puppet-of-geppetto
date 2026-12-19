"""Deployment safety and cleanup behavior without a device."""

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from android_session import (
    BINARY_COMMANDS,
    COMMANDS,
    LAUNCH,
    Adb,
    SessionError,
    cleanup,
    run_session,
)


class FakeAdb:
    serial = "emulator-test"

    def __init__(self, *, emulator=True, failure=None, collision=False):
        self.emulator, self.failure, self.collision = emulator, failure, collision
        self.calls = []

    def shell(self, args, **kwargs):
        self.calls.append(args)
        if args[:1] == ["getprop"]:
            values = {
                "ro.kernel.qemu": "1" if self.emulator else "0",
                "ro.build.version.sdk": "34",
                "ro.product.cpu.abi": "x86_64",
            }
            return subprocess.CompletedProcess(args, 0, values[args[1]] + "\n", "")
        if args[0] == "mkdir" and self.collision:
            raise subprocess.CalledProcessError(1, args)
        if args[:3] == ["sh", "-c", LAUNCH]:
            if self.failure:
                raise self.failure
            if kwargs.get("text") is False:
                return subprocess.CompletedProcess(args, 0, b"\x00\x00\x01\xff", b"")
            return subprocess.CompletedProcess(args, 69, "", "unavailable")
        return subprocess.CompletedProcess(args, 0, "", "")

    def run(self, args, **kwargs):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / "carlo").write_bytes(b"native-binary-fixture")
        self.manifest = root / "manifest.json"
        self.manifest.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "android_api": 29,
                    "artifacts": [
                        {
                            "target": "x86_64-linux-android",
                            "file": "carlo",
                            "sha256": hashlib.sha256((root / "carlo").read_bytes()).hexdigest(),
                        }
                    ],
                }
            )
        )

    def test_physical_device_refused_before_deployment(self):
        adb = FakeAdb(emulator=False)
        with self.assertRaises(SessionError):
            run_session(adb, self.manifest, "doctor", 1, False)
        self.assertEqual(len(adb.calls), 1)

    def test_nonzero_agent_exit_keeps_its_code_and_cleans_session(self):
        adb = FakeAdb()
        result = run_session(adb, self.manifest, "doctor", 1, False)
        self.assertEqual(result["exit_code"], 69)
        # A blocking `serve` has no place in a run-to-completion session.
        self.assertNotIn("serve", COMMANDS)
        self.assertTrue(result["cleanup_removed"])
        self.assertTrue(any(len(call) > 3 and call[3] == "carlo-cleanup" for call in adb.calls))

    def test_binder_probe_uses_bounded_launch_and_existing_cleanup(self):
        adb = FakeAdb()
        result = run_session(adb, self.manifest, "binder-probe", 1, False)
        self.assertEqual(result["command"], ["binder-probe"])
        self.assertTrue(result["cleanup_removed"])
        launch = next(call for call in adb.calls if call[:3] == ["sh", "-c", LAUNCH])
        self.assertEqual(launch[-1], "binder-probe")

    def test_binary_stdout_goes_only_to_the_requested_file(self):
        adb, output = FakeAdb(), Path(self.temp.name) / "out/stream.h264"
        result = run_session(adb, self.manifest, "video-encode-dump", 1, False, output)
        self.assertEqual(output.read_bytes(), b"\x00\x00\x01\xff")
        self.assertEqual(result["stdout_bytes"], 4)
        self.assertEqual(result["stdout_sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
        self.assertNotIn("stdout", result)
        self.assertTrue(result["cleanup_removed"])
        json.dumps(result)
        self.assertEqual(
            BINARY_COMMANDS, {"video-encode-dump", "display-mirror-dump", "hierarchy-dump"}
        )
        self.assertEqual(COMMANDS["display-mirror-probe"], ["display-mirror-probe"])
        self.assertEqual(COMMANDS["display-mirror-dump"], ["display-mirror-dump"])
        self.assertEqual(COMMANDS["display-fault-probe"], ["display-fault-probe"])
        for command, path in [
            ("video-encode-dump", None),
            ("display-mirror-dump", None),
            ("hierarchy-dump", None),
            ("hierarchy-probe", output),
            ("hierarchy-tests", output),
            ("display-mirror-probe", output),
            ("doctor", output),
        ]:
            adb = FakeAdb()
            with self.assertRaises(SessionError):
                run_session(adb, self.manifest, command, 1, False, path)
            self.assertEqual(adb.calls, [])

    def test_hierarchy_dump_is_file_only_and_its_test_run_is_filtered(self):
        adb, output = FakeAdb(), Path(self.temp.name) / "out/hierarchy.xml"
        result = run_session(adb, self.manifest, "hierarchy-dump", 1, False, output)
        self.assertEqual(result["command"], ["hierarchy-dump"])
        self.assertEqual(result["stdout_bytes"], len(output.read_bytes()))
        # UI contents never enter the JSON report, only their size and digest.
        self.assertNotIn("stdout", result)
        self.assertTrue(result["cleanup_removed"])
        adb = FakeAdb()
        result = run_session(adb, self.manifest, "hierarchy-probe", 1, False)
        self.assertEqual(result["command"], ["hierarchy-probe"])
        self.assertIn("stdout", result)
        self.assertEqual(
            COMMANDS["hierarchy-tests"],
            ["accessibility::hierarchy::android_", "--test-threads=1", "--nocapture"],
        )
        # The unfiltered harness run is unchanged.
        self.assertEqual(COMMANDS["accessibility-tests"], ["--test-threads=1", "--nocapture"])

    def test_timeout_and_push_failure_both_clean_owned_directory(self):
        adb = FakeAdb(failure=subprocess.TimeoutExpired("adb", 1))
        result = run_session(adb, self.manifest, "doctor", 1, False)
        self.assertEqual(result["exit_code"], 124)
        self.assertTrue(result["cleanup_removed"])
        adb = FakeAdb()
        with patch.object(adb, "run", side_effect=subprocess.CalledProcessError(1, "push")):
            with self.assertRaises(SessionError):
                run_session(adb, self.manifest, "doctor", 1, False)
        self.assertTrue(any(len(call) > 3 and call[3] == "carlo-cleanup" for call in adb.calls))

    def test_collision_does_not_clean_a_directory_we_did_not_create(self):
        adb = FakeAdb(collision=True)
        with self.assertRaises(subprocess.CalledProcessError):
            run_session(adb, self.manifest, "doctor", 1, False)
        self.assertFalse(any(call[0] == "sh" for call in adb.calls))

    def test_hash_mismatch_refuses_before_mkdir(self):
        (self.manifest.parent / "carlo").write_bytes(b"changed")
        adb = FakeAdb()
        with self.assertRaises(SessionError):
            run_session(adb, self.manifest, "doctor", 1, False)
        self.assertFalse(any(call[0] == "mkdir" for call in adb.calls))

    def test_cleanup_rejects_paths_outside_our_session_prefix(self):
        for directory in [
            "/data/local/tmp",
            "/data/local/tmp/carlo-../other",
            "/data/local/tmp/carlo-" + "a" * 32 + "/..",
        ]:
            with self.assertRaises(SessionError):
                cleanup(FakeAdb(), directory)

    def test_shell_caller_data_is_quoted_before_device_reparse(self):
        with patch("android_session.subprocess.run") as run:
            Adb("serial").shell(["echo", "$(sensitive)", "a b"])
            self.assertEqual(
                run.call_args.args[0],
                ["adb", "-s", "serial", "shell", "-T", "echo '$(sensitive)' 'a b'"],
            )


    def test_cleanup_handles_vanishing_pid_and_still_rejects_persistent_invalid_pid(self):
        from android_session import CLEANUP

        # 1. Persistent empty pid file must still exit 65.
        d1 = Path(self.temp.name) / "carlo-empty-pid"
        d1.mkdir()
        (d1 / "pid").write_text("")
        res1 = subprocess.run(["sh", "-c", CLEANUP, "carlo-cleanup", str(d1)], capture_output=True)
        self.assertEqual(res1.returncode, 65)
        self.assertTrue(d1.exists())

        # 2. Persistent non-numeric pid file must still exit 65.
        d2 = Path(self.temp.name) / "carlo-bad-pid"
        d2.mkdir()
        (d2 / "pid").write_text("not-a-pid\n")
        res2 = subprocess.run(["sh", "-c", CLEANUP, "carlo-cleanup", str(d2)], capture_output=True)
        self.assertEqual(res2.returncode, 65)
        self.assertTrue(d2.exists())

        # 3. No pid file (already removed by LAUNCH) removes directory cleanly.
        d3 = Path(self.temp.name) / "carlo-no-pid"
        d3.mkdir()
        res3 = subprocess.run(["sh", "-c", CLEANUP, "carlo-cleanup", str(d3)], capture_output=True)
        self.assertEqual(res3.returncode, 0)
        self.assertFalse(d3.exists())


if __name__ == "__main__":
    unittest.main()
