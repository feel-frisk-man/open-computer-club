"""Интеграционные тесты серверной части агента клиентских ПК (PostgreSQL).

Проверяются токены ПК, GET /api/agent/state, синхронизация состояния сессии,
обновление last_seen_at/agent_version/agent_locked, контекст /pcs и миграция
старой схемы pcs. Используется ТОЛЬКО тестовая БД clubdb_test.

Запуск из корня проекта:
    .venv\\Scripts\\python.exe -m unittest discover -s tests -v
    .venv\\Scripts\\python.exe -m unittest tests.test_agent_api -v

По умолчанию:
    postgresql+psycopg2://club:club123@127.0.0.1:5432/clubdb_test
Другую ТЕСТОВУЮ БД можно задать через TEST_DATABASE_URL (имя обязано
оканчиваться на _test). DATABASE_URL выставляется до импорта app.database,
т.к. читается при импорте модуля. Рабочая БД clubdb тестами не затрагивается.
"""
import base64
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_TEST_DATABASE_URL = (
    "postgresql+psycopg2://club:club123@127.0.0.1:5432/clubdb_test"
)
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
TEST_DB_NAME = urlparse(TEST_DATABASE_URL).path.lstrip("/")
if not TEST_DATABASE_URL.startswith("postgresql"):
    raise RuntimeError(
        f"Ожидается PostgreSQL-URL для тестовой БД, получено: {TEST_DATABASE_URL!r}"
    )
if not TEST_DB_NAME.endswith("_test"):
    raise RuntimeError(
        "Тесты пересоздают таблицы, поэтому БД должна оканчиваться на _test, "
        f"получено: {TEST_DATABASE_URL!r}"
    )

# ВАЖНО: env задаётся ДО импорта app.database / app.main.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "test-admin-pass"
os.environ["SESSION_SECRET"] = "test-session-secret"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import inspect as sa_inspect  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from starlette.requests import Request  # noqa: E402

import app.main as main_module  # noqa: E402
from app.database import Base, SessionLocal, engine, init_db  # noqa: E402
from app.main import (  # noqa: E402
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    app,
    create_admin_session,
)
from app.models import Client, ClientSession, PC  # noqa: E402

AUTH_ERROR = "Неверный или отсутствующий токен агента"
PC_AGENT_COLUMNS = ("agent_token", "last_seen_at", "agent_version", "agent_locked")
AGENT_STATE_KEYS = {
    "pc_id",
    "pc_number",
    "pc_note",
    "is_active",
    "session_active",
    "should_unlock",
    "session",
    "server_time",
    "poll_interval",
}
SESSION_KEYS = {
    "id",
    "client_id",
    "client_name",
    "started_at",
    "note",
    "hourly_rate",
}


def make_request(path: str = "/", query: str = "") -> Request:
    """Минимальный ASGI-запрос для прямого вызова view-функций (проверка контекста)."""
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": query.encode("utf-8"),
            "root_path": "",
            "headers": [
                (b"host", b"testserver"),
                (
                    b"cookie",
                    f"admin_session={create_admin_session()}".encode("ascii"),
                ),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }
    )


