#!/usr/bin/env python3
"""Клиентский агент компьютерного клуба: CLI, headless-режим и экран блокировки.

Запуск (Windows, обычно через pythonw.exe для работы без консоли):

    pythonw.exe client_agent.py --config C:\\ProgramData\\ComputerClubAgent\\config.json

Режимы:
    * по умолчанию — полноэкранный tkinter-экран блокировки;
    * ``--once`` — один запрос состояния, JSON в stdout, код возврата 0/2;
    * ``--headless`` — цикл опроса без GUI (для отладки/сервера).

Логика блокировки:
    * старт агента — экран заблокирован;
    * на сервере появилась активная игровая сессия ПК -> окно скрывается
      (ПК разблокирован);
    * сессия завершилась -> окно снова показывается и перехватывает ввод;
    * администратор может локально разблокировать ПК с экрана блокировки:
      Ctrl+Alt+Shift+U -> PIN -> Enter (Escape — отмена);
    * при ошибке сети/токена экран остаётся заблокированным (или сохраняется
      админ-разблокировка), текст ошибки выводится на экране.

Зависимости: только стандартная библиотека Python 3.11+ (tkinter 8.6 — для GUI).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterable, Optional

# Импорт ядра работает и как пакет (agent.client_agent), и как скрипт
# (python agent/client_agent.py: каталог скрипта уже в sys.path).
try:  # pragma: no cover - ветка выбирается способом запуска
    from .agent_core import (
        AGENT_VERSION,
        AgentConfig,
        AgentController,
        AgentError,
        AgentNetworkError,
        DEFAULT_ADMIN_PIN,
        load_config,
        protect_process_from_user_termination,
    )
except ImportError:  # pragma: no cover
    from agent_core import (  # type: ignore[no-redef]
        AGENT_VERSION,
        AgentConfig,
        AgentController,
        AgentError,
        AgentNetworkError,
        DEFAULT_ADMIN_PIN,
        load_config,
        protect_process_from_user_termination,
    )

# tkinter импортируется мягко: без него работают --once и --headless.
try:  # pragma: no cover - зависит от окружения
    import tkinter as tk
    from tkinter import font as tkfont
except Exception as _tk_exc:  # noqa: BLE001 - tkinter может отсутствовать или быть сломан
    tk = None  # type: ignore[assignment]
    tkfont = None  # type: ignore[assignment]
    TK_IMPORT_ERROR: Optional[BaseException] = _tk_exc
else:
    TK_IMPORT_ERROR = None


LOGGER_NAME = "club_agent"
LOG_MAX_BYTES = 1_048_576
LOG_BACKUP_COUNT = 3

#: Клавиши, которые экран блокировки старается «съесть» (return "break").
BLOCKED_KEY_PATTERNS = (
    "<Alt-Tab>",
    "<Alt-Escape>",
    "<Alt-F4>",
    "<Control-Escape>",
    "<Control-F4>",
    "<Control-Shift-Escape>",
    "<Super_L>",
    "<Super_R>",
    "<App>",
    "<Menu>",
)

#: Варианты горячей клавиши админ-разблокировки (регистр u/U зависит от Shift/CapsLock).
ADMIN_UNLOCK_PATTERNS = (
    "<Control-Alt-Shift-u>",
    "<Control-Alt-Shift-U>",
)


# ---------------------------------------------------------------------------
# Потоки вывода и логирование
# ---------------------------------------------------------------------------


def _configure_stdio() -> None:
    """Настроить UTF-8 для stdout/stderr (важно для --once и кириллицы в JSON)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError, AttributeError):
            pass


def _safe_print(text: str = "", *, err: bool = False) -> None:
    """Напечатать строку, не падая при отсутствующем потоке (pythonw)."""
    stream = sys.stderr if err else sys.stdout
    if stream is None:
        return
    try:
        print(text, file=stream, flush=True)
    except (OSError, ValueError):
        pass


def _stderr_is_tty() -> bool:
    stream = sys.stderr
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except (ValueError, OSError):
        return False


