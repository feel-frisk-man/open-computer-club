"""Тесты клиентского агента: ядро, конфигурация, HTTP-клиент, CLI и GUI.

Запуск из корня проекта:
    .venv\\Scripts\\python.exe -m unittest tests.test_agent_core -v
    .venv\\Scripts\\python.exe -m unittest discover -s tests -v

Тесты не требуют PostgreSQL и внешней сети: HTTP-часть проверяется на локальном
``http.server`` (127.0.0.1, эфемерный порт), GUI — на tkinter без глобального
захвата ввода (``grab=False``). Если tkinter/дисплей недоступны, GUI-тесты
пропускаются, остальные продолжают работать.
"""

from __future__ import annotations

import contextlib
import copy
import gc
import hashlib
import io
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent import agent_core, client_agent  # noqa: E402
from agent.agent_core import (  # noqa: E402
    AGENT_VERSION,
    DEFAULT_ADMIN_PIN,
    DEFAULT_ADMIN_PIN_SHA256,
    AgentApiClient,
    AgentAuthError,
    AgentConfig,
    AgentConfigError,
    AgentController,
    AgentError,
    AgentNetworkError,
    AgentProtocolError,
    build_process_protection_sddl,
    hash_pin,
    load_config,
    next_lock_state,
    parse_windows_identity,
    verify_pin,
)

AGENT_DIR = ROOT / "agent"
CLIENT_SCRIPT = AGENT_DIR / "client_agent.py"
EXAMPLE_CONFIG = AGENT_DIR / "config.example.json"


# ---------------------------------------------------------------------------
# Общие заготовки
# ---------------------------------------------------------------------------


def make_temp_dir(prefix: str = "club_agent_test_") -> Path:
    """Создать временный каталог через Path.mkdir (tempfile.mkdtemp под sandbox бывает с урезанными правами)."""
    base = Path(tempfile.gettempdir())
    for _ in range(100):
        candidate = base / f"{prefix}{uuid.uuid4().hex[:12]}"
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        return candidate
    raise RuntimeError("Не удалось создать временный каталог для тестов")


def make_config(**overrides) -> AgentConfig:
    values = dict(
        server_url="http://127.0.0.1:8000",
        pc_number=1,
        agent_token="test-token-123",
        admin_pin_sha256=hash_pin("1234"),
        admin_pin=None,
        poll_interval=2.0,
        request_timeout=5.0,
        log_file=None,
        config_path=None,
    )
    values.update(overrides)
    return AgentConfig(**values)


def make_state(session_active: bool = False, pc_number: int = 1, **overrides) -> dict:
    session = None
    if session_active:
        session = {
            "id": 7,
            "client_id": 3,
            "client_name": "Иван Петров",
            "started_at": "2026-12-28T21:50:00",
            "note": "Тестовая сессия",
            "hourly_rate": 500.0,
        }
    data = {
        "pc_id": pc_number,
        "pc_number": pc_number,
        "pc_note": "",
        "is_active": True,
        "session_active": bool(session_active),
        "should_unlock": bool(session_active),
        "session": session,
        "server_time": "2026-12-28T21:50:01",
        "poll_interval": 2,
    }
    data.update(overrides)
    return data


class FakeApi:
    """Подмена AgentApiClient: выдаёт заранее заданные ответы/исключения."""

    def __init__(self) -> None:
        self.items: list = []
        self.calls: list[dict] = []
        self._last: object = None

    def push(self, item):
        self.items.append(item)
        return self

    def push_state(self, **kwargs):
        return self.push(make_state(**kwargs))

    def push_error(self, error):
        if isinstance(error, str):
            error = AgentNetworkError(error)
        return self.push(error)

    def fetch_state(self, version=None, locked=None):
        self.calls.append({"version": version, "locked": locked})
        if self.items:
            item = self.items.pop(0)
            self._last = item
        elif self._last is not None:
            # Фоновый опрос в GUI может запросить больше ответов, чем задано:
            # после исчерпания очереди повторяем последний ответ/ошибку.
            item = self._last
        else:
            raise AssertionError("FakeApi: не задан ответ для fetch_state")
        if isinstance(item, BaseException):
            raise item
        return copy.deepcopy(item)


# ---------------------------------------------------------------------------
# PIN администратора
# ---------------------------------------------------------------------------


class PinTests(unittest.TestCase):
    def test_known_hash_of_default_pin(self):
        self.assertEqual(
            hash_pin("1234"),
            "03ac674216f3e15c761ee1a5e255f067953623c8b388b4459e13f978d7c846f4",
        )
        self.assertEqual(DEFAULT_ADMIN_PIN, "1234")
        self.assertEqual(DEFAULT_ADMIN_PIN_SHA256, hash_pin("1234"))
        self.assertEqual(len(hash_pin("1234")), 64)

    def test_hash_is_utf8_lowercase_hex(self):
        self.assertEqual(
            hash_pin("Пароль"), hashlib.sha256("Пароль".encode("utf-8")).hexdigest()
        )
        self.assertTrue(all(ch in "0123456789abcdef" for ch in hash_pin("Пароль")))

    def test_verify_default_pin(self):
        cfg = make_config()
        self.assertTrue(verify_pin("1234", cfg))
        self.assertFalse(verify_pin("1235", cfg))
        self.assertFalse(verify_pin("", cfg))
        self.assertFalse(verify_pin("12345", cfg))
        self.assertFalse(verify_pin(" 1234", cfg))

    def test_verify_custom_hash_and_unicode_pin(self):
        pin = "секрет"
        cfg = make_config(admin_pin_sha256=hash_pin(pin))
        self.assertTrue(verify_pin(pin, cfg))
        self.assertFalse(verify_pin("секрет ", cfg))
        self.assertFalse(verify_pin("1234", cfg))

    def test_verify_accepts_uppercase_stored_hash(self):
        cfg = make_config(admin_pin_sha256=hash_pin("4321").upper())
        self.assertTrue(verify_pin("4321", cfg))

    def test_verify_without_hash_rejects_any_pin(self):
        cfg = make_config(admin_pin_sha256="")
        self.assertFalse(verify_pin("1234", cfg))


# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------


class ConfigTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = make_temp_dir("club_agent_cfg_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.object(
            agent_core, "DEFAULT_CONFIG_PATH", self.tmp / "default" / "config.json"
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_config(self, data, name="config.json", *, bom=False) -> Path:
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(data, ensure_ascii=False)
        if bom:
            path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))
        else:
            path.write_text(text, encoding="utf-8")
        return path

    def file_data(self, **overrides) -> dict:
        data = {
            "server_url": "http://127.0.0.1:9000",
            "pc_number": 3,
            "agent_token": "file-token",
            "admin_pin_sha256": hash_pin("1111"),
            "poll_interval": 1.5,
            "request_timeout": 4.0,
            "log_file": str(self.tmp / "file.log"),
        }
        data.update(overrides)
        return data


