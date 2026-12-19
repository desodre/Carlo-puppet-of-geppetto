"""Controlador Android para o servidor MCP Code Mode do Carlo.

Reusa `Adb`, `resolve_artifact`, `ServeSession`, `ControlClient` e as checagens
de acessibilidade existentes, sem expor shell arbitrário, filesystem ou rede.
Nunca enumera dispositivos não autorizados nem registra conteúdo de UI ou
credenciais de sessão.
"""

from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from android_session import Adb, SessionError, resolve_artifact
from carlo_protocol import VERSION, ControlClient, ProtocolError
from serve_session import ExposureError, ServeSession, first_call, validate_hello
from smoke_hierarchy import accessibility_state, refuse_if_accessibility_in_use, restored

# Limites de argumentos de entrada.
MAX_COORD = 100_000
MAX_SWIPE_DURATION_MS = 10_000
MAX_TEXT_LEN = 256
MAX_SERIAL_LEN = 128
AGENT_TIMEOUT_SECONDS = 30.0
DEFAULT_ADB_TIMEOUT_SECONDS = 10.0
SHUTDOWN_TIMEOUT_SECONDS = 2.0

SAFE_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")

# Allowlist de teclas seguras: sem desbloquear, desligar ou suspender o aparelho.
KEY_ALLOWLIST: dict[str, str] = {
    "HOME": "KEYCODE_HOME",
    "BACK": "KEYCODE_BACK",
    "ENTER": "KEYCODE_ENTER",
    "TAB": "KEYCODE_TAB",
    "DEL": "KEYCODE_DEL",
    "ESCAPE": "KEYCODE_ESCAPE",
    "SPACE": "KEYCODE_SPACE",
    "DPAD_UP": "KEYCODE_DPAD_UP",
    "DPAD_DOWN": "KEYCODE_DPAD_DOWN",
    "DPAD_LEFT": "KEYCODE_DPAD_LEFT",
    "DPAD_RIGHT": "KEYCODE_DPAD_RIGHT",
    "DPAD_CENTER": "KEYCODE_DPAD_CENTER",
    "APP_SWITCH": "KEYCODE_APP_SWITCH",
    "MENU": "KEYCODE_MENU",
    "VOLUME_UP": "KEYCODE_VOLUME_UP",
    "VOLUME_DOWN": "KEYCODE_VOLUME_DOWN",
}

HIERARCHY_ERROR_CODES = frozenset(
    {
        "unavailable",
        "conflict",
        "windows_unavailable",
        "inconsistent_snapshot",
        "truncated",
        "unsupported_node",
        "timeout",
        "internal",
    }
)

ANDROID_ERROR_CODES = frozenset(
    {
        "unauthorized_device",
        "physical_device_refused",
        "device_offline",
        "invalid_argument",
        "manifest_missing",
        "hierarchy_unavailable",
        "accessibility_in_use",
        "accessibility_not_restored",
        "accessibility_not_verified",
        "timeout",
        "adb_failed",
        "protocol_error",
        "session_error",
        "cleanup_failed",
        "conflict",
        "windows_unavailable",
        "inconsistent_snapshot",
        "truncated",
        "unsupported_node",
        "internal",
    }
)