def setup_logging(log_file: Optional[str], *, console: bool = False) -> logging.Logger:
    """Настроить логгер агента: RotatingFileHandler (UTF-8) и/или stderr.

    Токен и PIN администратора в логи не попадают — только события и ошибки.
    Если файл лога недоступен, агент продолжает работу (предупреждение в stderr).
    """
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # noqa: BLE001
            pass
    logger.setLevel(logging.INFO)
    logger.propagate = False

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    file_failed: Optional[BaseException] = None
    if log_file:
        try:
            # Раскрываем %LOCALAPPDATA% и т.п.: один config.json используется
            # всеми пользователями ПК, а лог у каждого должен быть в своём профиле.
            path = Path(os.path.expandvars(str(log_file))).expanduser()
            parent = path.parent
            if str(parent) not in ("", "."):
                parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                path,
                maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUP_COUNT,
                encoding="utf-8",
                delay=False,
            )
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except (OSError, ValueError) as exc:
            file_failed = exc

    if console and sys.stderr is not None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

    if not logger.handlers:
        logger.addHandler(logging.NullHandler())

    if file_failed is not None:
        logger.warning("Не удалось открыть файл лога %s: %s", log_file, file_failed)
    return logger


def close_logging(logger: Optional[logging.Logger] = None) -> None:
    """Закрыть и снять обработчики логгера (чтобы не держать файл на Windows)."""
    target = logger if logger is not None else logging.getLogger(LOGGER_NAME)
    for handler in list(target.handlers):
        target.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Логирование и форматирование переходов состояния
# ---------------------------------------------------------------------------


def _session_description(snapshot: dict[str, Any]) -> str:
    active = snapshot.get("session_active")
    if active is True:
        session = snapshot.get("session")
        name = ""
        if isinstance(session, dict):
            name = str(session.get("client_name") or "").strip()
        return f"активна (клиент: {name or 'клиент'})"
    if active is False:
        return "нет"
    return "неизвестно"


def log_state_change(
    logger: logging.Logger,
    before: Optional[dict[str, Any]],
    after: dict[str, Any],
) -> None:
    """Залогировать изменения состояния (без токена и PIN)."""
    if not after:
        return
    was: dict[str, Any] = before or {}
    if not was:
        screen = "заблокирован" if after.get("locked") else "разблокирован"
        logger.info(
            "Начальное состояние: ПК-%s, экран %s, сессия: %s",
            after.get("pc_number"),
            screen,
            _session_description(after),
        )
    else:
        if was.get("session_active") != after.get("session_active"):
            if after.get("session_active") is True:
                session = after.get("session")
                name = ""
                if isinstance(session, dict):
                    name = str(session.get("client_name") or "").strip()
                logger.info("Началась игровая сессия: клиент %s", name or "клиент")
            elif was.get("session_active") is True:
                logger.info("Игровая сессия завершена")
        if was.get("admin_override") != after.get("admin_override"):
            logger.info(
                "Админ-разблокировка: %s",
                "включена" if after.get("admin_override") else "сброшена",
            )
        if was.get("locked") != after.get("locked"):
            logger.info(
                "Экран %s", "разблокирован" if not after.get("locked") else "заблокирован"
            )
        if was.get("pc_number") != after.get("pc_number"):
            logger.info(
                "Номер ПК изменён: %s -> %s",
                was.get("pc_number"),
                after.get("pc_number"),
            )
    if was.get("error") != after.get("error"):
        if after.get("error"):
            logger.warning("Ошибка: %s", after.get("error"))
        elif was.get("error"):
            logger.info("Связь с сервером восстановлена")


def _state_key(snapshot: dict[str, Any]) -> tuple[Any, ...]:
    return (
        snapshot.get("locked"),
        snapshot.get("admin_override"),
        snapshot.get("session_active"),
        snapshot.get("pc_number"),
        snapshot.get("error"),
        snapshot.get("status_message"),
        json.dumps(snapshot.get("session"), sort_keys=True, ensure_ascii=False, default=str),
    )


def _format_state_line(snapshot: dict[str, Any]) -> str:
    screen = "заблокирован" if snapshot.get("locked") else "разблокирован"
    parts = [
        f"[{time.strftime('%H:%M:%S')}] ПК-{snapshot.get('pc_number')}: экран {screen}",
        f"сессия: {_session_description(snapshot)}",
        f"статус: {snapshot.get('status_message')}",
    ]
    if snapshot.get("admin_override"):
        parts.append("админ-разблокировка: да")
    if snapshot.get("error"):
        parts.append(f"ошибка: {snapshot.get('error')}")
    return " | ".join(parts)


# ---------------------------------------------------------------------------
# Режим --once
# ---------------------------------------------------------------------------


def _once_error_payload(message: str, pc_number: Any = None) -> dict[str, Any]:
    return {
        "ok": False,
        "pc_number": pc_number,
        "locked": True,
        "admin_override": False,
        "session_active": None,
        "session": None,
        "error": message,
        "agent_version": AGENT_VERSION,
    }