class LoadConfigTests(ConfigTestBase):
    def test_default_missing_file_uses_defaults_and_override_token(self):
        cfg = load_config(environ={}, agent_token="cli-token")
        self.assertEqual(cfg.server_url, "http://127.0.0.1:8000")
        self.assertEqual(cfg.pc_number, 1)
        self.assertEqual(cfg.agent_token, "cli-token")
        self.assertEqual(cfg.poll_interval, 2.0)
        self.assertEqual(cfg.request_timeout, 5.0)
        self.assertIsNone(cfg.log_file)
        self.assertEqual(cfg.admin_pin_sha256, DEFAULT_ADMIN_PIN_SHA256)
        self.assertTrue(verify_pin("1234", cfg))
        self.assertFalse(verify_pin("0000", cfg))
        self.assertEqual(
            cfg.config_path, str(self.tmp / "default" / "config.json")
        )

    def test_default_config_file_loaded(self):
        path = self.write_config(self.file_data(), name="default/config.json")
        env = {"CLUB_AGENT_IGNORED": "1"}  # не CLUB_AGENT_* из известных
        cfg = load_config(environ=env)
        self.assertEqual(cfg.config_path, str(path))
        self.assertEqual(cfg.server_url, "http://127.0.0.1:9000")
        self.assertEqual(cfg.pc_number, 3)
        self.assertEqual(cfg.agent_token, "file-token")
        self.assertEqual(cfg.admin_pin_sha256, hash_pin("1111"))
        self.assertEqual(cfg.poll_interval, 1.5)
        self.assertEqual(cfg.request_timeout, 4.0)
        self.assertEqual(cfg.log_file, str(self.tmp / "file.log"))
        self.assertTrue(verify_pin("1111", cfg))
        self.assertFalse(verify_pin("1234", cfg))

    def test_explicit_path_with_utf8_bom(self):
        path = self.write_config(self.file_data(), name="bom.json", bom=True)
        cfg = load_config(path=path, environ={})
        self.assertEqual(cfg.agent_token, "file-token")
        self.assertEqual(cfg.pc_number, 3)

    def test_missing_explicit_path_raises(self):
        missing = self.tmp / "nope.json"
        with self.assertRaises(AgentConfigError) as ctx:
            load_config(path=missing, environ={})
        self.assertIn("не найден", str(ctx.exception))
        self.assertIsInstance(ctx.exception, AgentError)

    def test_env_config_path_used_and_validated(self):
        path = self.write_config(self.file_data(), name="env-path.json")
        cfg = load_config(environ={"CLUB_AGENT_CONFIG": str(path)})
        self.assertEqual(cfg.agent_token, "file-token")
        with self.assertRaises(AgentConfigError):
            load_config(environ={"CLUB_AGENT_CONFIG": str(self.tmp / "missing.json")})

    def test_invalid_json_and_non_object_raise(self):
        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(AgentConfigError) as ctx:
            load_config(path=bad, environ={})
        self.assertIn("JSON", str(ctx.exception))

        array = self.tmp / "array.json"
        array.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertRaises(AgentConfigError):
            load_config(path=array, environ={})

    def test_file_without_admin_fields_uses_default_pin(self):
        path = self.write_config({"agent_token": "only-token"})
        cfg = load_config(path=path, environ={})
        self.assertEqual(cfg.admin_pin_sha256, DEFAULT_ADMIN_PIN_SHA256)
        self.assertTrue(verify_pin("1234", cfg))

    def test_file_plain_admin_pin_is_hashed(self):
        path = self.write_config(self.file_data(admin_pin="2468", admin_pin_sha256=None))
        cfg = load_config(path=path, environ={})
        self.assertEqual(cfg.admin_pin_sha256, hash_pin("2468"))
        self.assertEqual(cfg.admin_pin, "2468")
        self.assertTrue(verify_pin("2468", cfg))
        self.assertFalse(verify_pin("1234", cfg))

    def test_file_hash_preferred_over_plain(self):
        path = self.write_config(
            self.file_data(admin_pin="2468", admin_pin_sha256=hash_pin("1357"))
        )
        cfg = load_config(path=path, environ={})
        self.assertTrue(verify_pin("1357", cfg))
        self.assertFalse(verify_pin("2468", cfg))
        self.assertIsNone(cfg.admin_pin)

    def test_file_empty_plain_pin_falls_back_to_default(self):
        path = self.write_config(self.file_data(admin_pin="", admin_pin_sha256=None))
        cfg = load_config(path=path, environ={})
        self.assertEqual(cfg.admin_pin_sha256, DEFAULT_ADMIN_PIN_SHA256)

    def test_env_overrides_file(self):
        path = self.write_config(self.file_data())
        env = {
            "CLUB_AGENT_SERVER_URL": "http://10.0.0.5:8081/",
            "CLUB_AGENT_PC_NUMBER": "7",
            "CLUB_AGENT_TOKEN": "env-token",
            "CLUB_AGENT_ADMIN_PIN": "2468",
            "CLUB_AGENT_POLL_INTERVAL": "0.75",
            "CLUB_AGENT_REQUEST_TIMEOUT": "2.5",
            "CLUB_AGENT_LOG_FILE": str(self.tmp / "env.log"),
        }
        cfg = load_config(path=path, environ=env)
        self.assertEqual(cfg.server_url, "http://10.0.0.5:8081")
        self.assertEqual(cfg.pc_number, 7)
        self.assertEqual(cfg.agent_token, "env-token")
        self.assertEqual(cfg.poll_interval, 0.75)
        self.assertEqual(cfg.request_timeout, 2.5)
        self.assertEqual(cfg.log_file, str(self.tmp / "env.log"))
        self.assertEqual(cfg.admin_pin_sha256, hash_pin("2468"))
        self.assertTrue(verify_pin("2468", cfg))
        self.assertFalse(verify_pin("1111", cfg))

    def test_env_sha256_beats_env_plain(self):
        env = {
            "CLUB_AGENT_SERVER_URL": "http://127.0.0.1:8000",
            "CLUB_AGENT_TOKEN": "env-token",
            "CLUB_AGENT_ADMIN_PIN": "2468",
            "CLUB_AGENT_ADMIN_PIN_SHA256": hash_pin("9999"),
        }
        cfg = load_config(environ=env)
        self.assertEqual(cfg.admin_pin_sha256, hash_pin("9999"))
        self.assertTrue(verify_pin("9999", cfg))
        self.assertFalse(verify_pin("2468", cfg))

    def test_empty_env_values_are_ignored(self):
        path = self.write_config(self.file_data())
        env = {
            "CLUB_AGENT_SERVER_URL": "",
            "CLUB_AGENT_PC_NUMBER": "  ",
            "CLUB_AGENT_TOKEN": "",
            "CLUB_AGENT_ADMIN_PIN": "",
            "CLUB_AGENT_ADMIN_PIN_SHA256": "",
            "CLUB_AGENT_POLL_INTERVAL": "",
            "CLUB_AGENT_REQUEST_TIMEOUT": "",
        }
        cfg = load_config(path=path, environ=env)
        self.assertEqual(cfg.server_url, "http://127.0.0.1:9000")
        self.assertEqual(cfg.pc_number, 3)
        self.assertEqual(cfg.agent_token, "file-token")
        self.assertEqual(cfg.poll_interval, 1.5)
        self.assertEqual(cfg.request_timeout, 4.0)
        self.assertTrue(verify_pin("1111", cfg))

    def test_overrides_override_env_and_file(self):
        path = self.write_config(self.file_data())
        env = {
            "CLUB_AGENT_SERVER_URL": "http://10.0.0.5:8081",
            "CLUB_AGENT_PC_NUMBER": "7",
            "CLUB_AGENT_TOKEN": "env-token",
            "CLUB_AGENT_ADMIN_PIN_SHA256": hash_pin("9999"),
            "CLUB_AGENT_POLL_INTERVAL": "0.75",
            "CLUB_AGENT_REQUEST_TIMEOUT": "2.5",
            "CLUB_AGENT_LOG_FILE": str(self.tmp / "env.log"),
        }
        cfg = load_config(
            path,
            environ=env,
            server_url="https://club.example.com/",
            pc_number=5,
            agent_token="cli-token",
            admin_pin="4321",
            poll_interval=3.25,
            request_timeout=6.5,
            log_file=str(self.tmp / "cli.log"),
        )
        self.assertEqual(cfg.server_url, "https://club.example.com")
        self.assertEqual(cfg.pc_number, 5)
        self.assertEqual(cfg.agent_token, "cli-token")
        self.assertEqual(cfg.poll_interval, 3.25)
        self.assertEqual(cfg.request_timeout, 6.5)
        self.assertEqual(cfg.log_file, str(self.tmp / "cli.log"))
        self.assertEqual(cfg.admin_pin_sha256, hash_pin("4321"))
        self.assertTrue(verify_pin("4321", cfg))
        self.assertFalse(verify_pin("9999", cfg))

    def test_override_sha256_beats_override_plain(self):
        cfg = load_config(
            environ={},
            agent_token="t",
            admin_pin="4321",
            admin_pin_sha256=hash_pin("7777"),
        )
        self.assertEqual(cfg.admin_pin_sha256, hash_pin("7777"))
        self.assertTrue(verify_pin("7777", cfg))
        self.assertFalse(verify_pin("4321", cfg))

    def test_server_url_normalization(self):
        cases = [
            ("http://127.0.0.1:8000/", "http://127.0.0.1:8000"),
            ("http://127.0.0.1:8000///", "http://127.0.0.1:8000"),
            ("https://club.example.com/", "https://club.example.com"),
            ("https://club.example.com/base/", "https://club.example.com/base"),
            ("  http://localhost:8000  ", "http://localhost:8000"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                cfg = load_config(environ={}, agent_token="t", server_url=raw)
                self.assertEqual(cfg.server_url, expected)

    def test_pc_number_coercion(self):
        self.assertEqual(
            load_config(environ={}, agent_token="t", pc_number="7").pc_number, 7
        )
        self.assertEqual(
            load_config(environ={}, agent_token="t", pc_number=2.0).pc_number, 2
        )
        path = self.write_config({"agent_token": "t", "pc_number": "5"})
        self.assertEqual(load_config(path=path, environ={}).pc_number, 5)

    def test_token_from_file_empty_and_env_fallback(self):
        path = self.write_config(self.file_data(agent_token="   "))
        with self.assertRaises(AgentConfigError):
            load_config(path=path, environ={})
        cfg = load_config(path=path, environ={"CLUB_AGENT_TOKEN": "env-token"})
        self.assertEqual(cfg.agent_token, "env-token")

    def test_invalid_values_raise_config_error(self):
        invalid_common = [
            ("server_url", "ftp://host"),
            ("server_url", "127.0.0.1:8000"),
            ("server_url", "http://"),
            ("server_url", "http:///path"),
            ("server_url", "http://host with space"),
            ("server_url", ""),
            ("pc_number", 0),
            ("pc_number", -1),
            ("pc_number", "abc"),
            ("pc_number", "2.5"),
            ("pc_number", True),
            ("pc_number", False),
            ("pc_number", 2.5),
            ("poll_interval", 0),
            ("poll_interval", -0.5),
            ("poll_interval", "abc"),
            ("poll_interval", float("nan")),
            ("poll_interval", float("inf")),
            ("poll_interval", True),
            ("request_timeout", 0),
            ("request_timeout", -1),
            ("request_timeout", "abc"),
            ("request_timeout", float("inf")),
            ("request_timeout", False),
            ("admin_pin_sha256", "zzz"),
            ("admin_pin_sha256", "1234"),
            ("admin_pin_sha256", "a" * 63),
            ("admin_pin_sha256", "g" * 64),
        ]
        for field, value in invalid_common:
            with self.subTest(field=field, value=value):
                with self.assertRaises(AgentConfigError):
                    load_config(environ={}, agent_token="t", **{field: value})

        for bad_token in ("", "   "):
            with self.subTest(token=bad_token):
                with self.assertRaises(AgentConfigError) as ctx:
                    load_config(environ={}, agent_token=bad_token)
                self.assertIn("токен", str(ctx.exception))

        for bad_server in ("ftp://host", "http://", "127.0.0.1:8000"):
            with self.subTest(bad_server=bad_server):
                with self.assertRaises(AgentConfigError) as ctx:
                    load_config(environ={}, agent_token="t", server_url=bad_server)
                self.assertIn("server_url", str(ctx.exception))

        with self.assertRaises(AgentConfigError) as ctx:
            load_config(environ={}, agent_token="t", pc_number=0)
        self.assertIn("pc_number", str(ctx.exception))

        with self.assertRaises(AgentConfigError) as ctx:
            load_config(environ={}, agent_token="t", poll_interval=0)
        self.assertIn("poll_interval", str(ctx.exception))

    def test_invalid_hash_in_file_raises_even_with_plain(self):
        path = self.write_config(
            self.file_data(admin_pin="2468", admin_pin_sha256="not-a-hash")
        )
        with self.assertRaises(AgentConfigError):
            load_config(path=path, environ={})

    def test_example_config_is_valid(self):
        cfg = load_config(path=EXAMPLE_CONFIG, environ={})
        self.assertEqual(cfg.server_url, "http://127.0.0.1:8000")
        self.assertEqual(cfg.pc_number, 1)
        self.assertTrue(cfg.agent_token)
        # HTTP-заголовок X-Agent-Token кодируется latin-1: заготовка обязана быть ASCII.
        self.assertTrue(cfg.agent_token.isascii(), cfg.agent_token)
        self.assertEqual(cfg.admin_pin_sha256, DEFAULT_ADMIN_PIN_SHA256)
        self.assertTrue(verify_pin("1234", cfg))
        self.assertEqual(cfg.poll_interval, 2.0)
        self.assertEqual(cfg.request_timeout, 5.0)
        self.assertTrue(cfg.log_file.lower().endswith("agent.log"))

    def test_public_dict_hides_secrets(self):
        cfg = make_config(agent_token="super-secret-token")
        public = cfg.public_dict()
        self.assertEqual(public["server_url"], "http://127.0.0.1:8000")
        self.assertEqual(public["pc_number"], 1)
        text = json.dumps(public, ensure_ascii=False)
        self.assertNotIn("super-secret-token", text)
        self.assertNotIn("admin_pin", public)
        self.assertNotIn("agent_token", public)


# ---------------------------------------------------------------------------
# Чистая функция переходов
# ---------------------------------------------------------------------------


class NextLockStateTests(unittest.TestCase):
    def test_active_session_unlocks_and_resets_override(self):
        for current_locked in (True, False):
            for admin_override in (True, False):
                for previous in (None, False, True):
                    with self.subTest(
                        locked=current_locked, override=admin_override, prev=previous
                    ):
                        self.assertEqual(
                            next_lock_state(current_locked, admin_override, previous, True),
                            (False, False),
                        )

    def test_finished_session_locks_and_resets_override(self):
        for current_locked in (True, False):
            for admin_override in (True, False):
                with self.subTest(locked=current_locked, override=admin_override):
                    self.assertEqual(
                        next_lock_state(current_locked, admin_override, True, False),
                        (True, False),
                    )

    def test_no_session_keeps_admin_override(self):
        for current_locked in (True, False):
            for previous in (None, False):
                with self.subTest(locked=current_locked, prev=previous):
                    self.assertEqual(
                        next_lock_state(current_locked, True, previous, False),
                        (False, True),
                    )

    def test_no_session_without_override_locks(self):
        for current_locked in (True, False):
            for previous in (None, False):
                with self.subTest(locked=current_locked, prev=previous):
                    self.assertEqual(
                        next_lock_state(current_locked, False, previous, False),
                        (True, False),
                    )

    def test_full_transition_table(self):
        cases = [
            # (current_locked, admin_override, previous_session_active, session_active) -> (locked, override)
            (True, False, None, True, (False, False)),
            (True, False, False, True, (False, False)),
            (False, True, False, True, (False, False)),
            (False, True, None, True, (False, False)),
            (True, True, True, True, (False, False)),
            (True, False, True, False, (True, False)),
            (False, True, True, False, (True, False)),
            (False, False, True, False, (True, False)),
            (True, False, None, False, (True, False)),
            (True, False, False, False, (True, False)),
            (True, True, None, False, (False, True)),
            (True, True, False, False, (False, True)),
            (False, True, False, False, (False, True)),
            (False, True, None, False, (False, True)),
            (False, False, None, False, (True, False)),
            (False, False, False, False, (True, False)),
        ]
        for locked, override, prev, active, expected in cases:
            with self.subTest(locked=locked, override=override, prev=prev, active=active):
                self.assertEqual(
                    next_lock_state(locked, override, prev, active), expected
                )


# ---------------------------------------------------------------------------
# Контроллер с FakeApi
# ---------------------------------------------------------------------------


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.config = make_config()
        self.controller = AgentController(self.config, self.api)

    # -- начальное состояние и базовые переходы ------------------------------

    def test_initial_state(self):
        c = self.controller
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertIsNone(c.session_active)
        self.assertIsNone(c.session)
        self.assertEqual(c.pc_number, 1)
        self.assertIsNone(c.error)
        self.assertEqual(c.status_message, "Ожидание авторизации")
        snapshot = c.snapshot()
        self.assertTrue(snapshot["locked"])
        self.assertIsNone(snapshot["error"])
        self.assertEqual(snapshot["agent_version"], AGENT_VERSION)
        self.assertNotIn("test-token-123", json.dumps(snapshot, ensure_ascii=False))

    def test_first_poll_inactive(self):
        state = make_state(session_active=False)
        self.api.push(state)
        data = self.controller.fetch_and_apply()
        self.assertEqual(data, state)
        self.assertEqual(
            self.api.calls, [{"version": AGENT_VERSION, "locked": True}]
        )
        c = self.controller
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertIs(c.session_active, False)
        self.assertIsNone(c.session)
        self.assertIsNone(c.error)
        self.assertEqual(c.status_message, "Ожидание авторизации")

    def test_active_session_unlocks(self):
        self.api.push_state(session_active=True)
        data = self.controller.fetch_and_apply()
        self.assertIsNotNone(data)
        c = self.controller
        self.assertFalse(c.locked)
        self.assertIs(c.session_active, True)
        self.assertFalse(c.admin_override)
        self.assertIsNone(c.error)
        self.assertEqual(c.status_message, "Идёт сессия: Иван Петров")
        self.assertEqual(c.session["client_name"], "Иван Петров")
        self.assertEqual(c.session["id"], 7)
        self.assertEqual(c.session["hourly_rate"], 500.0)

        # Следующий опрос передаёт серверу уже разблокированное состояние.
        self.api.push_state(session_active=True)
        self.controller.fetch_and_apply()
        self.assertEqual(
            self.api.calls,
            [
                {"version": AGENT_VERSION, "locked": True},
                {"version": AGENT_VERSION, "locked": False},
            ],
        )
        self.assertFalse(self.controller.locked)

    def test_session_end_locks_and_resets_status(self):
        self.api.push_state(session_active=True)
        self.api.push_state(session_active=False)
        self.api.push_state(session_active=False)
        c = self.controller
        c.fetch_and_apply()
        self.assertFalse(c.locked)

        c.fetch_and_apply()
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertIs(c.session_active, False)
        self.assertIsNone(c.session)
        self.assertEqual(c.status_message, "Сессия завершена — ПК заблокирован")
        self.assertEqual(self.api.calls[-1]["locked"], False)

        # Следующий пустой ответ: оверрайда нет, снова ожидание авторизации.
        c.fetch_and_apply()
        self.assertTrue(c.locked)
        self.assertEqual(c.status_message, "Ожидание авторизации")
        self.assertEqual(self.api.calls[-1]["locked"], True)

    def test_session_without_client_name_uses_generic_label(self):
        state = make_state(session_active=True)
        state["session"]["client_name"] = ""
        self.api.push(state)
        self.controller.fetch_and_apply()
        self.assertEqual(self.controller.status_message, "Идёт сессия: клиент")

    # -- локальная админ-разблокировка ---------------------------------------

    def test_admin_unlock_without_session_persists(self):
        self.api.push_state()
        self.api.push_state()
        self.api.push_state()
        c = self.controller
        c.fetch_and_apply()
        self.assertTrue(c.locked)

        self.assertTrue(c.authenticate_admin("1234"))
        self.assertFalse(c.locked)
        self.assertTrue(c.admin_override)
        self.assertEqual(c.status_message, "Разблокировано администратором")

        for _ in range(2):
            c.fetch_and_apply()
            self.assertFalse(c.locked)
            self.assertTrue(c.admin_override)
            self.assertEqual(c.status_message, "Разблокировано администратором")
            self.assertIsNone(c.error)
        # Первый запрос — locked=1 (до разблокировки), далее — locked=0.
        self.assertEqual(
            [call["locked"] for call in self.api.calls], [True, False, False]
        )

    def test_wrong_pin_does_not_unlock(self):
        self.api.push_state()
        c = self.controller
        c.fetch_and_apply()
        self.assertFalse(c.authenticate_admin("0000"))
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertEqual(c.status_message, "Ожидание авторизации")
        self.assertFalse(c.authenticate_admin(""))
        self.assertFalse(c.authenticate_admin("12345"))
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)

    def test_session_start_and_end_after_admin_unlock_resets_override(self):
        self.api.push_state(session_active=False)
        self.api.push_state(session_active=False)
        self.api.push_state(session_active=True)
        self.api.push_state(session_active=False)
        self.api.push_state(session_active=False)
        c = self.controller
        c.fetch_and_apply()
        self.assertTrue(c.authenticate_admin("1234"))
        self.assertFalse(c.locked)
        self.assertTrue(c.admin_override)

        # Пустой ответ сохраняет админ-разблокировку.
        c.fetch_and_apply()
        self.assertFalse(c.locked)
        self.assertTrue(c.admin_override)
        self.assertEqual(c.status_message, "Разблокировано администратором")

        # Началась сессия — оверрайд сбрасывается, но ПК разблокирован сессией.
        c.fetch_and_apply()
        self.assertFalse(c.locked)
        self.assertFalse(c.admin_override)
        self.assertIs(c.session_active, True)
        self.assertEqual(c.status_message, "Идёт сессия: Иван Петров")

        # Сессия завершилась — ПК блокируется, оверрайд уже сброшен.
        c.fetch_and_apply()
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertIsNone(c.session)
        self.assertEqual(c.status_message, "Сессия завершена — ПК заблокирован")

        # Повторный пустой ответ — обычное ожидание авторизации.
        c.fetch_and_apply()
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertEqual(c.status_message, "Ожидание авторизации")

    def test_admin_lock_without_session(self):
        self.api.push_state()
        c = self.controller
        c.fetch_and_apply()
        self.assertTrue(c.authenticate_admin("1234"))
        self.assertFalse(c.locked)
        c.admin_lock()
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertEqual(c.status_message, "Ожидание авторизации")

    def test_admin_lock_keeps_active_session_unlocked(self):
        self.api.push_state(session_active=True)
        c = self.controller
        c.fetch_and_apply()
        c.admin_lock()
        self.assertFalse(c.locked)
        self.assertFalse(c.admin_override)
        self.assertIs(c.session_active, True)
        self.assertEqual(c.status_message, "Идёт сессия: Иван Петров")

    def test_admin_lock_from_override_state(self):
        c = self.controller
        self.assertTrue(c.authenticate_admin("1234"))
        self.assertFalse(c.locked)
        c.admin_lock()
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)

    # -- ошибки ---------------------------------------------------------------

    def test_network_error_preserves_unlocked_session_state(self):
        self.api.push_state(session_active=True)
        self.api.push_error("Нет связи с сервером: соединение отклонено")
        self.api.push_state(session_active=True)
        self.api.push_state(session_active=False)
        c = self.controller
        c.fetch_and_apply()
        self.assertFalse(c.locked)
        session_before = copy.deepcopy(c.session)

        result = c.fetch_and_apply()
        self.assertIsNone(result)
        self.assertEqual(c.error, "Нет связи с сервером: соединение отклонено")
        self.assertFalse(c.locked)
        self.assertIs(c.session_active, True)
        self.assertEqual(c.session, session_before)
        self.assertFalse(c.admin_override)
        self.assertEqual(c.status_message, "Идёт сессия: Иван Петров")

        # Связь восстановилась — ошибка сбрасывается.
        c.fetch_and_apply()
        self.assertIsNone(c.error)
        self.assertFalse(c.locked)
        c.fetch_and_apply()
        self.assertTrue(c.locked)
        self.assertEqual(c.status_message, "Сессия завершена — ПК заблокирован")

    def test_network_error_preserves_admin_override(self):
        self.api.push_state(session_active=False)
        self.api.push_error(AgentAuthError("Токен агента не принят сервером"))
        self.api.push_state(session_active=False)
        c = self.controller
        c.fetch_and_apply()
        self.assertTrue(c.authenticate_admin("1234"))

        self.assertIsNone(c.fetch_and_apply())
        self.assertEqual(c.error, "Токен агента не принят сервером")
        self.assertFalse(c.locked)
        self.assertTrue(c.admin_override)
        self.assertEqual(c.status_message, "Разблокировано администратором")

        c.fetch_and_apply()
        self.assertIsNone(c.error)
        self.assertFalse(c.locked)
        self.assertTrue(c.admin_override)

    def test_error_at_start_keeps_screen_locked(self):
        self.api.push_error(AgentAuthError("Токен агента не принят сервером"))
        c = self.controller
        self.assertIsNone(c.fetch_and_apply())
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertIsNone(c.session_active)
        self.assertEqual(c.error, "Токен агента не принят сервером")
        self.assertEqual(c.status_message, "Ожидание авторизации")
        snapshot = c.snapshot()
        self.assertTrue(snapshot["locked"])
        self.assertIsNotNone(snapshot["error"])

    def test_protocol_error_is_stored(self):
        self.api.push_error(
            AgentProtocolError("Сервер вернул некорректный JSON: Expecting value")
        )
        c = self.controller
        self.assertIsNone(c.fetch_and_apply())
        self.assertTrue(c.locked)
        self.assertIn("некорректный JSON", c.error)
        self.assertEqual(c.status_message, "Ожидание авторизации")

    def test_apply_error_direct_preserves_state(self):
        c = self.controller
        c.apply_error("boom")
        self.assertEqual(c.error, "boom")
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertIsNone(c.session_active)
        c.apply_error("   ")
        self.assertEqual(c.error, "Неизвестная ошибка")

    def test_unexpected_oserror_from_api_is_handled(self):
        class BrokenApi:
            def fetch_state(self, version=None, locked=None):
                raise OSError("сокет закрыт")

        c = AgentController(make_config(), BrokenApi())
        self.assertIsNone(c.fetch_and_apply())
        self.assertTrue(c.locked)
        self.assertIn("сокет закрыт", c.error)

    # -- несовпадение номера ПК ------------------------------------------------

    def test_pc_number_mismatch_does_not_unlock(self):
        self.api.push_state(session_active=True, pc_number=2)
        self.api.push_state(session_active=True, pc_number=1)
        c = self.controller
        self.assertIsNone(c.fetch_and_apply())
        self.assertTrue(c.locked)
        self.assertFalse(c.admin_override)
        self.assertIsNone(c.session_active)
        self.assertIsNone(c.session)
        self.assertEqual(c.pc_number, 1)
        self.assertEqual(c.status_message, "Ожидание авторизации")
        self.assertIn("№2", c.error)
        self.assertIn("ПК-1", c.error)
        self.assertIn("не совпадает", c.error)

        # После исправления ответа (тот же ПК) экран разблокируется.
        self.assertIsNotNone(c.fetch_and_apply())
        self.assertIsNone(c.error)
        self.assertFalse(c.locked)
        self.assertIs(c.session_active, True)
        self.assertEqual(c.pc_number, 1)

    def test_pc_number_mismatch_keeps_unlocked_state(self):
        self.api.push_state(session_active=True)
        self.api.push_state(session_active=False, pc_number=2)
        self.api.push_state(session_active=False)
        c = self.controller
        c.fetch_and_apply()
        self.assertFalse(c.locked)
        session_before = copy.deepcopy(c.session)

        self.assertIsNone(c.fetch_and_apply())
        self.assertFalse(c.locked)
        self.assertIs(c.session_active, True)
        self.assertEqual(c.session, session_before)
        self.assertFalse(c.admin_override)
        self.assertIn("не совпадает", c.error)
        self.assertEqual(c.status_message, "Идёт сессия: Иван Петров")

        c.fetch_and_apply()
        self.assertIsNone(c.error)
        self.assertTrue(c.locked)
        self.assertEqual(c.status_message, "Сессия завершена — ПК заблокирован")

    def test_apply_server_data_non_mapping(self):
        c = self.controller
        self.assertFalse(c.apply_server_data("oops"))
        self.assertTrue(c.locked)
        self.assertEqual(c.error, "Сервер вернул неожиданный формат ответа")
        self.assertTrue(c.apply_server_data(make_state(session_active=False)))
        self.assertIsNone(c.error)
        self.assertIs(c.session_active, False)

    # -- прочее ----------------------------------------------------------------

    def test_session_active_falls_back_to_should_unlock(self):
        state = make_state(session_active=True)
        del state["session_active"]
        self.api.push(state)
        self.controller.fetch_and_apply()
        self.assertFalse(self.controller.locked)
        self.assertIs(self.controller.session_active, True)

    def test_invalid_poll_interval_hint_is_ignored(self):
        for hint in ("abc", 0, -5, None, True):
            with self.subTest(hint=hint):
                api = FakeApi()
                c = AgentController(make_config(poll_interval=3.0), api)
                api.push(make_state(poll_interval=hint))
                c.fetch_and_apply()
                self.assertEqual(c.effective_poll_interval, 3.0)

    def test_effective_poll_interval(self):
        # Сервер рекомендует 2 с, конфиг 5 с -> не реже рекомендации (2 с).
        api = FakeApi()
        c = AgentController(make_config(poll_interval=5.0), api)
        api.push(make_state(poll_interval=2))
        c.fetch_and_apply()
        self.assertEqual(c.effective_poll_interval, 2.0)

        # Конфиг 0.1 с (отладка) -> более частый опрос остаётся возможным.
        api2 = FakeApi()
        c2 = AgentController(make_config(poll_interval=0.1), api2)
        api2.push(make_state(poll_interval=2))
        c2.fetch_and_apply()
        self.assertEqual(c2.effective_poll_interval, 0.1)

        # Без подсказки сервера — значение конфига.
        api3 = FakeApi()
        c3 = AgentController(make_config(poll_interval=1.25), api3)
        api3.push(make_state(poll_interval=None))
        c3.fetch_and_apply()
        self.assertEqual(c3.effective_poll_interval, 1.25)

        # Нижняя граница, чтобы не крутиться в busy-loop.
        api4 = FakeApi()
        c4 = AgentController(make_config(poll_interval=0.001), api4)
        api4.push(make_state(poll_interval=None))
        c4.fetch_and_apply()
        self.assertEqual(c4.effective_poll_interval, agent_core.MIN_POLL_INTERVAL)

    def test_snapshot_returns_copy_and_contains_fields(self):
        self.api.push_state(session_active=True, pc_note="У окна", pc_id=11)
        c = self.controller
        c.fetch_and_apply()
        snapshot = c.snapshot()
        for key in (
            "locked",
            "admin_override",
            "session_active",
            "session",
            "pc_number",
            "error",
            "status_message",
            "agent_version",
        ):
            self.assertIn(key, snapshot)
        self.assertEqual(snapshot["pc_note"], "У окна")
        self.assertEqual(snapshot["pc_id"], 11)
        snapshot["session"]["client_name"] = "Изменено"
        snapshot["locked"] = True
        self.assertEqual(c.session["client_name"], "Иван Петров")
        self.assertFalse(c.locked)
        self.assertNotIn("test-token-123", json.dumps(snapshot, ensure_ascii=False))


