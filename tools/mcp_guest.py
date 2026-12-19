#!/usr/bin/env python3
"""Executor convidado QuickJS-NG isolado dentro do sandbox bubblewrap.

Comunica-se exclusivamente por linhas JSON delimitadas em stdin/stdout.
Não expõe filesystem, rede, shell ou variáveis de ambiente ao código JS:
apenas o objeto congelado `android`.
"""

from __future__ import annotations

import json
import resource
import sys
from typing import Any

MAX_INIT_LINE_BYTES = 128 * 1024
MAX_REPLY_LINE_BYTES = 16 * 1024 * 1024
DEFAULT_MEMORY_BYTES = 64 * 1024 * 1024
DEFAULT_STACK_BYTES = 512 * 1024
DEFAULT_CPU_SECONDS = 30
DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
DEFAULT_MAX_OPS = 16
MAX_PENDING_JOBS = 10_000


def _reject_constant(_val: str) -> Any:
    raise ValueError("invalid_json_constant")


def _write_message(payload: dict[str, Any]) -> None:
    line = (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
            "utf-8", errors="strict"
        )
        + b"\n"
    )
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()


def _read_bounded_line(limit: int) -> bytes | None:
    line = sys.stdin.buffer.readline(limit + 1)
    if not line:
        return None
    if len(line) > limit or not line.endswith(b"\n"):
        raise ValueError("ipc_frame_too_large")
    return line


def _apply_cpu_limit(cpu_seconds: int) -> None:
    if cpu_seconds <= 0:
        return
    try:
        _soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
        target = cpu_seconds if hard == resource.RLIM_INFINITY else min(cpu_seconds, hard)
        resource.setrlimit(resource.RLIMIT_CPU, (target, target))
    except (OSError, ValueError):
        pass


def _build_bootstrap_js() -> str:
    return """
(function () {
  const ipc = globalThis.__carlo_ipc;
  const finishOk = globalThis.__carlo_finish_ok;
  const finishErr = globalThis.__carlo_finish_error;
  delete globalThis.__carlo_ipc;
  delete globalThis.__carlo_finish_ok;
  delete globalThis.__carlo_finish_error;

  function invoke(op, args) {
    const raw = ipc(op, JSON.stringify(args));
    const reply = JSON.parse(raw);
    if (!reply.ok) {
      const err = new Error(reply.code || "android_error");
      err.code = reply.code || "android_error";
      throw err;
    }
    return reply.result;
  }

  const api = Object.freeze({
    devices: () => invoke("devices", []),
    info: (serial) => invoke("info", [serial]),
    tap: (serial, x, y) => invoke("tap", [serial, x, y]),
    swipe: (serial, x1, y1, x2, y2, durationMs) =>
      invoke("swipe", [serial, x1, y1, x2, y2, durationMs]),
    press: (serial, key) => invoke("press", [serial, key]),
    typeText: (serial, text) => invoke("typeText", [serial, text]),
    hierarchy: (serial) => invoke("hierarchy", [serial]),
  });

  Object.defineProperty(globalThis, "android", {
    value: api,
    writable: false,
    enumerable: true,
    configurable: false,
  });

  return function runUserSource(source) {
    let fn;
    try {
      fn = (0, eval)("(" + source + "\\n)");
    } catch (e) {
      finishErr("syntax_error");
      return;
    }
    if (typeof fn !== "function") {
      finishErr("invalid_code");
      return;
    }
    Promise.resolve()
      .then(() => fn())
      .then((val) => {
        let encoded;
        try {
          encoded = JSON.stringify(val === undefined ? null : val);
        } catch (e) {
          finishErr("non_serializable_result");
          return;
        }
        if (typeof encoded !== "string") {
          encoded = "null";
        }
        finishOk(encoded);
      })
      .catch((err) => {
        const code =
          err && typeof err === "object" && typeof err.code === "string"
            ? err.code
            : "js_error";
        finishErr(code);
      });
  };
})();
"""