def run_once(config: AgentConfig) -> int:
    """Один запрос состояния: JSON в stdout, exit 0 при успехе и 2 при ошибке."""
    logger = setup_logging(config.log_file, console=False)
    try:
        controller = AgentController(config)
        logger.info(
            "Проверка связи (--once): сервер=%s, ПК-%s, версия=%s",
            config.server_url,
            config.pc_number,
            AGENT_VERSION,
        )
        data = controller.fetch_and_apply()
        snapshot = controller.snapshot()
        payload = {
            "ok": data is not None,
            "pc_number": snapshot.get("pc_number", config.pc_number),
            "locked": snapshot["locked"],
            "admin_override": snapshot["admin_override"],
            "session_active": snapshot["session_active"],
            "session": snapshot["session"],
            "error": snapshot["error"],
            "status_message": snapshot["status_message"],
            "agent_version": AGENT_VERSION,
        }
        if data is not None:
            logger.info(
                "Проверка успешна: ПК-%s, session_active=%s, locked=%s",
                payload["pc_number"],
                payload["session_active"],
                payload["locked"],
            )
        else:
            logger.warning("Проверка не удалась: %s", payload["error"])
        _safe_print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if data is not None else 2
    finally:
        close_logging(logger)


# ---------------------------------------------------------------------------
# Режим --headless
# ---------------------------------------------------------------------------


def run_headless(
    config: AgentConfig,
    *,
    max_polls: Optional[int] = None,
    exit_after: Optional[float] = None,
) -> int:
    """Цикл опроса без GUI: печатает изменения состояния и завершается по Ctrl+C."""
    logger = setup_logging(config.log_file, console=True)
    if protect_process_from_user_termination():
        logger.info(
            "Процесс агента защищён от завершения пользователями без прав администратора (DACL)"
        )
    controller = AgentController(config)
    logger.info(
        "Старт агента (headless): сервер=%s, ПК-%s, версия=%s, интервал опроса %.2f с",
        config.server_url,
        config.pc_number,
        AGENT_VERSION,
        config.poll_interval,
    )
    _safe_print(
        f"ПК-{config.pc_number}: агент запущен (headless), сервер {config.server_url}"
    )
    last_snapshot: Optional[dict[str, Any]] = None
    last_key: Optional[tuple[Any, ...]] = None
    polls = 0
    started = time.monotonic()
    try:
        while True:
            if exit_after is not None and time.monotonic() - started >= exit_after:
                break

            controller.fetch_and_apply()
            snapshot = controller.snapshot()
            key = _state_key(snapshot)
            if key != last_key:
                log_state_change(logger, last_snapshot, snapshot)
                _safe_print(_format_state_line(snapshot))
                last_snapshot = snapshot
                last_key = key

            polls += 1
            if max_polls is not None and polls >= max_polls:
                break

            delay = controller.effective_poll_interval
            if exit_after is not None:
                remaining = exit_after - (time.monotonic() - started)
                if remaining <= 0:
                    break
                delay = min(delay, remaining)
            if delay > 0:
                time.sleep(delay)
    except KeyboardInterrupt:
        _safe_print("Остановлено пользователем.")
        logger.info("Остановлено пользователем (Ctrl+C)")
    finally:
        close_logging(logger)
    return 0


# ---------------------------------------------------------------------------
# GUI: полноэкранный экран блокировки (tkinter)
# ---------------------------------------------------------------------------


def format_rate(rate: Any) -> str:
    """Отформатировать тариф для экрана: 500.0 -> '500', 500.5 -> '500.5'."""
    try:
        return f"{float(rate):g}"
    except (TypeError, ValueError):
        return str(rate)