# ---------------------------------------------------------------------------
# HTTP-клиент на локальном http.server
# ---------------------------------------------------------------------------


class _AgentHandler(BaseHTTPRequestHandler):
    """Мини-сервер /api/agent/state для тестов AgentApiClient и CLI."""

    server_version = "FakeAgentServer/1.0"

    def do_GET(self):  # noqa: N802 - имя метода задаёт BaseHTTPRequestHandler
        state = self.server.handler_state  # type: ignore[attr-defined]
        state["requests"].append(
            {
                "path": self.path,
                "method": self.command,
                "headers": {key.lower(): value for key, value in self.headers.items()},
            }
        )

        delay = float(state.get("delay") or 0.0)
        if delay > 0:
            time.sleep(delay)

        status = int(state.get("status") or 200)
        raw = state.get("raw")
        sequence = state.get("sequence")
        if raw is not None:
            body = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        elif sequence is not None:
            if len(sequence) > 1:
                payload = sequence.pop(0)
            else:
                payload = sequence[0]
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        else:
            payload = state.get("payload")
            if payload is None:
                payload = {}
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        try:
            self.send_response(status)
            self.send_header(
                "Content-Type", state.get("content_type") or "application/json; charset=utf-8"
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def log_message(self, format, *args):  # noqa: A002 - сигнатура базового класса
        pass


@contextlib.contextmanager
def fake_http_server(
    payload=None,
    *,
    status: int = 200,
    raw=None,
    delay: float = 0.0,
    sequence=None,
):
    """Запустить локальный HTTP-сервер на 127.0.0.1:0; вернуть (port, state)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _AgentHandler)
    server.daemon_threads = True  # type: ignore[attr-defined]
    state = {
        "requests": [],
        "payload": payload,
        "status": status,
        "raw": raw,
        "delay": delay,
        "sequence": sequence,
        "content_type": "application/json; charset=utf-8",
    }
    server.handler_state = state  # type: ignore[attr-defined]
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.02},
        daemon=True,
        name="fake-agent-http",
    )
    thread.start()
    try:
        yield server.server_address[1], state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class AgentApiClientTests(unittest.TestCase):
    def test_state_url_encodes_query(self):
        client = AgentApiClient("http://127.0.0.1:8000/", "tok", 5.0)
        url = client.state_url(version="1.0.0 beta+test", locked=True)
        parts = urlsplit(url)
        self.assertEqual(parts.scheme, "http")
        self.assertEqual(parts.netloc, "127.0.0.1:8000")
        self.assertEqual(parts.path, "/api/agent/state")
        query = parse_qs(parts.query)
        self.assertEqual(query["version"], ["1.0.0 beta+test"])
        self.assertEqual(query["locked"], ["1"])
        self.assertNotIn(" ", url)

    def test_fetch_state_success_headers_and_query(self):
        payload = make_state(session_active=True)
        # Токены сервера — ASCII (secrets.token_urlsafe); заголовки HTTP — latin-1.
        token = "tok en+spec/="
        with fake_http_server(payload=payload) as (port, state):
            client = AgentApiClient(f"http://127.0.0.1:{port}/", token, timeout=2.0)
            data = client.fetch_state(version="9.9.9", locked=True)
            self.assertEqual(data, payload)
            request = state["requests"][0]
            self.assertEqual(request["method"], "GET")
            parts = urlsplit(request["path"])
            self.assertEqual(parts.path, "/api/agent/state")
            query = parse_qs(parts.query)
            self.assertEqual(query["version"], ["9.9.9"])
            self.assertEqual(query["locked"], ["1"])
            self.assertEqual(request["headers"]["x-agent-token"], token)
            self.assertEqual(request["headers"]["accept"], "application/json")
            self.assertIn("ComputerClubAgent/", request["headers"]["user-agent"])

            # locked=False -> locked=0; locked=None -> параметр отсутствует.
            client.fetch_state(version="9.9.9", locked=False)
            query_false = parse_qs(urlsplit(state["requests"][1]["path"]).query)
            self.assertEqual(query_false["locked"], ["0"])
            client.fetch_state()
            query_default = parse_qs(urlsplit(state["requests"][2]["path"]).query)
            self.assertEqual(query_default["version"], [AGENT_VERSION])
            self.assertNotIn("locked", query_default)

    def test_401_raises_auth_error_with_russian_message(self):
        payload = {"detail": "Неверный или отсутствующий токен агента"}
        with fake_http_server(payload=payload, status=401) as (port, _state):
            client = AgentApiClient(f"http://127.0.0.1:{port}", "bad-token", timeout=2.0)
            with self.assertRaises(AgentAuthError) as ctx:
                client.fetch_state()
            self.assertEqual(str(ctx.exception), "Токен агента не принят сервером")
            self.assertIsInstance(ctx.exception, AgentError)
            self.assertNotIsInstance(ctx.exception, AgentNetworkError)
            self.assertNotIn("bad-token", str(ctx.exception))

    def test_non_ascii_token_raises_clear_config_error(self):
        # Кириллическая заготовка/токен раньше давали UnicodeEncodeError latin-1
        # внутри http.client («ordinal not in range(256)»).
        for token in ("ТОКЕН", "ВСТАВЬТЕ_ТОКЕН_АГЕНТА_СО_СТРАНИЦЫ_/pcs"):
            client = AgentApiClient("http://127.0.0.1:8000", token, timeout=2.0)
            with self.assertRaises(AgentConfigError) as ctx:
                client.fetch_state()
            message = str(ctx.exception)
            self.assertIn("недопустимые символы", message)
            self.assertIn("латиница", message)
            self.assertIn("/pcs", message)
            self.assertNotIn("latin-1", message)

    def test_control_characters_in_token_rejected(self):
        for token in ("bad\ntoken", "bad\ttoken", "bad\r\nX-Evil: 1"):
            client = AgentApiClient("http://127.0.0.1:8000", token, timeout=2.0)
            with self.assertRaises(AgentConfigError) as ctx:
                client.fetch_state()
            self.assertIn("управляющие символы", str(ctx.exception))

    def test_cyrillic_hostname_is_encoded_to_idna(self):
        client = AgentApiClient("http://пример.рф:8000/", "tok", timeout=2.0)
        self.assertEqual(client.server_url, "http://xn--e1afmkfd.xn--p1ai:8000")
        self.assertEqual(
            client.state_url(),
            f"http://xn--e1afmkfd.xn--p1ai:8000/api/agent/state?version={AGENT_VERSION}",
        )

    def test_500_raises_protocol_error_with_detail(self):
        with fake_http_server(payload={"detail": "boom"}, status=500) as (port, _state):
            client = AgentApiClient(f"http://127.0.0.1:{port}", "tok", timeout=2.0)
            with self.assertRaises(AgentProtocolError) as ctx:
                client.fetch_state()
            message = str(ctx.exception)
            self.assertIn("HTTP 500", message)
            self.assertIn("boom", message)
            self.assertNotIn("tok", message)

    def test_404_and_403_raise_protocol_error(self):
        with fake_http_server(payload={"detail": "Not Found"}, status=404) as (port, _state):
            client = AgentApiClient(f"http://127.0.0.1:{port}", "tok", timeout=2.0)
            with self.assertRaises(AgentProtocolError) as ctx:
                client.fetch_state()
            self.assertIn("HTTP 404", str(ctx.exception))
            self.assertIn("API агента", str(ctx.exception))

        with fake_http_server(payload={"detail": "Forbidden"}, status=403) as (port, _state):
            client = AgentApiClient(f"http://127.0.0.1:{port}", "tok", timeout=2.0)
            with self.assertRaises(AgentProtocolError) as ctx:
                client.fetch_state()
            self.assertIn("HTTP 403", str(ctx.exception))
            self.assertIn("Forbidden", str(ctx.exception))

    def test_invalid_json_and_non_object_raise_protocol_error(self):
        with fake_http_server(raw=b"not a json") as (port, _state):
            client = AgentApiClient(f"http://127.0.0.1:{port}", "tok", timeout=2.0)
            with self.assertRaises(AgentProtocolError) as ctx:
                client.fetch_state()
            self.assertIn("JSON", str(ctx.exception))

        with fake_http_server(raw=b"[1, 2, 3]") as (port, _state):
            client = AgentApiClient(f"http://127.0.0.1:{port}", "tok", timeout=2.0)
            with self.assertRaises(AgentProtocolError) as ctx:
                client.fetch_state()
            self.assertIn("JSON-объект", str(ctx.exception))

        with fake_http_server(raw=b"\xff\xfe\x00\x01") as (port, _state):
            client = AgentApiClient(f"http://127.0.0.1:{port}", "tok", timeout=2.0)
            with self.assertRaises(AgentProtocolError) as ctx:
                client.fetch_state()
            self.assertIn("UTF-8", str(ctx.exception))

    def test_connection_refused_raises_network_error(self):
        port = _closed_port()
        client = AgentApiClient(f"http://127.0.0.1:{port}", "secret-token", timeout=1.0)
        with self.assertRaises(AgentNetworkError) as ctx:
            client.fetch_state()
        message = str(ctx.exception)
        self.assertTrue(message.startswith("Нет связи с сервером:"), message)
        self.assertIsInstance(ctx.exception, AgentError)
        self.assertNotIn("secret-token", message)

    def test_timeout_raises_network_error(self):
        with fake_http_server(payload=make_state(), delay=0.6) as (port, _state):
            client = AgentApiClient(f"http://127.0.0.1:{port}", "tok", timeout=0.15)
            started = time.monotonic()
            with self.assertRaises(AgentNetworkError) as ctx:
                client.fetch_state()
            elapsed = time.monotonic() - started
            message = str(ctx.exception)
            self.assertTrue(message.startswith("Нет связи с сервером:"), message)
            self.assertIn("ожидания", message)
            self.assertLess(elapsed, 2.0)

    def test_injected_opener_is_used(self):
        calls = []

        class FakeResponse:
            status = 200

            def read(self):
                return json.dumps(make_state(), ensure_ascii=False).encode("utf-8")

            def close(self):
                calls.append("closed")

        def opener(request, timeout=None):
            calls.append((request.full_url, dict(request.header_items()), timeout))
            return FakeResponse()

        client = AgentApiClient(
            "http://club.local:8000/", "tok-1", timeout=1.5, opener=opener
        )
        data = client.fetch_state(version="1.2.3", locked=False)
        self.assertIs(data["pc_number"], 1)
        url, headers, timeout = calls[0]
        self.assertEqual(timeout, 1.5)
        parts = urlsplit(url)
        self.assertEqual(parts.netloc, "club.local:8000")
        self.assertEqual(parts.path, "/api/agent/state")
        query = parse_qs(parts.query)
        self.assertEqual(query["version"], ["1.2.3"])
        self.assertEqual(query["locked"], ["0"])
        lowered = {key.lower(): value for key, value in headers.items()}
        self.assertEqual(lowered["x-agent-token"], "tok-1")
        self.assertEqual(calls[-1], "closed")

    def test_external_http_error_from_opener(self):
        import urllib.error
        import urllib.request

        def opener(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"detail":"x"}')
            )

        client = AgentApiClient("http://club.local:8000", "tok", timeout=1.0, opener=opener)
        with self.assertRaises(AgentAuthError):
            client.fetch_state()


# ---------------------------------------------------------------------------
# CLI: --version, --once, --headless
# ---------------------------------------------------------------------------


def _cli_env(extra: dict | None = None) -> dict:
    env = {key: value for key, value in os.environ.items() if not key.startswith("CLUB_AGENT_")}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


def run_cli(args, *, timeout: float = 30.0, env: dict | None = None):
    return subprocess.run(
        [sys.executable, str(CLIENT_SCRIPT), *args],
        cwd=str(ROOT),
        env=env if env is not None else _cli_env(),
        capture_output=True,
        timeout=timeout,
    )


def _stdout(result) -> str:
    return result.stdout.decode("utf-8", errors="replace")


def _stderr(result) -> str:
    return result.stderr.decode("utf-8", errors="replace")


ONCE_KEYS = {
    "ok",
    "pc_number",
    "locked",
    "admin_override",
    "session_active",
    "session",
    "error",
}


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = make_temp_dir("club_agent_cli_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write_config(self, server_url: str, **overrides) -> Path:
        data = {
            "server_url": server_url,
            "pc_number": 1,
            "agent_token": "cli-token-abc",
            "admin_pin_sha256": hash_pin("1234"),
            "poll_interval": 2.0,
            "request_timeout": 2.0,
            "log_file": str(self.tmp / "agent.log"),
        }
        data.update(overrides)
        path = self.tmp / "config.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def test_version_without_config(self):
        result = run_cli(["--version"])
        self.assertEqual(result.returncode, 0, _stderr(result))
        self.assertIn(AGENT_VERSION, _stdout(result))
        self.assertIn("client_agent", _stdout(result))

    def test_once_success_inactive_then_active(self):
        with fake_http_server(payload=make_state(session_active=False)) as (port, state):
            config_path = self.write_config(f"http://127.0.0.1:{port}")
            inactive = run_cli(["--config", str(config_path), "--once"])
            self.assertEqual(inactive.returncode, 0, _stderr(inactive))
            payload = json.loads(_stdout(inactive))
            self.assertTrue(ONCE_KEYS.issubset(payload.keys()), payload.keys())
            self.assertIs(payload["ok"], True)
            self.assertEqual(payload["pc_number"], 1)
            self.assertIs(payload["locked"], True)
            self.assertIs(payload["admin_override"], False)
            self.assertIs(payload["session_active"], False)
            self.assertIsNone(payload["session"])
            self.assertIsNone(payload["error"])

            request = state["requests"][0]
            query = parse_qs(urlsplit(request["path"]).query)
            self.assertEqual(query["version"], [AGENT_VERSION])
            self.assertEqual(query["locked"], ["1"])
            self.assertEqual(request["headers"]["x-agent-token"], "cli-token-abc")

            # Активная сессия на сервере -> ПК разблокируется.
            state["payload"] = make_state(session_active=True)
            active = run_cli(["--config", str(config_path), "--once"])
            self.assertEqual(active.returncode, 0, _stderr(active))
            payload_active = json.loads(_stdout(active))
            self.assertIs(payload_active["ok"], True)
            self.assertIs(payload_active["locked"], False)
            self.assertIs(payload_active["session_active"], True)
            self.assertIs(payload_active["admin_override"], False)
            self.assertEqual(payload_active["session"]["client_name"], "Иван Петров")
            self.assertIsNone(payload_active["error"])

            # Лог создан в UTF-8; токена и PIN в нём нет.
            log_text = (self.tmp / "agent.log").read_text(encoding="utf-8")
            self.assertIn("ПК-1", log_text)
            self.assertNotIn("cli-token-abc", log_text)
            self.assertNotIn("1234", log_text)

    def test_once_wrong_token_exit_2(self):
        with fake_http_server(
            payload={"detail": "Неверный или отсутствующий токен агента"}, status=401
        ) as (port, _state):
            config_path = self.write_config(f"http://127.0.0.1:{port}")
            result = run_cli(["--config", str(config_path), "--once"])
            self.assertEqual(result.returncode, 2, _stderr(result))
            payload = json.loads(_stdout(result))
            self.assertTrue(ONCE_KEYS.issubset(payload.keys()))
            self.assertIs(payload["ok"], False)
            self.assertEqual(payload["error"], "Токен агента не принят сервером")
            self.assertIs(payload["locked"], True)
            self.assertIs(payload["admin_override"], False)
            self.assertIsNone(payload["session"])
            self.assertEqual(payload["pc_number"], 1)

    def test_once_server_unreachable_exit_2(self):
        port = _closed_port()
        config_path = self.write_config(f"http://127.0.0.1:{port}")
        result = run_cli(["--config", str(config_path), "--once"])
        self.assertEqual(result.returncode, 2, _stderr(result))
        payload = json.loads(_stdout(result))
        self.assertIs(payload["ok"], False)
        self.assertTrue(payload["error"].startswith("Нет связи с сервером:"), payload["error"])
        self.assertIs(payload["locked"], True)
        self.assertIsNone(payload["session_active"])

    def test_once_pc_number_mismatch_exit_2(self):
        with fake_http_server(payload=make_state(session_active=True, pc_number=5)) as (
            port,
            _state,
        ):
            config_path = self.write_config(f"http://127.0.0.1:{port}", pc_number=1)
            result = run_cli(["--config", str(config_path), "--once"])
            self.assertEqual(result.returncode, 2, _stderr(result))
            payload = json.loads(_stdout(result))
            self.assertIs(payload["ok"], False)
            self.assertIn("не совпадает", payload["error"])
            self.assertIs(payload["locked"], True)
            self.assertIsNone(payload["session_active"])
            self.assertIsNone(payload["session"])

    def test_once_missing_token_exit_2_json_error(self):
        config_path = self.write_config("http://127.0.0.1:1", agent_token="")
        result = run_cli(["--config", str(config_path), "--once"])
        self.assertEqual(result.returncode, 2, _stderr(result))
        payload = json.loads(_stdout(result))
        self.assertTrue(ONCE_KEYS.issubset(payload.keys()))
        self.assertIs(payload["ok"], False)
        self.assertIn("токен", payload["error"])
        self.assertIs(payload["locked"], True)
        self.assertIs(payload["admin_override"], False)

    def test_once_missing_config_file_exit_2_json_error(self):
        result = run_cli(["--config", str(self.tmp / "nope.json"), "--once"])
        self.assertEqual(result.returncode, 2, _stderr(result))
        payload = json.loads(_stdout(result))
        self.assertIs(payload["ok"], False)
        self.assertIn("не найден", payload["error"])

    def test_once_cli_overrides_config(self):
        with fake_http_server(payload=make_state(session_active=False, pc_number=2)) as (
            port,
            state,
        ):
            config_path = self.write_config(
                "http://127.0.0.1:1", pc_number=1, agent_token="file-token"
            )
            result = run_cli(
                [
                    "--config",
                    str(config_path),
                    "--server",
                    f"http://127.0.0.1:{port}/",
                    "--pc",
                    "2",
                    "--token",
                    "override-token",
                    "--once",
                ]
            )
            self.assertEqual(result.returncode, 0, _stderr(result))
            payload = json.loads(_stdout(result))
            self.assertIs(payload["ok"], True)
            self.assertEqual(payload["pc_number"], 2)
            self.assertEqual(state["requests"][0]["headers"]["x-agent-token"], "override-token")

    def test_once_env_overrides_config(self):
        with fake_http_server(payload=make_state(session_active=False, pc_number=4)) as (
            port,
            state,
        ):
            config_path = self.write_config(
                "http://127.0.0.1:1", pc_number=1, agent_token="file-token"
            )
            env = _cli_env(
                {
                    "CLUB_AGENT_SERVER_URL": f"http://127.0.0.1:{port}",
                    "CLUB_AGENT_PC_NUMBER": "4",
                    "CLUB_AGENT_TOKEN": "env-token",
                }
            )
            result = run_cli(["--config", str(config_path), "--once"], env=env)
            self.assertEqual(result.returncode, 0, _stderr(result))
            payload = json.loads(_stdout(result))
            self.assertIs(payload["ok"], True)
            self.assertEqual(payload["pc_number"], 4)
            self.assertEqual(state["requests"][0]["headers"]["x-agent-token"], "env-token")

    def test_once_without_config_uses_cli_and_default_pin(self):
        with fake_http_server(payload=make_state(session_active=False)) as (port, state):
            env = _cli_env()
            result = run_cli(
                [
                    "--server",
                    f"http://127.0.0.1:{port}",
                    "--pc",
                    "1",
                    "--token",
                    "standalone-token",
                    "--once",
                ],
                env=env,
            )
            self.assertEqual(result.returncode, 0, _stderr(result))
            self.assertIs(json.loads(_stdout(result))["ok"], True)
            self.assertEqual(
                state["requests"][0]["headers"]["x-agent-token"], "standalone-token"
            )

    def test_headless_prints_only_state_changes(self):
        sequence = [
            make_state(session_active=False, poll_interval=0.05),
            make_state(session_active=True, poll_interval=0.05),
            make_state(session_active=False, poll_interval=0.05),
        ]
        with fake_http_server(sequence=sequence) as (port, state):
            config_path = self.write_config(
                f"http://127.0.0.1:{port}", poll_interval=0.05, request_timeout=2.0
            )
            result = run_cli(
                [
                    "--config",
                    str(config_path),
                    "--headless",
                    "--poll-interval",
                    "0.05",
                    "--max-polls",
                    "5",
                ],
                timeout=30.0,
            )
            self.assertEqual(result.returncode, 0, _stderr(result))
            output = _stdout(result)
            self.assertIn("Ожидание авторизации", output)
            self.assertIn("Идёт сессия: Иван Петров", output)
            self.assertIn("Сессия завершена — ПК заблокирован", output)
            state_lines = [line for line in output.splitlines() if line.startswith("[")]
            # 4 изменения: ожидание -> сессия -> завершена -> снова ожидание
            # (последний пустой ответ меняет статус с «Сессия завершена» на
            # «Ожидание авторизации», хотя экран уже заблокирован).
            self.assertEqual(len(state_lines), 4, output)
            self.assertIn("Ожидание авторизации", state_lines[0])
            self.assertIn("экран заблокирован", state_lines[0])
            self.assertIn("экран разблокирован", state_lines[1])
            self.assertIn("экран заблокирован", state_lines[2])
            self.assertIn("Сессия завершена — ПК заблокирован", state_lines[2])
            self.assertIn("Ожидание авторизации", state_lines[3])
            self.assertEqual(len(state["requests"]), 5)
            self.assertNotIn("cli-token-abc", output)

            log_text = (self.tmp / "agent.log").read_text(encoding="utf-8")
            self.assertIn("Экран разблокирован", log_text)
            self.assertIn("Экран заблокирован", log_text)
            self.assertIn("Игровая сессия завершена", log_text)
            self.assertNotIn("cli-token-abc", log_text)
            self.assertNotIn("1234", log_text)

    def test_headless_exit_after(self):
        with fake_http_server(payload=make_state(session_active=False, poll_interval=0.05)) as (
            port,
            state,
        ):
            config_path = self.write_config(
                f"http://127.0.0.1:{port}", poll_interval=0.05, request_timeout=2.0
            )
            started = time.monotonic()
            result = run_cli(
                ["--config", str(config_path), "--headless", "--exit-after", "0.35"],
                timeout=20.0,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(result.returncode, 0, _stderr(result))
            self.assertLess(elapsed, 10.0)
            self.assertGreaterEqual(len(state["requests"]), 2)

    def test_headless_error_reported_once(self):
        with fake_http_server(payload={"detail": "bad"}, status=401) as (port, state):
            config_path = self.write_config(
                f"http://127.0.0.1:{port}", poll_interval=0.05, request_timeout=2.0
            )
            result = run_cli(
                [
                    "--config",
                    str(config_path),
                    "--headless",
                    "--max-polls",
                    "3",
                ],
                timeout=20.0,
            )
            self.assertEqual(result.returncode, 0, _stderr(result))
            output = _stdout(result)
            self.assertEqual(output.count("Токен агента не принят сервером"), 1, output)
            self.assertIn("экран заблокирован", output)
            self.assertEqual(len(state["requests"]), 3)

    def test_gui_unavailable_gives_clear_error_and_headless_hint(self):
        cfg = make_config(log_file=None)
        buffer = io.StringIO()
        with mock.patch.object(client_agent, "tk", None), contextlib.redirect_stderr(buffer):
            code = client_agent.run_gui(cfg)
        self.assertEqual(code, 1)
        text = buffer.getvalue()
        self.assertIn("tkinter", text)
        self.assertIn("--headless", text)


# ---------------------------------------------------------------------------
# GUI (tkinter, без глобального захвата)
# ---------------------------------------------------------------------------


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class GuiTests(unittest.TestCase):
    def setUp(self):
        if client_agent.tk is None:
            self.skipTest(f"tkinter недоступен: {client_agent.TK_IMPORT_ERROR}")
        try:
            self.root = client_agent.tk.Tk()
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"Tk недоступен (нет дисплея?): {exc}")
        self.addCleanup(self._destroy_root)
        self.api = FakeApi()
        self.config = make_config(poll_interval=0.05, request_timeout=1.0)
        self.controller = AgentController(self.config, self.api)
        self.logger = logging.getLogger("test_club_agent_gui")
        self.log_handler = _ListHandler()
        self.logger.handlers = [self.log_handler]
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.addCleanup(self._cleanup_logger)

    def _destroy_root(self):
        # Tk-переменные (StringVar и т.п.) из LockScreenApp должны быть
        # собраны в главном потоке, пока жив Tcl-интерпретатор, иначе при
        # полном прогоне unittest (в одном процессе с другими тестами)
        # возможен Tcl_AsyncDelete / "main thread is not in main loop".
        gc.collect()
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass
        self.root = None
        gc.collect()

    def _cleanup_logger(self):
        for handler in list(self.logger.handlers):
            self.logger.removeHandler(handler)
            handler.close()

    def make_app(self):
        app = client_agent.LockScreenApp(
            self.root,
            self.config,
            self.controller,
            self.logger,
            grab=False,  # не перехватываем ввод всей ОС во время тестов
        )
        self.addCleanup(app.stop)
        self.root.update()
        return app

    def _pump_until(self, predicate, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return True
            time.sleep(0.01)
        self.root.update()
        return bool(predicate())

    def test_initial_lock_screen(self):
        app = self.make_app()
        self.assertTrue(app.visible)
        self.assertEqual(self.root.state(), "normal")
        self.assertEqual(app.title_label.cget("text"), "КОМПЬЮТЕРНЫЙ КЛУБ")
        self.assertEqual(app.pc_label.cget("text"), "ПК-1")
        self.assertEqual(app.lock_label.cget("text"), "Компьютер заблокирован")
        self.assertEqual(app.status_label.cget("text"), "Ожидание авторизации")
        self.assertEqual(app.error_label.cget("text"), "")
        self.assertIn("Ctrl+Alt+Shift+U", app.hint_label.cget("text"))
        self.assertIn("разблокировать", app.hint_label.cget("text"))
        self.assertEqual(app.pin_entry.cget("show"), "*")
        self.assertFalse(app.pin_frame.winfo_ismapped())
        self.assertFalse(app.pin_mode)
        self.assertTrue(self.controller.locked)
        # Окно без рамки, поверх всех, на весь экран.
        self.assertTrue(bool(self.root.overrideredirect()))
        self.assertTrue(int(self.root.attributes("-topmost")))
        geometry = self.root.geometry()
        expected_prefix = f"{self.root.winfo_screenwidth()}x{self.root.winfo_screenheight()}+"
        self.assertTrue(geometry.startswith(expected_prefix), geometry)
        self.assertIn("+0+0", geometry)

    def test_screen_hides_during_session_and_returns_after_end(self):
        app = self.make_app()
        self.assertTrue(app.visible)

        # Пустой ответ сервера — экран остаётся заблокированным.
        app._handle_message("data", make_state(session_active=False))
        self.root.update()
        self.assertTrue(app.visible)
        self.assertEqual(self.root.state(), "normal")
        self.assertEqual(app.status_label.cget("text"), "Ожидание авторизации")

        # Активная сессия — окно скрывается (ПК разблокирован).
        app._handle_message("data", make_state(session_active=True))
        self.root.update()
        self.assertFalse(self.controller.locked)
        self.assertFalse(app.visible)
        self.assertEqual(self.root.state(), "withdrawn")

        # Повторный активный ответ — окно остаётся скрытым.
        app._handle_message("data", make_state(session_active=True))
        self.root.update()
        self.assertFalse(app.visible)

        # Сессия завершилась — окно снова показано и перехватывает ввод.
        app._handle_message("data", make_state(session_active=False))
        self.root.update()
        self.assertTrue(self.controller.locked)
        self.assertTrue(app.visible)
        self.assertEqual(self.root.state(), "normal")
        self.assertEqual(app.lock_label.cget("text"), "Компьютер заблокирован")
        self.assertEqual(app.status_label.cget("text"), "Игровой сеанс завершён")
        self.assertTrue(int(self.root.attributes("-topmost")))

        # Следующий пустой ответ — ожидание авторизации.
        app._handle_message("data", make_state(session_active=False))
        self.root.update()
        self.assertEqual(app.status_label.cget("text"), "Ожидание авторизации")
        self.assertTrue(app.visible)

    def test_admin_pin_unlock_flow(self):
        app = self.make_app()
        self.assertEqual(app.open_pin_mode(), "break")
        self.root.update()
        self.assertTrue(app.pin_mode)
        self.assertTrue(app.pin_frame.winfo_ismapped())

        # Неверный PIN: сообщение, поле очищено, экран всё ещё заблокирован.
        app.pin_var.set("0000")
        self.assertEqual(app.submit_pin(), "break")
        self.root.update()
        self.assertEqual(app.pin_error_var.get(), "Неверный PIN")
        self.assertEqual(app.pin_var.get(), "")
        self.assertTrue(self.controller.locked)
        self.assertFalse(self.controller.admin_override)
        self.assertTrue(app.visible)
        self.assertTrue(app.pin_mode)
        self.assertIn("Неверный PIN администратора", self.log_handler.messages)
        self.assertFalse(any("0000" in message for message in self.log_handler.messages))

        # Верный PIN: админ-разблокировка, окно скрыто.
        app.pin_var.set("1234")
        app.submit_pin()
        self.root.update()
        self.assertTrue(self.controller.admin_override)
        self.assertFalse(self.controller.locked)
        self.assertFalse(app.visible)
        self.assertFalse(app.pin_mode)
        self.assertEqual(self.root.state(), "withdrawn")
        self.assertEqual(
            self.controller.snapshot()["status_message"], "Разблокировано администратором"
        )
        self.assertTrue(
            any("разблокировал ПК по PIN" in message for message in self.log_handler.messages)
        )
        self.assertFalse(any("1234" in message for message in self.log_handler.messages))

        # Следующий пустой ответ сервера сохраняет админ-разблокировку.
        app._handle_message("data", make_state(session_active=False))
        self.root.update()
        self.assertFalse(app.visible)
        self.assertTrue(self.controller.admin_override)
        self.assertFalse(self.controller.locked)
        self.assertEqual(self.root.state(), "withdrawn")

    def test_escape_cancels_pin_entry(self):
        app = self.make_app()
        app.open_pin_mode()
        self.root.update()
        app.pin_var.set("12")
        self.assertEqual(app.cancel_pin(), "break")
        self.root.update()
        self.assertFalse(app.pin_mode)
        self.assertFalse(app.pin_frame.winfo_ismapped())
        self.assertEqual(app.pin_var.get(), "")
        self.assertEqual(app.pin_error_var.get(), "")
        self.assertTrue(self.controller.locked)
        self.assertFalse(self.controller.admin_override)
        self.assertTrue(app.visible)

    def test_network_error_is_shown_while_locked(self):
        app = self.make_app()
        app._handle_message("error", "Нет связи с сервером: соединение отклонено")
        self.root.update()
        self.assertTrue(self.controller.locked)
        self.assertTrue(app.visible)
        self.assertIn("Нет связи с сервером", app.error_label.cget("text"))
        self.assertEqual(app.status_label.cget("text"), "Ожидание авторизации")

        # Связь восстановилась — ошибка исчезает.
        app._handle_message("data", make_state(session_active=False))
        self.root.update()
        self.assertEqual(app.error_label.cget("text"), "")
        self.assertIsNone(self.controller.error)

    def test_background_polling_updates_ui(self):
        # Интервал 0.3 с: между опросами UI успевает показать разблокировку,
        # а не применить оба ответа в одном тике.
        self.config.poll_interval = 0.3
        app = self.make_app()
        self.api.push_state(session_active=True, poll_interval=0.3)
        self.api.push_state(session_active=False, poll_interval=0.05)
        app.start()
        self.addCleanup(app.stop)

        self.assertTrue(
            self._pump_until(lambda: self.controller.locked is False),
            "агент не разблокировал экран по активной сессии",
        )
        self.assertFalse(app.visible)
        self.assertEqual(self.root.state(), "withdrawn")

        self.assertTrue(
            self._pump_until(lambda: self.controller.locked is True),
            "агент не заблокировал экран после завершения сессии",
        )
        self.assertTrue(app.visible)
        self.assertEqual(self.root.state(), "normal")
        self.assertEqual(app.status_label.cget("text"), "Игровой сеанс завершён")
        self.assertEqual(self.api.calls[0]["locked"], True)
        self.assertEqual(self.api.calls[1]["locked"], False)
        self.assertIn("Экран разблокирован", self.log_handler.messages)
        self.assertIn("Экран заблокирован", self.log_handler.messages)
        self.assertIn("Игровая сессия завершена", self.log_handler.messages)
        self.assertFalse(
            any("test-token-123" in message for message in self.log_handler.messages)
        )

    def test_background_error_keeps_screen_locked(self):
        app = self.make_app()
        self.api.push_error(AgentAuthError("Токен агента не принят сервером"))
        app.start()
        self.addCleanup(app.stop)
        self.assertTrue(
            self._pump_until(lambda: self.controller.error is not None),
            "ошибка не дошла до контроллера",
        )
        self.root.update()
        self.assertTrue(self.controller.locked)
        self.assertTrue(app.visible)
        self.assertIn("Токен агента не принят сервером", app.error_label.cget("text"))
        self.assertEqual(app.status_label.cget("text"), "Ожидание авторизации")


class WindowsProcessProtectionHelpersTests(unittest.TestCase):
    """Чистые помощники защиты процесса от завершения пользователем (Windows)."""

    def test_parse_admin_identity_by_sid(self):
        user_info = "User Name  SID\nkos-ws2\\ksdr  S-1-5-21-1-2-3-1001"
        group_info = (
            "Group  SID\nBUILTIN\\Administrators  S-1-5-32-544\n"
            "BUILTIN\\Users  S-1-5-32-545"
        )
        sid, is_admin = parse_windows_identity(user_info, group_info)
        self.assertEqual(sid, "S-1-5-21-1-2-3-1001")
        self.assertTrue(is_admin)

    def test_parse_standard_user_identity_without_admin_sid(self):
        user_info = "User Name  SID\nkos-ws2\\user1  S-1-5-21-1-2-3-1005"
        group_info = (
            "Group  SID\nBUILTIN\\Users  S-1-5-32-545\n"
            "NT AUTHORITY\\Authenticated Users  S-1-5-11"
        )
        sid, is_admin = parse_windows_identity(user_info, group_info)
        self.assertEqual(sid, "S-1-5-21-1-2-3-1005")
        self.assertFalse(is_admin)

    def test_parse_identity_handles_empty_output(self):
        self.assertEqual(parse_windows_identity("", ""), (None, False))
        self.assertEqual(parse_windows_identity("no sid here", ""), (None, False))

    def test_standard_user_sddl_denies_terminate_before_allow_owner(self):
        sid = "S-1-5-21-1-2-3-1005"
        sddl = build_process_protection_sddl(sid, False)
        self.assertEqual(
            sddl,
            f"D:(D;;0x0001;;;{sid})(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;OW)",
        )
        # deny-ACE обязан идти до allow-ACE владельца (OW), иначе доступ разрешится.
        self.assertLess(sddl.index("(D;;0x0001"), sddl.index("(A;;GA;;;OW)"))

    def test_admin_owner_sddl_allows_only_system_admin_owner(self):
        sddl = build_process_protection_sddl("S-1-5-21-1-2-3-1001", True)
        self.assertEqual(sddl, "D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;OW)")
        self.assertNotIn("(D;;", sddl)
        # Обычные пользователи (BU/Users) не получают allow на PROCESS_TERMINATE.
        self.assertNotIn(";;;BU)", sddl)


if __name__ == "__main__":
    unittest.main(verbosity=2)
