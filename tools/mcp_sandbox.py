"""Sandbox Linux fail-closed com bubblewrap (`bwrap`) e QuickJS-NG para MCP Code Mode.

Cada execução `code` inicia um novo processo convidado (`mcp_guest.py`) com:
- namespaces privados (`--unshare-all`, incluindo rede isolada);
- `--die-with-parent`, `--cap-drop ALL`, `--clearenv`, `--new-session`;
- somente o binário Python canônico, bibliotecas mínimas do sistema em
  somente-leitura, `mcp_guest.py` e os arquivos do pacote `quickjs` necessários
  (nunca `/usr/bin` inteiro, `/home`, `/tmp` do host, repositório ou `adb`);
- IPC JSON delimitado por pipes com leitura/escrita não bloqueante, deadline
  monotônico de parede e interrupção responsiva por sinal.
"""

from __future__ import annotations

import errno
import functools
import importlib.util
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from mcp_android import ANDROID_ERROR_CODES, AndroidOpError

MAX_CODE_BYTES = 16 * 1024
MAX_OUTPUT_BYTES = 64 * 1024
MAX_INIT_LINE_BYTES = 128 * 1024
MAX_GUEST_TO_HOST_BYTES = 128 * 1024
MAX_HOST_TO_GUEST_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_OPS = 16
DEFAULT_WALL_TIMEOUT_SECONDS = 45.0
CLEANUP_RESERVE_SECONDS = 5.0
GUEST_SCRIPT = Path(__file__).resolve().parent / "mcp_guest.py"

ALLOWED_OPS = frozenset({"devices", "info", "tap", "swipe", "press", "typeText", "hierarchy"})

PUBLIC_ERROR_MESSAGES: dict[str, str] = {
    "sandbox_unavailable": "sandbox Linux (bubblewrap/QuickJS-NG) indisponível",
    "code_too_large": "código excede o limite máximo de 16 KiB",
    "invalid_code": "código deve ser uma função JS (ex.: async () => { ... })",
    "syntax_error": "erro de sintaxe no código JS",
    "js_error": "erro de execução no código JS",
    "unsettled_promise": "promise retornada pelo código JS não foi resolvida",
    "non_serializable_result": "resultado do código JS não é serializável em JSON",
    "output_too_large": "saída JSON excede o limite máximo de 64 KiB",
    "op_limit_exceeded": "limite máximo de 16 operações Android por execução atingido",
    "timeout": "execução excedeu o prazo máximo permitido",
    "resource_limit": "limite de memória ou pilha do runtime JS excedido",
    "ipc_error": "falha de comunicação com o processo isolado",
    "sandbox_failed": "processo isolado encerrou de forma inesperada",
    "interrupted": "execução interrompida por sinal",
}

ALLOWED_GUEST_ERROR_CODES = frozenset(PUBLIC_ERROR_MESSAGES.keys()) | ANDROID_ERROR_CODES


class SandboxError(Exception):
    """Erro público com código constante e mensagem segura (sem vazar código/UI/stderr)."""

    def __init__(self, code: str, message: str | None = None):
        safe_code = code if code in ALLOWED_GUEST_ERROR_CODES else "js_error"
        safe_msg = message or PUBLIC_ERROR_MESSAGES.get(safe_code, "falha na execução isolada")
        super().__init__(safe_msg)
        self.code = safe_code
        self.message = safe_msg


@dataclass(frozen=True)
class SandboxConfig:
    wall_timeout: float = DEFAULT_WALL_TIMEOUT_SECONDS
    cleanup_reserve: float = CLEANUP_RESERVE_SECONDS
    max_code_bytes: int = MAX_CODE_BYTES
    max_output_bytes: int = MAX_OUTPUT_BYTES
    max_ops: int = MAX_OPS
    memory_bytes: int = 64 * 1024 * 1024
    stack_bytes: int = 512 * 1024

    def effective_cleanup_reserve(self) -> float:
        """Reserva de limpeza proporcional para timeouts curtos (ex.: `--timeout 5`)."""
        return min(self.cleanup_reserve, self.wall_timeout * 0.25)


def _reject_constant(_val: str) -> Any:
    raise ValueError("invalid_json_constant")


def check_json_depth(raw: str, max_depth: int = MAX_JSON_DEPTH) -> None:
    depth = 0
    in_string = False
    escaped = False
    for ch in raw:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise ValueError("json_too_deep")
        elif ch in "}]":
            depth -= 1


