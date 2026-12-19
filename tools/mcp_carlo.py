#!/usr/bin/env python3
"""Servidor MCP stdio (Code Mode) para o Carlo em host Linux.

Implementação enxuta em biblioteca padrão Python seguindo MCP stdio JSON-RPC 2.0
(referência 2025-11-25 com negociação para 2025-06-18, 2025-03-26 e 2024-11-05).
Expõe uma única ferramenta `code`, executada em processo QuickJS-NG isolado por
bubblewrap. Stdout carrega exclusivamente o protocolo JSON-RPC.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import select
import signal
import sys
import time
from pathlib import Path
from typing import Any, BinaryIO

# Permite execução direta via `python3 tools/mcp_carlo.py`.
TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from mcp_android import AndroidConfig, AndroidController, AndroidOpError  # noqa: E402
from mcp_sandbox import (  # noqa: E402
    DEFAULT_WALL_TIMEOUT_SECONDS,
    SandboxConfig,
    SandboxError,
    SandboxRunner,
    parse_safe_json,
)

SERVER_NAME = "carlo-mcp"
SERVER_VERSION = "0.1.0"
LATEST_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
MAX_RPC_LINE_BYTES = 64 * 1024
WRITE_TIMEOUT_SECONDS = 5.0

CODE_TOOL_DESCRIPTION = (
    "Executa um programa JavaScript (estilo `async () => { ... }`) em sandbox "
    "isolado QuickJS-NG + bubblewrap com acesso somente à API `android` nos "
    "dispositivos explicitamente configurados.\n\n"
    "API disponível no objeto global congelado `android`:\n"
    "- `android.devices()` -> lista de `{serial, allowPhysical}` configurados\n"
    "- `android.info(serial)` -> perfil/estado do dispositivo e disponibilidade de hierarquia\n"
    "- `android.tap(serial, x, y)` -> toque em coordenadas inteiras\n"
    "- `android.swipe(serial, x1, y1, x2, y2, durationMs)` -> gesto de arraste\n"
    "- `android.press(serial, key)` -> tecla da allowlist (HOME, BACK, ENTER, TAB, DEL, ESCAPE, SPACE, DPAD_*, APP_SWITCH, MENU, VOLUME_UP, VOLUME_DOWN)\n"
    "- `android.typeText(serial, text)` -> texto ASCII imprimível seguro (sem '%', espaços suportados)\n"
    "- `android.hierarchy(serial)` -> XML completo do Carlo (requer `--manifest` e perfil suportado)\n\n"
    "Limites: código até 16 KiB, saída JSON até 64 KiB, até 16 operações por chamada.\n\n"
    "Exemplo:\n"
    "```js\n"
    "async () => {\n"
    "  const devs = await android.devices();\n"
    "  const serial = devs[0].serial;\n"
    "  const info = await android.info(serial);\n"
    "  await android.press(serial, 'HOME');\n"
    "  return { serial, api: info.androidApi };\n"
    "}\n"
    "```"
)

CODE_TOOL_SCHEMA: dict[str, Any] = {
    "name": "code",
    "description": CODE_TOOL_DESCRIPTION,
    "inputSchema": {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": "Função JavaScript (ex.: `async () => { ... }`) que retorna um valor JSON.",
            }
        },
        "required": ["code"],
        "additionalProperties": False,
    },
}


def negotiate_protocol_version(requested: Any) -> str:
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return LATEST_PROTOCOL_VERSION


def _is_valid_id(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)) or isinstance(value, str)


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_text_result(payload: Any, *, is_error: bool) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, allow_nan=False),
            }
        ],
        "isError": is_error,
    }


class McpServer:
    """Servidor MCP stdio com execução serializada de chamadas `code`."""

    def __init__(
        self,
        controller: AndroidController,
        runner: SandboxRunner,
        *,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ) -> None:
        self.controller = controller
        self.runner = runner
        self.stdin = stdin if stdin is not None else sys.stdin.buffer
        self.stdout = stdout if stdout is not None else sys.stdout.buffer
        self._stop_requested = False
        self._wakeup_r, self._wakeup_w = os.pipe()
        os.set_blocking(self._wakeup_r, False)
        os.set_blocking(self._wakeup_w, False)
        self.handshake_done = False
        self.initialized = False
        self.protocol_version = LATEST_PROTOCOL_VERSION

    def request_stop(self) -> None:
        self._stop_requested = True
        try:
            os.write(self._wakeup_w, b"x")
        except OSError:
            pass

    def close_wakeup(self) -> None:
        for fd in (self._wakeup_r, self._wakeup_w):
            try:
                os.close(fd)
            except OSError:
                pass

    def _write_message(self, message: dict[str, Any]) -> bool:
        """Escreve uma linha JSON-RPC em stdout sem bloquear indefinidamente.

        Retorna `False` se o cliente encerrou o pipe (BrokenPipe/EOF), atingiu
        deadline de escrita ou houve sinal de parada.
        """
        data = (
            json.dumps(
                message, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            ).encode("utf-8", errors="strict")
            + b"\n"
        )
        stdout_fd: int | None = None
        try:
            stdout_fd = self.stdout.fileno()
        except (AttributeError, OSError, ValueError):
            stdout_fd = None

        if stdout_fd is None:
            try:
                self.stdout.write(data)
                self.stdout.flush()
                return True
            except (BrokenPipeError, OSError):
                self._stop_requested = True
                return False

        was_blocking = os.get_blocking(stdout_fd)
        try:
            os.set_blocking(stdout_fd, False)
            view = memoryview(data)
            written = 0
            deadline = time.monotonic() + WRITE_TIMEOUT_SECONDS
            while written < len(data):
                if self._stop_requested:
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._stop_requested = True
                    return False
                try:
                    readable, writable, _ = select.select(
                        [self._wakeup_r], [stdout_fd], [], min(0.2, remaining)
                    )
                except InterruptedError:
                    continue
                if self._wakeup_r in readable or self._stop_requested:
                    return False
                if not writable:
                    continue
                try:
                    n = os.write(stdout_fd, view[written:])
                except BlockingIOError:
                    continue
                except OSError as exc:
                    if exc.errno in (errno.EPIPE, errno.EBADF, errno.ECONNRESET):
                        self._stop_requested = True
                        return False
                    self._stop_requested = True
                    return False
                if n <= 0:
                    self._stop_requested = True
                    return False
                written += n
            return True
        finally:
            try:
                os.set_blocking(stdout_fd, was_blocking)
            except OSError:
                pass

    def _execute_code(self, code: str) -> dict[str, Any]:
        wall_deadline = time.monotonic() + self.runner.config.wall_timeout
        exec_deadline = wall_deadline - self.runner.config.effective_cleanup_reserve()
        try:
            session = self.controller.open_call_session(wall_deadline=wall_deadline)
        except TypeError:
            session = self.controller.open_call_session()
        primary_error: tuple[str, str] | None = None
        result_value: Any = None
        try:
            result_value = self.runner.run(
                code,
                lambda op, args, deadline: session.dispatch(op, args, deadline=deadline),
                deadline=exec_deadline,
                wakeup_fd=self._wakeup_r,
                should_stop=lambda: self._stop_requested,
            )
        except SandboxError as err:
            primary_error = (err.code, err.message)
        except AndroidOpError as err:
            primary_error = (err.code, err.message)
        except Exception:
            primary_error = ("internal", "erro interno durante a execução")
        finally:
            cleanup_errors = session.close(cleanup_deadline=wall_deadline)

        if primary_error is not None:
            err_obj: dict[str, Any] = {
                "code": primary_error[0],
                "message": primary_error[1],
            }
            if cleanup_errors:
                err_obj["cleanupErrors"] = cleanup_errors
            return _tool_text_result({"error": err_obj}, is_error=True)

        if cleanup_errors:
            return _tool_text_result(
                {
                    "error": {
                        "code": cleanup_errors[0],
                        "message": "falha durante limpeza da sessão Android",
                        "cleanupErrors": cleanup_errors,
                    }
                },
                is_error=True,
            )

        return _tool_text_result(result_value, is_error=False)

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, -32600, "Invalid Request")

        has_id = "id" in message
        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params")

        if has_id and not _is_valid_id(req_id):
            return _jsonrpc_error(None, -32600, "Invalid Request: id must be integer or string")

        if not isinstance(method, str):
            return _jsonrpc_error(req_id if has_id else None, -32600, "Invalid Request")

        # Notificações (sem "id") nunca recebem resposta.
        if not has_id:
            if method == "notifications/initialized":
                self.initialized = True
            return None

        if method == "initialize":
            if params is not None and not isinstance(params, dict):
                return _jsonrpc_error(req_id, -32602, "Invalid params")
            requested = None
            if isinstance(params, dict) and "protocolVersion" in params:
                requested = params["protocolVersion"]
                if not isinstance(requested, str) or not requested:
                    return _jsonrpc_error(req_id, -32602, "Invalid params: protocolVersion must be string")
            self.protocol_version = negotiate_protocol_version(requested)
            self.handshake_done = True
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": self.protocol_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": [CODE_TOOL_SCHEMA]})

        if method == "tools/call":
            if not self.handshake_done:
                return _jsonrpc_error(req_id, -32002, "Server not initialized")
            if not isinstance(params, dict):
                return _jsonrpc_error(req_id, -32602, "Invalid params")
            name = params.get("name")
            arguments = params.get("arguments")
            if name != "code":
                return _jsonrpc_error(req_id, -32602, "Unknown tool")
            if not isinstance(arguments, dict) or not isinstance(arguments.get("code"), str):
                return _jsonrpc_error(req_id, -32602, "Invalid params: expected {code: string}")
            if set(arguments.keys()) - {"code"}:
                return _jsonrpc_error(req_id, -32602, "Invalid params: unexpected argument")
            return _jsonrpc_result(req_id, self._execute_code(arguments["code"]))

        return _jsonrpc_error(req_id, -32601, "Method not found")

    def _read_next_line_fd(self, fd: int, buf: bytearray) -> tuple[bytes | None, bool]:
        """Lê uma linha de `fd` respeitando `_wakeup_r` e `MAX_RPC_LINE_BYTES`.

        Retorna `(linha, too_large)`. `(None, False)` indica EOF ou parada por sinal.
        """
        discarding = False
        while not self._stop_requested:
            nl = buf.find(b"\n")
            if nl != -1:
                line_len = nl + 1
                line = bytes(buf[:line_len])
                del buf[:line_len]
                if discarding or line_len > MAX_RPC_LINE_BYTES:
                    return (b"", True)
                return (line, False)
            if len(buf) > MAX_RPC_LINE_BYTES:
                discarding = True
                buf.clear()
            try:
                readable, _, _ = select.select([fd, self._wakeup_r], [], [], 0.5)
            except InterruptedError:
                continue
            if self._wakeup_r in readable or self._stop_requested:
                return (None, False)
            if fd not in readable:
                continue
            chunk = os.read(fd, 8192)
            if not chunk:
                if discarding:
                    return (b"", True)
                if buf:
                    tail = bytes(buf)
                    buf.clear()
                    return (tail, len(tail) > MAX_RPC_LINE_BYTES)
                return (None, False)
            buf.extend(chunk)
        return (None, False)

    def _read_next_line_stream(self) -> tuple[bytes | None, bool]:
        """Fallback para streams em memória (ex.: `io.BytesIO` em testes unitários)."""
        raw = self.stdin.readline(MAX_RPC_LINE_BYTES + 1)
        if not raw:
            return (None, False)
        if len(raw) > MAX_RPC_LINE_BYTES:
            if not raw.endswith(b"\n"):
                while True:
                    chunk = self.stdin.readline(MAX_RPC_LINE_BYTES)
                    if not chunk or chunk.endswith(b"\n"):
                        break
            return (b"", True)
        return (raw, False)

    def serve_forever(self) -> int:
        stdin_fd: int | None = None
        try:
            stdin_fd = self.stdin.fileno()
        except (AttributeError, OSError, ValueError):
            stdin_fd = None

        buf = bytearray()
        try:
            while not self._stop_requested:
                if stdin_fd is not None:
                    raw, too_large = self._read_next_line_fd(stdin_fd, buf)
                else:
                    raw, too_large = self._read_next_line_stream()
                if too_large:
                    if not self._write_message(_jsonrpc_error(None, -32600, "Message too large")):
                        break
                    continue
                if raw is None:
                    break
                if not raw.strip():
                    continue
                try:
                    decoded = parse_safe_json(raw)
                except (UnicodeDecodeError, ValueError):
                    if not self._write_message(_jsonrpc_error(None, -32700, "Parse error")):
                        break
                    continue
                response = self.handle_message(decoded)
                if response is not None and not self._stop_requested:
                    if not self._write_message(response):
                        break
        finally:
            self.close_wakeup()
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Servidor MCP stdio (Code Mode) para o Carlo em host Linux."
    )
    parser.add_argument(
        "--serial",
        action="append",
        required=True,
        help="Serial ADB autorizado (repetível para múltiplos dispositivos).",
    )
    parser.add_argument(
        "--allow-physical",
        action="append",
        default=[],
        metavar="SERIAL",
        help="Autoriza dispositivo físico específico (repetível; deve constar em --serial).",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Caminho opcional para dist/manifest.json (necessário para android.hierarchy).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_WALL_TIMEOUT_SECONDS,
        help=f"Prazo máximo em segundos por chamada code (padrão: {DEFAULT_WALL_TIMEOUT_SECONDS}).",
    )
    args = parser.parse_args(argv)
    if not (5.0 <= args.timeout <= 300.0):
        parser.error("--timeout deve estar entre 5 e 300 segundos")
    # Deduplica preservando ordem e valida --allow-physical sem permissão global.
    serials = tuple(dict.fromkeys(args.serial))
    allow_physical = frozenset(args.allow_physical)
    try:
        args.android_config = AndroidConfig(
            serials=serials,
            allow_physical=allow_physical,
            manifest_path=args.manifest.resolve() if args.manifest is not None else None,
        )
    except (ValueError, AndroidOpError) as exc:
        parser.error(str(exc))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    controller = AndroidController(args.android_config)
    runner = SandboxRunner(SandboxConfig(wall_timeout=args.timeout))
    # Pré-computa e cacheia o comando bubblewrap no startup (fora do deadline por chamada).
    try:
        runner.prepare()
    except SandboxError:
        pass
    server = McpServer(controller, runner)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        server.request_stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    return server.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