class AndroidOpError(Exception):
    """Erro público com código constante e mensagem segura (sem UI/stderr/código)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def validate_serial(serial: str) -> str:
    if not isinstance(serial, str) or SAFE_SERIAL_RE.fullmatch(serial) is None:
        raise AndroidOpError("invalid_argument", "serial inválido")
    return serial


def _validate_int(value: Any, *, minimum: int, maximum: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AndroidOpError("invalid_argument", f"{name} deve ser inteiro")
    if not (minimum <= value <= maximum):
        raise AndroidOpError("invalid_argument", f"{name} fora do intervalo permitido")
    return value


def encode_input_text(text: Any) -> str:
    """Valida ASCII imprimível seguro (sem `%`) e codifica espaços como `%s`."""
    if not isinstance(text, str) or not (1 <= len(text) <= MAX_TEXT_LEN):
        raise AndroidOpError(
            "invalid_argument",
            f"text deve ser string ASCII com 1..{MAX_TEXT_LEN} caracteres",
        )
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code > 0x7E or ch == "%":
            raise AndroidOpError(
                "invalid_argument",
                "text aceita apenas ASCII imprimível (0x20..0x7E) sem '%'",
            )
    return text.replace(" ", "%s")


def _remaining_timeout(deadline: float | None, cap: float) -> float:
    if deadline is None:
        return cap
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AndroidOpError("timeout", "prazo da operação expirado")
    return min(cap, remaining)


def _is_offline_error(exc: subprocess.CalledProcessError) -> bool:
    stderr = getattr(exc, "stderr", "") or ""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("ascii", errors="ignore")
    lower = stderr.lower()
    return any(
        marker in lower
        for marker in ("device offline", "not found", "no devices", "closed", "unauthorized")
    )


class _DeadlineAdb:
    """Adaptador de `Adb` que limita `run` e `shell` ao deadline monotônico atual."""

    def __init__(self, inner: Any, deadline: float | None) -> None:
        self._inner = inner
        self._deadline = deadline
        self.serial = getattr(inner, "serial", "")

    def set_deadline(self, deadline: float | None) -> None:
        self._deadline = deadline

    def run(self, args: list[str], *, timeout: float = 15, check: bool = True, text: bool = True):
        bounded = _remaining_timeout(self._deadline, timeout)
        return self._inner.run(args, timeout=bounded, check=check, text=text)

    def shell(self, args: list[str], *, timeout: float = 15, check: bool = True, text: bool = True):
        bounded = _remaining_timeout(self._deadline, timeout)
        return self._inner.shell(args, timeout=bounded, check=check, text=text)

    def popen(self, args: list[str]):
        _remaining_timeout(self._deadline, 1.0)
        return self._inner.popen(args)


@dataclass(frozen=True)
class AndroidConfig:
    serials: tuple[str, ...]
    allow_physical: frozenset[str] = frozenset()
    manifest_path: Path | None = None

    def __post_init__(self) -> None:
        if not self.serials:
            raise ValueError("ao menos um --serial é obrigatório")
        seen: set[str] = set()
        for serial in self.serials:
            validate_serial(serial)
            if serial in seen:
                raise ValueError(f"serial duplicado: {serial}")
            seen.add(serial)
        for serial in self.allow_physical:
            if serial not in seen:
                raise ValueError(
                    f"--allow-physical {serial} exige que o mesmo serial esteja em --serial"
                )


class _DeviceServeHandle:
    """Sessão `carlo serve` lazy para um dispositivo durante uma chamada `code`."""

    def __init__(
        self,
        *,
        adb: Any,
        bounded_adb: _DeadlineAdb,
        session: Any,
        client: Any,
        emulator: bool,
        hierarchy_available: bool,
        accessibility_baseline: dict[str, Any] | None,
    ) -> None:
        self.adb = adb
        self.bounded_adb = bounded_adb
        self.session = session
        self.client = client
        self.emulator = emulator
        self.hierarchy_available = hierarchy_available
        self.accessibility_baseline = accessibility_baseline
        self.hierarchy_attempted = False


class AndroidController:
    """Fábrica de sessões por chamada `code` com política de autorização fixa."""

    def __init__(
        self,
        config: AndroidConfig,
        *,
        adb_factory: Callable[[str], Any] = Adb,
        serve_session_factory: Callable[[Any, Path], Any] = ServeSession,
        control_client_factory: Callable[..., Any] = ControlClient,
    ) -> None:
        self.config = config
        self._adb_factory = adb_factory
        self._serve_session_factory = serve_session_factory
        self._control_client_factory = control_client_factory

    def open_call_session(self, *, wall_deadline: float | None = None) -> AndroidCallSession:
        return AndroidCallSession(
            self.config,
            adb_factory=self._adb_factory,
            serve_session_factory=self._serve_session_factory,
            control_client_factory=self._control_client_factory,
            wall_deadline=wall_deadline,
        )


class AndroidCallSession:
    """Escopo de uma única execução `code`.

    Reutiliza no máximo uma sessão `carlo serve` por dispositivo dentro da
    mesma chamada e garante teardown ao encerrar.
    """

    def __init__(
        self,
        config: AndroidConfig,
        *,
        adb_factory: Callable[[str], Any] = Adb,
        serve_session_factory: Callable[[Any, Path], Any] = ServeSession,
        control_client_factory: Callable[..., Any] = ControlClient,
        wall_deadline: float | None = None,
    ) -> None:
        self.config = config
        self._adb_factory = adb_factory
        self._serve_session_factory = serve_session_factory
        self._control_client_factory = control_client_factory
        self._wall_deadline = wall_deadline
        self._adbs: dict[str, Any] = {}
        self._verified_emulator: dict[str, bool] = {}
        self._serve_handles: dict[str, _DeviceServeHandle] = {}
        self._cleanup_errors: list[str] = []
        self._closed = False

    def _require_configured(self, serial: Any) -> str:
        if not isinstance(serial, str) or serial not in self.config.serials:
            raise AndroidOpError("unauthorized_device", "dispositivo não configurado")
        return serial

    def _adb(self, serial: str) -> Any:
        adb = self._adbs.get(serial)
        if adb is None:
            adb = self._adb_factory(serial)
            self._adbs[serial] = adb
        return adb

    def _run_shell(
        self,
        adb: Any,
        args: list[str],
        *,
        deadline: float | None,
        cap: float = DEFAULT_ADB_TIMEOUT_SECONDS,
    ) -> str:
        timeout = _remaining_timeout(deadline, cap)
        try:
            result = adb.shell(args, timeout=timeout, check=True, text=True)
        except subprocess.TimeoutExpired:
            raise AndroidOpError("timeout", "comando ADB excedeu o prazo") from None
        except subprocess.CalledProcessError as exc:
            if _is_offline_error(exc):
                raise AndroidOpError("device_offline", "dispositivo offline ou inacessível") from None
            raise AndroidOpError("adb_failed", "comando ADB falhou no dispositivo") from None
        except (OSError, subprocess.SubprocessError):
            raise AndroidOpError("device_offline", "dispositivo indisponível via ADB") from None
        return result.stdout

    def _verify_device(self, serial: Any, *, deadline: float | None) -> tuple[Any, bool]:
        valid_serial = self._require_configured(serial)
        adb = self._adb(valid_serial)
        if valid_serial in self._verified_emulator:
            _remaining_timeout(deadline, DEFAULT_ADB_TIMEOUT_SECONDS)
            return adb, self._verified_emulator[valid_serial]
        timeout = _remaining_timeout(deadline, DEFAULT_ADB_TIMEOUT_SECONDS)
        try:
            result = adb.shell(["getprop", "ro.kernel.qemu"], timeout=timeout, check=True, text=True)
        except subprocess.TimeoutExpired:
            raise AndroidOpError("timeout", "tempo esgotado ao verificar dispositivo") from None
        except (subprocess.SubprocessError, OSError):
            raise AndroidOpError("device_offline", "dispositivo offline ou inacessível") from None
        emulator = result.stdout.strip() == "1"
        if not emulator and valid_serial not in self.config.allow_physical:
            raise AndroidOpError(
                "physical_device_refused",
                "dispositivo físico recusado sem --allow-physical explícito",
            )
        self._verified_emulator[valid_serial] = emulator
        return adb, emulator

    # --- Operações expostas ao sandbox JS ---

    def devices(self) -> list[dict[str, Any]]:
        return [
            {
                "serial": serial,
                "allowPhysical": serial in self.config.allow_physical,
            }
            for serial in self.config.serials
        ]

    def info(self, serial: Any, *, deadline: float | None = None) -> dict[str, Any]:
        adb, emulator = self._verify_device(serial, deadline=deadline)
        sdk_raw = self._run_shell(adb, ["getprop", "ro.build.version.sdk"], deadline=deadline).strip()
        abi = self._run_shell(adb, ["getprop", "ro.product.cpu.abi"], deadline=deadline).strip()
        release = self._run_shell(adb, ["getprop", "ro.build.version.release"], deadline=deadline).strip()
        try:
            android_api: int | None = int(sdk_raw)
        except ValueError:
            android_api = None

        manifest_configured = self.config.manifest_path is not None
        hierarchy_available = False
        hierarchy_reason = "manifest_missing"
        handle = self._serve_handles.get(serial)
        if handle is not None:
            hierarchy_available = handle.hierarchy_available
            hierarchy_reason = "ok" if handle.hierarchy_available else "unsupported_profile"
        elif manifest_configured:
            assert self.config.manifest_path is not None
            if not self.config.manifest_path.is_file():
                hierarchy_reason = "manifest_not_found"
            else:
                hierarchy_reason = "requires_serve_handshake"

        return {
            "serial": serial,
            "emulator": emulator,
            "allowPhysical": serial in self.config.allow_physical,
            "androidApi": android_api,
            "abi": abi or None,
            "androidRelease": release or None,
            "manifestConfigured": manifest_configured,
            "hierarchyAvailable": hierarchy_available,
            "hierarchyReason": hierarchy_reason,
        }

    def tap(self, serial: Any, x: Any, y: Any, *, deadline: float | None = None) -> dict[str, Any]:
        adb, _ = self._verify_device(serial, deadline=deadline)
        ix = _validate_int(x, minimum=0, maximum=MAX_COORD, name="x")
        iy = _validate_int(y, minimum=0, maximum=MAX_COORD, name="y")
        self._run_shell(adb, ["input", "tap", str(ix), str(iy)], deadline=deadline)
        return {"ok": True}

    def swipe(
        self,
        serial: Any,
        x1: Any,
        y1: Any,
        x2: Any,
        y2: Any,
        duration_ms: Any,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        adb, _ = self._verify_device(serial, deadline=deadline)
        ix1 = _validate_int(x1, minimum=0, maximum=MAX_COORD, name="x1")
        iy1 = _validate_int(y1, minimum=0, maximum=MAX_COORD, name="y1")
        ix2 = _validate_int(x2, minimum=0, maximum=MAX_COORD, name="x2")
        iy2 = _validate_int(y2, minimum=0, maximum=MAX_COORD, name="y2")
        dur = _validate_int(duration_ms, minimum=1, maximum=MAX_SWIPE_DURATION_MS, name="durationMs")
        self._run_shell(
            adb,
            ["input", "swipe", str(ix1), str(iy1), str(ix2), str(iy2), str(dur)],
            deadline=deadline,
        )
        return {"ok": True}

    def press(self, serial: Any, key: Any, *, deadline: float | None = None) -> dict[str, Any]:
        adb, _ = self._verify_device(serial, deadline=deadline)
        if not isinstance(key, str) or key not in KEY_ALLOWLIST:
            raise AndroidOpError("invalid_argument", "tecla não permitida")
        keycode = KEY_ALLOWLIST[key]
        self._run_shell(adb, ["input", "keyevent", keycode], deadline=deadline)
        return {"ok": True, "key": key}

    def type_text(self, serial: Any, text: Any, *, deadline: float | None = None) -> dict[str, Any]:
        adb, _ = self._verify_device(serial, deadline=deadline)
        encoded = encode_input_text(text)
        self._run_shell(adb, ["input", "text", encoded], deadline=deadline)
        return {"ok": True}

    def _ensure_serve_handle(self, serial: str, *, deadline: float | None) -> _DeviceServeHandle:
        existing = self._serve_handles.get(serial)
        if existing is not None:
            return existing

        if self.config.manifest_path is None or not self.config.manifest_path.is_file():
            raise AndroidOpError("manifest_missing", "manifesto Carlo não configurado para hierarquia")

        adb, emulator = self._verify_device(serial, deadline=deadline)
        bounded_adb = _DeadlineAdb(adb, deadline)
        allow_physical = serial in self.config.allow_physical

        # Regra de acessibilidade em dispositivo físico: recusar se já houver serviço ativo.
        accessibility_baseline: dict[str, Any] | None = None
        if not emulator:
            try:
                accessibility_baseline = accessibility_state(bounded_adb)
                refuse_if_accessibility_in_use(accessibility_baseline)
            except AndroidOpError:
                raise
            except SessionError:
                raise AndroidOpError(
                    "accessibility_in_use",
                    "serviço de acessibilidade ativo no dispositivo físico; hierarquia recusada",
                ) from None
            except subprocess.TimeoutExpired:
                raise AndroidOpError("timeout", "tempo esgotado ao consultar acessibilidade") from None
            except (subprocess.SubprocessError, OSError):
                raise AndroidOpError("adb_failed", "falha ao consultar estado de acessibilidade") from None

        try:
            binary, info = resolve_artifact(bounded_adb, self.config.manifest_path, allow_physical=allow_physical)
        except AndroidOpError:
            raise
        except subprocess.TimeoutExpired:
            raise AndroidOpError("timeout", "tempo esgotado ao resolver artefato Carlo") from None
        except SessionError:
            raise AndroidOpError("hierarchy_unavailable", "artefato Carlo indisponível para este dispositivo") from None
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            raise AndroidOpError("hierarchy_unavailable", "falha ao resolver manifesto Carlo") from None

        session = None
        base_cleanup_dl = self._wall_deadline if self._wall_deadline is not None else deadline
        try:
            session = self._serve_session_factory(bounded_adb, binary)
            try:
                ready = session.start(deadline=deadline)
            except TypeError:
                ready = session.start()
            timeout = _remaining_timeout(deadline, AGENT_TIMEOUT_SECONDS)
            try:
                conn = session.connect(deadline=deadline)
            except TypeError:
                conn = session.connect()
            try:
                try:
                    raw_client = self._control_client_factory(
                        conn, timeout=timeout, deadline=deadline
                    )
                except TypeError:
                    raw_client = self._control_client_factory(conn, timeout=timeout)
            except Exception:
                if hasattr(conn, "close"):
                    try:
                        conn.close()
                    except OSError:
                        pass
                raise
            client = session.track(raw_client)
            hello = first_call(
                client,
                {"command": "hello", "protocol": VERSION, "session": ready["session"]},
            )
            validate_hello(hello, info.get("android_api"), info.get("abi"))
        except (AndroidOpError, subprocess.TimeoutExpired, TimeoutError, ExposureError, SessionError, ProtocolError, OSError, subprocess.SubprocessError) as exc:
            if session is not None:
                if base_cleanup_dl is not None:
                    now = time.monotonic()
                    share = max(0.0, base_cleanup_dl - now) / (len(self._serve_handles) + 1)
                    setup_cleanup_dl: float | None = now + share
                else:
                    setup_cleanup_dl = None
                err = self._safe_close_session(
                    session, bounded_adb=bounded_adb, cleanup_deadline=setup_cleanup_dl
                )
                if err is not None:
                    self._cleanup_errors.append(err)
            if isinstance(exc, AndroidOpError):
                raise
            if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError)):
                raise AndroidOpError("timeout", "tempo esgotado ao iniciar sessão Carlo serve") from None
            raise AndroidOpError("session_error", "falha ao iniciar sessão Carlo serve") from None

        hierarchy_available = any(
            entry.get("name") == "binder_hierarchy" and entry.get("available") is True
            for entry in hello.get("capabilities", [])
            if isinstance(entry, dict)
        )
        handle = _DeviceServeHandle(
            adb=adb,
            bounded_adb=bounded_adb,
            session=session,
            client=client,
            emulator=emulator,
            hierarchy_available=hierarchy_available,
            accessibility_baseline=accessibility_baseline,
        )
        self._serve_handles[serial] = handle
        return handle

    def hierarchy(self, serial: Any, *, deadline: float | None = None) -> str:
        valid_serial = self._require_configured(serial)
        handle = self._ensure_serve_handle(valid_serial, deadline=deadline)
        if not handle.hierarchy_available:
            raise AndroidOpError(
                "hierarchy_unavailable",
                "hierarquia nativa indisponível para este perfil de dispositivo",
            )
        timeout = _remaining_timeout(deadline, AGENT_TIMEOUT_SECONDS)
        if hasattr(handle.client, "set_deadline"):
            handle.client.set_deadline(deadline)
        elif hasattr(handle.client, "connection") and hasattr(handle.client.connection, "settimeout"):
            handle.client.connection.settimeout(timeout)
        handle.hierarchy_attempted = True
        try:
            xml_bytes = handle.client.hierarchy_dump()
        except ProtocolError as error:
            if error.code == "unavailable":
                raise AndroidOpError("hierarchy_unavailable", "hierarquia nativa indisponível") from None
            if error.code in HIERARCHY_ERROR_CODES:
                raise AndroidOpError(error.code, f"hierarchy.dump falhou: {error.code}") from None
            raise AndroidOpError("protocol_error", "erro de protocolo ao obter hierarquia") from None
        except TimeoutError:
            raise AndroidOpError("timeout", "tempo esgotado ao obter hierarquia") from None
        except OSError:
            raise AndroidOpError("session_error", "erro de transporte ao obter hierarquia") from None
        return xml_bytes.decode("utf-8")

    def dispatch(self, op: str, args: list[Any], *, deadline: float | None = None) -> Any:
        if op == "devices":
            if len(args) != 0:
                raise AndroidOpError("invalid_argument", "devices() não aceita argumentos")
            return self.devices()
        if op == "info":
            if len(args) != 1:
                raise AndroidOpError("invalid_argument", "info(serial) requer 1 argumento")
            return self.info(args[0], deadline=deadline)
        if op == "tap":
            if len(args) != 3:
                raise AndroidOpError("invalid_argument", "tap(serial, x, y) requer 3 argumentos")
            return self.tap(args[0], args[1], args[2], deadline=deadline)
        if op == "swipe":
            if len(args) != 6:
                raise AndroidOpError(
                    "invalid_argument",
                    "swipe(serial, x1, y1, x2, y2, durationMs) requer 6 argumentos",
                )
            return self.swipe(args[0], args[1], args[2], args[3], args[4], args[5], deadline=deadline)
        if op == "press":
            if len(args) != 2:
                raise AndroidOpError("invalid_argument", "press(serial, key) requer 2 argumentos")
            return self.press(args[0], args[1], deadline=deadline)
        if op == "typeText":
            if len(args) != 2:
                raise AndroidOpError("invalid_argument", "typeText(serial, text) requer 2 argumentos")
            return self.type_text(args[0], args[1], deadline=deadline)
        if op == "hierarchy":
            if len(args) != 1:
                raise AndroidOpError("invalid_argument", "hierarchy(serial) requer 1 argumento")
            return self.hierarchy(args[0], deadline=deadline)
        raise AndroidOpError("invalid_argument", "operação desconhecida")

    @staticmethod
    def _safe_close_session(
        session: Any,
        *,
        bounded_adb: _DeadlineAdb | None = None,
        cleanup_deadline: float | None = None,
    ) -> str | None:
        if bounded_adb is not None:
            bounded_adb.set_deadline(cleanup_deadline)
        try:
            try:
                session.close(deadline=cleanup_deadline, grace=0.5)
            except TypeError:
                session.close()
        except (AndroidOpError, SessionError, OSError, subprocess.SubprocessError, TimeoutError):
            return "cleanup_failed"
        if getattr(session, "forward_removed", None) is False:
            return "cleanup_failed"
        return None

    def close(self, *, cleanup_deadline: float | None = None) -> list[str]:
        """Encerra todas as sessões abertas em best-effort com prazo próprio de limpeza.

        Retorna uma lista de códigos de erro de cleanup (vazia em sucesso),
        sem ocultar erros primários e sem vazar dados.
        """
        if self._closed:
            return list(self._cleanup_errors)
        self._closed = True
        deadline = (
            cleanup_deadline
            if cleanup_deadline is not None
            else (self._wall_deadline if self._wall_deadline is not None else time.monotonic() + 5.0)
        )
        errors = list(self._cleanup_errors)
        handles = list(self._serve_handles.values())
        self._serve_handles.clear()
        total_handles = len(handles)
        for idx, handle in enumerate(handles):
            remaining_handles = total_handles - idx
            now = time.monotonic()
            remaining_budget = max(0.0, deadline - now)
            per_handle_share = remaining_budget / remaining_handles
            shutdown_budget = min(SHUTDOWN_TIMEOUT_SECONDS, per_handle_share * 0.4)
            handle_deadline = now + per_handle_share
            try:
                shutdown_dl = now + shutdown_budget
                if shutdown_budget > 0:
                    if hasattr(handle.client, "set_deadline"):
                        handle.client.set_deadline(shutdown_dl)
                    elif hasattr(handle.client, "connection") and hasattr(handle.client.connection, "settimeout"):
                        handle.client.connection.settimeout(shutdown_budget)
                    handle.client.call({"command": "shutdown"})
            except (AndroidOpError, ProtocolError, OSError, TimeoutError):
                pass
            close_err = self._safe_close_session(
                handle.session, bounded_adb=handle.bounded_adb, cleanup_deadline=handle_deadline
            )
            if close_err is not None:
                errors.append(close_err)
            if not handle.emulator and handle.hierarchy_attempted and handle.accessibility_baseline is not None:
                if handle_deadline - time.monotonic() <= 0:
                    errors.append("accessibility_not_verified")
                else:
                    try:
                        handle.bounded_adb.set_deadline(handle_deadline)
                        if not restored(handle.bounded_adb, handle.accessibility_baseline):
                            errors.append("accessibility_not_restored")
                    except AndroidOpError:
                        errors.append("accessibility_not_verified")
                    except (subprocess.SubprocessError, OSError):
                        errors.append("accessibility_not_restored")
        self._cleanup_errors = errors
        return errors
