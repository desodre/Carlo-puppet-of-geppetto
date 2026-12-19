#!/usr/bin/env python3
"""Run a bounded native diagnostic command in a private, verified Android session."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import subprocess
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMANDS = {
    "doctor": ["doctor", "--json"],
    "version": ["--version"],
    "binder-probe": ["binder-probe"],
    "node-query-probe": ["node-query-probe"],
    "node-read-probe": ["node-read-probe"],
    "hierarchy-probe": ["hierarchy-probe"],
    "hierarchy-dump": ["hierarchy-dump"],
    "video-encode-probe": ["video-encode-probe"],
    "video-encode-dump": ["video-encode-dump"],
    "surface-parcel-probe": ["surface-parcel-probe"],
    "display-mirror-probe": ["display-mirror-probe"],
    "display-mirror-dump": ["display-mirror-dump"],
    "display-fault-probe": ["display-fault-probe"],
    "accessibility-tests": ["--test-threads=1", "--nocapture"],
    "video-tests": ["video::native::", "--test-threads=1", "--nocapture"],
    # One profile-gated snapshot through the library test harness; counters only.
    "hierarchy-tests": ["accessibility::hierarchy::android_", "--test-threads=1", "--nocapture"],
    "accessibility-probe": ["accessibility-probe"],
    "accessibility-hold": ["accessibility-probe", "--hold-ms", "10000"],
}
# Stdout of these commands is raw bytes: it goes to a caller-chosen file, never a report.
# The hierarchy dump is XML holding UI contents: it is handled the same way.
BINARY_COMMANDS = {"video-encode-dump", "display-mirror-dump", "hierarchy-dump"}
ABI_TARGETS = {"x86_64": "x86_64-linux-android", "arm64-v8a": "aarch64-linux-android"}

# Caller data is passed as positional shell arguments, never interpolated as code.
LAUNCH = """directory="$1"; shift
"$@" & child=$!
printf '%s\n' "$child" > "$directory/pid"
trap 'kill "$child" 2>/dev/null || :; wait "$child" 2>/dev/null || :' HUP INT TERM
wait "$child"; result=$?
rm -f "$directory/pid"
exit "$result"
"""
CLEANUP = """directory="$1"
if test -f "$directory/pid"; then
  pid=$(cat "$directory/pid" 2>/dev/null)
  if test -z "$pid"; then
    if test -f "$directory/pid"; then
      exit 65
    fi
  else
    case "$pid" in *[!0-9]*) exit 65;; esac
    actual=$(readlink "/proc/$pid/exe" 2>/dev/null || :)
    if test "$actual" = "$directory/carlo"; then
      kill "$pid" 2>/dev/null || :
      n=0
      while test "$n" -lt 10 && test "$(readlink "/proc/$pid/exe" 2>/dev/null || :)" = "$directory/carlo"; do
        sleep 0.1; n=$((n + 1))
      done
      if test "$(readlink "/proc/$pid/exe" 2>/dev/null || :)" = "$directory/carlo"; then
        kill -9 "$pid" 2>/dev/null || :
        n=0
        while test "$n" -lt 10 && test "$(readlink "/proc/$pid/exe" 2>/dev/null || :)" = "$directory/carlo"; do
          sleep 0.1; n=$((n + 1))
        done
        test "$(readlink "/proc/$pid/exe" 2>/dev/null || :)" != "$directory/carlo" || exit 75
      fi
    fi
  fi
