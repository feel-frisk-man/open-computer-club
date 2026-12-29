"""Ядро клиентского агента компьютерного клуба (без tkinter и внешних зависимостей).

Модуль содержит всё, что можно проверить без графического интерфейса:

* конфигурацию (:class:`AgentConfig`, :func:`load_config`);
* PIN администратора (:func:`hash_pin`, :func:`verify_pin`);
* HTTP-клиент API агента (:class:`AgentApiClient`);
* чистую функцию перехода состояния экрана :func:`next_lock_state`;
* контроллер состояния блокировки :class:`AgentController`.

Смысл работы агента: пока на сервере нет активной игровой сессии для данного ПК,
экран заблокирован; при старте сессии (авторизации в веб-приложении) ПК
разблокируется, при завершении сессии — снова блокируется. Администратор может
локально разблокировать ПК PIN-кодом с экрана блокировки (admin override
сохраняется, пока не начнётся и не закончится следующая сессия).

Модуль использует только стандартную библиотеку Python 3.11+.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import math
import os
import re
import socket
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------

AGENT_VERSION = "1.0.0"

DEFAULT_SERVER_URL = "http://127.0.0.1:8000"
DEFAULT_PC_NUMBER = 1
DEFAULT_ADMIN_PIN = "1234"
DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_REQUEST_TIMEOUT = 5.0

#: SHA-256 hex от UTF-8 строки "1234" — PIN администратора по умолчанию.
DEFAULT_ADMIN_PIN_SHA256 = (
    "03ac674216f3e15c761ee1a5e255f067953623c8b388b4459e13f978d7c846f4"
)

#: Ключи окружения, переопределяющие значения файла конфигурации.
CONFIG_ENV_VAR = "CLUB_AGENT_CONFIG"
ENV_SERVER_URL = "CLUB_AGENT_SERVER_URL"
ENV_PC_NUMBER = "CLUB_AGENT_PC_NUMBER"
ENV_TOKEN = "CLUB_AGENT_TOKEN"
ENV_ADMIN_PIN = "CLUB_AGENT_ADMIN_PIN"
ENV_ADMIN_PIN_SHA256 = "CLUB_AGENT_ADMIN_PIN_SHA256"
ENV_POLL_INTERVAL = "CLUB_AGENT_POLL_INTERVAL"
ENV_REQUEST_TIMEOUT = "CLUB_AGENT_REQUEST_TIMEOUT"
ENV_LOG_FILE = "CLUB_AGENT_LOG_FILE"

#: Путь к конфигурации по умолчанию — agent/config.json рядом с этим модулем.
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

#: Минимальный интервал опроса, чтобы не нагружать сервер в цикле.
MIN_POLL_INTERVAL = 0.05

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# Исключения
# ---------------------------------------------------------------------------


class AgentError(Exception):
    """Базовая ошибка агента (конфигурация, сеть, протокол, авторизация)."""


class AgentAuthError(AgentError):
    """Сервер отклонил токен агента (HTTP 401)."""


class AgentNetworkError(AgentError):
    """Сервер недоступен: нет соединения, таймаут, обрыв."""


class AgentProtocolError(AgentError):
    """Сервер ответил неожиданно: неверный HTTP-статус, не JSON и т.п."""


class AgentConfigError(AgentError):
    """Ошибка в файле конфигурации, переменных окружения или аргументах CLI."""


# ---------------------------------------------------------------------------
# PIN администратора
# ---------------------------------------------------------------------------


def hash_pin(pin: str) -> str:
    """Вернуть SHA-256 hex (нижний регистр) от UTF-8 строки PIN."""
    return hashlib.sha256(str(pin).encode("utf-8")).hexdigest()


def verify_pin(pin: str, config: "AgentConfig") -> bool:
    """Проверить PIN администратора сравнением SHA-256 через hmac.compare_digest.

    В конфигурации всегда хранится ``admin_pin_sha256`` (открытый PIN, если он
    был задан, преобразуется в хэш при загрузке). Пустой PIN не принимается.
    """
    if not isinstance(pin, str):
        pin = str(pin)
    expected = str(getattr(config, "admin_pin_sha256", "") or "").strip().lower()
    if not expected:
        return False
    return hmac.compare_digest(hash_pin(pin), expected)


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------


@dataclass
class AgentConfig:
    """Параметры работы агента (см. agent/config.example.json)."""

    server_url: str = DEFAULT_SERVER_URL
    pc_number: int = DEFAULT_PC_NUMBER
    agent_token: str = ""
    admin_pin_sha256: str = DEFAULT_ADMIN_PIN_SHA256
    admin_pin: Optional[str] = None
    poll_interval: float = DEFAULT_POLL_INTERVAL
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT
    log_file: Optional[str] = None
    config_path: Optional[str] = field(default=None, repr=False)

    def public_dict(self) -> dict[str, Any]:
        """Безопасное представление конфигурации (без токена и PIN)."""
        return {
            "server_url": self.server_url,
            "pc_number": self.pc_number,
            "poll_interval": self.poll_interval,
            "request_timeout": self.request_timeout,
            "log_file": self.log_file,
            "agent_version": AGENT_VERSION,
        }


def _env_get(env: Mapping[str, str], name: str) -> Optional[str]:
    """Вернуть непустое значение переменной окружения или None."""
    value = env.get(name)
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _parse_pc_number(value: Any) -> int:
    if isinstance(value, bool):
        raise AgentConfigError(
            f"Некорректный pc_number: {value!r}. Ожидается целое число >= 1"
        )
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise AgentConfigError(
                f"Некорректный pc_number: {value!r}. Ожидается целое число >= 1"
            )
        number = int(value)
    elif isinstance(value, str):
        text = value.strip()
        try:
            number = int(text, 10)
        except ValueError:
            raise AgentConfigError(
                f"Некорректный pc_number: {value!r}. Ожидается целое число >= 1"
            ) from None
    else:
        raise AgentConfigError(
            f"Некорректный pc_number: {value!r}. Ожидается целое число >= 1"
        )
    if number < 1:
        raise AgentConfigError(
            f"Некорректный pc_number: {value!r}. Ожидается целое число >= 1"
        )
    return number


def _parse_positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise AgentConfigError(
            f"Некорректный {name}: {value!r}. Ожидается число больше 0"
        )
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise AgentConfigError(
            f"Некорректный {name}: {value!r}. Ожидается число больше 0"
        ) from None
    if not math.isfinite(number) or number <= 0:
        raise AgentConfigError(
            f"Некорректный {name}: {value!r}. Ожидается число больше 0"
        )
    return number


def _normalize_server_url(value: Any) -> str:
    text = str(value).strip().rstrip("/")
    if not text or any(ch.isspace() for ch in text):
        raise AgentConfigError(
            f"Некорректный server_url: {value!r}. "
            "Ожидается адрес вида http://host:port или https://host:port"
        )
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        parsed = None
    if (
        parsed is None
        or parsed.scheme.lower() not in ("http", "https")
        or not parsed.netloc
        or not parsed.hostname
    ):
        raise AgentConfigError(
            f"Некорректный server_url: {value!r}. "
            "Ожидается адрес вида http://host:port или https://host:port"
        )
    return text


def _normalize_pin_hash(value: Any) -> str:
    text = str(value).strip().lower()
    if not _HEX64_RE.fullmatch(text):
        raise AgentConfigError(
            f"Некорректный admin_pin_sha256: {value!r}. "
            "Ожидается SHA-256 в hex (64 символа)"
        )
    return text


def load_config(
    path: Optional[os.PathLike[str] | str] = None,
    *,
    server_url: Any = None,
    pc_number: Any = None,
    agent_token: Any = None,
    admin_pin: Any = None,
    admin_pin_sha256: Any = None,
    poll_interval: Any = None,
    request_timeout: Any = None,
    log_file: Any = None,
    environ: Optional[Mapping[str, str]] = None,
) -> AgentConfig:
    """Загрузить конфигурацию агента.

    Порядок приоритета (от низшего к высшему):
        значения по умолчанию -> JSON-файл -> переменные окружения -> аргументы
        (``overrides``/CLI).

    Путь к файлу: явный ``path`` -> ``CLUB_AGENT_CONFIG`` -> ``agent/config.json``
    рядом с модулем. Отсутствие файла по умолчанию допустимо (тогда нужен токен
    из окружения или аргументов); отсутствие явно указанного файла — ошибка.

    PIN администратора: ``admin_pin_sha256`` (hex) имеет приоритет над
    ``admin_pin`` (открытый PIN) в пределах одного источника; если не задан ни
    один — используется PIN по умолчанию «1234».

    ``environ`` позволяет подменить окружение в тестах; по умолчанию
    используется ``os.environ``.
    """
    env: Mapping[str, str] = os.environ if environ is None else environ

    # --- определяем путь к конфигурации -----------------------------------
    explicit_path = False
    config_path: Path
    if path is not None and str(path).strip():
        config_path = Path(str(path)).expanduser()
        explicit_path = True
    else:
        env_config = _env_get(env, CONFIG_ENV_VAR)
        if env_config:
            config_path = Path(env_config).expanduser()
            explicit_path = True
        else:
            config_path = DEFAULT_CONFIG_PATH

    # --- читаем JSON-файл --------------------------------------------------
    file_data: dict[str, Any] = {}
    if config_path.is_file():
        try:
            raw_text = config_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise AgentConfigError(
                f"Не удалось прочитать файл конфигурации {config_path}: {exc}"
            ) from exc
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise AgentConfigError(
                f"Некорректный JSON в файле конфигурации {config_path}: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise AgentConfigError(
                f"Файл конфигурации {config_path} должен содержать JSON-объект"
            )
        file_data = parsed
    elif explicit_path:
        raise AgentConfigError(f"Файл конфигурации не найден: {config_path}")

    # --- server_url ---------------------------------------------------------
    raw_server: Any = server_url
    if raw_server is None:
        raw_server = _env_get(env, ENV_SERVER_URL)
    if raw_server is None:
        raw_server = file_data.get("server_url")
    if raw_server is None:
        raw_server = DEFAULT_SERVER_URL
    normalized_server = _normalize_server_url(raw_server)

    # --- pc_number ----------------------------------------------------------
    raw_pc: Any = pc_number
    if raw_pc is None:
        raw_pc = _env_get(env, ENV_PC_NUMBER)
    if raw_pc is None:
        raw_pc = file_data.get("pc_number")
    if raw_pc is None:
        raw_pc = DEFAULT_PC_NUMBER
    parsed_pc = _parse_pc_number(raw_pc)

    # --- agent_token --------------------------------------------------------
    raw_token: Any = agent_token
    if raw_token is None:
        raw_token = _env_get(env, ENV_TOKEN)
    if raw_token is None:
        raw_token = file_data.get("agent_token")
    if raw_token is None:
        raw_token = ""
    if not isinstance(raw_token, str):
        if isinstance(raw_token, (int, float)) and not isinstance(raw_token, bool):
            raw_token = str(raw_token)
        else:
            raise AgentConfigError(
                f"Некорректный agent_token: {raw_token!r}. Ожидается непустая строка"
            )
    token = raw_token.strip()
    if not token:
        raise AgentConfigError(
            "Не задан токен агента (agent_token). Укажите его в config.json, "
            "переменной CLUB_AGENT_TOKEN или ключом --token."
        )

    # --- poll_interval / request_timeout -----------------------------------
    raw_poll: Any = poll_interval
    if raw_poll is None:
        raw_poll = _env_get(env, ENV_POLL_INTERVAL)
    if raw_poll is None:
        raw_poll = file_data.get("poll_interval")
    if raw_poll is None:
        raw_poll = DEFAULT_POLL_INTERVAL
    parsed_poll = _parse_positive_float(raw_poll, "poll_interval")

    raw_timeout: Any = request_timeout
    if raw_timeout is None:
        raw_timeout = _env_get(env, ENV_REQUEST_TIMEOUT)
    if raw_timeout is None:
        raw_timeout = file_data.get("request_timeout")
    if raw_timeout is None:
        raw_timeout = DEFAULT_REQUEST_TIMEOUT
    parsed_timeout = _parse_positive_float(raw_timeout, "request_timeout")

    # --- log_file -----------------------------------------------------------
    raw_log: Any = log_file
    if raw_log is None:
        raw_log = _env_get(env, ENV_LOG_FILE)
    if raw_log is None:
        raw_log = file_data.get("log_file")
    if raw_log is not None:
        raw_log = str(raw_log).strip()
        if not raw_log:
            raw_log = None
    resolved_log: Optional[str] = (
        str(Path(raw_log).expanduser()) if raw_log is not None else None
    )

    # --- PIN администратора -------------------------------------------------
    # Выбираем последний заданный источник: (режим, значение).
    pin_mode = "hash"
    pin_value: Any = DEFAULT_ADMIN_PIN_SHA256

    def _apply_pin_layer(plain: Any, sha: Any) -> None:
        nonlocal pin_mode, pin_value
        if sha is not None and str(sha).strip() != "":
            pin_mode, pin_value = "hash", sha
        elif plain is not None and str(plain) != "":
            pin_mode, pin_value = "plain", str(plain)

    _apply_pin_layer(file_data.get("admin_pin"), file_data.get("admin_pin_sha256"))
    _apply_pin_layer(_env_get(env, ENV_ADMIN_PIN), _env_get(env, ENV_ADMIN_PIN_SHA256))
    _apply_pin_layer(admin_pin, admin_pin_sha256)

    if pin_mode == "hash":
        resolved_hash = _normalize_pin_hash(pin_value)
        resolved_plain: Optional[str] = None
    else:
        resolved_plain = pin_value
        resolved_hash = hash_pin(resolved_plain)

    return AgentConfig(
        server_url=normalized_server,
        pc_number=parsed_pc,
        agent_token=token,
        admin_pin_sha256=resolved_hash,
        admin_pin=resolved_plain,
        poll_interval=parsed_poll,
        request_timeout=parsed_timeout,
        log_file=resolved_log,
        config_path=str(config_path),
    )


# ---------------------------------------------------------------------------
# HTTP-клиент API агента
# ---------------------------------------------------------------------------


_WINDOWS_ADMIN_SID = "S-1-5-32-544"
_WINDOWS_SID_RE = re.compile(r"S-\d+(?:-\d+)+")


def parse_windows_identity(user_info: str, group_info: str) -> tuple[Optional[str], bool]:
    """Разобрать вывод ``whoami /user`` и ``whoami /groups``.

    Возвращает ``(SID текущего пользователя, является ли он администратором)``.
    Проверка не зависит от языка Windows: используются только SID.
    """
    match = _WINDOWS_SID_RE.search(user_info or "")
    user_sid = match.group(0) if match else None
    is_admin = _WINDOWS_ADMIN_SID in (group_info or "")
    return user_sid, is_admin


def current_windows_identity() -> tuple[Optional[str], bool]:
    """Вернуть ``(SID пользователя, администратор ли он)`` на Windows."""
    if os.name != "nt":
        return None, False
    try:
        user_info = subprocess.run(
            ["whoami", "/user"],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=5,
        ).stdout
        group_info = subprocess.run(
            ["whoami", "/groups"],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=5,
        ).stdout
    except Exception:  # noqa: BLE001 - whoami может быть недоступен
        return None, False
    return parse_windows_identity(user_info, group_info)


def build_process_protection_sddl(user_sid: Optional[str], is_admin: bool) -> str:
    """Собрать SDDL DACL процесса агента.

    Разрешаем полный доступ только SYSTEM, Administrators и владельцу (OW).
    Остальные пользователи (без прав администратора) не имеют allow-ACE на
    PROCESS_TERMINATE и получают «Отказано в доступе» (Диспетчер задач/taskkill).
    Если владелец процесса — обычный пользователь, дополнительно ставим
    deny-ACE именно ему (он получил бы доступ как владелец по OW).
    Deny-ACE обязан идти ПЕРВЫМ (канонический порядок DACL), иначе allow-ACE
    владельца сработает раньше и разрешит завершение.
    """
    allow = "(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;OW)"
    if is_admin or not user_sid:
        return f"D:{allow}"
    return f"D:(D;;0x0001;;;{user_sid}){allow}"


def protect_process_from_user_termination() -> bool:
    """Защитить процесс агента от завершения пользователями без прав администратора.

    На Windows процессу ставится DACL: полный доступ только SYSTEM,
    Administrators и владельцу; для обычного пользователя-владельца —
    ``Deny PROCESS_TERMINATE`` (0x0001). После этого Диспетчер задач / taskkill,
    запущенные под пользователем без прав администратора (в т.ч. под другим
    обычным пользователем), получают «Отказано в доступе»; администратор может
    завершить процесс. Применяется и к агенту, запущенному под администратором.
    """
    if os.name != "nt":
        return False
    try:
        user_sid, is_admin = current_windows_identity()
        if not user_sid:
            return False
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        sddl = build_process_protection_sddl(user_sid, is_admin)
        convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.ULONG),
        ]
        convert.restype = wintypes.BOOL
        p_sd = ctypes.c_void_p()
        if not convert(sddl, 1, ctypes.byref(p_sd), None) or not p_sd.value:
            return False
        try:
            get_dacl = advapi32.GetSecurityDescriptorDacl
            get_dacl.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(wintypes.BOOL),
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(wintypes.BOOL),
            ]
            get_dacl.restype = wintypes.BOOL
            present = wintypes.BOOL()
            defaulted = wintypes.BOOL()
            p_dacl = ctypes.c_void_p()
            if (
                not get_dacl(
                    p_sd,
                    ctypes.byref(present),
                    ctypes.byref(p_dacl),
                    ctypes.byref(defaulted),
                )
                or not present.value
                or not p_dacl.value
            ):
                return False
            open_process = kernel32.OpenProcess
            open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_process.restype = wintypes.HANDLE
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [wintypes.HANDLE]
            close_handle.restype = wintypes.BOOL
            get_pid = kernel32.GetCurrentProcessId
            get_pid.restype = wintypes.DWORD
            # PROCESS_WRITE_DAC (0x00040000) | PROCESS_READ_CONTROL (0x00020000)
            handle = open_process(0x00040000 | 0x00020000, False, get_pid())
            if not handle:
                return False
            try:
                set_security_info = advapi32.SetSecurityInfo
                set_security_info.argtypes = [
                    wintypes.HANDLE,
                    wintypes.DWORD,
                    wintypes.DWORD,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                ]
                set_security_info.restype = wintypes.DWORD
                # SE_KERNEL_OBJECT = 6, DACL_SECURITY_INFORMATION = 4
                rc = set_security_info(handle, 6, 4, None, None, p_dacl, None)
                return rc == 0
            finally:
                close_handle(handle)
        finally:
            local_free = kernel32.LocalFree
            local_free.argtypes = [ctypes.c_void_p]
            local_free.restype = ctypes.c_void_p
            local_free(p_sd)
    except Exception:  # noqa: BLE001 - защита не должна ронять агента
        return False


def _ascii_server_url(value: Any) -> str:
    """Нормализовать server_url для HTTP-запроса (IDN-домен -> punycode, путь -> ASCII).

    ``http.client`` кодирует строку запроса и заголовок Host в latin-1/ASCII,
    поэтому кириллический домен или путь в адресе сервера иначе приводили бы к
    ``UnicodeEncodeError`` внутри urllib.
    """
    text = _normalize_server_url(value)
    parts = urllib.parse.urlsplit(text)
    host = parts.hostname or ""
    host_changed = False
    ascii_host = host
    if host and not host.isascii():
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise AgentConfigError(
                f"Некорректное имя сервера в server_url: {value!r}"
            ) from exc
        host_changed = True
    path = urllib.parse.quote(parts.path or "", safe="/%:@!$&'()*+,;=-._~")
    path_changed = path != (parts.path or "")
    if host_changed or path_changed:
        if host_changed:
            userinfo = ""
            if parts.username is not None:
                userinfo = parts.username
                if parts.password is not None:
                    userinfo += ":" + parts.password
                userinfo += "@"
            try:
                port = f":{parts.port}" if parts.port is not None else ""
            except ValueError as exc:
                raise AgentConfigError(
                    f"Некорректный порт в server_url: {value!r}"
                ) from exc
            netloc = f"{userinfo}{ascii_host}{port}"
        else:
            netloc = parts.netloc
        text = urllib.parse.urlunsplit(
            (parts.scheme, netloc, path, parts.query, parts.fragment)
        )
    return text


class AgentApiClient:
    """Клиент ``GET {server_url}/api/agent/state`` через urllib.request.

    Все сетевые и протокольные ошибки преобразуются в исключения
    :class:`AgentError` с понятными русскими сообщениями; токен передаётся в
    заголовке ``X-Agent-Token`` и никогда не попадает в текст ошибок/логов.
    """

    def __init__(
        self,
        server_url: str,
        token: str,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        *,
        opener: Any = None,
    ) -> None:
        self.server_url = _ascii_server_url(server_url)
        self.token = str(token)
        self.timeout = float(timeout)
        self._opener = opener if opener is not None else urllib.request.urlopen

    # -- публичное API -------------------------------------------------------

    def state_url(self, version: Optional[str] = None, locked: Optional[bool] = None) -> str:
        """Собрать URL запроса состояния с корректно закодированными параметрами."""
        version_value = (
            AGENT_VERSION
            if version is None or not str(version).strip()
            else str(version).strip()
        )
        params: dict[str, str] = {"version": version_value}
        if locked is not None:
            params["locked"] = "1" if locked else "0"
        return f"{self.server_url}/api/agent/state?{urllib.parse.urlencode(params)}"

    def fetch_state(
        self, version: Optional[str] = None, locked: Optional[bool] = None
    ) -> dict[str, Any]:
        """Запросить состояние ПК у сервера и вернуть разобранный JSON-объект."""
        # Заголовки HTTP в http.client кодируются latin-1: не-ASCII токен
        # (например, кириллическая заготовка из примера конфига) давал бы
        # неочевидный UnicodeEncodeError. Проверяем заранее и объясняем причину.
        if not self.token:
            raise AgentConfigError(
                "Не задан токен агента. Скопируйте токен ПК со страницы "
                "«Компьютеры» (/pcs)."
            )
        try:
            self.token.encode("ascii")
        except UnicodeEncodeError as exc:
            raise AgentConfigError(
                "Токен агента содержит недопустимые символы: ожидается латиница, "
                "цифры, '-' и '_'. Скопируйте токен со страницы «Компьютеры» "
                "(/pcs) и при необходимости переустановите агента."
            ) from exc
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in self.token):
            raise AgentConfigError(
                "Токен агента содержит управляющие символы (перевод строки/табуляция)."
            )
        url = self.state_url(version=version, locked=locked)
        headers = {
            "X-Agent-Token": self.token,
            "Accept": "application/json",
            "User-Agent": f"ComputerClubAgent/{AGENT_VERSION}",
            "Cache-Control": "no-cache",
        }
        request = urllib.request.Request(url, headers=headers, method="GET")

        try:
            response = self._opener(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            status = exc.code
            body = b""
            try:
                body = exc.read() or b""
            except Exception:  # noqa: BLE001 - тело ошибки не должно ломать обработку
                body = b""
            finally:
                try:
                    exc.close()
                except Exception:  # noqa: BLE001
                    pass
            self._raise_http_error(status, body)
        except (socket.timeout, TimeoutError) as exc:
            raise AgentNetworkError(self._timeout_message()) from exc
        except urllib.error.URLError as exc:
            raise AgentNetworkError(self._network_message(exc.reason)) from exc
        except UnicodeError as exc:
            raise AgentConfigError(
                f"Недопустимые символы в адресе или заголовках запроса к серверу: {exc}"
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise AgentNetworkError(f"Нет связи с сервером: {exc}") from exc

        try:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            body = response.read()
        except (socket.timeout, TimeoutError) as exc:
            raise AgentNetworkError(self._timeout_message()) from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise AgentNetworkError(f"Нет связи с сервером: {exc}") from exc
        finally:
            close = getattr(response, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass

        if status == 401:
            raise AgentAuthError("Токен агента не принят сервером")
        if status != 200:
            self._raise_http_error(status, body)

        try:
            text = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body)
        except UnicodeDecodeError as exc:
            raise AgentProtocolError(
                f"Сервер вернул ответ не в кодировке UTF-8: {exc}"
            ) from exc
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AgentProtocolError(f"Сервер вернул некорректный JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise AgentProtocolError(
                "Сервер вернул неожиданный формат ответа: ожидался JSON-объект"
            )
        return data

    # -- внутренние помощники ------------------------------------------------

    def _timeout_message(self) -> str:
        return (
            "Нет связи с сервером: превышено время ожидания ответа "
            f"({self.timeout:g} с)"
        )

    def _network_message(self, reason: Any) -> str:
        text = str(reason)
        lowered = text.lower()
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in lowered:
            return self._timeout_message()
        if isinstance(reason, ConnectionRefusedError) or "refused" in lowered:
            return "Нет связи с сервером: соединение отклонено (сервер недоступен)"
        if isinstance(reason, socket.gaierror) or "getaddrinfo" in lowered:
            return f"Нет связи с сервером: не удалось разрешить имя сервера ({text})"
        return f"Нет связи с сервером: {text}"

    @staticmethod
    def _extract_detail(body: Any) -> str:
        if not body:
            return ""
        if isinstance(body, (bytes, bytearray)):
            text = bytes(body).decode("utf-8", errors="replace")
        else:
            text = str(body)
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            detail = parsed.get("detail")
            if isinstance(detail, str):
                return detail.strip()[:500]
            if detail is not None:
                return str(detail)[:500]
        return text.strip()[:500]

    def _raise_http_error(self, status: int, body: Any) -> None:
        if status == 401:
            raise AgentAuthError("Токен агента не принят сервером")
        detail = self._extract_detail(body)
        if status == 404:
            raise AgentProtocolError(
                "Сервер не поддерживает API агента (HTTP 404). Проверьте адрес сервера."
            )
        if status >= 500:
            message = f"Сервер временно недоступен (HTTP {status})"
        else:
            message = f"Сервер вернул ошибку HTTP {status}"
        if detail:
            message = f"{message}: {detail}"
        raise AgentProtocolError(message)


# ---------------------------------------------------------------------------
# Логика блокировки
# ---------------------------------------------------------------------------


def next_lock_state(
    current_locked: bool,
    admin_override: bool,
    previous_session_active: Optional[bool],
    session_active: bool,
) -> tuple[bool, bool]:
    """Вычислить новое состояние экрана по ответу сервера.

    Возвращает пару ``(locked, admin_override)``:

    * ``session_active`` истинно -> ``(False, False)``: сессия идёт, ПК
      разблокирован, админ-оверрайд сбрасывается;
    * сессия не активна, но предыдущий опрос был активен -> ``(True, False)``:
      сессия завершилась — блокируем и сбрасываем оверрайд;
    * сессия не активна и не была активна -> при ``admin_override`` остаёмся
      разблокированными ``(False, True)``, иначе блокируем ``(True, False)``.

    ``current_locked`` не влияет на результат (нужен, чтобы подчеркнуть, что
    переход зависит от активности сессии и оверрайда, а не от прошлого экрана).
    """
    del current_locked  # состояние экрана определяется сессией и оверрайдом
    if session_active:
        return False, False
    if previous_session_active is True:
        return True, False
    if admin_override:
        return False, True
    return True, False


# ---------------------------------------------------------------------------
# Контроллер состояния
# ---------------------------------------------------------------------------


class AgentController:
    """Состояние экрана блокировки и его переходы по ответам сервера.

    Контроллер не рисует GUI и не запускает потоки: его вызывают UI-поток
    (после получения данных из очереди) и тесты. Доступ к полям защищён RLock.
    """

    def __init__(
        self,
        config: AgentConfig,
        api_client: Optional[AgentApiClient] = None,
    ) -> None:
        self.config = config
        self.api: Any = (
            api_client
            if api_client is not None
            else AgentApiClient(config.server_url, config.agent_token, config.request_timeout)
        )
        self._lock = threading.RLock()

        # Начальное состояние: экран заблокирован, сессия ещё неизвестна.
        self.locked: bool = True
        self.admin_override: bool = False
        self.session_active: Optional[bool] = None
        self.session: Optional[dict[str, Any]] = None
        self.pc_number: int = config.pc_number
        self.error: Optional[str] = None
        self.status_message: str = "Ожидание авторизации"

        # Дополнительная информация от сервера (не обязательная для работы).
        self.pc_id: Optional[int] = None
        self.pc_note: str = ""
        self.is_active: Optional[bool] = None
        self.server_time: Optional[str] = None
        self.server_poll_interval: Optional[float] = None

    # -- свойства ------------------------------------------------------------

    @property
    def effective_poll_interval(self) -> float:
        """Интервал опроса: конфиг, но не реже рекомендованного сервером.

        Сервер может вернуть ``poll_interval``; агент не будет опрашивать реже
        этой рекомендации, при этом CLI/конфиг может задать и более частый
        опрос (например, для отладки). Нижняя граница — MIN_POLL_INTERVAL.
        """
        interval = float(self.config.poll_interval)
        hint = self.server_poll_interval
        if hint is not None and hint > 0:
            interval = min(interval, float(hint))
        return max(MIN_POLL_INTERVAL, interval)

    # -- запрос и применение состояния --------------------------------------

    def fetch_and_apply(self) -> Optional[dict[str, Any]]:
        """Один цикл: запросить состояние у API и применить его.

        При ошибке сети/протокола/авторизации сохраняет текущие ``locked`` и
        ``admin_override``, записывает текст в ``error`` и возвращает ``None``.
        При успехе применяет данные и возвращает их; при несовпадении номера ПК
        возвращает ``None`` (ошибка выставлена, состояние не разблокируется).
        """
        with self._lock:
            try:
                data = self.api.fetch_state(version=AGENT_VERSION, locked=self.locked)
            except AgentError as exc:
                self.apply_error(str(exc))
                return None
            except (OSError, ValueError) as exc:
                # Непредвиденная сетевая ошибка пользовательской реализации API.
                self.apply_error(f"Ошибка обращения к серверу: {exc}")
                return None
            if self.apply_server_data(data):
                return data
            return None

    def apply_server_data(self, data: Mapping[str, Any]) -> bool:
        """Применить успешный ответ сервера.

        Возвращает ``True``, если состояние обновлено, и ``False``, если
        ответ некорректен или номер ПК не совпал с настроенным (в этом случае
        выставляется ``error``, а состояние экрана/сессии не меняется).
        """
        with self._lock:
            if not isinstance(data, Mapping):
                self.apply_error("Сервер вернул неожиданный формат ответа")
                return False

            # Проверка номера ПК: чужой токен/ПК не должен разблокировать экран.
            server_pc_raw = data.get("pc_number")
            server_pc: Optional[int] = None
            if server_pc_raw is not None:
                if isinstance(server_pc_raw, bool):
                    server_pc = None
                else:
                    try:
                        server_pc = int(server_pc_raw)
                    except (TypeError, ValueError):
                        server_pc = None
            configured_pc = self.config.pc_number
            if configured_pc is not None and server_pc_raw is not None:
                if server_pc is None or server_pc != int(configured_pc):
                    self.error = (
                        f"ПК на сервере (№{server_pc_raw}) не совпадает с настроенным "
                        f"ПК-{configured_pc}. Проверьте agent_token и pc_number в конфиге."
                    )
                    return False

            previous_active = self.session_active
            if "session_active" in data:
                session_active = bool(data.get("session_active"))
            else:
                session_active = bool(data.get("should_unlock", False))

            new_locked, new_override = next_lock_state(
                self.locked,
                self.admin_override,
                previous_active,
                session_active,
            )

            self.locked = new_locked
            self.admin_override = new_override
            self.session_active = session_active

            raw_session = data.get("session")
            if isinstance(raw_session, Mapping):
                self.session = dict(raw_session) if session_active else None
            else:
                self.session = None

            if server_pc is not None:
                self.pc_number = server_pc
            if data.get("pc_id") is not None:
                try:
                    self.pc_id = int(data.get("pc_id"))
                except (TypeError, ValueError):
                    self.pc_id = None
            self.pc_note = str(data.get("pc_note") or "")
            if "is_active" in data:
                self.is_active = bool(data.get("is_active"))
            server_time = data.get("server_time")
            self.server_time = str(server_time) if server_time is not None else None

            poll_hint = data.get("poll_interval")
            if poll_hint is not None and not isinstance(poll_hint, bool):
                try:
                    hint_value = float(poll_hint)
                except (TypeError, ValueError):
                    hint_value = 0.0
                if math.isfinite(hint_value) and hint_value > 0:
                    self.server_poll_interval = hint_value

            self.error = None

            if session_active:
                name = ""
                if isinstance(self.session, Mapping):
                    name = str(self.session.get("client_name") or "").strip()
                self.status_message = f"Идёт сессия: {name or 'клиент'}"
            elif previous_active is True:
                self.status_message = "Сессия завершена — ПК заблокирован"
            elif new_override:
                self.status_message = "Разблокировано администратором"
            else:
                self.status_message = "Ожидание авторизации"
            return True

    def apply_error(self, message: str) -> None:
        """Зафиксировать ошибку, сохранив текущее состояние экрана и сессии."""
        with self._lock:
            text = str(message).strip() if message is not None else ""
            self.error = text or "Неизвестная ошибка"

    # -- локальное администрирование ----------------------------------------

    def authenticate_admin(self, pin: str) -> bool:
        """Проверить PIN администратора; при успехе разблокировать экран локально.

        Возвращает ``True`` при верном PIN (``admin_override=True``,
        ``locked=False``) и ``False`` при неверном (состояние не меняется).
        """
        with self._lock:
            if not verify_pin(pin, self.config):
                return False
            self.admin_override = True
            self.locked = False
            self.status_message = "Разблокировано администратором"
            return True

    def admin_lock(self) -> None:
        """Снять админ-разблокировку и заблокировать ПК, если нет активной сессии."""
        with self._lock:
            self.admin_override = False
            if self.session_active is True:
                # Сессия ещё идёт — экран остаётся разблокированным.
                self.locked = False
            else:
                self.locked = True
                self.status_message = "Ожидание авторизации"

    # -- снимок состояния ----------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Копия текущего состояния (без токена и PIN)."""
        with self._lock:
            session_copy = dict(self.session) if isinstance(self.session, Mapping) else None
            return {
                "locked": self.locked,
                "admin_override": self.admin_override,
                "session_active": self.session_active,
                "session": session_copy,
                "pc_number": self.pc_number,
                "error": self.error,
                "status_message": self.status_message,
                "pc_id": self.pc_id,
                "pc_note": self.pc_note,
                "is_active": self.is_active,
                "server_time": self.server_time,
                "server_poll_interval": self.server_poll_interval,
                "agent_version": AGENT_VERSION,
            }


__all__ = [
    "AGENT_VERSION",
    "DEFAULT_SERVER_URL",
    "DEFAULT_PC_NUMBER",
    "DEFAULT_ADMIN_PIN",
    "DEFAULT_ADMIN_PIN_SHA256",
    "DEFAULT_POLL_INTERVAL",
    "DEFAULT_REQUEST_TIMEOUT",
    "DEFAULT_CONFIG_PATH",
    "CONFIG_ENV_VAR",
    "AgentError",
    "AgentAuthError",
    "AgentNetworkError",
    "AgentProtocolError",
    "AgentConfigError",
    "AgentConfig",
    "AgentApiClient",
    "AgentController",
    "hash_pin",
    "verify_pin",
    "load_config",
    "next_lock_state",
]