def parse_safe_json(raw_bytes: bytes, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    text = raw_bytes.decode("utf-8", errors="strict")
    check_json_depth(text, max_depth=max_depth)
    return json.loads(text, parse_constant=_reject_constant)


def _resolve_quickjs_mounts() -> list[tuple[Path, str]]:
    """Localiza somente os arquivos/diretório do pacote `quickjs` e sua extensão `_quickjs*.so`."""
    spec = importlib.util.find_spec("quickjs")
    if spec is None or spec.origin is None:
        raise SandboxError("sandbox_unavailable", "pacote quickjs-ng não encontrado no ambiente Python")
    origin = Path(spec.origin).resolve()
    mounts: dict[str, Path] = {}
    if spec.submodule_search_locations:
        pkg_dir = origin.parent
        mounts[f"/sandbox/site-packages/{pkg_dir.name}"] = pkg_dir
        search_parent = pkg_dir.parent
    else:
        mounts[f"/sandbox/site-packages/{origin.name}"] = origin
        search_parent = origin.parent

    # Extensão nativa compilada (_quickjs*.so) pode ser irmã do diretório `quickjs/` ou do módulo.
    for sibling in sorted(search_parent.glob("_quickjs*.so")):
        resolved = sibling.resolve()
        mounts[f"/sandbox/site-packages/{resolved.name}"] = resolved

    ext_spec = importlib.util.find_spec("_quickjs")
    if ext_spec is not None and ext_spec.origin is not None:
        ext_path = Path(ext_spec.origin).resolve()
        mounts[f"/sandbox/site-packages/{ext_path.name}"] = ext_path

    return [(src, dst) for dst, src in mounts.items()]


_TRUSTED_LIB_PREFIXES = ("/usr/lib/", "/usr/lib64/", "/lib/", "/lib64/")
_LDD_PATH_RE = re.compile(r"(/[^\s()]+)")


@functools.lru_cache(maxsize=8)
def _ldd_libs(binary_path: str) -> tuple[str, ...]:
    """Resolve bibliotecas dinâmicas confiáveis usadas por `binary_path` via `ldd`."""
    ldd = shutil.which("ldd")
    if ldd is None:
        raise SandboxError("sandbox_unavailable", "utilitário ldd não encontrado")
    try:
        res = subprocess.run(
            [ldd, binary_path],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise SandboxError("sandbox_unavailable", "falha ao inspecionar bibliotecas dinâmicas") from None
    libs: list[str] = []
    seen: set[str] = set()
    for line in res.stdout.splitlines():
        for match in _LDD_PATH_RE.findall(line):
            if match.startswith(_TRUSTED_LIB_PREFIXES) and os.path.exists(match):
                if match not in seen:
                    seen.add(match)
                    libs.append(match)
    return tuple(libs)


@functools.lru_cache(maxsize=4)
def _python_stdlib_dirs(python_bin: str) -> tuple[str, ...]:
    """Obtém diretórios da biblioteca padrão (sem site-packages) do `python_bin`."""
    try:
        res = subprocess.run(
            [
                python_bin,
                "-s",
                "-S",
                "-c",
                "import sysconfig, json; p = sysconfig.get_paths(); print(json.dumps([p.get('stdlib'), p.get('platstdlib')]))",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        raw_dirs = json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise SandboxError("sandbox_unavailable", "falha ao localizar biblioteca padrão do Python") from None
    dirs: list[str] = []
    for item in raw_dirs:
        if isinstance(item, str) and item.startswith(_TRUSTED_LIB_PREFIXES) and os.path.isdir(item):
            real = os.path.realpath(item)
            if real not in dirs:
                dirs.append(real)
    if not dirs:
        raise SandboxError("sandbox_unavailable", "biblioteca padrão do Python não encontrada")
    return tuple(dirs)


def _resolve_sandbox_python(extra_binaries: tuple[str, ...] = ()) -> tuple[str, list[str]]:
    """Resolve o binário Python canônico, stdlib e `.so` exatos (Fedora e Debian/Ubuntu).

    Nunca monta `/usr/bin`, `/bin`, `/usr/lib` ou `/usr/lib64` inteiros.
    """
    candidates = [
        Path(sys.base_prefix) / "bin" / "python3",
        Path(os.path.realpath(sys.executable)),
        Path("/usr/bin/python3"),
    ]
    python_path: str | None = None
    for candidate in candidates:
        if candidate.is_file():
            resolved = os.path.realpath(candidate)
            if resolved.startswith(("/usr/", "/bin/")):
                python_path = resolved
                break
    if python_path is None:
        raise SandboxError(
            "sandbox_unavailable",
            "Python do sistema em /usr/bin/python3 não encontrado para o sandbox",
        )

    mounts: list[str] = ["--ro-bind", python_path, python_path]
    bound_paths: set[str] = {python_path}

    # Symlinks de topo (/lib -> usr/lib, /lib64 -> usr/lib64 no Fedora)
    for link_path in ("/lib", "/lib64"):
        if Path(link_path).is_symlink():
            mounts.extend(["--symlink", os.readlink(link_path), link_path])

    # Biblioteca padrão do Python (sem site-packages/dist-packages de terceiros).
    for stdlib_dir in _python_stdlib_dirs(python_path):
        if stdlib_dir not in bound_paths:
            mounts.extend(["--ro-bind", stdlib_dir, stdlib_dir])
            bound_paths.add(stdlib_dir)
            for pkg_sub in ("site-packages", "dist-packages"):
                sub_path = Path(stdlib_dir) / pkg_sub
                if sub_path.is_dir():
                    mounts.extend(["--tmpfs", str(sub_path)])

    # Bibliotecas dinâmicas realmente utilizadas pelo Python e pela extensão _quickjs*.so.
    all_libs: list[str] = []
    for target in (python_path, *extra_binaries):
        for lib in _ldd_libs(target):
            if lib not in all_libs:
                all_libs.append(lib)
    if not any("ld-linux" in lib for lib in all_libs):
        raise SandboxError("sandbox_unavailable", "loader dinâmico ld-linux não encontrado")

    for lib in all_libs:
        real_lib = os.path.realpath(lib)
        if real_lib not in bound_paths and real_lib.startswith(_TRUSTED_LIB_PREFIXES):
            mounts.extend(["--ro-bind", real_lib, real_lib])
            bound_paths.add(real_lib)
        # Se `lib` é um symlink em outro caminho (ex.: /lib64/ld-linux-x86-64.so.2 ou soname),
        # garante que o caminho esperado também exista no sandbox.
        if lib != real_lib and lib not in bound_paths:
            # Em Fedora /lib64 é symlink para /usr/lib64; não duplicar se já aponta para o mesmo lugar.
            if not (lib.startswith("/lib64/") and Path("/lib64").is_symlink() and ("/usr" + lib) in bound_paths):
                if not (lib.startswith("/lib/") and Path("/lib").is_symlink() and ("/usr" + lib) in bound_paths):
                    mounts.extend(["--ro-bind", real_lib, lib])
                    bound_paths.add(lib)

    return python_path, mounts


@functools.lru_cache(maxsize=4)
def _cached_bwrap_command(guest_script: Path) -> tuple[str, ...]:
    if sys.platform != "linux":
        raise SandboxError("sandbox_unavailable", "bubblewrap requer host Linux")
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise SandboxError("sandbox_unavailable", "executável bwrap (bubblewrap) não encontrado")
    if not guest_script.is_file():
        raise SandboxError("sandbox_unavailable", "script convidado mcp_guest.py ausente")

    quickjs_mounts = _resolve_quickjs_mounts()
    so_binaries = tuple(str(src) for src, _dst in quickjs_mounts if src.suffix == ".so")
    python_bin, system_mounts = _resolve_sandbox_python(extra_binaries=so_binaries)

    cmd = [
        bwrap,
        "--unshare-all",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--new-session",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/sandbox",
        "--dir",
        "/sandbox/site-packages",
        *system_mounts,
        "--ro-bind",
        str(guest_script.resolve()),
        "/sandbox/mcp_guest.py",
    ]
    for src, dst in quickjs_mounts:
        cmd.extend(["--ro-bind", str(src), dst])

    cmd.extend(
        [
            "--setenv",
            "PYTHONPATH",
            "/sandbox/site-packages",
            "--setenv",
            "PYTHONDONTWRITEBYTECODE",
            "1",
            "--setenv",
            "PYTHONNOUSERSITE",
            "1",
            "--setenv",
            "LC_ALL",
            "C.UTF-8",
            "--chdir",
            "/tmp",
            python_bin,
            "-s",
            "-S",
            "/sandbox/mcp_guest.py",
        ]
    )
    return tuple(cmd)


def build_bwrap_command(*, guest_script: Path = GUEST_SCRIPT) -> list[str]:
    """Constrói (com cache por processo) a linha de comando fail-closed do bubblewrap."""
    return list(_cached_bwrap_command(guest_script.resolve()))


def _write_all_bounded(
    fd: int,
    data: bytes,
    deadline: float,
    *,
    wakeup_fd: int | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        if should_stop is not None and should_stop():
            raise SandboxError("interrupted")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SandboxError("timeout")
        rlist = [wakeup_fd] if wakeup_fd is not None else []
        readable, writable, _ = select.select(rlist, [fd], [], min(0.2, remaining))
        if wakeup_fd is not None and wakeup_fd in readable:
            raise SandboxError("interrupted")
        if not writable:
            continue
        try:
            n = os.write(fd, view[written:])
        except BlockingIOError:
            continue
        except OSError as exc:
            if exc.errno in (errno.EPIPE, errno.EBADF):
                raise SandboxError("sandbox_failed") from None
            raise SandboxError("ipc_error") from None
        if n <= 0:
            raise SandboxError("sandbox_failed")
        written += n


def _read_line_bounded(
    fd: int,
    buffer: bytearray,
    limit: int,
    deadline: float,
    *,
    wakeup_fd: int | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> bytes | None:
    while True:
        nl = buffer.find(b"\n")
        if nl != -1:
            if nl + 1 > limit:
                raise SandboxError("ipc_error")
            line = bytes(buffer[: nl + 1])
            del buffer[: nl + 1]
            return line
        if len(buffer) >= limit:
            raise SandboxError("ipc_error")
        if should_stop is not None and should_stop():
            raise SandboxError("interrupted")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SandboxError("timeout")
        rlist = [fd] + ([wakeup_fd] if wakeup_fd is not None else [])
        readable, _, _ = select.select(rlist, [], [], min(0.2, remaining))
        if wakeup_fd is not None and wakeup_fd in readable:
            raise SandboxError("interrupted")
        if fd not in readable:
            continue
        try:
            chunk = os.read(fd, min(65536, limit + 1 - len(buffer)))
        except BlockingIOError:
            continue
        except OSError:
            raise SandboxError("ipc_error") from None
        if not chunk:
            if buffer:
                raise SandboxError("ipc_error")
            return None
        buffer.extend(chunk)


class SandboxRunner:
    """Executa um programa JS isolado com bubblewrap + QuickJS-NG."""

    def __init__(
        self,
        config: SandboxConfig | None = None,
        *,
        command_builder: Callable[[], list[str]] = build_bwrap_command,
    ) -> None:
        self.config = config or SandboxConfig()
        self._command_builder = command_builder
        self._prepared_cmd: tuple[str, ...] | None = None
        self._prepare_error_code: str | None = None

    def _resolve_command(self) -> list[str]:
        if self._prepare_error_code is not None:
            raise SandboxError(self._prepare_error_code)
        if self._prepared_cmd is not None:
            return list(self._prepared_cmd)
        try:
            cmd = self._command_builder()
        except SandboxError as err:
            self._prepare_error_code = err.code
            raise SandboxError(self._prepare_error_code) from None
        except Exception:
            self._prepare_error_code = "sandbox_unavailable"
            raise SandboxError(self._prepare_error_code) from None
        self._prepared_cmd = tuple(cmd)
        return list(self._prepared_cmd)

    def prepare(self) -> None:
        """Pré-computa e cacheia o comando bubblewrap fora do deadline por chamada."""
        self._resolve_command()

    def run(
        self,
        code: str,
        dispatcher: Callable[[str, list[Any], float], Any],
        *,
        deadline: float | None = None,
        wakeup_fd: int | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> Any:
        if not isinstance(code, str) or not code.strip():
            raise SandboxError("invalid_code")
        try:
            code_bytes = code.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise SandboxError("invalid_code") from None
        if len(code_bytes) > self.config.max_code_bytes:
            raise SandboxError("code_too_large")

        if deadline is None:
            exec_budget = max(1.0, self.config.wall_timeout - self.config.effective_cleanup_reserve())
            deadline = time.monotonic() + exec_budget
        else:
            exec_budget = deadline - time.monotonic()
            if exec_budget <= 0:
                raise SandboxError("timeout")

        cmd = self._resolve_command()
        remaining_after_cmd = deadline - time.monotonic()
        if remaining_after_cmd <= 0:
            raise SandboxError("timeout")
        cpu_seconds = max(1, int(remaining_after_cmd))

        init_payload = (
            json.dumps(
                {
                    "type": "run",
                    "code": code,
                    "limits": {
                        "max_ops": self.config.max_ops,
                        "max_output_bytes": self.config.max_output_bytes,
                        "cpu_seconds": cpu_seconds,
                        "memory_bytes": self.config.memory_bytes,
                        "stack_bytes": self.config.stack_bytes,
                    },
                },
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8", errors="strict")
            + b"\n"
        )
        if len(init_payload) > MAX_INIT_LINE_BYTES:
            raise SandboxError("code_too_large")

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError:
            raise SandboxError("sandbox_unavailable") from None

        assert proc.stdin is not None and proc.stdout is not None
        in_fd = proc.stdin.fileno()
        out_fd = proc.stdout.fileno()
        os.set_blocking(in_fd, False)
        os.set_blocking(out_fd, False)

        read_buf = bytearray()
        op_count = 0

        try:
            _write_all_bounded(
                in_fd, init_payload, deadline, wakeup_fd=wakeup_fd, should_stop=should_stop
            )

            while True:
                raw_line = _read_line_bounded(
                    out_fd,
                    read_buf,
                    MAX_GUEST_TO_HOST_BYTES,
                    deadline,
                    wakeup_fd=wakeup_fd,
                    should_stop=should_stop,
                )
                if raw_line is None:
                    rc = proc.poll()
                    if rc is None:
                        try:
                            rc = proc.wait(timeout=0.2)
                        except subprocess.TimeoutExpired:
                            rc = None
                    if rc in (-signal.SIGXCPU, -signal.SIGKILL, 128 + signal.SIGXCPU, 128 + signal.SIGKILL):
                        raise SandboxError("timeout")
                    raise SandboxError("sandbox_failed")
                try:
                    msg = parse_safe_json(raw_line)
                except Exception:
                    raise SandboxError("ipc_error") from None
                if not isinstance(msg, dict):
                    raise SandboxError("ipc_error")

                msg_type = msg.get("type")
                if msg_type == "result":
                    value = msg.get("value")
                    try:
                        encoded = json.dumps(
                            value, separators=(",", ":"), ensure_ascii=False, allow_nan=False
                        ).encode("utf-8", errors="strict")
                    except (TypeError, ValueError, UnicodeEncodeError):
                        raise SandboxError("non_serializable_result") from None
                    if len(encoded) > self.config.max_output_bytes:
                        raise SandboxError("output_too_large")
                    return value

                if msg_type == "error":
                    raw_code = msg.get("code")
                    safe_code = (
                        raw_code
                        if isinstance(raw_code, str) and raw_code in ALLOWED_GUEST_ERROR_CODES
                        else "js_error"
                    )
                    raise SandboxError(safe_code)

                if msg_type == "call":
                    call_id = msg.get("id")
                    op = msg.get("op")
                    args = msg.get("args")
                    if (
                        isinstance(call_id, bool)
                        or not isinstance(call_id, int)
                        or not isinstance(op, str)
                        or op not in ALLOWED_OPS
                        or not isinstance(args, list)
                    ):
                        reply = {
                            "type": "reply",
                            "id": call_id if (isinstance(call_id, int) and not isinstance(call_id, bool)) else 0,
                            "ok": False,
                            "code": "invalid_argument",
                        }
                    elif op_count >= self.config.max_ops:
                        reply = {"type": "reply", "id": call_id, "ok": False, "code": "op_limit_exceeded"}
                    else:
                        op_count += 1
                        try:
                            res = dispatcher(op, args, deadline)
                            reply = {"type": "reply", "id": call_id, "ok": True, "result": res}
                        except AndroidOpError as err:
                            reply = {"type": "reply", "id": call_id, "ok": False, "code": err.code}
                        except Exception:
                            reply = {"type": "reply", "id": call_id, "ok": False, "code": "internal"}

                    reply_bytes = (
                        json.dumps(
                            reply, separators=(",", ":"), ensure_ascii=False, allow_nan=False
                        ).encode("utf-8", errors="strict")
                        + b"\n"
                    )
                    if len(reply_bytes) > MAX_HOST_TO_GUEST_BYTES:
                        reply_bytes = (
                            json.dumps(
                                {"type": "reply", "id": call_id, "ok": False, "code": "output_too_large"},
                                separators=(",", ":"),
                            ).encode("utf-8")
                            + b"\n"
                        )
                    _write_all_bounded(
                        in_fd, reply_bytes, deadline, wakeup_fd=wakeup_fd, should_stop=should_stop
                    )
                    continue

                raise SandboxError("ipc_error")
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.stdout.close()
            except OSError:
                pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