class LockScreenApp:
    """Полноэкранное окно блокировки с фоновым опросом сервера.

    Поток опроса только получает сырые данные ``api.fetch_state`` и кладёт их в
    очередь; UI-поток применяет их через :class:`AgentController` (``root.after``)
    и обновляет окно. Видимость окна соответствует ``controller.locked``.
    """

    TITLE_TEXT = "КОМПЬЮТЕРНЫЙ КЛУБ"
    LOCKED_TEXT = "Компьютер заблокирован"
    UNLOCKED_TEXT = "ПК разблокирован"
    WAITING_TEXT = "Ожидание авторизации"
    SESSION_ENDED_TEXT = "Игровой сеанс завершён"
    ADMIN_UNLOCKED_TEXT = "Разблокировано администратором"
    ADMIN_HINT = "Администратор: Ctrl+Alt+Shift+U — разблокировать"
    PIN_HINT = "Enter — разблокировать · Esc — отмена"
    PIN_PROMPT = "Введите PIN администратора"
    WRONG_PIN_TEXT = "Неверный PIN"

    UI_TICK_MS = 80
    ENFORCE_MS = 700

    # Палитра тёмного экрана блокировки.
    BG = "#0b1220"
    PANEL = "#111a2e"
    TEXT = "#f1f5f9"
    MUTED = "#94a3b8"
    ACCENT = "#38bdf8"
    OK = "#4ade80"
    ERROR = "#fca5a5"
    ENTRY_BG = "#1e293b"
    ENTRY_BORDER = "#334155"

    def __init__(
        self,
        root: Any,
        config: AgentConfig,
        controller: AgentController,
        logger: logging.Logger,
        *,
        grab: bool = True,
    ) -> None:
        self.root = root
        self.config = config
        self.controller = controller
        self.logger = logger
        self.grab = bool(grab)
        self.api: Any = controller.api

        self.incoming: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self.stop_event = threading.Event()
        self.shared: dict[str, Any] = {
            "locked": bool(controller.locked),
            "interval": float(controller.effective_poll_interval),
        }
        self.visible = False
        self.pin_mode = False
        self._stopped = False
        self._thread: Optional[threading.Thread] = None
        self._tick_job: Optional[str] = None
        self._enforce_job: Optional[str] = None
        self._exit_job: Optional[str] = None

        self._build_ui()
        self._refresh_ui()
        self._show_window()

    # -- построение интерфейса ----------------------------------------------

    def _make_font(self, size: int, *, weight: str = "normal") -> Any:
        return tkfont.Font(family="Segoe UI", size=size, weight=weight)

    def _build_ui(self) -> None:
        root = self.root
        root.title(f"Компьютерный клуб — ПК-{self.config.pc_number}")
        root.configure(bg=self.BG)
        try:
            root.resizable(False, False)
        except tk.TclError:
            pass
        root.overrideredirect(True)
        root.protocol("WM_DELETE_WINDOW", self._on_close_request)

        screen_width = max(1, int(root.winfo_screenwidth()))
        wrap_length = max(420, int(screen_width * 0.72))

        font_title = self._make_font(26, weight="bold")
        font_pc = self._make_font(68, weight="bold")
        font_lock = self._make_font(36, weight="bold")
        font_status = self._make_font(24)
        font_session = self._make_font(16)
        font_error = self._make_font(15)
        font_hint = self._make_font(13)
        font_pin_prompt = self._make_font(17)
        font_pin_entry = self._make_font(28, weight="bold")
        font_pin_error = self._make_font(15, weight="bold")

        self.container = tk.Frame(root, bg=self.BG)
        self.container.place(relx=0.5, rely=0.5, anchor="center")

        self.accent_bar = tk.Frame(self.container, bg=self.ACCENT, height=4, width=96)
        self.accent_bar.pack(pady=(0, 22))
        self.accent_bar.pack_propagate(False)

        self.title_label = tk.Label(
            self.container,
            text=self.TITLE_TEXT,
            fg=self.ACCENT,
            bg=self.BG,
            font=font_title,
        )
        self.title_label.pack(pady=(0, 10))

        self.pc_label = tk.Label(
            self.container,
            text=f"ПК-{self.config.pc_number}",
            fg=self.TEXT,
            bg=self.BG,
            font=font_pc,
        )
        self.pc_label.pack(pady=(0, 14))

        self.lock_label = tk.Label(
            self.container,
            text=self.LOCKED_TEXT,
            fg=self.TEXT,
            bg=self.BG,
            font=font_lock,
        )
        self.lock_label.pack(pady=(0, 10))

        self.status_label = tk.Label(
            self.container,
            text=self.WAITING_TEXT,
            fg=self.TEXT,
            bg=self.BG,
            font=font_status,
        )
        self.status_label.pack(pady=(0, 8))

        self.session_label = tk.Label(
            self.container,
            text="",
            fg=self.MUTED,
            bg=self.BG,
            font=font_session,
        )
        self.session_label.pack(pady=(0, 4))

        self.error_label = tk.Label(
            self.container,
            text="",
            fg=self.ERROR,
            bg=self.BG,
            font=font_error,
            wraplength=wrap_length,
            justify="center",
        )
        self.error_label.pack(pady=(8, 4))

        # --- поле ввода PIN (скрыто до горячей клавиши) -------------------
        self.pin_frame = tk.Frame(self.container, bg=self.BG)
        self.pin_prompt_label = tk.Label(
            self.pin_frame,
            text=self.PIN_PROMPT,
            fg=self.TEXT,
            bg=self.BG,
            font=font_pin_prompt,
        )
        self.pin_prompt_label.pack(pady=(6, 8))

        self.pin_var = tk.StringVar(master=root, value="")
        self.pin_entry = tk.Entry(
            self.pin_frame,
            textvariable=self.pin_var,
            show="*",
            width=12,
            font=font_pin_entry,
            justify="center",
            bg=self.ENTRY_BG,
            fg=self.TEXT,
            insertbackground=self.TEXT,
            relief="flat",
            bd=0,
            highlightthickness=2,
            highlightbackground=self.ENTRY_BORDER,
            highlightcolor=self.ACCENT,
        )
        self.pin_entry.pack(pady=(0, 8), ipady=6)
        self.pin_error_var = tk.StringVar(master=root, value="")
        self.pin_error_label = tk.Label(
            self.pin_frame,
            textvariable=self.pin_error_var,
            fg=self.ERROR,
            bg=self.BG,
            font=font_pin_error,
        )
        self.pin_error_label.pack(pady=(0, 2))
        self.pin_hint_label = tk.Label(
            self.pin_frame,
            text=self.PIN_HINT,
            fg=self.MUTED,
            bg=self.BG,
            font=font_hint,
        )
        self.pin_hint_label.pack(pady=(0, 4))

        self.hint_label = tk.Label(
            self.container,
            text=self.ADMIN_HINT,
            fg=self.MUTED,
            bg=self.BG,
            font=font_hint,
        )
        self.hint_label.pack(pady=(24, 0))

        self._bind_hotkeys()

    def _bind(self, pattern: str, handler: Any) -> None:
        try:
            self.root.bind(pattern, handler)
        except tk.TclError:
            pass

    def _bind_hotkeys(self) -> None:
        for pattern in ADMIN_UNLOCK_PATTERNS:
            self._bind(pattern, self.open_pin_mode)
        for pattern in BLOCKED_KEY_PATTERNS:
            self._bind(pattern, self._block_key)
        for pattern in ("<Return>", "<KP_Enter>"):
            self._bind(pattern, self.submit_pin)
        self._bind("<Escape>", self.cancel_pin)
        # В поле PIN клавиши обрабатываются виджетом; "break" не даёт событию
        # всплыть к корневому окну и сработать дважды.
        for pattern in ("<Return>", "<KP_Enter>"):
            try:
                self.pin_entry.bind(pattern, self.submit_pin)
            except tk.TclError:
                pass
        try:
            self.pin_entry.bind("<Escape>", self.cancel_pin)
        except tk.TclError:
            pass

    # -- горячие клавиши и PIN -----------------------------------------------

    def _block_key(self, event: Any = None) -> str:
        """Поглотить «опасную» клавишу (Alt+Tab, Win, Alt+F4 и т.п.)."""
        del event
        return "break"

    def open_pin_mode(self, event: Any = None) -> str:
        """Ctrl+Alt+Shift+U: показать поле ввода PIN администратора."""
        del event
        if not self.controller.locked:
            return "break"
        if not self.pin_mode:
            self.pin_mode = True
            self.pin_var.set("")
            self.pin_error_var.set("")
            try:
                self.pin_frame.pack(pady=(10, 0))
            except tk.TclError:
                pass
            self._refresh_ui()
        try:
            self.root.lift()
            self.pin_entry.focus_force()
        except tk.TclError:
            pass
        return "break"

    def submit_pin(self, event: Any = None) -> str:
        """Enter: проверить PIN; верный — разблокировать и скрыть окно."""
        del event
        if not self.pin_mode:
            return "break"
        pin = self.pin_var.get()
        before = self.controller.snapshot()
        if self.controller.authenticate_admin(pin):
            after = self.controller.snapshot()
            log_state_change(self.logger, before, after)
            self.logger.info("Администратор разблокировал ПК по PIN")
            self.shared["locked"] = bool(self.controller.locked)
            self.shared["interval"] = self.controller.effective_poll_interval
            self._reset_pin_mode()
            self._refresh_ui()
            self._apply_visibility()
        else:
            self.pin_error_var.set(self.WRONG_PIN_TEXT)
            self.pin_var.set("")
            self.logger.warning("Неверный PIN администратора")
            try:
                self.pin_entry.focus_force()
            except tk.TclError:
                pass
        return "break"

    def cancel_pin(self, event: Any = None) -> str:
        """Escape: закрыть поле PIN без разблокировки."""
        del event
        if self.pin_mode:
            self._reset_pin_mode()
            self._refresh_ui()
            try:
                self.root.focus_force()
            except tk.TclError:
                pass
        return "break"

    def _reset_pin_mode(self) -> None:
        self.pin_mode = False
        try:
            self.pin_var.set("")
            self.pin_error_var.set("")
            self.pin_frame.pack_forget()
        except tk.TclError:
            pass

    # -- обновление интерфейса ------------------------------------------------

    def _refresh_ui(self) -> None:
        snapshot = self.controller.snapshot()
        locked = bool(snapshot.get("locked"))
        status_text: str

        try:
            self.pc_label.config(text=f"ПК-{snapshot.get('pc_number')}")
            if locked:
                self.lock_label.config(text=self.LOCKED_TEXT, fg=self.TEXT)
                message = str(snapshot.get("status_message") or "")
                if message.startswith("Сессия завершена"):
                    status_text = self.SESSION_ENDED_TEXT
                elif message.startswith("Идёт сессия"):
                    status_text = message
                elif snapshot.get("admin_override"):
                    status_text = self.ADMIN_UNLOCKED_TEXT
                else:
                    status_text = self.WAITING_TEXT
            else:
                self.lock_label.config(text=self.UNLOCKED_TEXT, fg=self.OK)
                if snapshot.get("admin_override"):
                    status_text = self.ADMIN_UNLOCKED_TEXT
                elif snapshot.get("session_active"):
                    status_text = str(snapshot.get("status_message") or "Идёт сессия")
                else:
                    status_text = str(snapshot.get("status_message") or self.WAITING_TEXT)
            self.status_label.config(text=status_text)

            session = snapshot.get("session")
            session_text = ""
            if snapshot.get("session_active") and isinstance(session, dict):
                name = str(session.get("client_name") or "клиент")
                parts = [f"Клиент: {name}"]
                rate = session.get("hourly_rate")
                if rate is not None:
                    parts.append(f"тариф: {format_rate(rate)} ₽/ч")
                session_text = "  ·  ".join(parts)
            elif snapshot.get("admin_override"):
                session_text = "Сессия не начата — доступ разрешён администратором"
            self.session_label.config(text=session_text)

            error = snapshot.get("error")
            self.error_label.config(text=f"Ошибка: {error}" if error else "")
            self.hint_label.config(
                text=(
                    "Введите PIN администратора  ·  Enter — разблокировать  ·  Esc — отмена"
                    if self.pin_mode
                    else self.ADMIN_HINT
                )
            )
        except tk.TclError:
            pass

    # -- видимость окна и перехват ввода ---------------------------------------

    def _grab(self) -> None:
        if not self.grab:
            return
        root = self.root
        try:
            if root.grab_current() is root:
                return
        except tk.TclError:
            pass
        try:
            root.grab_set_global()
        except tk.TclError:
            try:
                if root.grab_current() is None:
                    root.grab_set()
            except tk.TclError:
                pass

    def _show_window(self) -> None:
        """Показать полноэкранное окно поверх всех и захватить ввод."""
        self._reset_pin_mode()
        root = self.root
        try:
            root.deiconify()
            root.overrideredirect(True)
            width = max(1, int(root.winfo_screenwidth()))
            height = max(1, int(root.winfo_screenheight()))
            root.geometry(f"{width}x{height}+0+0")
            root.update_idletasks()
            root.attributes("-topmost", True)
            root.lift()
            root.update_idletasks()
            root.focus_force()
        except tk.TclError:
            pass
        self.visible = True
        self._grab()

    def _hide_window(self) -> None:
        """Скрыть окно и отпустить захват ввода (ПК разблокирован)."""
        self._reset_pin_mode()
        if self.visible and self.grab:
            try:
                self.root.grab_release()
            except tk.TclError:
                pass
        try:
            self.root.withdraw()
        except tk.TclError:
            pass
        self.visible = False

    def _apply_visibility(self) -> None:
        want_visible = bool(self.controller.locked)
        if want_visible and not self.visible:
            self._show_window()
        elif not want_visible and self.visible:
            self._hide_window()

    def _enforce_window(self) -> None:
        """Периодически подтверждать topmost/grab/focus, пока экран заблокирован."""
        if self._stopped:
            return
        self._enforce_job = None
        try:
            if self.visible and self.controller.locked:
                self.root.attributes("-topmost", True)
                self.root.lift()
                self._grab()
                if self.pin_mode:
                    try:
                        focused = self.root.focus_get()
                    except (tk.TclError, KeyError):
                        focused = None
                    if focused is not self.pin_entry:
                        self.pin_entry.focus_force()
                else:
                    self.root.focus_force()
        except tk.TclError:
            pass
        if not self._stopped:
            try:
                self._enforce_job = self.root.after(self.ENFORCE_MS, self._enforce_window)
            except tk.TclError:
                pass

    def _on_close_request(self, event: Any = None) -> str:
        """Окно нельзя закрыть крестиком/Alt+F4, пока работает агент."""
        del event
        return "break"

    # -- очередь и фоновый опрос ------------------------------------------------

    def _handle_message(self, kind: str, payload: Any) -> bool:
        """Применить сообщение фонового потока (вызывается только в UI-потоке)."""
        before = self.controller.snapshot()
        if kind == "data":
            self.controller.apply_server_data(payload)
        elif kind == "error":
            self.controller.apply_error(str(payload))
        else:
            return False
        after = self.controller.snapshot()
        self.shared["locked"] = bool(self.controller.locked)
        self.shared["interval"] = float(self.controller.effective_poll_interval)
        if after != before:
            log_state_change(self.logger, before, after)
            self._refresh_ui()
            self._apply_visibility()
            return True
        return False

    def _drain_messages(self) -> None:
        while True:
            try:
                kind, payload = self.incoming.get_nowait()
            except queue.Empty:
                break
            self._handle_message(kind, payload)
            if self._stopped:
                break

    def _tick(self) -> None:
        if self._stopped:
            return
        self._tick_job = None
        self._drain_messages()
        if self._stopped:
            return
        try:
            self._tick_job = self.root.after(self.UI_TICK_MS, self._tick)
        except tk.TclError:
            pass

    def _poll_loop(self) -> None:
        """Фоновый поток: только запрос к API и отправка результата в очередь."""
        while not self.stop_event.is_set():
            try:
                data = self.api.fetch_state(
                    version=AGENT_VERSION, locked=bool(self.shared.get("locked", True))
                )
                self.incoming.put(("data", data))
            except AgentError as exc:
                self.incoming.put(("error", str(exc)))
            except Exception as exc:  # noqa: BLE001 - поток не должен умирать от ошибки
                self.incoming.put(
                    ("error", f"Внутренняя ошибка агента: {type(exc).__name__}: {exc}")
                )
            try:
                interval = float(self.shared.get("interval") or self.config.poll_interval)
            except (TypeError, ValueError):
                interval = float(self.config.poll_interval)
            if interval < 0.05:
                interval = 0.05
            if self.stop_event.wait(interval):
                break

    # -- жизненный цикл --------------------------------------------------------

    def start(self) -> None:
        """Запустить фоновый опрос и UI-таймеры (вызывается после mainloop-настройки)."""
        self._tick_job = self.root.after(self.UI_TICK_MS, self._tick)
        self._enforce_job = self.root.after(self.ENFORCE_MS, self._enforce_window)
        self._thread = threading.Thread(
            target=self._poll_loop, name="club-agent-poll", daemon=True
        )
        self._thread.start()

    def shutdown(self) -> None:
        """Остановить агент и закрыть окно (можно вызывать из таймера/тестов)."""
        if self._stopped:
            return
        self._stopped = True
        self.stop_event.set()
        # Снимаем отложенные after-задачи, чтобы Tk не ругался
        # «invalid command name» после destroy().
        for attr in ("_tick_job", "_enforce_job", "_exit_job"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        if self.visible and self.grab:
            try:
                self.root.grab_release()
            except tk.TclError:
                pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def stop(self) -> None:
        """Дождаться фонового потока и уничтожить окно."""
        self.stop_event.set()
        self.shutdown()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)


