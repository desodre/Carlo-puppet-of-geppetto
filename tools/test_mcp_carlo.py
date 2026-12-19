"""Testes unitários e de integração do servidor MCP stdio Code Mode."""

from __future__ import annotations

import importlib.util
import io
import json
import shutil
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any

from mcp_android import AndroidConfig, AndroidController, AndroidOpError
from mcp_carlo import (
    LATEST_PROTOCOL_VERSION,
    MAX_RPC_LINE_BYTES,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpServer,
    negotiate_protocol_version,
    parse_args,
)
from mcp_sandbox import SandboxConfig, SandboxError, SandboxRunner, build_bwrap_command
from test_mcp_android import FakeAdb


class FakeRunner(SandboxRunner):
    """Executor determinístico para testar o protocolo MCP sem QuickJS/bwrap."""

    def __init__(self, handler) -> None:
        super().__init__(SandboxConfig())
        self._handler = handler

    def run(self, code: str, dispatcher, *, deadline=None, wakeup_fd=None, should_stop=None) -> Any:
        return self._handler(code, dispatcher)


class McpProtocolTests(unittest.TestCase):
    def test_cli_validation(self) -> None:
        args = parse_args(
            [
                "--serial",
                "emulator-5554",
                "--serial",
                "phys-1",
                "--allow-physical",
                "phys-1",
            ]
        )
        self.assertEqual(args.android_config.serials, ("emulator-5554", "phys-1"))
        self.assertEqual(args.android_config.allow_physical, frozenset({"phys-1"}))

        with self.assertRaises(SystemExit):
            parse_args(["--serial", "emulator-5554", "--allow-physical", "other-device"])

        min_args = parse_args(["--serial", "emulator-5554", "--timeout", "5"])
        cfg = SandboxConfig(wall_timeout=min_args.timeout)
        self.assertGreater(cfg.wall_timeout - cfg.effective_cleanup_reserve(), 0.0)

    def test_protocol_version_negotiation(self) -> None:
        for version in SUPPORTED_PROTOCOL_VERSIONS:
            self.assertEqual(negotiate_protocol_version(version), version)
        self.assertEqual(negotiate_protocol_version("2099-01-01"), LATEST_PROTOCOL_VERSION)
        self.assertEqual(negotiate_protocol_version(None), LATEST_PROTOCOL_VERSION)

    def test_strict_ids_handshake_json_bounds_and_framing_recovery(self) -> None:
        adb = FakeAdb("emulator-5554")
        cfg = AndroidConfig(serials=("emulator-5554",))
        ctrl = AndroidController(cfg, adb_factory=lambda s: adb)
        server = McpServer(ctrl, FakeRunner(lambda _c, _d: 1))

        # tools/call antes do handshake é recusado.
        pre = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "code", "arguments": {"code": "async () => 1"}},
            }
        )
        assert pre is not None
        self.assertEqual(pre["error"]["code"], -32002)

        # IDs inválidos (bool, None, dict, float) são recusados.
        for bad_id in (True, None, {"a": 1}, 1.5):
            resp = server.handle_message({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
            assert resp is not None
            self.assertEqual(resp["error"]["code"], -32600)

        # initialize com protocolVersion não-string é recusado.
        bad_init = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": 123},
            }
        )
        assert bad_init is not None
        self.assertEqual(bad_init["error"]["code"], -32602)

        # NaN, profundidade excessiva e linha == MAX_RPC_LINE_BYTES + 1 terminando em \n.
        deep = "[" * 70 + "]" * 70
        oversized_with_nl = "a" * MAX_RPC_LINE_BYTES + "\n"
        stream_data = (
            '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":NaN}}\n'
            + deep
            + "\n"
            + oversized_with_nl
            + '{"jsonrpc":"2.0","id":"ok-after","method":"ping"}\n'
        )
        stdin = io.BytesIO(stream_data.encode("utf-8"))
        stdout = io.BytesIO()
        srv2 = McpServer(ctrl, FakeRunner(lambda _c, _d: 1), stdin=stdin, stdout=stdout)
        self.assertEqual(srv2.serve_forever(), 0)
        resps = [json.loads(line) for line in stdout.getvalue().decode("utf-8").splitlines()]
        self.assertEqual(len(resps), 4)
        self.assertEqual(resps[0]["error"]["code"], -32700)
        self.assertEqual(resps[1]["error"]["code"], -32700)
        self.assertEqual(resps[2]["error"]["code"], -32600)
        self.assertEqual(resps[3]["id"], "ok-after")
        self.assertEqual(resps[3]["result"], {})

    def test_stdio_session_list_call_recovery_and_eof(self) -> None:
        adb = FakeAdb("emulator-5554")
        cfg = AndroidConfig(serials=("emulator-5554",))
        ctrl = AndroidController(cfg, adb_factory=lambda s: adb)

        def fake_exec(code: str, dispatch) -> Any:
            if "LEAK_SECRET_UI" in code:
                raise SandboxError("SENTINEL_LEAK_CODE")
            devs = dispatch("devices", [], 9999999999.0)
            serial = devs[0]["serial"]
            info = dispatch("info", [serial], 9999999999.0)
            if info["emulator"]:
                dispatch("press", [serial, "HOME"], 9999999999.0)
            return {"serial": serial, "api": info["androidApi"], "branch": "emulator"}

        lines = [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "{linha-invalida-json",
            json.dumps({"jsonrpc": "2.0", "id": "ping-1", "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "code", "arguments": {"code": "async () => 1"}},
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "code",
                        "arguments": {"code": "async () => { /* LEAK_SECRET_UI */ }"},
                    },
                }
            ),
        ]
        stdin = io.BytesIO(("\n".join(lines) + "\n").encode("utf-8"))
        stdout = io.BytesIO()

        server = McpServer(ctrl, FakeRunner(fake_exec), stdin=stdin, stdout=stdout)
        exit_code = server.serve_forever()
        self.assertEqual(exit_code, 0)
        self.assertTrue(server.initialized)

        responses = [json.loads(line) for line in stdout.getvalue().decode("utf-8").splitlines()]
        self.assertEqual(len(responses), 6)

        self.assertEqual(responses[0]["id"], 1)
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", responses[0]["result"]["capabilities"])
        self.assertEqual(responses[1]["error"]["code"], -32700)
        self.assertEqual(responses[2]["id"], "ping-1")
        self.assertEqual(responses[2]["result"], {})
        self.assertEqual(responses[3]["id"], 2)
        self.assertEqual(len(responses[3]["result"]["tools"]), 1)
        self.assertEqual(responses[3]["result"]["tools"][0]["name"], "code")

        self.assertEqual(responses[4]["id"], 3)
        self.assertFalse(responses[4]["result"]["isError"])
        payload = json.loads(responses[4]["result"]["content"][0]["text"])
        self.assertEqual(payload, {"serial": "emulator-5554", "api": 34, "branch": "emulator"})

        self.assertEqual(responses[5]["id"], 4)
        self.assertTrue(responses[5]["result"]["isError"])
        err_text = responses[5]["result"]["content"][0]["text"]
        self.assertNotIn("LEAK_SECRET_UI", err_text)
        self.assertNotIn("SENTINEL_LEAK_CODE", err_text)
        err_payload = json.loads(err_text)
        self.assertEqual(err_payload["error"]["code"], "js_error")

    def test_teardown_runs_on_sandbox_failure(self) -> None:
        closed_flag = {"closed": False}

        class TrackingController(AndroidController):
            def open_call_session(self):
                sess = super().open_call_session()
                orig_close = sess.close

                def wrapped_close(*args, **kwargs):
                    closed_flag["closed"] = True
                    return orig_close(*args, **kwargs)

                sess.close = wrapped_close  # type: ignore[method-assign]
                return sess

        cfg = AndroidConfig(serials=("emulator-5554",))
        ctrl = TrackingController(cfg, adb_factory=lambda s: FakeAdb(s))

        def failing_exec(_code: str, _dispatch):
            raise AndroidOpError("device_offline", "dispositivo offline")

        server = McpServer(ctrl, FakeRunner(failing_exec))
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            }
        )
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "code", "arguments": {"code": "async () => 1"}},
            }
        )
        server.close_wakeup()
        self.assertTrue(closed_flag["closed"])
        assert resp is not None
        self.assertTrue(resp["result"]["isError"])
        err_payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(err_payload["error"]["code"], "device_offline")

    def test_failed_prepare_caches_error_without_retrying_builder_or_echo(self) -> None:
        calls = {"count": 0}

        def failing_builder() -> list[str]:
            calls["count"] += 1
            raise SandboxError("sandbox_unavailable", "SECRET_LDD_PATH_LEAK")

        runner = SandboxRunner(SandboxConfig(), command_builder=failing_builder)
        with self.assertRaises(SandboxError) as ctx:
            runner.prepare()
        self.assertEqual(ctx.exception.code, "sandbox_unavailable")
        self.assertEqual(calls["count"], 1)

        cfg = AndroidConfig(serials=("emulator-5554",))
        ctrl = AndroidController(cfg, adb_factory=lambda s: FakeAdb(s))
        server = McpServer(ctrl, runner)
        try:
            init_resp = server.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25"},
                }
            )
            assert init_resp is not None
            self.assertIn("tools", init_resp["result"]["capabilities"])

            list_resp = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert list_resp is not None
            self.assertEqual(list_resp["result"]["tools"][0]["name"], "code")

            for req_id, sentinel in ((3, "SECRET_CALL_ONE"), (4, "SECRET_CALL_TWO")):
                resp = server.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {
                            "name": "code",
                            "arguments": {"code": f"async () => {{ /* {sentinel} */ }}"},
                        },
                    }
                )
                assert resp is not None
                self.assertTrue(resp["result"]["isError"])
                err_text = resp["result"]["content"][0]["text"]
                self.assertNotIn("SECRET_LDD_PATH_LEAK", err_text)
                self.assertNotIn(sentinel, err_text)
                err_payload = json.loads(err_text)
                self.assertEqual(err_payload["error"]["code"], "sandbox_unavailable")

            self.assertEqual(calls["count"], 1)
        finally:
            server.close_wakeup()