fi
rm -rf "$directory"
test ! -e "$directory"
"""


class SessionError(RuntimeError):
    """A deployment failure with a safe, actionable message."""


class Adb:
    def __init__(self, serial: str):
        self.serial = serial

    def run(self, args: list[str], *, timeout: float = 15, check: bool = True, text: bool = True):
        return subprocess.run(
            ["adb", "-s", self.serial, *args],
            capture_output=True,
            text=text,
            timeout=timeout,
            check=check,
        )

    def shell(self, args: list[str], *, timeout: float = 15, check: bool = True, text: bool = True):
        return self.run(
            ["shell", "-T", shlex.join(args)], timeout=timeout, check=check, text=text
        )

    def popen(self, args: list[str]) -> subprocess.Popen:
        """Start a device command without waiting; the caller bounds and reaps it."""
        return subprocess.Popen(
            ["adb", "-s", self.serial, "shell", "-T", shlex.join(args)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )


def cleanup(adb: Adb, directory: str) -> None:
    if re.fullmatch(r"/data/local/tmp/carlo-[0-9a-f]{32}", directory) is None:
        raise SessionError("refusing cleanup outside an owned session directory")
    adb.shell(["sh", "-c", CLEANUP, "carlo-cleanup", directory], timeout=15)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        processes = adb.shell(["ps", "-A", "-o", "PID,ARGS"], timeout=5).stdout
        if directory not in processes:
            return
        time.sleep(0.05)
    raise SessionError("session processes did not exit after cleanup")


def resolve_artifact(adb: Adb, manifest_path: Path, allow_physical: bool) -> tuple[Path, dict]:
    """Authorize the device and pick the verified artifact for its ABI; changes nothing."""
    emulator = adb.shell(["getprop", "ro.kernel.qemu"]).stdout.strip() == "1"
    if not emulator and not allow_physical:
        raise SessionError(
            "physical device refused; explicit --allow-physical authorization required"
        )
    api = int(adb.shell(["getprop", "ro.build.version.sdk"]).stdout.strip())
    abi = adb.shell(["getprop", "ro.product.cpu.abi"]).stdout.strip()
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("schema_version") != 1 or api < manifest["android_api"]:
        raise SessionError("unsupported artifact manifest or Android API below its build floor")
    target = ABI_TARGETS.get(abi)
    artifact = next((entry for entry in manifest["artifacts"] if entry["target"] == target), None)
    if artifact is None:
        raise SessionError("manifest has no artifact for device ABI")
    binary = manifest_path.parent / artifact["file"]
    if hashlib.sha256(binary.read_bytes()).hexdigest() != artifact["sha256"]:
        raise SessionError("artifact SHA-256 does not match manifest")
    return binary, {"serial": adb.serial, "emulator": emulator, "android_api": api, "abi": abi}


def create_directory(adb: Adb) -> str:
    """Create an exclusive 0700 session directory. Ownership starts only after
    mkdir succeeds; never clean an existing path on failure."""
    directory = "/data/local/tmp/carlo-" + uuid.uuid4().hex
    adb.shell(["mkdir", "-m", "700", directory])
    return directory


def deploy(adb: Adb, binary: Path, directory: str) -> None:
    adb.run(["push", str(binary), directory + "/carlo"])
    adb.shell(["chmod", "700", directory + "/carlo"])


def run_session(
    adb: Adb,
    manifest_path: Path,
    command: str,
    timeout: float,
    allow_physical: bool,
    binary_output: Path | None = None,
) -> dict:
    raw_stdout = command in BINARY_COMMANDS
    if raw_stdout != (binary_output is not None):
        raise SessionError("binary output file is required for, and only for, binary commands")
    binary, report = resolve_artifact(adb, manifest_path, allow_physical)
    directory = create_directory(adb)
    report.update(
        {"session_directory": directory, "command": COMMANDS[command], "cleanup_removed": False}
    )
    failure = None
    try:
        deploy(adb, binary, directory)
        result = adb.shell(
            [
                "sh",
                "-c",
                LAUNCH,
                "carlo-launch",
                directory,
                directory + "/carlo",
                *COMMANDS[command],
            ],
            timeout=timeout,
            check=False,
            text=not raw_stdout,
        )
        if raw_stdout:
            binary_output.parent.mkdir(parents=True, exist_ok=True)
            binary_output.write_bytes(result.stdout)
            report.update(
                {
                    "exit_code": result.returncode,
                    "stdout_bytes": len(result.stdout),
                    "stdout_sha256": hashlib.sha256(result.stdout).hexdigest(),
                    "stderr": result.stderr.decode(errors="replace"),
                }
            )
        else:
            report.update(
                {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
            )
    except subprocess.TimeoutExpired:
        report.update({"exit_code": 124, "error": "agent command timed out"})
    except (subprocess.SubprocessError, OSError) as error:
        failure = error
    finally:
        try:
            cleanup(adb, directory)
            report["cleanup_removed"] = True
        except (subprocess.SubprocessError, OSError, SessionError) as error:
            if failure is None:
                failure = error
            else:
                report["cleanup_error"] = str(error)
    if failure is not None:
        raise SessionError("deployment or cleanup failed: " + str(failure)) from failure
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--manifest", type=Path, default=ROOT / "dist/manifest.json")
    parser.add_argument("--command", choices=COMMANDS, default="doctor")
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--allow-physical", action="store_true")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--binary-output", type=Path, help="file for raw stdout of binary commands")
    args = parser.parse_args()
    if not 0 < args.timeout <= 300:
        parser.error("timeout must be finite and in (0, 300] seconds")
    try:
        report = run_session(
            Adb(args.serial),
            args.manifest.resolve(),
            args.command,
            args.timeout,
            args.allow_physical,
            args.binary_output,
        )
    except (SessionError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"carlo-session: {error}\n")
    text = json.dumps(report, indent=2) + "\n"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text)
    print(text, end="")
    raise SystemExit(report["exit_code"])


if __name__ == "__main__":
    main()