def run_gui(
    config: AgentConfig,
    *,
    no_grab: bool = False,
    exit_after: Optional[float] = None,
) -> int:
    """Запустить полноэкранный экран блокировки (tkinter)."""
    logger = setup_logging(config.log_file, console=_stderr_is_tty())
    if protect_process_from_user_termination():
        logger.info(
            "Процесс агента защищён от завершения пользователями без прав администратора (DACL)"
        )
    app: Optional[LockScreenApp] = None
    try:
        if tk is None:
            message = (
                "Не удалось запустить графический экран: tkinter недоступен "
                f"({TK_IMPORT_ERROR}). Запустите агент с ключом --headless."
            )
            logger.error(message)
            _safe_print(message, err=True)
            return 1
        try:
            root = tk.Tk()
        except Exception as exc:  # noqa: BLE001 - нет дисплея/сломанный Tk
            message = (
                f"Не удалось открыть окно блокировки: {exc}. "
                "Запустите агент с ключом --headless."
            )
            logger.error(message)
            _safe_print(message, err=True)
            return 1

        logger.info(
            "Старт агента: сервер=%s, ПК-%s, версия=%s, интервал опроса %.2f с",
            config.server_url,
            config.pc_number,
            AGENT_VERSION,
            config.poll_interval,
        )
        controller = AgentController(config)
        try:
            app = LockScreenApp(root, config, controller, logger, grab=not no_grab)
        except Exception:
            try:
                root.destroy()
            except Exception:  # noqa: BLE001
                pass
            raise
        if exit_after is not None:
            app._exit_job = root.after(
                int(max(0.0, float(exit_after)) * 1000), app.shutdown
            )
        app.start()
        try:
            root.mainloop()
        except KeyboardInterrupt:
            pass
        except Exception as exc:  # noqa: BLE001
            message = (
                f"Ошибка графического интерфейса: {exc}. "
                "Попробуйте запустить агент с ключом --headless."
            )
            logger.exception("Ошибка графического интерфейса")
            _safe_print(message, err=True)
            return 1
        finally:
            app.stop()
        return 0
    finally:
        if app is not None:
            try:
                app.stop()
            except Exception:  # noqa: BLE001
                pass
        close_logging(logger)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="client_agent.py",
        description=(
            "Агент клиентского ПК компьютерного клуба: держит экран заблокированным "
            "до старта игровой сессии и разблокирует ПК после авторизации."
        ),
        epilog=(
            "Пример: client_agent.py --config C:\\ProgramData\\ComputerClubAgent\\config.json "
            "| client_agent.py --once --server http://127.0.0.1:8000 --pc 1 --token TOKEN"
        ),
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        default=None,
        help=(
            "Путь к config.json (по умолчанию agent/config.json рядом со скриптом "
            "или значение CLUB_AGENT_CONFIG)"
        ),
    )
    parser.add_argument(
        "--server",
        metavar="URL",
        default=None,
        help="Адрес сервера, например http://127.0.0.1:8000",
    )
    parser.add_argument(
        "--pc",
        type=int,
        metavar="N",
        default=None,
        help="Номер ПК (целое число >= 1)",
    )
    parser.add_argument(
        "--token",
        metavar="TOKEN",
        default=None,
        help="Токен агента этого ПК (со страницы /pcs веб-приложения)",
    )
    parser.add_argument(
        "--admin-pin",
        dest="admin_pin",
        metavar="PIN",
        default=None,
        help=f"PIN администратора (по умолчанию {DEFAULT_ADMIN_PIN})",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        metavar="SEC",
        default=None,
        help="Интервал опроса сервера в секундах (по умолчанию 2.0)",
    )
    parser.add_argument(
        "--log-file",
        metavar="PATH",
        default=None,
        help="Путь к файлу лога (для запуска через pythonw без консоли)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help=(
            "Один запрос состояния, печать JSON в stdout и выход "
            "(код 0 — успех, 2 — ошибка)"
        ),
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Цикл опроса без графического окна (отладка/сервер)",
    )
    parser.add_argument(
        "--no-grab",
        action="store_true",
        help="Не захватывать глобально клавиатуру/мышь (отладка GUI)",
    )
    parser.add_argument(
        "--exit-after",
        type=float,
        metavar="SEC",
        default=None,
        help=argparse.SUPPRESS,  # отладочный авто-выход через N секунд
    )
    parser.add_argument(
        "--max-polls",
        type=int,
        metavar="N",
        default=None,
        help=argparse.SUPPRESS,  # отладочный лимит опросов для --headless
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"client_agent {AGENT_VERSION}",
        help="Показать версию и выйти",
    )
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    """Точка входа CLI. Возвращает код выхода (0 — успех, 1/2 — ошибка)."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        config = load_config(
            path=args.config,
            server_url=args.server,
            pc_number=args.pc,
            agent_token=args.token,
            admin_pin=args.admin_pin,
            poll_interval=args.poll_interval,
            log_file=args.log_file,
        )
    except AgentError as exc:
        message = str(exc)
        if args.once:
            _safe_print(
                json.dumps(
                    _once_error_payload(message, args.pc), ensure_ascii=False, indent=2
                )
            )
        else:
            _safe_print(f"Ошибка конфигурации: {message}", err=True)
        return 2

    try:
        if args.once:
            return run_once(config)
        if args.headless:
            return run_headless(
                config, max_polls=args.max_polls, exit_after=args.exit_after
            )
        return run_gui(config, no_grab=args.no_grab, exit_after=args.exit_after)
    except KeyboardInterrupt:
        return 0
    except AgentError as exc:
        _safe_print(f"Ошибка агента: {exc}", err=True)
        return 2
    except Exception as exc:  # noqa: BLE001 - понятная ошибка вместо traceback в pythonw
        _safe_print(f"Критическая ошибка агента: {type(exc).__name__}: {exc}", err=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
