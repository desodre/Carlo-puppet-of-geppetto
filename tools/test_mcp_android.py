"""Testes unitários do controlador Android para Carlo MCP Code Mode."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from carlo_protocol import VERSION, ProtocolError
from mcp_android import (
    AndroidConfig,
    AndroidController,
    AndroidOpError,
    encode_input_text,
)


class FakeAdb:
    def __init__(
        self,
        serial: str,
        *,
        emulator: bool = True,
        online: bool = True,
        api: int = 34,
        abi: str = "x86_64",
        release: str = "14",
        accessibility_enabled: str = "0",
        accessibility_services: str = "null",
        restore_enabled: str | None = None,
    ) -> None:
        self.serial = serial
        self.emulator = emulator
        self.online = online
        self.api = api
        self.abi = abi
        self.release = release
        self.accessibility_enabled = accessibility_enabled
        self.accessibility_services = accessibility_services
        self.restore_enabled = restore_enabled
        self.shell_calls: list[list[str]] = []
        self._accessibility_reads = 0

    def shell(self, args: list[str], *, timeout: float = 15, check: bool = True, text: bool = True):
        self.shell_calls.append(list(args))
        if not self.online:
            raise subprocess.CalledProcessError(1, ["adb", "-s", self.serial, "shell"])
        if args == ["getprop", "ro.kernel.qemu"]:
            return subprocess.CompletedProcess(args, 0, "1\n" if self.emulator else "0\n", "")
        if args == ["getprop", "ro.build.version.sdk"]:
            return subprocess.CompletedProcess(args, 0, f"{self.api}\n", "")
        if args == ["getprop", "ro.product.cpu.abi"]:
            return subprocess.CompletedProcess(args, 0, f"{self.abi}\n", "")
        if args == ["getprop", "ro.build.version.release"]:
            return subprocess.CompletedProcess(args, 0, f"{self.release}\n", "")
        if args == ["settings", "get", "secure", "accessibility_enabled"]:
            self._accessibility_reads += 1
            val = self.accessibility_enabled
            if self._accessibility_reads > 1 and self.restore_enabled is not None:
                val = self.restore_enabled
            return subprocess.CompletedProcess(args, 0, f"{val}\n", "")
        if args == ["settings", "get", "secure", "enabled_accessibility_services"]:
            return subprocess.CompletedProcess(args, 0, f"{self.accessibility_services}\n", "")
        if args and args[0] == "input":
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")


class FakeControlClient:
    def __init__(
        self,
        *,
        api: int = 34,
        abi: str = "x86_64",
        hierarchy_available: bool = True,
        xml_payload: bytes = b"<hierarchy><node text='secret-ui'/></hierarchy>",
        dump_error: ProtocolError | None = None,
    ) -> None:
        self.api = api
        self.abi = abi
        self.hierarchy_available = hierarchy_available
        self.xml_payload = xml_payload
        self.dump_error = dump_error
        self.calls: list[dict] = []
        self.dump_count = 0
        self.closed = False

    def call(self, message: dict) -> dict:
        self.calls.append(message)
        cmd = message.get("command")
        if cmd == "hello":
            return {
                "ok": True,
                "protocol": VERSION,
                "agent": {"name": "carlo", "version": "0.1.0"},
                "device": {"android_api": self.api, "abi": self.abi, "architecture": self.abi},
                "capabilities": [
                    {"name": "serve_protocol", "available": True, "reason": "ok"},
                    {
                        "name": "binder_hierarchy",
                        "available": self.hierarchy_available,
                        "reason": "ok" if self.hierarchy_available else "unsupported_profile",
                    },
                ],
                "limits": {"control_bytes": 64 * 1024, "payload_bytes": 8 * 1024 * 1024},
            }
        if cmd == "shutdown":
            return {"ok": True}
        return {"ok": True}

    def hierarchy_dump(self) -> bytes:
        self.dump_count += 1
        if self.dump_error is not None:
            raise self.dump_error
        return self.xml_payload

    def close(self) -> None:
        self.closed = True


class FakeServeSession:
    def __init__(
        self,
        adb: FakeAdb,
        binary: Path,
        *,
        fail_close: bool = False,
        forward_removed: bool = True,
    ) -> None:
        self.adb = adb
        self.binary = binary
        self.fail_close = fail_close
        self.forward_removed = forward_removed
        self.port = 12345
        self.started = False
        self.closed = False
        self.session = "a" * 32

    def start(self) -> dict:
        self.started = True
        return {"session": self.session, "transport": "filesystem"}

    def connect(self):
        return object()

    def track(self, client):
        return client

    def close(self) -> None:
        self.closed = True
        if self.fail_close:
            raise OSError("cleanup failed")


def _write_manifest(tmpdir: Path, *, target: str = "x86_64-linux-android", api: int = 29) -> Path:
    binary = tmpdir / "carlo-bin"
    data = b"fake-carlo-binary"
    binary.write_bytes(data)
    manifest = tmpdir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "android_api": api,
                "artifacts": [
                    {
                        "target": target,
                        "file": binary.name,
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                ],
            }
        )
    )
    return manifest


class AndroidConfigTests(unittest.TestCase):
    def test_allow_physical_requires_serial(self) -> None:
        with self.assertRaises(ValueError):
            AndroidConfig(serials=("emulator-5554",), allow_physical=frozenset({"R58X"}))

    def test_duplicate_serial_rejected(self) -> None:
        with self.assertRaises(ValueError):
            AndroidConfig(serials=("emulator-5554", "emulator-5554"))

    def test_invalid_serial_rejected(self) -> None:
        with self.assertRaises(AndroidOpError):
            AndroidConfig(serials=("bad serial; rm -rf /",))


class AndroidControllerTests(unittest.TestCase):
    def test_devices_only_lists_configured(self) -> None:
        cfg = AndroidConfig(
            serials=("emulator-5554", "phys-1"),
            allow_physical=frozenset({"phys-1"}),
        )
        ctrl = AndroidController(cfg, adb_factory=lambda s: FakeAdb(s))
        sess = ctrl.open_call_session()
        self.assertEqual(
            sess.devices(),
            [
                {"serial": "emulator-5554", "allowPhysical": False},
                {"serial": "phys-1", "allowPhysical": True},
            ],
        )
        self.assertEqual(sess.close(), [])

    def test_unauthorized_and_offline_and_physical_refused(self) -> None:
        adbs = {
            "emulator-5554": FakeAdb("emulator-5554", online=False),
            "phys-no": FakeAdb("phys-no", emulator=False),
            "phys-ok": FakeAdb("phys-ok", emulator=False),
        }
        cfg = AndroidConfig(
            serials=("emulator-5554", "phys-no", "phys-ok"),
            allow_physical=frozenset({"phys-ok"}),
        )
        ctrl = AndroidController(cfg, adb_factory=lambda s: adbs[s])
        sess = ctrl.open_call_session()

        with self.assertRaises(AndroidOpError) as ctx:
            sess.tap("unknown-device", 10, 20)
        self.assertEqual(ctx.exception.code, "unauthorized_device")

        with self.assertRaises(AndroidOpError) as ctx:
            sess.tap("emulator-5554", 10, 20)
        self.assertEqual(ctx.exception.code, "device_offline")

        with self.assertRaises(AndroidOpError) as ctx:
            sess.tap("phys-no", 10, 20)
        self.assertEqual(ctx.exception.code, "physical_device_refused")

        self.assertEqual(sess.tap("phys-ok", 10, 20), {"ok": True})
        self.assertEqual(sess.close(), [])

    def test_input_actions_and_validation(self) -> None:
        adb = FakeAdb("emulator-5554")
        cfg = AndroidConfig(serials=("emulator-5554",))
        ctrl = AndroidController(cfg, adb_factory=lambda s: adb)
        sess = ctrl.open_call_session()

        self.assertEqual(sess.tap("emulator-5554", 100, 200), {"ok": True})
        self.assertEqual(sess.swipe("emulator-5554", 10, 20, 30, 40, 250), {"ok": True})
        self.assertEqual(sess.press("emulator-5554", "HOME"), {"ok": True, "key": "HOME"})
        self.assertEqual(sess.type_text("emulator-5554", "hello world!"), {"ok": True})

        self.assertIn(["input", "tap", "100", "200"], adb.shell_calls)
        self.assertIn(["input", "swipe", "10", "20", "30", "40", "250"], adb.shell_calls)
        self.assertIn(["input", "keyevent", "KEYCODE_HOME"], adb.shell_calls)
        self.assertIn(["input", "text", "hello%sworld!"], adb.shell_calls)

        with self.assertRaises(AndroidOpError) as ctx:
            sess.press("emulator-5554", "POWER")
        self.assertEqual(ctx.exception.code, "invalid_argument")

        with self.assertRaises(AndroidOpError) as ctx:
            sess.type_text("emulator-5554", "100% safe")
        self.assertEqual(ctx.exception.code, "invalid_argument")

        with self.assertRaises(AndroidOpError) as ctx:
            encode_input_text("linha1\nlinha2")
        self.assertEqual(ctx.exception.code, "invalid_argument")

        with self.assertRaises(AndroidOpError) as ctx:
            sess.tap("emulator-5554", True, 10)
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(sess.close(), [])

    def test_hierarchy_lazy_reuse_and_teardown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = _write_manifest(Path(tmp))
            adb = FakeAdb("emulator-5554")
            created_sessions: list[FakeServeSession] = []
            client = FakeControlClient(xml_payload=b"<hierarchy><node text='ok'/></hierarchy>")

            def make_session(a, b):
                s = FakeServeSession(a, b)
                created_sessions.append(s)
                return s

            cfg = AndroidConfig(serials=("emulator-5554",), manifest_path=manifest)
            ctrl = AndroidController(
                cfg,
                adb_factory=lambda s: adb,
                serve_session_factory=make_session,
                control_client_factory=lambda conn, timeout=10: client,
            )
            sess = ctrl.open_call_session()
            xml1 = sess.hierarchy("emulator-5554")
            xml2 = sess.hierarchy("emulator-5554")
            self.assertEqual(xml1, "<hierarchy><node text='ok'/></hierarchy>")
            self.assertEqual(xml2, xml1)
            self.assertEqual(len(created_sessions), 1)
            self.assertEqual(client.dump_count, 2)

            info = sess.info("emulator-5554")
            self.assertTrue(info["hierarchyAvailable"])

            self.assertEqual(sess.close(), [])
            self.assertTrue(created_sessions[0].closed)
            self.assertIn({"command": "shutdown"}, client.calls)

    def test_hierarchy_unavailable_and_manifest_missing(self) -> None:
        adb = FakeAdb("emulator-5554")
        cfg_no_manifest = AndroidConfig(serials=("emulator-5554",))
        sess = AndroidController(cfg_no_manifest, adb_factory=lambda s: adb).open_call_session()
        with self.assertRaises(AndroidOpError) as ctx:
            sess.hierarchy("emulator-5554")
        self.assertEqual(ctx.exception.code, "manifest_missing")
        self.assertEqual(sess.close(), [])

        with tempfile.TemporaryDirectory() as tmp:
            manifest = _write_manifest(Path(tmp))
            client = FakeControlClient(hierarchy_available=False)
            sessions: list[FakeServeSession] = []
            cfg = AndroidConfig(serials=("emulator-5554",), manifest_path=manifest)
            ctrl = AndroidController(
                cfg,
                adb_factory=lambda s: adb,
                serve_session_factory=lambda a, b: sessions.append(FakeServeSession(a, b)) or sessions[-1],
                control_client_factory=lambda conn, timeout=10: client,
            )
            sess2 = ctrl.open_call_session()
            with self.assertRaises(AndroidOpError) as ctx:
                sess2.hierarchy("emulator-5554")
            self.assertEqual(ctx.exception.code, "hierarchy_unavailable")
            self.assertEqual(sess2.close(), [])
            self.assertTrue(sessions[0].closed)

    def test_physical_accessibility_refusal_and_restore_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = _write_manifest(Path(tmp), target="aarch64-linux-android")
            adb_busy = FakeAdb(
                "phys-1",
                emulator=False,
                api=36,
                abi="arm64-v8a",
                accessibility_enabled="1",
            )
            cfg = AndroidConfig(
                serials=("phys-1",),
                allow_physical=frozenset({"phys-1"}),
                manifest_path=manifest,
            )
            sess_busy = AndroidController(cfg, adb_factory=lambda s: adb_busy).open_call_session()
            with self.assertRaises(AndroidOpError) as ctx:
                sess_busy.hierarchy("phys-1")
            self.assertEqual(ctx.exception.code, "accessibility_in_use")
            self.assertEqual(sess_busy.close(), [])

            # Dispositivo físico sem serviço ativo, mas falha em restaurar baseline.
            adb_unrestored = FakeAdb(
                "phys-1",
                emulator=False,
                api=36,
                abi="arm64-v8a",
                accessibility_enabled="0",
                restore_enabled="1",
            )
            client = FakeControlClient(api=36, abi="arm64-v8a", hierarchy_available=True)
            sess_ok = AndroidController(
                cfg,
                adb_factory=lambda s: adb_unrestored,
                serve_session_factory=lambda a, b: FakeServeSession(a, b),
                control_client_factory=lambda conn, timeout=10: client,
            ).open_call_session()
            self.assertIn("<hierarchy>", sess_ok.hierarchy("phys-1"))
            # Patch rápido de RESTORE_POLLS/POLL não necessário se usarmos restored no teste?
            # Para evitar espera de 5s no teste unitário, testamos via monkeypatch de mcp_android.restored.
            import mcp_android

            orig_restored = mcp_android.restored
            try:
                mcp_android.restored = lambda _adb, _base: False
                self.assertEqual(sess_ok.close(), ["accessibility_not_restored"])
            finally:
                mcp_android.restored = orig_restored

    def test_expired_deadline_prevents_mutation_and_forward_removed_checked(self) -> None:
        import time

        adb = FakeAdb("emulator-5554")
        cfg = AndroidConfig(serials=("emulator-5554",))
        sess = AndroidController(cfg, adb_factory=lambda s: adb).open_call_session()
        with self.assertRaises(AndroidOpError) as ctx:
            sess.tap("emulator-5554", 10, 20, deadline=time.monotonic() - 1.0)
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertEqual(adb.shell_calls, [])
        self.assertEqual(sess.close(), [])

        with tempfile.TemporaryDirectory() as tmp:
            manifest = _write_manifest(Path(tmp))
            adb2 = FakeAdb("emulator-5554")
            client = FakeControlClient()
            cfg2 = AndroidConfig(serials=("emulator-5554",), manifest_path=manifest)
            ctrl2 = AndroidController(
                cfg2,
                adb_factory=lambda s: adb2,
                serve_session_factory=lambda a, b: FakeServeSession(a, b, forward_removed=False),
                control_client_factory=lambda conn, timeout=10: client,
            )
            sess2 = ctrl2.open_call_session()
            # info() antes do handshake não deve abrir serve nem hashear artefato.
            info = sess2.info("emulator-5554")
            self.assertEqual(info["hierarchyReason"], "requires_serve_handshake")
            sess2.hierarchy("emulator-5554")
            self.assertEqual(sess2.close(), ["cleanup_failed"])

    def test_close_switches_deadline_and_closes_all_handles_best_effort(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as tmp:
            manifest = _write_manifest(Path(tmp))
            adbs = {"emu-1": FakeAdb("emu-1"), "emu-2": FakeAdb("emu-2")}
            sessions: list[FakeServeSession] = []

            def make_sess(adb, binary):
                # Primeiro handle falha no close; segundo deve fechar mesmo assim.
                s = FakeServeSession(adb, binary, fail_close=(len(sessions) == 0))
                sessions.append(s)
                return s

            cfg = AndroidConfig(serials=("emu-1", "emu-2"), manifest_path=manifest)
            ctrl = AndroidController(
                cfg,
                adb_factory=lambda s: adbs[s],
                serve_session_factory=make_sess,
                control_client_factory=lambda conn, timeout=10, deadline=None: FakeControlClient(),
            )
            sess = ctrl.open_call_session()
            # Abre duas sessões com deadline curto que expira antes do close().
            short_dl = time.monotonic() + 0.05
            sess.hierarchy("emu-1", deadline=short_dl)
            sess.hierarchy("emu-2", deadline=short_dl)
            time.sleep(0.06)
            # Mesmo após deadline de execução expirado, close() usa prazo próprio e fecha ambos.
            errs = sess.close(cleanup_deadline=time.monotonic() + 2.0)
            self.assertEqual(errs, ["cleanup_failed"])
            self.assertTrue(sessions[0].closed)
            self.assertTrue(sessions[1].closed)

    def test_raw_socket_closed_if_control_client_constructor_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = _write_manifest(Path(tmp))
            adb = FakeAdb("emulator-5554")
            raw_sock = type("Sock", (), {"closed": False, "close": lambda self: setattr(self, "closed", True)})()

            class SockSession(FakeServeSession):
                def connect(self, *, deadline=None):
                    return raw_sock

            def failing_client(_conn, timeout=10, deadline=None):
                raise OSError("client init failed")

            cfg = AndroidConfig(serials=("emulator-5554",), manifest_path=manifest)
            ctrl = AndroidController(
                cfg,
                adb_factory=lambda s: adb,
                serve_session_factory=lambda a, b: SockSession(a, b),
                control_client_factory=failing_client,
            )
            sess = ctrl.open_call_session()
            with self.assertRaises(AndroidOpError) as ctx:
                sess.hierarchy("emulator-5554")
            self.assertEqual(ctx.exception.code, "session_error")
            self.assertTrue(raw_sock.closed)
            self.assertEqual(sess.close(), [])

    def test_serve_session_reconcile_forward_only_removes_own_target(self) -> None:
        from serve_session import ServeSession

        class ReconcileAdb:
            def __init__(self) -> None:
                self.serial = "emu-1"
                self.removed: list[str] = []

            def run(self, args: list[str], *, timeout: float = 15, check: bool = True, text: bool = True):
                if args == ["forward", "--list"]:
                    out = (
                        "emu-2 tcp:11111 localabstract:carlo-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
                        "emu-1 tcp:22222 localabstract:carlo-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n"
                        "emu-1 tcp:33333 localabstract:carlo-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
                    )
                    return subprocess.CompletedProcess(args, 0, out, "")
                if args[:2] == ["forward", "--remove"]:
                    self.removed.append(args[2])
                    return subprocess.CompletedProcess(args, 0, "", "")
                return subprocess.CompletedProcess(args, 0, "", "")

            def shell(self, args: list[str], *, timeout: float = 15, check: bool = True, text: bool = True):
                return subprocess.CompletedProcess(args, 0, "", "")

        adb = ReconcileAdb()
        s = ServeSession.__new__(ServeSession)
        s.adb = adb
        s.directory = "/data/local/tmp/carlo-" + ("a" * 32)
        s.port = None
        s.forward_removed = None
        s._forward_target = "localabstract:carlo-" + ("a" * 32)
        s.process = None
        s.closers = []
        s._reconcile_forward()
        self.assertEqual(adb.removed, ["tcp:33333"])
        self.assertTrue(s.forward_removed)

    def test_multi_device_setup_failure_and_restore_preserve_second_handle_budget(self) -> None:
        import mcp_android

        clock = [100.0]
        orig_monotonic = mcp_android.time.monotonic
        try:
            mcp_android.time.monotonic = lambda: clock[0]
            with tempfile.TemporaryDirectory() as tmp:
                manifest = _write_manifest(Path(tmp))
                adbs = {"emu-1": FakeAdb("emu-1"), "emu-2": FakeAdb("emu-2")}
                close_deadlines: list[tuple[str, float | None, float]] = []

                class TimedSession(FakeServeSession):
                    def __init__(self, adb, binary, *, fail_start: bool = False):
                        super().__init__(adb, binary)
                        self.fail_start = fail_start

                    def start(self, *, deadline=None):
                        if self.fail_start:
                            raise OSError("setup boom")
                        return super().start()

                    def close(self, *, deadline=None, grace=0.0):
                        close_deadlines.append((self.adb.serial, deadline, clock[0]))
                        # Simula cleanup do setup falho consumindo exatamente até seu deadline.
                        if self.fail_start and deadline is not None:
                            clock[0] = deadline
                        self.closed = True

                cfg = AndroidConfig(serials=("emu-1", "emu-2"), manifest_path=manifest)
                ctrl = AndroidController(
                    cfg,
                    adb_factory=lambda s: adbs[s],
                    serve_session_factory=lambda a, b: TimedSession(a, b, fail_start=(a.serial == "emu-2")),
                    control_client_factory=lambda conn, timeout=10, deadline=None: FakeControlClient(),
                )
                # wall_deadline = 104.0 (4s restantes).
                sess = ctrl.open_call_session(wall_deadline=104.0)
                sess.hierarchy("emu-1", deadline=102.0)
                with self.assertRaises(AndroidOpError) as ctx:
                    sess.hierarchy("emu-2", deadline=102.0)
                self.assertEqual(ctx.exception.code, "session_error")
                # Setup falho em emu-2 recebeu metade do saldo (102.0), deixando 2.0s positivos para emu-1!
                self.assertEqual(close_deadlines[0][0], "emu-2")
                self.assertAlmostEqual(close_deadlines[0][1] or 0.0, 102.0)
                errs = sess.close(cleanup_deadline=104.0)
                self.assertEqual(errs, [])
                self.assertEqual(close_deadlines[1][0], "emu-1")
                self.assertGreater((close_deadlines[1][1] or 0.0) - close_deadlines[1][2], 0.0)
        finally:
            mcp_android.time.monotonic = orig_monotonic


if __name__ == "__main__":
    unittest.main()