def main() -> int:
    try:
        init_raw = _read_bounded_line(MAX_INIT_LINE_BYTES)
        if init_raw is None:
            _write_message({"type": "error", "code": "invalid_init"})
            return 1
        init_msg = json.loads(init_raw.decode("utf-8"), parse_constant=_reject_constant)
        if not isinstance(init_msg, dict) or init_msg.get("type") != "run":
            _write_message({"type": "error", "code": "invalid_init"})
            return 1
        code = init_msg.get("code")
        limits = init_msg.get("limits", {})
        if not isinstance(code, str) or not isinstance(limits, dict):
            _write_message({"type": "error", "code": "invalid_init"})
            return 1
    except Exception:
        _write_message({"type": "error", "code": "invalid_init"})
        return 1

    max_ops = int(limits.get("max_ops", DEFAULT_MAX_OPS))
    max_output_bytes = int(limits.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES))
    cpu_seconds = int(limits.get("cpu_seconds", DEFAULT_CPU_SECONDS))
    memory_bytes = int(limits.get("memory_bytes", DEFAULT_MEMORY_BYTES))
    stack_bytes = int(limits.get("stack_bytes", DEFAULT_STACK_BYTES))

    _apply_cpu_limit(cpu_seconds)

    try:
        import quickjs  # type: ignore[import-not-found]
    except Exception:
        _write_message({"type": "error", "code": "runtime_unavailable"})
        return 1

    ctx = quickjs.Context()
    if hasattr(ctx, "set_memory_limit"):
        ctx.set_memory_limit(memory_bytes)
    if hasattr(ctx, "set_max_stack_size"):
        ctx.set_max_stack_size(stack_bytes)
    # Nota: quickjs-ng não permite set_time_limit junto com add_callable;
    # o limite de CPU é imposto via RLIMIT_CPU hard + deadline externo no pai.

    op_count = 0
    call_id = 0
    outcome: dict[str, Any] = {"settled": False, "ok": False, "value_json": None, "code": None}

    def ipc_bridge(op: str, args_json: str) -> str:
        nonlocal op_count, call_id
        op_count += 1
        if op_count > max_ops:
            return json.dumps({"ok": False, "code": "op_limit_exceeded"})
        try:
            args = json.loads(args_json, parse_constant=_reject_constant)
            if not isinstance(args, list):
                return json.dumps({"ok": False, "code": "invalid_argument"})
        except Exception:
            return json.dumps({"ok": False, "code": "invalid_argument"})
        call_id += 1
        expected_id = call_id
        _write_message({"type": "call", "id": expected_id, "op": op, "args": args})
        try:
            reply_raw = _read_bounded_line(MAX_REPLY_LINE_BYTES)
            if reply_raw is None:
                return json.dumps({"ok": False, "code": "ipc_closed"})
            reply = json.loads(reply_raw.decode("utf-8"), parse_constant=_reject_constant)
        except Exception:
            return json.dumps({"ok": False, "code": "ipc_error"})
        if not isinstance(reply, dict) or reply.get("type") != "reply" or reply.get("id") != expected_id:
            return json.dumps({"ok": False, "code": "ipc_error"})
        if reply.get("ok") is True:
            return json.dumps({"ok": True, "result": reply.get("result")}, ensure_ascii=False, allow_nan=False)
        err_code = reply.get("code")
        return json.dumps({"ok": False, "code": err_code if isinstance(err_code, str) else "android_error"})

    def finish_ok(value_json: str) -> None:
        outcome["settled"] = True
        outcome["ok"] = True
        outcome["value_json"] = value_json

    def finish_error(err_code: str) -> None:
        outcome["settled"] = True
        outcome["ok"] = False
        outcome["code"] = err_code if isinstance(err_code, str) and err_code else "js_error"

    ctx.add_callable("__carlo_ipc", ipc_bridge)
    ctx.add_callable("__carlo_finish_ok", finish_ok)
    ctx.add_callable("__carlo_finish_error", finish_error)

    try:
        run_user_source = ctx.eval(_build_bootstrap_js())
        run_user_source(code)
        if hasattr(ctx, "execute_pending_job"):
            jobs = 0
            while jobs < MAX_PENDING_JOBS and ctx.execute_pending_job():
                jobs += 1
    except Exception as exc:
        msg = str(exc).lower()
        if "memory" in msg or "stack" in msg:
            _write_message({"type": "error", "code": "resource_limit"})
            return 0
        if "syntax" in msg:
            _write_message({"type": "error", "code": "syntax_error"})
            return 0
        _write_message({"type": "error", "code": "js_error"})
        return 0

    if not outcome["settled"]:
        _write_message({"type": "error", "code": "unsettled_promise"})
        return 0

    if not outcome["ok"]:
        _write_message({"type": "error", "code": outcome["code"] or "js_error"})
        return 0

    encoded_val = outcome["value_json"]
    if not isinstance(encoded_val, str):
        _write_message({"type": "error", "code": "internal_error"})
        return 0
    try:
        encoded_bytes = encoded_val.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        _write_message({"type": "error", "code": "non_serializable_result"})
        return 0
    if len(encoded_bytes) > max_output_bytes:
        _write_message({"type": "error", "code": "output_too_large"})
        return 0

    try:
        parsed_val = json.loads(encoded_val, parse_constant=_reject_constant)
    except Exception:
        _write_message({"type": "error", "code": "non_serializable_result"})
        return 0

    _write_message({"type": "result", "value": parsed_val})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