HAS_REAL_SANDBOX = (
    sys.platform == "linux"
    and shutil.which("bwrap") is not None
    and importlib.util.find_spec("quickjs") is not None
)


@unittest.skipUnless(HAS_REAL_SANDBOX, "requer Linux com bwrap e quickjs-ng instalados")
class RealSandboxIntegrationTests(unittest.TestCase):
    def _run_js(self, code: str, *, wall_timeout: float = 10.0) -> Any:
        runner = SandboxRunner(SandboxConfig(wall_timeout=wall_timeout, cleanup_reserve=1.0))
        adb = FakeAdb("emulator-5554")
        cfg = AndroidConfig(serials=("emulator-5554",))
        sess = AndroidController(cfg, adb_factory=lambda s: adb).open_call_session()
        try:
            return runner.run(code, lambda op, args, dl: sess.dispatch(op, args, deadline=dl))
        finally:
            sess.close()

    def test_bwrap_does_not_mount_usr_bin_or_home(self) -> None:
        cmd = build_bwrap_command()
        pairs = list(zip(cmd, cmd[1:]))
        self.assertNotIn(("--ro-bind", "/usr/bin"), pairs)
        self.assertNotIn(("--ro-bind", "/bin"), pairs)
        self.assertNotIn(("--ro-bind", "/usr/lib"), pairs)
        self.assertNotIn(("--ro-bind", "/usr/lib64"), pairs)
        self.assertNotIn(("--ro-bind", "/home"), pairs)
        self.assertTrue(any("python3" in dst for op, dst in pairs if op == "--ro-bind"))
        self.assertTrue(any("_quickjs" in dst for op, dst in pairs if op == "--ro-bind"))
        # site-packages sob stdlib deve ser sobreposto com --tmpfs vazio
        self.assertTrue(any("site-packages" in dst for op, dst in pairs if op == "--tmpfs"))

    def test_compound_program_unicode_and_sentinel_error_redaction(self) -> None:
        result = self._run_js(
            """
            async () => {
              const devs = await android.devices();
              const info = await android.info(devs[0].serial);
              if (info.emulator) {
                await android.tap(devs[0].serial, 10, 20);
                return { ok: true, api: info.androidApi, label: 'olá "mundo" 🚀' };
              }
              return { ok: false };
            }
            """
        )
        self.assertEqual(result, {"ok": True, "api": 34, "label": 'olá "mundo" 🚀'})

        # Erro JS com err.code arbitrário (sentinela) deve ser mapeado para js_error sem vazar.
        with self.assertRaises(SandboxError) as ctx:
            self._run_js(
                """
                async () => {
                  const e = new Error("SENTINEL_MSG_999");
                  e.code = "SENTINEL_CODE_999";
                  throw e;
                }
                """
            )
        self.assertEqual(ctx.exception.code, "js_error")
        self.assertNotIn("SENTINEL", ctx.exception.message)

    def test_no_io_and_no_privileged_globals_in_sandbox(self) -> None:
        result = self._run_js(
            """
            async () => ({
              hasFetch: typeof fetch !== "undefined",
              hasRequire: typeof require !== "undefined",
              hasProcess: typeof process !== "undefined",
              hasIpc: typeof globalThis.__carlo_ipc !== "undefined",
              hasFinish: typeof globalThis.__carlo_finish_ok !== "undefined",
              hasAndroid: typeof android === "object",
            })
            """
        )
        self.assertEqual(
            result,
            {
                "hasFetch": False,
                "hasRequire": False,
                "hasProcess": False,
                "hasIpc": False,
                "hasFinish": False,
                "hasAndroid": True,
            },
        )

    def test_op_limit_and_timeout_recovery(self) -> None:
        with self.assertRaises(SandboxError) as ctx:
            self._run_js(
                """
                async () => {
                  for (let i = 0; i < 20; i++) {
                    await android.devices();
                  }
                  return true;
                }
                """
            )
        self.assertEqual(ctx.exception.code, "op_limit_exceeded")

        with self.assertRaises(SandboxError) as ctx:
            self._run_js("async () => { while (true) {} }", wall_timeout=3.0)
        self.assertEqual(ctx.exception.code, "timeout")

        # Recuperação após timeout: próxima chamada funciona normalmente.
        self.assertEqual(self._run_js("async () => 42"), 42)

    def test_subprocess_stdio_server_eof_and_sigterm(self) -> None:
        script = Path(__file__).resolve().parent / "mcp_carlo.py"
        # 1. EOF limpo após initialize + tools/call
        proc = subprocess.Popen(
            [sys.executable, str(script), "--serial", "emulator-5554"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            init_req = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25"},
                }
            )
            call_req = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "code",
                        "arguments": {"code": "async () => (await android.devices()).length"},
                    },
                }
            )
            out, _err = proc.communicate(init_req + "\n" + call_req + "\n", timeout=15)
            self.assertEqual(proc.returncode, 0)
            resps = [json.loads(line) for line in out.splitlines() if line.strip()]
            self.assertEqual(len(resps), 2)
            self.assertEqual(resps[1]["result"]["isError"], False)
            self.assertEqual(json.loads(resps[1]["result"]["content"][0]["text"]), 1)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        # 2. SIGTERM em servidor ocioso encerra prontamente
        idle_proc = subprocess.Popen(
            [sys.executable, str(script), "--serial", "emulator-5554"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(0.2)
            idle_proc.send_signal(signal.SIGTERM)
            self.assertEqual(idle_proc.wait(timeout=5), 0)
        finally:
            if idle_proc.poll() is None:
                idle_proc.kill()
                idle_proc.wait(timeout=5)
            for stream in (idle_proc.stdin, idle_proc.stdout, idle_proc.stderr):
                if stream is not None:
                    stream.close()

        # 3. SIGTERM durante loop infinito no guest encerra servidor e recolhe guest
        busy_proc = subprocess.Popen(
            [sys.executable, str(script), "--serial", "emulator-5554"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert busy_proc.stdin is not None and busy_proc.stdout is not None
            busy_proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25"},
                    }
                )
                + "\n"
            )
            busy_proc.stdin.flush()
            busy_proc.stdout.readline()
            busy_proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "code",
                            "arguments": {"code": "async () => { while (true) {} }"},
                        },
                    }
                )
                + "\n"
            )
            busy_proc.stdin.flush()
            time.sleep(0.3)
            busy_proc.send_signal(signal.SIGTERM)
            self.assertEqual(busy_proc.wait(timeout=5), 0)
        finally:
            if busy_proc.poll() is None:
                busy_proc.kill()
                busy_proc.wait(timeout=5)
            for stream in (busy_proc.stdin, busy_proc.stdout, busy_proc.stderr):
                if stream is not None:
                    stream.close()

        # 4. Cliente que encerra leitura (BrokenPipe) encerra servidor limpamente
        bp_proc = subprocess.Popen(
            [sys.executable, str(script), "--serial", "emulator-5554"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert bp_proc.stdin is not None and bp_proc.stdout is not None
            bp_proc.stdout.close()
            bp_proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "ping",
                    }
                )
                + "\n"
            )
            bp_proc.stdin.flush()
            self.assertEqual(bp_proc.wait(timeout=5), 0)
        finally:
            if bp_proc.poll() is None:
                bp_proc.kill()
                bp_proc.wait(timeout=5)
            for stream in (bp_proc.stdin, bp_proc.stderr):
                if stream is not None:
                    stream.close()


if __name__ == "__main__":
    unittest.main()