class AgentApiTestCase(unittest.TestCase):
    """Базовый класс: TestClient и чистая схема в тестовой БД перед каждым тестом."""

    @classmethod
    def setUpClass(cls):
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        if engine.url.database != TEST_DB_NAME:
            raise RuntimeError(
                "Движок приложения подключён не к тестовой БД: "
                f"{engine.url.database!r} != {TEST_DB_NAME!r}. "
                "Похоже, DATABASE_URL был установлен до импорта тестов."
            )
        cls.client = TestClient(app, follow_redirects=False)
        login_response = cls.client.post(
            "/login",
            data={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        )
        if login_response.status_code != 303:
            raise RuntimeError(
                "Не удалось войти администратором для тестов агента: "
                f"{login_response.status_code} {login_response.text[:200]}"
            )

    def setUp(self):
        # Пересоздаём схему ТОЛЬКО в тестовой БД (проверено в setUpClass).
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)

    # ---------- вспомогательные методы ----------

    @staticmethod
    def _pc_snapshot(pc: PC) -> dict:
        return {
            "id": pc.id,
            "number": pc.number,
            "note": pc.note,
            "price_per_hour": pc.price_per_hour,
            "is_active": pc.is_active,
            "agent_token": pc.agent_token,
            "token": pc.agent_token,  # короткий псевдоним для тестов
            "last_seen_at": pc.last_seen_at,
            "agent_version": pc.agent_version,
            "agent_locked": pc.agent_locked,
        }

    def fetch_pc(self, pc_id: int) -> dict:
        """Актуальный снимок ПК из БД (без «протухших» ORM-атрибутов)."""
        with SessionLocal() as db:
            pc = db.get(PC, pc_id)
            self.assertIsNotNone(pc, f"ПК {pc_id} не найден в БД")
            return self._pc_snapshot(pc)

    def fetch_pc_by_number(self, number: int) -> dict:
        with SessionLocal() as db:
            pc = db.query(PC).filter(PC.number == number).one()
            return self._pc_snapshot(pc)

    def add_client(self, name="Иван Петров", phone="79990000000") -> int:
        response = self.client.post("/clients", data={"name": name, "phone": phone})
        self.assertEqual(
            response.status_code,
            303,
            f"POST /clients: {response.status_code} {response.text[:300]}",
        )
        with SessionLocal() as db:
            client = db.query(Client).order_by(Client.id.desc()).first()
            self.assertIsNotNone(client, "клиент не создан в БД")
            return client.id

    def add_pc(self, number=1, price=500.0, note="i5") -> dict:
        """Создать ПК через POST /pcs и вернуть снимок его полей из БД."""
        response = self.client.post(
            "/pcs",
            data={"number": number, "price_per_hour": price, "note": note},
        )
        self.assertEqual(
            response.status_code,
            303,
            f"POST /pcs: {response.status_code} {response.text[:300]}",
        )
        return self.fetch_pc_by_number(number)

    def get_agent_state(self, token=None, params=None, headers=None):
        """GET /api/agent/state; token=None — заголовок X-Agent-Token не отправлять."""
        request_headers = {}
        if token is not None:
            request_headers["X-Agent-Token"] = token
        if headers:
            request_headers.update(headers)
        return self.client.get(
            "/api/agent/state", params=params or {}, headers=request_headers
        )

    def start_session(self, client_id, pc_id, note="") -> int:
        response = self.client.post(
            "/start", data={"client_id": client_id, "pc_id": pc_id, "note": note}
        )
        self.assertEqual(
            response.status_code,
            303,
            f"POST /start: {response.status_code} {response.text[:300]}",
        )
        with SessionLocal() as db:
            session = (
                db.query(ClientSession)
                .filter(
                    ClientSession.ended_at.is_(None),
                    ClientSession.pc_id == pc_id,
                )
                .order_by(ClientSession.id.desc())
                .first()
            )
            self.assertIsNotNone(session, "активная сессия не создана в БД")
            return session.id

    def end_session(self, session_id) -> None:
        response = self.client.post(f"/sessions/{session_id}/end")
        self.assertEqual(
            response.status_code,
            303,
            f"POST /sessions/{session_id}/end: {response.status_code} {response.text[:300]}",
        )

    # ---------- токены ПК ----------

    def test_post_pc_assigns_unique_agent_tokens(self):
        pc1 = self.add_pc(1, 500, "i5")
        pc2 = self.add_pc(2, 400, "i7")
        pc3 = self.add_pc(3, 300, "старый")

        tokens = [pc["agent_token"] for pc in (pc1, pc2, pc3)]
        for pc, token in zip((pc1, pc2, pc3), tokens):
            self.assertIsInstance(token, str, f"ПК-{pc['number']}: токен не строка")
            self.assertTrue(token.strip(), f"ПК-{pc['number']}: пустой токен")
            self.assertGreaterEqual(len(token), 24, f"ПК-{pc['number']}: токен слишком короткий")
            self.assertLessEqual(len(token), 64, f"ПК-{pc['number']}: токен длиннее колонки")

        # Токены уникальны у разных ПК и реально сохранены в БД.
        self.assertEqual(len(set(tokens)), 3, f"токены ПК не уникальны: {tokens!r}")
        for pc in (pc1, pc2, pc3):
            self.assertEqual(self.fetch_pc(pc["id"])["agent_token"], pc["agent_token"])

        # Каждый ПК авторизуется своим токеном и получает собственные данные.
        for pc in (pc1, pc2, pc3):
            response = self.get_agent_state(pc["agent_token"])
            self.assertEqual(response.status_code, 200, response.text[:300])
            data = response.json()
            self.assertEqual(data["pc_id"], pc["id"])
            self.assertEqual(data["pc_number"], pc["number"])

    def test_agent_token_unique_index_and_multiple_nulls(self):
        inspector = sa_inspect(engine)
        indexes = {index["name"]: index for index in inspector.get_indexes("pcs")}
        self.assertIn(
            "uq_pcs_agent_token",
            indexes,
            "в схеме нет уникального индекса токена uq_pcs_agent_token",
        )
        self.assertTrue(indexes["uq_pcs_agent_token"]["unique"])
        self.assertEqual(indexes["uq_pcs_agent_token"]["column_names"], ["agent_token"])

        # NULL допускается многократно: старые ПК без токена можно вставить.
        with SessionLocal() as db:
            db.add(PC(number=1, price_per_hour=100, note="без токена 1", is_active=True))
            db.add(PC(number=2, price_per_hour=100, note="без токена 2", is_active=True))
            db.add(
                PC(
                    number=3,
                    price_per_hour=100,
                    note="с токеном",
                    is_active=True,
                    agent_token="dup-token",
                )
            )
            db.commit()

        # Дубликат непустого токена нарушает уникальный индекс.
        with SessionLocal() as db:
            db.add(
                PC(
                    number=4,
                    price_per_hour=100,
                    note="дубль токена",
                    is_active=True,
                    agent_token="dup-token",
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

        with SessionLocal() as db:
            pcs = db.query(PC).order_by(PC.number).all()
            self.assertEqual([pc.number for pc in pcs], [1, 2, 3])
            self.assertIsNone(pcs[0].agent_token)
            self.assertIsNone(pcs[1].agent_token)
            self.assertEqual(pcs[2].agent_token, "dup-token")

    def test_ensure_agent_tokens_backfills_and_is_idempotent(self):
        # Старые ПК без токена и один ПК с уже выданным токеном.
        with SessionLocal() as db:
            db.add(PC(number=1, price_per_hour=500, note="старый 1", is_active=True))
            db.add(PC(number=2, price_per_hour=300, note="старый 2", is_active=True))
            db.add(
                PC(
                    number=3,
                    price_per_hour=200,
                    note="с токеном",
                    is_active=True,
                    agent_token="already-set-token",
                )
            )
            db.commit()

        generated = main_module.ensure_agent_tokens()
        self.assertEqual(generated, 2, "токены должны получить ровно два старых ПК")

        with SessionLocal() as db:
            pcs = {pc.number: pc for pc in db.query(PC).order_by(PC.number).all()}
            self.assertIsNotNone(pcs[1].agent_token)
            self.assertIsNotNone(pcs[2].agent_token)
            self.assertNotEqual(
                pcs[1].agent_token, pcs[2].agent_token, "разным ПК выданы одинаковые токены"
            )
            self.assertEqual(
                pcs[3].agent_token,
                "already-set-token",
                "существующий токен не должен перезаписываться",
            )
            tokens = {number: pc.agent_token for number, pc in pcs.items()}

        # Повторный вызов идемпотентен и не меняет уже выданные токены.
        self.assertEqual(main_module.ensure_agent_tokens(), 0)
        for number, token in tokens.items():
            self.assertEqual(self.fetch_pc_by_number(number)["agent_token"], token)

        # Выданные токены сразу работают: каждый указывает на свой ПК.
        for number, token in tokens.items():
            response = self.get_agent_state(token)
            self.assertEqual(response.status_code, 200, f"ПК-{number}: {response.text[:300]}")
            data = response.json()
            self.assertEqual(data["pc_number"], number)
            self.assertEqual(data["pc_id"], self.fetch_pc_by_number(number)["id"])
            self.assertIs(data["session_active"], False)
            self.assertIs(data["should_unlock"], False)
            self.assertIsNone(data["session"])

    # ---------- GET /api/agent/state ----------

    def test_agent_state_requires_valid_token(self):
        pc = self.add_pc(1, 500, "i5")

        # Нет заголовка / пустой / неверный токен -> 401 с точным JSON (НЕ 422).
        bad_cases = [
            ("без заголовков", None, {}),
            ("пустой X-Agent-Token", "", {}),
            ("пробелы в X-Agent-Token", "   ", {}),
            ("неверный токен", "wrong-token", {}),
            ("похожий токен", "x" * 32, {}),
            ("токен с лишним символом", pc["agent_token"] + "x", {}),
            ("чужой Basic", None, {"Authorization": "Basic dXNlcjpwYXNz"}),
            ("пустой Bearer", None, {"Authorization": "Bearer"}),
            ("пробельный Bearer", None, {"Authorization": "Bearer   "}),
            ("другая схема", None, {"Authorization": "Token abc"}),
            ("неверный Bearer", None, {"Authorization": "Bearer wrong-token"}),
        ]
        for label, token, headers in bad_cases:
            response = self.get_agent_state(token, headers=headers)
            self.assertEqual(
                response.status_code,
                401,
                f"{label}: ожидался 401, получено {response.status_code}: {response.text[:300]}",
            )
            self.assertEqual(response.json(), {"detail": AUTH_ERROR}, label)

        # Неизвестные/битые query-параметры не превращают 401 в 422.
        response = self.client.get(
            "/api/agent/state", params={"version": "v1.2.3", "locked": "maybe"}
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": AUTH_ERROR})

        # Неудачная авторизация ничего не пишет в БД: ПК не «засветился» онлайн.
        snapshot = self.fetch_pc(pc["id"])
        self.assertIsNone(snapshot["last_seen_at"])
        self.assertIsNone(snapshot["agent_version"])
        self.assertIsNone(snapshot["agent_locked"])

    def test_agent_state_initial_contract_fields(self):
        pc = self.add_pc(1, 500, "i5")
        before = datetime.now()
        response = self.get_agent_state(pc["agent_token"])
        after = datetime.now()

        self.assertEqual(response.status_code, 200, response.text[:300])
        data = response.json()
        self.assertEqual(set(data.keys()), AGENT_STATE_KEYS)
        self.assertEqual(data["pc_id"], pc["id"])
        self.assertEqual(data["pc_number"], 1)
        self.assertEqual(data["pc_note"], "i5")
        self.assertIs(data["is_active"], True)
        self.assertIs(data["session_active"], False)
        self.assertIs(data["should_unlock"], False)
        self.assertIsNone(data["session"])
        self.assertEqual(data["poll_interval"], 2)

        # server_time — ISO без микросекунд, близко к текущему времени.
        self.assertEqual(len(data["server_time"]), 19, data["server_time"])
        server_time = datetime.fromisoformat(data["server_time"])
        self.assertEqual(server_time.microsecond, 0)
        self.assertLessEqual(before.replace(microsecond=0), server_time)
        self.assertLessEqual(server_time, after)

        # presence обновился, а version/locked до первого отчёта агента — NULL.
        snapshot = self.fetch_pc(pc["id"])
        self.assertIsNotNone(snapshot["last_seen_at"], "last_seen_at не обновлён")
        self.assertGreaterEqual(snapshot["last_seen_at"], before)
        self.assertLessEqual(snapshot["last_seen_at"], after)
        self.assertIsNone(snapshot["agent_version"])
        self.assertIsNone(snapshot["agent_locked"])

        # ПК с пустым примечанием: pc_note — "", а не null.
        pc2 = self.add_pc(2, 300, "")
        data2 = self.get_agent_state(pc2["agent_token"]).json()
        self.assertEqual(data2["pc_note"], "")

        # Старая запись с note IS NULL: pc_note тоже "", а не null.
        with SessionLocal() as db:
            db.add(
                PC(
                    number=3,
                    price_per_hour=100,
                    note=None,
                    is_active=True,
                    agent_token="legacy-null-note-token",
                )
            )
            db.commit()
        data3 = self.get_agent_state("legacy-null-note-token").json()
        self.assertEqual(data3["pc_note"], "")

    def test_agent_state_updates_last_seen_version_and_locked(self):
        pc = self.add_pc(1, 500, "i5")
        token = pc["agent_token"]
        old_seen = datetime.now() - timedelta(hours=1)

        # Имитируем давнее присутствие, чтобы проверить именно обновление.
        with SessionLocal() as db:
            db.get(PC, pc["id"]).last_seen_at = old_seen
            db.commit()

        before = datetime.now()
        response = self.get_agent_state(token, params={"version": "v1.2.3", "locked": "1"})
        self.assertEqual(response.status_code, 200, response.text[:300])
        snapshot = self.fetch_pc(pc["id"])
        self.assertEqual(snapshot["agent_version"], "v1.2.3")
        self.assertIs(snapshot["agent_locked"], True)
        self.assertGreater(snapshot["last_seen_at"], old_seen, "last_seen_at не обновился")
        self.assertGreaterEqual(snapshot["last_seen_at"], before)

        # locked=0 -> False; version обновляется.
        response = self.get_agent_state(token, params={"version": "v1.2.4", "locked": "0"})
        self.assertEqual(response.status_code, 200)
        snapshot = self.fetch_pc(pc["id"])
        self.assertEqual(snapshot["agent_version"], "v1.2.4")
        self.assertIs(snapshot["agent_locked"], False)

        # Все истинные и ложные значения locked (регистр/пробелы не важны).
        for value in ("1", "true", "TRUE", "yes", "on", " true ", "Yes"):
            response = self.get_agent_state(token, params={"locked": value})
            self.assertEqual(response.status_code, 200, f"locked={value!r}")
            self.assertIs(
                self.fetch_pc(pc["id"])["agent_locked"], True, f"locked={value!r} -> True"
            )
        for value in ("0", "false", "FALSE", "no", "off", " false ", "No"):
            response = self.get_agent_state(token, params={"locked": value})
            self.assertEqual(response.status_code, 200, f"locked={value!r}")
            self.assertIs(
                self.fetch_pc(pc["id"])["agent_locked"], False, f"locked={value!r} -> False"
            )

        # Невалидное значение locked игнорируется: состояние не меняется.
        self.assertEqual(self.get_agent_state(token, params={"locked": "1"}).status_code, 200)
        for invalid in ("maybe", "", "2", "да", "null", "truee"):
            response = self.get_agent_state(token, params={"locked": invalid})
            self.assertEqual(response.status_code, 200, f"locked={invalid!r}: {response.text[:200]}")
            self.assertIs(
                self.fetch_pc(pc["id"])["agent_locked"],
                True,
                f"невалидный locked={invalid!r} не должен менять состояние",
            )

        # Пустая версия не затирает ранее сохранённую.
        self.assertEqual(self.get_agent_state(token, params={"version": ""}).status_code, 200)
        self.assertEqual(self.fetch_pc(pc["id"])["agent_version"], "v1.2.4")

        # Слишком длинная версия обрезается до 40 символов (длина колонки).
        long_version = "v" + "9" * 59
        self.assertEqual(
            self.get_agent_state(token, params={"version": long_version}).status_code, 200
        )
        snapshot = self.fetch_pc(pc["id"])
        self.assertEqual(snapshot["agent_version"], long_version[:40])
        self.assertEqual(len(snapshot["agent_version"]), 40)

        # Запрос без version/locked: last_seen_at обновляется, version/locked
        # остаются прежними (агент мог не передать параметры).
        with SessionLocal() as db:
            db.get(PC, pc["id"]).last_seen_at = old_seen
            db.commit()
        response = self.get_agent_state(token)
        self.assertEqual(response.status_code, 200)
        snapshot = self.fetch_pc(pc["id"])
        self.assertGreater(snapshot["last_seen_at"], old_seen)
        self.assertEqual(snapshot["agent_version"], long_version[:40])
        self.assertIs(snapshot["agent_locked"], True)

    def test_agent_state_accepts_authorization_bearer_fallback(self):
        pc = self.add_pc(1, 500, "i5")
        token = pc["agent_token"]

        # X-Agent-Token нет — токен берётся из Authorization: Bearer.
        for auth in (
            f"Bearer {token}",
            f"bearer {token}",
            f"BEARER   {token}  ",
        ):
            response = self.get_agent_state(None, headers={"Authorization": auth})
            self.assertEqual(response.status_code, 200, f"{auth!r}: {response.text[:300]}")
            self.assertEqual(response.json()["pc_id"], pc["id"])
            self.assertIsNotNone(self.fetch_pc(pc["id"])["last_seen_at"])

        # X-Agent-Token имеет приоритет над заголовком Authorization.
        response = self.get_agent_state(
            token, headers={"Authorization": "Bearer wrong-token"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["pc_id"], pc["id"])

        # Невалидный Bearer -> 401.
        response = self.get_agent_state(None, headers={"Authorization": "Bearer wrong-token"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": AUTH_ERROR})

    def test_agent_state_isolated_per_pc(self):
        client_a = self.add_client("Иван Петров", "79990000000")
        client_b = self.add_client("Пётр Сидоров", "79991112233")
        pc1 = self.add_pc(1, 500, "i5")
        pc2 = self.add_pc(2, 300, "i7")

        # Активная сессия только на ПК-1.
        self.start_session(client_a, pc1["id"], "сессия на ПК-1")

        data1 = self.get_agent_state(pc1["token"]).json()
        data2 = self.get_agent_state(pc2["token"]).json()

        self.assertEqual(data1["pc_id"], pc1["id"])
        self.assertEqual(data1["pc_number"], 1)
        self.assertIs(data1["session_active"], True)
        self.assertIs(data1["should_unlock"], True)
        self.assertEqual(data1["session"]["client_name"], "Иван Петров")
        self.assertEqual(data1["session"]["client_id"], client_a)

        # ПК-2 тот же запрос отдаёт свою пустую сессию (чужой клиент не виден).
        self.assertEqual(data2["pc_id"], pc2["id"])
        self.assertEqual(data2["pc_number"], 2)
        self.assertIs(data2["session_active"], False)
        self.assertIs(data2["should_unlock"], False)
        self.assertIsNone(data2["session"])
        self.assertNotEqual(client_a, client_b)

        # presence обновлён у обоих ПК, но данные не перепутаны.
        self.assertIsNotNone(self.fetch_pc(pc1["id"])["last_seen_at"])
        self.assertIsNotNone(self.fetch_pc(pc2["id"])["last_seen_at"])

    def test_agent_state_reflects_session_lifecycle(self):
        client_id = self.add_client("Иван Петров", "79990000000")
        pc = self.add_pc(1, 500, "i5")
        token = pc["agent_token"]

        # 1. До старта сессии: ПК заблокирован, session=null.
        data = self.get_agent_state(token, params={"locked": "1"}).json()
        self.assertIs(data["session_active"], False)
        self.assertIs(data["should_unlock"], False)
        self.assertIsNone(data["session"])
        self.assertIs(self.fetch_pc(pc["id"])["agent_locked"], True)

        # 2. Старт сессии через веб-приложение = авторизация -> разблокировать.
        session_id = self.start_session(client_id, pc["id"], "  игровой сеанс  ")
        with SessionLocal() as db:
            active = db.get(ClientSession, session_id)
            started_at = active.started_at
            self.assertIsNone(active.ended_at)

        data = self.get_agent_state(token, params={"locked": "1", "version": "v1.2.3"}).json()
        self.assertIs(data["session_active"], True)
        self.assertIs(data["should_unlock"], True)
        session = data["session"]
        self.assertIsNotNone(session)
        self.assertEqual(set(session.keys()), SESSION_KEYS)
        self.assertEqual(session["id"], session_id)
        self.assertEqual(session["client_id"], client_id)
        self.assertEqual(session["client_name"], "Иван Петров")
        self.assertEqual(session["started_at"], started_at.isoformat())
        self.assertEqual(session["note"], "игровой сеанс")
        self.assertEqual(session["hourly_rate"], 500.0)

        # В первом запросе агент ещё сообщал locked=1 (экран был заблокирован
        # до применения ответа) — это состояние сохранено.
        snapshot = self.fetch_pc(pc["id"])
        self.assertIs(snapshot["agent_locked"], True)
        self.assertEqual(snapshot["agent_version"], "v1.2.3")

        # Следующий опрос: агент уже разблокировал экран и сообщает locked=0.
        data = self.get_agent_state(token, params={"locked": "0"}).json()
        self.assertIs(data["session_active"], True)
        self.assertIs(data["should_unlock"], True)
        snapshot = self.fetch_pc(pc["id"])
        self.assertIs(snapshot["agent_locked"], False)
        self.assertEqual(snapshot["agent_version"], "v1.2.3")

        # Смена цены ПК во время сессии не меняет снимок ставки в ответе агенту.
        with SessionLocal() as db:
            db.get(PC, pc["id"]).price_per_hour = 1000.0
            db.commit()
        data = self.get_agent_state(token).json()
        self.assertIs(data["should_unlock"], True)
        self.assertEqual(data["session"]["hourly_rate"], 500.0)

        # 3. Завершение сессии = блокировка -> should_unlock=False, session=null.
        self.end_session(session_id)
        data = self.get_agent_state(token, params={"locked": "0"}).json()
        self.assertIs(data["session_active"], False)
        self.assertIs(data["should_unlock"], False)
        self.assertIsNone(data["session"])
        self.assertIs(self.fetch_pc(pc["id"])["agent_locked"], False)
        with SessionLocal() as db:
            finished = db.get(ClientSession, session_id)
            self.assertIsNotNone(finished.ended_at)
            self.assertEqual(finished.hourly_rate, 500.0)
            self.assertEqual(finished.cost, 8.33)

        # 4. Повторный цикл: новая сессия снова разблокирует ПК.
        new_session_id = self.start_session(client_id, pc["id"], "второй сеанс")
        self.assertNotEqual(new_session_id, session_id)
        data = self.get_agent_state(token, params={"locked": "1"}).json()
        self.assertIs(data["session_active"], True)
        self.assertIs(data["should_unlock"], True)
        self.assertEqual(data["session"]["id"], new_session_id)
        self.assertEqual(data["session"]["note"], "второй сеанс")
        # Новая сессия считает по новой цене 1000 ₽/ч.
        self.assertEqual(data["session"]["hourly_rate"], 1000.0)
        self.assertIs(self.fetch_pc(pc["id"])["agent_locked"], True)

        self.end_session(new_session_id)
        data = self.get_agent_state(token, params={"locked": "0"}).json()
        self.assertIs(data["session_active"], False)
        self.assertIs(data["should_unlock"], False)
        self.assertIsNone(data["session"])
        self.assertIs(self.fetch_pc(pc["id"])["agent_locked"], False)

        # 5. Сессия другого клиента на том же ПК тоже разблокирует его.
        other_client = self.add_client("Пётр Сидоров", "79991112233")
        third_session_id = self.start_session(other_client, pc["id"], "третий сеанс")
        data = self.get_agent_state(token).json()
        self.assertIs(data["should_unlock"], True)
        self.assertEqual(data["session"]["id"], third_session_id)
        self.assertEqual(data["session"]["client_id"], other_client)
        self.assertEqual(data["session"]["client_name"], "Пётр Сидоров")
        self.end_session(third_session_id)
        data = self.get_agent_state(token).json()
        self.assertIs(data["should_unlock"], False)
        self.assertIsNone(data["session"])

    def test_agent_state_for_disabled_pc(self):
        pc = self.add_pc(1, 500, "i5")
        token = pc["agent_token"]

        # Выключаем ПК (сессии нет — выключение разрешено).
        response = self.client.post(f"/pcs/{pc['id']}/toggle")
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertIs(self.fetch_pc(pc["id"])["is_active"], False)

        data = self.get_agent_state(token, params={"locked": "1"}).json()
        self.assertEqual(data["pc_id"], pc["id"])
        self.assertIs(data["is_active"], False)
        self.assertIs(data["session_active"], False)
        self.assertIs(data["should_unlock"], False)
        self.assertIsNone(data["session"])
        # presence обновляется и у выключенного ПК (агент жив, просто ПК выключен).
        self.assertIsNotNone(self.fetch_pc(pc["id"])["last_seen_at"])
        self.assertIs(self.fetch_pc(pc["id"])["agent_locked"], True)

    # ---------- GET /pcs: статус агента в контексте ----------

    def test_pcs_page_context_includes_agent_status(self):
        client_id = self.add_client("Иван Петров", "79990000000")
        pc_online = self.add_pc(1, 500, "i5")
        pc_stale = self.add_pc(2, 300, "i7")
        pc_never = self.add_pc(3, 200, "старый")

        # Активная сессия на ПК-1 — проверяем, что busy_pc_ids сохранился.
        self.start_session(client_id, pc_online["id"], "активная")

        # ПК-1 пингует сервер прямо сейчас -> онлайн.
        self.assertEqual(
            self.get_agent_state(
                pc_online["token"], params={"version": "v1.2.3", "locked": "1"}
            ).status_code,
            200,
        )

        # ПК-2 видели 30 секунд назад -> офлайн (порог 15 с).
        with SessionLocal() as db:
            stale_pc = db.get(PC, pc_stale["id"])
            stale_pc.last_seen_at = datetime.now() - timedelta(seconds=30)
            stale_pc.agent_version = "v1.0.0"
            stale_pc.agent_locked = False
            db.commit()

        # ПК-3 не подключался вовсе -> last_seen_at None.

        with SessionLocal() as db:
            response = main_module.pcs_page(make_request("/pcs"), db=db)
            ctx = response.context
            self.assertIn("pcs", ctx)
            self.assertIn("busy_pc_ids", ctx)
            self.assertIn("agent_online_ids", ctx)
            self.assertEqual(ctx["busy_pc_ids"], {pc_online["id"]})
            self.assertEqual(ctx["agent_online_ids"], {pc_online["id"]})
            self.assertEqual(
                {p.id for p in ctx["pcs"]},
                {pc_online["id"], pc_stale["id"], pc_never["id"]},
            )

            by_id = {p.id: p for p in ctx["pcs"]}
            online = by_id[pc_online["id"]]
            self.assertEqual(online.agent_token, pc_online["token"])
            self.assertIs(online.agent_locked, True)
            self.assertEqual(online.agent_version, "v1.2.3")
            self.assertIsNotNone(online.last_seen_at)

            stale = by_id[pc_stale["id"]]
            self.assertEqual(stale.agent_token, pc_stale["token"])
            self.assertIs(stale.agent_locked, False)
            self.assertEqual(stale.agent_version, "v1.0.0")
            self.assertIsNotNone(stale.last_seen_at)

            never = by_id[pc_never["id"]]
            self.assertEqual(never.agent_token, pc_never["token"])
            self.assertIsNone(never.last_seen_at)
            self.assertIsNone(never.agent_version)
            self.assertIsNone(never.agent_locked)

            # Порог онлайна: 14 секунд — ещё онлайн, 16 секунд — уже офлайн.
            stale_pc = db.get(PC, pc_stale["id"])
            stale_pc.last_seen_at = datetime.now() - timedelta(seconds=14)
            db.commit()
            ctx2 = main_module.pcs_page(make_request("/pcs"), db=db).context
            self.assertEqual(
                ctx2["agent_online_ids"],
                {pc_online["id"], pc_stale["id"]},
                "ПК с last_seen_at 14 секунд назад должен считаться онлайн",
            )
            stale_pc.last_seen_at = datetime.now() - timedelta(seconds=16)
            db.commit()
            ctx3 = main_module.pcs_page(make_request("/pcs"), db=db).context
            self.assertEqual(
                ctx3["agent_online_ids"],
                {pc_online["id"]},
                "ПК с last_seen_at 16 секунд назад должен считаться офлайн",
            )

        # HTML страницы /pcs: видны токены и статус агента; старые данные ПК на месте.
        page = self.client.get("/pcs")
        self.assertEqual(page.status_code, 200, page.text[:500])
        self.assertIn("500", page.text)
        self.assertIn("i5", page.text)
        self.assertIn(pc_online["token"], page.text, "токен ПК-1 не отображён на /pcs")
        self.assertIn(pc_stale["token"], page.text, "токен ПК-2 не отображён на /pcs")
        self.assertIn(pc_never["token"], page.text, "токен ПК-3 не отображён на /pcs")
        # ПК-1 онлайн и сообщил locked=1; ПК-2 последний раз был 16+ с назад; ПК-3 не подключался.
        self.assertIn("онлайн", page.text)
        self.assertIn("экран заблокирован", page.text)
        self.assertIn("офлайн", page.text)
        self.assertIn("не подключён", page.text)

    # ---------- миграция старой схемы ----------

    def test_legacy_pcs_schema_migration_adds_agent_fields(self):
        # Имитируем старую БД: в pcs нет колонок агента и уникального индекса.
        with engine.begin() as connection:
            connection.execute(text("DROP INDEX IF EXISTS uq_pcs_agent_token"))
            for column in PC_AGENT_COLUMNS:
                connection.execute(text(f"ALTER TABLE pcs DROP COLUMN {column}"))
            connection.execute(
                text(
                    "INSERT INTO pcs (number, note, price_per_hour, is_active) "
                    "VALUES (7, 'старый ПК', 500, TRUE)"
                )
            )

        before_columns = {c["name"] for c in sa_inspect(engine).get_columns("pcs")}
        for column in PC_AGENT_COLUMNS:
            self.assertNotIn(column, before_columns, f"{column} не удалось удалить из pcs")
        before_indexes = {i["name"] for i in sa_inspect(engine).get_indexes("pcs")}
        self.assertNotIn("uq_pcs_agent_token", before_indexes)

        # Миграция должна досоздать колонки и индекс, не потеряв старую запись.
        init_db()

        after_columns = {c["name"] for c in sa_inspect(engine).get_columns("pcs")}
        for column in PC_AGENT_COLUMNS:
            self.assertIn(column, after_columns, f"миграция не добавила pcs.{column}")
        after_indexes = {i["name"]: i for i in sa_inspect(engine).get_indexes("pcs")}
        self.assertIn(
            "uq_pcs_agent_token",
            after_indexes,
            "миграция не создала уникальный индекс uq_pcs_agent_token",
        )
        self.assertTrue(after_indexes["uq_pcs_agent_token"]["unique"])
        self.assertEqual(after_indexes["uq_pcs_agent_token"]["column_names"], ["agent_token"])

        with SessionLocal() as db:
            legacy = db.query(PC).filter(PC.number == 7).one()
            self.assertEqual(legacy.note, "старый ПК")
            self.assertEqual(legacy.price_per_hour, 500.0)
            self.assertIs(legacy.is_active, True)
            self.assertIsNone(legacy.agent_token)
            self.assertIsNone(legacy.last_seen_at)
            self.assertIsNone(legacy.agent_version)
            self.assertIsNone(legacy.agent_locked)

        # Повторный вызов миграции идемпотентен.
        init_db()
        init_db()

        # ensure_agent_tokens выдаёт токен старому ПК, и агент может им пользоваться.
        generated = main_module.ensure_agent_tokens()
        self.assertEqual(generated, 1, "токен должен получить ровно один старый ПК")
        with SessionLocal() as db:
            legacy = db.query(PC).filter(PC.number == 7).one()
            token = legacy.agent_token
            self.assertIsInstance(token, str)
            self.assertTrue(token.strip())

        response = self.get_agent_state(token)
        self.assertEqual(response.status_code, 200, response.text[:300])
        data = response.json()
        self.assertEqual(data["pc_number"], 7)
        self.assertEqual(data["pc_note"], "старый ПК")
        self.assertIs(data["is_active"], True)
        self.assertIs(data["session_active"], False)
        self.assertIs(data["should_unlock"], False)
        self.assertIsNone(data["session"])

        # Уникальность токена работает и после миграции старой схемы.
        with SessionLocal() as db:
            db.add(
                PC(
                    number=8,
                    price_per_hour=100,
                    note="",
                    is_active=True,
                    agent_token=token,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

    # ---------- список ПК для интерактивного установщика ----------

    def test_agent_pcs_endpoint_lists_tokens_and_live_statuses(self):
        pc1 = self.add_pc(1, 500, "i5")
        pc2 = self.add_pc(2, 400, "i7")

        response = self.client.get("/api/agent/pcs")
        self.assertEqual(response.status_code, 200, response.text[:300])
        data = response.json()
        self.assertIn("pcs", data)
        self.assertIn("server_time", data)
        items = data["pcs"]
        self.assertEqual([p["pc_number"] for p in items], [1, 2])
        for item, pc in zip(items, (pc1, pc2)):
            self.assertEqual(item["pc_id"], pc["id"])
            self.assertEqual(item["note"], pc["note"])
            self.assertEqual(item["agent_token"], pc["agent_token"])
            self.assertTrue(str(item["agent_token"]).isascii())
            self.assertIs(item["is_active"], True)
            self.assertIs(item["is_busy"], False)
            self.assertIs(item["session_active"], False)
            self.assertIs(item["online"], False)
            self.assertIsNone(item["agent_locked"])
            self.assertIsNone(item["last_seen_at"])

        # Сессия на ПК-1 + агент ПК-1 вышел на связь.
        client_id = self.add_client()
        self.start_session(client_id, pc1["id"], "мастер")
        state_response = self.get_agent_state(
            pc1["agent_token"], params={"version": "1.2.3", "locked": "1"}
        )
        self.assertEqual(state_response.status_code, 200, state_response.text[:300])

        items = self.client.get("/api/agent/pcs").json()["pcs"]
        first, second = items
        self.assertEqual(first["pc_number"], 1)
        self.assertIs(first["online"], True)
        self.assertIs(first["agent_locked"], True)
        self.assertEqual(first["agent_version"], "1.2.3")
        self.assertIsInstance(first["last_seen_at"], str)
        self.assertIs(first["session_active"], True)
        self.assertIs(first["is_busy"], True)
        self.assertEqual(second["pc_number"], 2)
        self.assertIs(second["online"], False)
        self.assertIs(second["session_active"], False)

    def test_agent_pcs_endpoint_backfills_missing_token(self):
        with SessionLocal() as db:
            pc = PC(number=5, price_per_hour=100, note="", is_active=True)
            db.add(pc)
            db.commit()
            self.assertIsNone(pc.agent_token)
            pc_id = pc.id

        items = self.client.get("/api/agent/pcs").json()["pcs"]
        item = next(p for p in items if p["pc_id"] == pc_id)
        self.assertEqual(item["pc_number"], 5)
        token = item["agent_token"]
        self.assertIsInstance(token, str)
        self.assertTrue(token.strip())
        self.assertTrue(token.isascii())
        self.assertEqual(self.fetch_pc(pc_id)["agent_token"], token)
        self.assertEqual(self.get_agent_state(token).status_code, 200)

    def test_agent_pcs_requires_admin_session_or_basic(self):
        pc = self.add_pc(1, 500, "i5")
        anon = TestClient(app, follow_redirects=False)

        # Без входа (ни cookie, ни Basic) список ПК с токенами недоступен.
        response = anon.get("/api/agent/pcs")
        self.assertEqual(response.status_code, 401)
        self.assertIn(
            "Basic",
            response.headers.get("www-authenticate", ""),
            "должен предлагаться HTTP Basic для установщика",
        )

        # Неверный Basic — 401.
        bad = base64.b64encode(b"admin:wrong-password").decode("ascii")
        response = anon.get(
            "/api/agent/pcs", headers={"Authorization": f"Basic {bad}"}
        )
        self.assertEqual(response.status_code, 401)

        # Верный Basic (как у мастера установки) — 200, токен на месте.
        good = base64.b64encode(
            f"{ADMIN_USERNAME}:{ADMIN_PASSWORD}".encode("utf-8")
        ).decode("ascii")
        response = anon.get(
            "/api/agent/pcs", headers={"Authorization": f"Basic {good}"}
        )
        self.assertEqual(response.status_code, 200, response.text[:300])
        items = response.json()["pcs"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["agent_token"], pc["agent_token"])

        # Сессия браузера (cookie) тоже подходит; /api/agent/state по-прежнему
        # работает по токену ПК без входа администратора.
        self.assertEqual(self.client.get("/api/agent/pcs").status_code, 200)
        state = anon.get(
            "/api/agent/state",
            headers={"X-Agent-Token": pc["agent_token"]},
        )
        self.assertEqual(state.status_code, 200, state.text[:300])

    def test_prepaid_session_auto_ends_when_agent_polls(self):
        pc = self.add_pc(1, 500, "i5")
        client_id = self.add_client()
        response = self.client.post(
            "/start",
            data={
                "client_id": client_id,
                "pc_id": pc["id"],
                "prepaid_minutes": "15",
            },
        )
        self.assertEqual(response.status_code, 303, response.text[:300])
        with SessionLocal() as db:
            session = (
                db.query(ClientSession)
                .filter(ClientSession.ended_at.is_(None))
                .one()
            )
            session_id = session.id
            planned_end = datetime.now() - timedelta(seconds=2)
            session.planned_end_at = planned_end
            session.started_at = planned_end - timedelta(minutes=15)
            db.commit()

        # Агент опрашивает состояние: просроченная предоплата закрывается,
        # экран должен быть заблокирован (should_unlock=False).
        state = self.get_agent_state(
            pc["agent_token"], params={"version": "1.0.0", "locked": "0"}
        )
        self.assertEqual(state.status_code, 200, state.text[:300])
        payload = state.json()
        self.assertIs(payload["session_active"], False)
        self.assertIs(payload["should_unlock"], False)
        self.assertIsNone(payload["session"])

        with SessionLocal() as db:
            session = db.get(ClientSession, session_id)
            self.assertIsNotNone(session.ended_at)
            self.assertEqual(session.ended_at, planned_end)
            self.assertEqual(session.cost, 125.0)
            self.assertEqual(session.prepaid_cost, 125.0)
            pc_row = db.get(PC, pc["id"])
            self.assertEqual(pc_row.last_seen_at is not None, True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
