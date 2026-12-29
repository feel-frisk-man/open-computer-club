"""Интеграционные тесты бэкенда против PostgreSQL (тестовая БД clubdb_test).

Запуск из корня проекта:
    .venv\\Scripts\\python.exe -m unittest discover -s tests -v

По умолчанию используется:
    postgresql+psycopg2://club:club123@127.0.0.1:5432/clubdb_test
Другую ТЕСТОВУЮ БД можно задать через TEST_DATABASE_URL (имя обязано
оканчиваться на _test). DATABASE_URL выставляется до импорта app.database,
т.к. читается при импорте модуля. Рабочая БД clubdb тестами не затрагивается:
таблицы пересоздаются только в тестовой БД.
"""
import os
import re
import sys
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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
from starlette.requests import Request  # noqa: E402

import app.main as main_module  # noqa: E402
from app.database import Base, SessionLocal, engine, init_db  # noqa: E402
from app.main import (  # noqa: E402
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    app,
    compute_cost,
    create_admin_session,
)
from app.models import Client, ClientSession, PC  # noqa: E402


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


class PostgresTestCase(unittest.TestCase):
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
        # follow_redirects=False — чтобы проверять Location (?ok=/?err=).
        cls.client = TestClient(app, follow_redirects=False)
        cls.client_follow = TestClient(app, follow_redirects=True)
        login_response = cls.client.post(
            "/login",
            data={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        )
        if login_response.status_code != 303:
            raise RuntimeError(
                "Не удалось войти администратором для тестов: "
                f"{login_response.status_code} {login_response.text[:200]}"
            )
        login_follow = cls.client_follow.post(
            "/login",
            data={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        )
        if login_follow.status_code != 200:
            raise RuntimeError(
                "Не удалось войти администратором (follow) для тестов: "
                f"{login_follow.status_code} {login_follow.text[:200]}"
            )

    def setUp(self):
        # Пересоздаём схему ТОЛЬКО в тестовой БД (проверено в setUpClass).
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)

    # ---------- вспомогательные методы ----------

    def assertRedirect(self, response, expected_path, key=None, contains=None):
        """Проверить 303-редирект и (опционально) флеш-параметр ok/err."""
        self.assertEqual(
            response.status_code,
            303,
            f"ожидался 303, получено {response.status_code}: {response.text[:300]}",
        )
        location = response.headers.get("location")
        self.assertIsNotNone(location, "нет заголовка Location")
        parsed = urlparse(location)
        self.assertEqual(parsed.path, expected_path, f"неожиданный путь редиректа: {location}")
        query = parse_qs(parsed.query)
        if key is not None:
            self.assertIn(key, query, f"в Location нет параметра {key}: {location}")
            self.assertTrue(query[key] and query[key][0], f"параметр {key} пуст: {location}")
            if contains is not None:
                self.assertTrue(
                    any(contains.lower() in value.lower() for value in query[key]),
                    f"{contains!r} не найден в {key}={query[key]!r}",
                )
        return query

    def add_client(self, name="Иван Петров", phone="79990000000") -> int:
        response = self.client.post("/clients", data={"name": name, "phone": phone})
        self.assertRedirect(response, "/clients", "ok")
        with SessionLocal() as db:
            client = db.query(Client).order_by(Client.id.desc()).first()
            self.assertIsNotNone(client, "клиент не создан в БД")
            return client.id

    def add_pc(self, number=1, price=500.0, note="i5") -> int:
        response = self.client.post(
            "/pcs",
            data={"number": number, "price_per_hour": price, "note": note},
        )
        self.assertRedirect(response, "/pcs", "ok")
        with SessionLocal() as db:
            pc = db.query(PC).order_by(PC.id.desc()).first()
            self.assertIsNotNone(pc, "ПК не создан в БД")
            return pc.id

    def start_session(self, client_id, pc_id, note="") -> int:
        response = self.client.post(
            "/start", data={"client_id": client_id, "pc_id": pc_id, "note": note}
        )
        self.assertRedirect(response, "/", "ok")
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
        self.assertRedirect(response, "/", "ok")

    # ---------- тесты ----------

    def test_health_endpoint(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_schema_created_with_hourly_rate_column(self):
        inspector = sa_inspect(engine)
        tables = set(inspector.get_table_names())
        self.assertTrue({"clients", "pcs", "sessions"}.issubset(tables), tables)
        columns = {column["name"] for column in inspector.get_columns("sessions")}
        self.assertIn("hourly_rate", columns)
        for column in ("prepaid_minutes", "planned_end_at", "prepaid_cost"):
            self.assertIn(column, columns, f"нет колонки sessions.{column}")

    def test_legacy_schema_migration_adds_hourly_rate(self):
        # Имитируем старую БД: колонки hourly_rate и индекса ещё нет.
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE sessions DROP COLUMN hourly_rate"))
            connection.execute(text("DROP INDEX uq_sessions_active_pc"))
        columns = {c["name"] for c in sa_inspect(engine).get_columns("sessions")}
        self.assertNotIn("hourly_rate", columns)

        init_db()  # должен досоздать колонку и индекс в существующей таблице

        columns = {c["name"] for c in sa_inspect(engine).get_columns("sessions")}
        self.assertIn("hourly_rate", columns)
        indexes = {i["name"] for i in sa_inspect(engine).get_indexes("sessions")}
        self.assertIn("uq_sessions_active_pc", indexes)

    def test_db_index_prevents_two_active_sessions_on_same_pc(self):
        from sqlalchemy.exc import IntegrityError

        client1 = self.add_client("Иван Петров")
        client2 = self.add_client("Пётр Сидоров")
        pc_id = self.add_pc(1, 500, "i5")
        self.start_session(client1, pc_id)

        # Прямая вставка второй активной сессии на тот же ПК нарушает индекс.
        with SessionLocal() as db:
            db.add(
                ClientSession(
                    client_id=client2,
                    pc_id=pc_id,
                    started_at=datetime.now(),
                    hourly_rate=500.0,
                )
            )
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()
        with SessionLocal() as db:
            active = db.query(ClientSession).filter(ClientSession.ended_at.is_(None)).all()
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0].client_id, client1)

    def test_full_lifecycle_create_start_end_report_delete(self):
        client_id = self.add_client("Иван Петров", "79990000000")
        pc_id = self.add_pc(1, 500, "i5")

        # Старт сессии: проверяем запись в PostgreSQL и снимок ставки.
        response = self.client.post(
            "/start",
            data={"client_id": client_id, "pc_id": pc_id, "note": "  тест  "},
        )
        self.assertRedirect(response, "/", "ok")
        with SessionLocal() as db:
            sessions = db.query(ClientSession).all()
            self.assertEqual(len(sessions), 1)
            session = sessions[0]
            session_id = session.id
            self.assertEqual(session.client_id, client_id)
            self.assertEqual(session.pc_id, pc_id)
            self.assertEqual(session.note, "тест")
            self.assertIsNone(session.ended_at)
            self.assertEqual(session.hourly_rate, 500.0)
            self.assertTrue(db.get(PC, pc_id).is_active)
            self.assertEqual(
                db.query(ClientSession).filter(ClientSession.ended_at.is_(None)).count(),
                1,
            )

        # Страницы рендерятся, дашборд показывает клиента и занятый ПК.
        for path in ("/", "/clients", "/pcs", "/report"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200, f"GET {path}: {page.status_code}")
        dashboard = self.client.get("/")
        self.assertIn("Иван Петров", dashboard.text)
        self.assertIn("ПК-1", dashboard.text)

        # Завершение сессии: 1 минута при 500 ₽/ч = 8.33.
        response = self.client.post(f"/sessions/{session_id}/end")
        query = self.assertRedirect(response, "/", "ok")
        self.assertTrue(any("8.33" in value for value in query["ok"]), query["ok"])
        with SessionLocal() as db:
            session = db.get(ClientSession, session_id)
            self.assertIsNotNone(session.ended_at)
            elapsed = (session.ended_at - session.started_at).total_seconds()
            self.assertLess(elapsed, 60, f"тест шёл слишком долго: {elapsed:.1f} с")
            expected = round(max(int(elapsed // 60), 1) / 60 * 500, 2)
            self.assertEqual(expected, 8.33)
            self.assertEqual(session.hourly_rate, 500.0, "снимок ставки изменён")
            self.assertEqual(session.cost, expected)
            self.assertEqual(session.cost, 8.33)

        # Отчёт содержит клиента и стоимость сессии.
        report = self.client.get("/report", params={"days": 7})
        self.assertEqual(report.status_code, 200)
        self.assertIn("Иван Петров", report.text)
        self.assertTrue(
            "8.33" in report.text or "8,33" in report.text,
            "стоимость 8.33 не отображена в отчёте",
        )

        # Удаление клиента после завершения сессии: удаляются и его сессии.
        response = self.client.post(f"/clients/{client_id}/delete")
        self.assertRedirect(response, "/clients", "ok")
        with SessionLocal() as db:
            self.assertIsNone(db.get(Client, client_id))
            self.assertEqual(db.query(ClientSession).count(), 0)
        clients_page = self.client.get("/clients")
        self.assertEqual(clients_page.status_code, 200)
        self.assertNotIn("Иван Петров", clients_page.text)

    def test_template_context_contract_and_busy_stats(self):
        client1 = self.add_client("Иван Петров", "79990000000")
        client2 = self.add_client("Пётр Сидоров", "79991112233")
        pc1 = self.add_pc(1, 500, "i5")
        pc2 = self.add_pc(2, 300, "i7")
        pc3 = self.add_pc(3, 200, "старый")

        # Выключенный ПК не входит в total/free/busy.
        self.assertRedirect(self.client.post(f"/pcs/{pc3}/toggle"), "/pcs", "ok")
        with SessionLocal() as db:
            self.assertFalse(db.get(PC, pc3).is_active)

        # Активная сессия client1 на pc1.
        active_session_id = self.start_session(client1, pc1, "активная")

        # Завершённая сегодня сессия client2 на pc2: 5 минут * 300 ₽/ч = 25.00.
        today = datetime.now().date()
        ended_at = datetime.combine(today, time(12, 0))
        started_at = ended_at - timedelta(minutes=5)
        with SessionLocal() as db:
            done = ClientSession(
                client_id=client2,
                pc_id=pc2,
                started_at=started_at,
                ended_at=ended_at,
                cost=compute_cost(300, started_at, ended_at),
                note="завершённая",
                hourly_rate=300.0,
            )
            db.add(done)
            db.commit()
            done_id = done.id
        self.assertEqual(compute_cost(300, started_at, ended_at), 25.0)

        with SessionLocal() as db:
            # --- index ---
            index_response = main_module.index(make_request("/"), db=db)
            ctx = index_response.context
            for key in (
                "active",
                "now",
                "today_total",
                "today_sessions",
                "free_pcs",
                "busy_pcs",
                "total_pcs",
                "clients",
                "pcs",
                "busy_pc_ids",
            ):
                self.assertIn(key, ctx, f"index: в контексте нет {key}")
            self.assertEqual(ctx["free_pcs"], 1, "свободен только активный ПК-2")
            self.assertEqual(ctx["busy_pcs"], 1, "занят только активный ПК-1")
            self.assertEqual(ctx["total_pcs"], 2, "выключенный ПК-3 не считается")
            self.assertEqual(ctx["busy_pc_ids"], {pc1})
            self.assertEqual([s.id for s in ctx["active"]], [active_session_id])
            self.assertEqual(ctx["today_total"], 25.0)
            self.assertEqual(ctx["today_sessions"], 1)
            self.assertEqual({c.id for c in ctx["clients"]}, {client1, client2})
            self.assertEqual({p.id for p in ctx["pcs"]}, {pc1, pc2, pc3})

            # --- clients ---
            clients_response = main_module.clients_page(make_request("/clients"), db=db)
            cctx = clients_response.context
            self.assertIn("clients", cctx)
            self.assertIn("active_client_ids", cctx)
            self.assertEqual(cctx["active_client_ids"], {client1})
            self.assertEqual({c.id for c in cctx["clients"]}, {client1, client2})

            # --- pcs ---
            pcs_response = main_module.pcs_page(make_request("/pcs"), db=db)
            pctx = pcs_response.context
            self.assertIn("pcs", pctx)
            self.assertIn("busy_pc_ids", pctx)
            self.assertEqual(pctx["busy_pc_ids"], {pc1})
            self.assertEqual({p.id for p in pctx["pcs"]}, {pc1, pc2, pc3})

            # --- report ---
            report_response = main_module.report(
                make_request("/report", "days=7"), days=7, db=db
            )
            rctx = report_response.context
            for key in (
                "days",
                "calendar",
                "period_total",
                "top",
                "recent",
                "period_sessions",
            ):
                self.assertIn(key, rctx, f"report: в контексте нет {key}")
            self.assertEqual(rctx["days"], 7)
            self.assertEqual(len(rctx["calendar"]), 7)
            self.assertEqual(rctx["calendar"][-1][0], today)
            self.assertEqual(rctx["calendar"][-1][1], 1)
            self.assertEqual(rctx["calendar"][-1][2], 25.0)
            self.assertEqual(rctx["period_total"], 25.0)
            self.assertEqual(rctx["period_sessions"], 1)
            self.assertEqual(
                [(c.name, spent) for c, spent in rctx["top"]],
                [("Пётр Сидоров", 25.0)],
            )
            self.assertEqual([s.id for s in rctx["recent"]], [done_id])
            self.assertEqual(rctx["recent"][0].cost, 25.0)

    def test_double_start_forbidden_and_pc_busy(self):
        client1 = self.add_client("Иван Петров")
        client2 = self.add_client("Пётр Сидоров")
        pc1 = self.add_pc(1, 500, "i5")
        session_id = self.start_session(client1, pc1, "первая")

        # Повторный старт на занятом ПК запрещён.
        response = self.client.post(
            "/start", data={"client_id": client2, "pc_id": pc1, "note": "вторая"}
        )
        query = self.assertRedirect(response, "/", "err", contains="занят")
        self.assertTrue(query["err"])
        with SessionLocal() as db:
            active = db.query(ClientSession).filter(ClientSession.ended_at.is_(None)).all()
            self.assertEqual(len(active), 1, "должна остаться ровно одна активная сессия")
            self.assertEqual(active[0].id, session_id)
            self.assertEqual(active[0].client_id, client1)

        # Несуществующие клиент/ПК и некорректные id.
        for payload in (
            {"client_id": 99999, "pc_id": pc1},
            {"client_id": client1, "pc_id": 99999},
            {"client_id": "abc", "pc_id": pc1},
            {"client_id": client1, "pc_id": "abc"},
            {"client_id": "", "pc_id": ""},
        ):
            response = self.client.post("/start", data=payload)
            self.assertRedirect(response, "/", "err")
        with SessionLocal() as db:
            self.assertEqual(
                db.query(ClientSession).filter(ClientSession.ended_at.is_(None)).count(),
                1,
            )

        # Завершаем первую — ПК освобождается, второй клиент может начать.
        self.end_session(session_id)
        second_id = self.start_session(client2, pc1, "вторая")
        self.assertNotEqual(second_id, session_id)
        with SessionLocal() as db:
            active = db.query(ClientSession).filter(ClientSession.ended_at.is_(None)).all()
            self.assertEqual([s.id for s in active], [second_id])
            self.assertEqual(active[0].client_id, client2)

        # Завершаем вторую и запускаем третью (освобождение ПК работает повторно).
        self.end_session(second_id)
        third_id = self.start_session(client1, pc1, "третья")
        with SessionLocal() as db:
            self.assertEqual(
                db.query(ClientSession).filter(ClientSession.ended_at.is_(None)).count(),
                1,
            )
            self.assertEqual(db.get(ClientSession, third_id).client_id, client1)

        # Повторное завершение уже завершённой сессии идемпотентно.
        with SessionLocal() as db:
            completed = db.get(ClientSession, second_id)
            ended_before = completed.ended_at
            cost_before = completed.cost
        self.assertIsNotNone(ended_before)
        self.assertRedirect(self.client.post(f"/sessions/{second_id}/end"), "/", "ok")
        with SessionLocal() as db:
            completed = db.get(ClientSession, second_id)
            self.assertEqual(completed.ended_at, ended_before)
            self.assertEqual(completed.cost, cost_before)

        # Несуществующая сессия.
        self.assertRedirect(self.client.post("/sessions/999999/end"), "/", "err")

        # Выключенный ПК нельзя занять.
        pc2 = self.add_pc(2, 300, "i7")
        self.assertRedirect(self.client.post(f"/pcs/{pc2}/toggle"), "/pcs", "ok")
        response = self.client.post("/start", data={"client_id": client1, "pc_id": pc2})
        self.assertRedirect(response, "/", "err", contains="выключен")
        with SessionLocal() as db:
            self.assertFalse(db.get(PC, pc2).is_active)
            self.assertEqual(
                db.query(ClientSession).filter(ClientSession.pc_id == pc2).count(), 0
            )

        # Включаем обратно — старт снова возможен.
        self.assertRedirect(self.client.post(f"/pcs/{pc2}/toggle"), "/pcs", "ok")
        fourth_id = self.start_session(client2, pc2, "четвёртая")
        with SessionLocal() as db:
            self.assertEqual(db.get(ClientSession, fourth_id).hourly_rate, 300.0)
            self.assertEqual(
                db.query(ClientSession).filter(ClientSession.ended_at.is_(None)).count(),
                2,
            )

    def test_delete_pc_rules_and_pcs_page_button(self):
        client1 = self.add_client("Иван Петров")
        client2 = self.add_client("Пётр Сидоров")
        pc1 = self.add_pc(1, 500, "i5")
        pc2 = self.add_pc(2, 300, "i7")

        # На /pcs есть кнопка/форма удаления для каждого ПК и подтверждение.
        page = self.client.get("/pcs")
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'action="/pcs/{pc1}/delete"', page.text)
        self.assertIn(f'action="/pcs/{pc2}/delete"', page.text)
        self.assertIn("Удалить ПК-1 и все его сессии?", page.text)

        # Активная сессия на ПК-1: удалить нельзя, ПК и сессия остаются.
        sid = self.start_session(client1, pc1, "активная")
        response = self.client.post(f"/pcs/{pc1}/delete")
        query = self.assertRedirect(response, "/pcs", "err", contains="активная")
        self.assertIn("Нельзя удалить ПК-1", query["err"][0])
        with SessionLocal() as db:
            self.assertIsNotNone(db.get(PC, pc1))
            session = db.get(ClientSession, sid)
            self.assertIsNotNone(session)
            self.assertIsNone(session.ended_at)

        # У занятого ПК кнопка удаления disabled.
        page = self.client.get("/pcs")
        self.assertRegex(
            page.text,
            rf'(?s)action="/pcs/{pc1}/delete".*?<button[^>]*disabled',
        )

        # ПК-2 без сессий удаляется сразу.
        response = self.client.post(f"/pcs/{pc2}/delete")
        self.assertRedirect(response, "/pcs", "ok")
        with SessionLocal() as db:
            self.assertIsNone(db.get(PC, pc2))
        self.assertNotIn(f'action="/pcs/{pc2}/delete"', self.client.get("/pcs").text)

        # Завершаем сессию ПК-1: теперь ПК удаляется вместе с завершённой сессией,
        # клиент и чужие ПК/сессии остаются нетронутыми.
        self.end_session(sid)
        other_pc = self.add_pc(3, 400, "остаётся")
        other_sid = self.start_session(client2, other_pc, "другая")
        response = self.client.post(f"/pcs/{pc1}/delete")
        self.assertRedirect(response, "/pcs", "ok", contains="удал")
        with SessionLocal() as db:
            self.assertIsNone(db.get(PC, pc1))
            self.assertEqual(
                db.query(ClientSession).filter(ClientSession.pc_id == pc1).count(),
                0,
            )
            self.assertIsNotNone(db.get(Client, client1))
            self.assertIsNotNone(db.get(PC, other_pc))
            other_session = db.get(ClientSession, other_sid)
            self.assertIsNotNone(other_session)
            self.assertIsNone(other_session.ended_at)
        page = self.client.get("/pcs")
        self.assertNotIn(f'action="/pcs/{pc1}/delete"', page.text)
        self.assertIn(f'action="/pcs/{other_pc}/delete"', page.text)

    def test_delete_client_with_active_session_forbidden(self):
        client1 = self.add_client("Иван Петров")
        client2 = self.add_client("Пётр Сидоров")
        pc1 = self.add_pc(1, 500, "i5")
        pc2 = self.add_pc(2, 300, "i7")
        session_id = self.start_session(client1, pc1, "активная")

        # Нельзя удалить клиента с активной сессией.
        response = self.client.post(f"/clients/{client1}/delete")
        query = self.assertRedirect(response, "/clients", "err", contains="активная")
        self.assertTrue(query["err"])
        with SessionLocal() as db:
            self.assertIsNotNone(db.get(Client, client1))
            session = db.get(ClientSession, session_id)
            self.assertIsNotNone(session)
            self.assertIsNone(session.ended_at)
        page = self.client.get("/clients")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Иван Петров", page.text)

        # Завершаем сессию.
        self.end_session(session_id)

        # ПК с завершённой сессией удалить можно — сессии удаляются вместе с ПК.
        response = self.client.post(f"/pcs/{pc1}/delete")
        self.assertRedirect(response, "/pcs", "ok", contains="удал")
        with SessionLocal() as db:
            self.assertIsNone(db.get(PC, pc1))
            self.assertEqual(
                db.query(ClientSession).filter(ClientSession.pc_id == pc1).count(),
                0,
            )
            self.assertIsNotNone(db.get(Client, client1))
        # ПК без сессий — можно; несуществующий — err.
        response = self.client.post(f"/pcs/{pc2}/delete")
        self.assertRedirect(response, "/pcs", "ok")
        with SessionLocal() as db:
            self.assertIsNone(db.get(PC, pc2))
        self.assertRedirect(self.client.post("/pcs/999999/delete"), "/pcs", "err")

        # После завершения сессии удаление клиента разрешено: удаляются и его сессии.
        response = self.client.post(f"/clients/{client1}/delete")
        self.assertRedirect(response, "/clients", "ok")
        with SessionLocal() as db:
            self.assertIsNone(db.get(Client, client1))
            self.assertEqual(
                db.query(ClientSession).filter(ClientSession.client_id == client1).count(),
                0,
            )
            self.assertIsNotNone(db.get(Client, client2), "чужой клиент не должен пострадать")
        page = self.client.get("/clients")
        self.assertNotIn("Иван Петров", page.text)
        self.assertIn("Пётр Сидоров", page.text)

        # Несуществующий клиент.
        self.assertRedirect(self.client.post("/clients/999999/delete"), "/clients", "err")

    def test_toggle_pc_rules(self):
        client_id = self.add_client()
        pc_id = self.add_pc(1, 500, "i5")
        session_id = self.start_session(client_id, pc_id)

        # Нельзя выключить ПК с активной сессией.
        response = self.client.post(f"/pcs/{pc_id}/toggle")
        query = self.assertRedirect(response, "/pcs", "err", contains="сессия")
        self.assertTrue(query["err"])
        with SessionLocal() as db:
            self.assertTrue(db.get(PC, pc_id).is_active, "ПК не должен был выключиться")

        # После завершения сессии — можно выключить.
        self.end_session(session_id)
        response = self.client.post(f"/pcs/{pc_id}/toggle")
        self.assertRedirect(response, "/pcs", "ok")
        with SessionLocal() as db:
            self.assertFalse(db.get(PC, pc_id).is_active)

        # И включить обратно.
        response = self.client.post(f"/pcs/{pc_id}/toggle")
        self.assertRedirect(response, "/pcs", "ok")
        with SessionLocal() as db:
            self.assertTrue(db.get(PC, pc_id).is_active)

        # Несуществующий ПК.
        self.assertRedirect(self.client.post("/pcs/999999/toggle"), "/pcs", "err")

    def test_hourly_rate_snapshot_survives_pc_price_change(self):
        client_id = self.add_client()
        pc_id = self.add_pc(1, 500, "i5")
        first_id = self.start_session(client_id, pc_id, "по старой цене")

        # Меняем цену ПК уже после старта сессии.
        with SessionLocal() as db:
            db.get(PC, pc_id).price_per_hour = 1000.0
            db.commit()

        # Сессия должна считаться по снимку 500 ₽/ч, а не по новой цене 1000 ₽/ч.
        response = self.client.post(f"/sessions/{first_id}/end")
        query = self.assertRedirect(response, "/", "ok")
        self.assertTrue(any("8.33" in value for value in query["ok"]), query["ok"])
        with SessionLocal() as db:
            first = db.get(ClientSession, first_id)
            self.assertEqual(first.hourly_rate, 500.0, "снимок ставки должен остаться 500")
            self.assertEqual(
                first.cost,
                8.33,
                "расчёт должен идти по снимку 500 ₽/ч, а не по новой цене 1000 ₽/ч",
            )
            self.assertEqual(db.get(PC, pc_id).price_per_hour, 1000.0)

        # Новая сессия после смены цены использует новую цену: 1 минута * 1000 ₽/ч = 16.67.
        second_id = self.start_session(client_id, pc_id, "по новой цене")
        with SessionLocal() as db:
            self.assertEqual(db.get(ClientSession, second_id).hourly_rate, 1000.0)
        response = self.client.post(f"/sessions/{second_id}/end")
        query = self.assertRedirect(response, "/", "ok")
        self.assertTrue(any("16.67" in value for value in query["ok"]), query["ok"])
        with SessionLocal() as db:
            second = db.get(ClientSession, second_id)
            self.assertEqual(second.hourly_rate, 1000.0)
            self.assertEqual(second.cost, 16.67)

    def test_legacy_session_without_snapshot_uses_pc_price(self):
        client_id = self.add_client()
        pc_id = self.add_pc(1, 400, "i5")
        started_at = datetime.now() - timedelta(minutes=2, seconds=5)

        # Старая запись: hourly_rate IS NULL, стоимость ещё не рассчитана.
        with SessionLocal() as db:
            legacy = ClientSession(
                client_id=client_id,
                pc_id=pc_id,
                started_at=started_at,
                ended_at=None,
                cost=None,
                note="старая запись",
                hourly_rate=None,
            )
            db.add(legacy)
            db.commit()
            legacy_id = legacy.id

        # Завершение: fallback на текущую цену ПК (400 ₽/ч), 2 минуты = 13.33.
        response = self.client.post(f"/sessions/{legacy_id}/end")
        query = self.assertRedirect(response, "/", "ok")
        self.assertTrue(any("13.33" in value for value in query["ok"]), query["ok"])
        with SessionLocal() as db:
            legacy = db.get(ClientSession, legacy_id)
            self.assertIsNotNone(legacy.ended_at)
            self.assertIsNone(legacy.hourly_rate, "старая запись не должна получать снимок задним числом")
            elapsed = (legacy.ended_at - legacy.started_at).total_seconds()
            self.assertGreaterEqual(elapsed, 120)
            self.assertLess(elapsed, 180, "тест шёл слишком долго")
            expected = round(2 / 60 * 400, 2)
            self.assertEqual(expected, 13.33)
            self.assertEqual(legacy.cost, expected)

    def test_report_aggregation_periods(self):
        client_a = self.add_client("Иван Петров", "79990000000")
        client_b = self.add_client("Пётр Сидоров", "79991112233")
        pc_a = self.add_pc(1, 500, "i5")
        pc_b = self.add_pc(2, 300, "i7")

        today = datetime.now().date()
        noon_today = datetime.combine(today, time(12, 0))

        def add_finished(client_id, pc_id, rate, minutes, days_ago, note) -> int:
            ended_at = noon_today - timedelta(days=days_ago)
            started_at = ended_at - timedelta(minutes=minutes)
            with SessionLocal() as db:
                session = ClientSession(
                    client_id=client_id,
                    pc_id=pc_id,
                    started_at=started_at,
                    ended_at=ended_at,
                    cost=compute_cost(rate, started_at, ended_at),
                    note=note,
                    hourly_rate=rate,
                )
                db.add(session)
                db.commit()
                db.refresh(session)
                return session.id

        s_today = add_finished(client_a, pc_a, 500, 10, 0, "сегодня")  # 83.33
        s_yesterday = add_finished(client_b, pc_b, 300, 20, 1, "вчера")  # 100.00
        s_3days = add_finished(client_a, pc_a, 500, 30, 3, "3 дня назад")  # 250.00
        s_10days = add_finished(client_a, pc_a, 500, 60, 10, "10 дней назад")  # 500.00

        with SessionLocal() as db:
            self.assertEqual(db.get(ClientSession, s_today).cost, 83.33)
            self.assertEqual(db.get(ClientSession, s_yesterday).cost, 100.0)
            self.assertEqual(db.get(ClientSession, s_3days).cost, 250.0)
            self.assertEqual(db.get(ClientSession, s_10days).cost, 500.0)

            # Период 7 дней: сегодня, вчера, 3 дня назад (10-дневная — вне периода).
            ctx7 = main_module.report(
                make_request("/report", "days=7"), days=7, db=db
            ).context
            self.assertEqual(ctx7["days"], 7)
            self.assertEqual(len(ctx7["calendar"]), 7)
            self.assertEqual(sum(int(s) for _, s, _ in ctx7["calendar"]), 3)
            self.assertEqual(ctx7["period_sessions"], 3)
            self.assertEqual(ctx7["period_total"], 433.33)
            self.assertEqual(ctx7["calendar"][-1][0], today)
            self.assertEqual(ctx7["calendar"][-1][1:], (1, 83.33))
            self.assertEqual(ctx7["calendar"][-2][1:], (1, 100.0))
            self.assertEqual(ctx7["calendar"][-4][1:], (1, 250.0))
            self.assertEqual(ctx7["calendar"][0][1:], (0, 0.0))
            self.assertEqual(
                [(c.name, spent) for c, spent in ctx7["top"]],
                [("Иван Петров", 333.33), ("Пётр Сидоров", 100.0)],
            )
            self.assertEqual(
                [s.id for s in ctx7["recent"]], [s_today, s_yesterday, s_3days]
            )

            # Период 14 дней: добавляется сессия 10-дневной давности.
            ctx14 = main_module.report(
                make_request("/report", "days=14"), days=14, db=db
            ).context
            self.assertEqual(ctx14["days"], 14)
            self.assertEqual(len(ctx14["calendar"]), 14)
            self.assertEqual(ctx14["period_sessions"], 4)
            self.assertEqual(ctx14["period_total"], 933.33)
            self.assertEqual(
                [(c.name, spent) for c, spent in ctx14["top"]],
                [("Иван Петров", 833.33), ("Пётр Сидоров", 100.0)],
            )
            self.assertEqual(
                [s.id for s in ctx14["recent"]],
                [s_today, s_yesterday, s_3days, s_10days],
            )

        # HTML отчёта за 7 дней: клиенты и итог периода отображаются.
        page7 = self.client.get("/report", params={"days": 7})
        self.assertEqual(page7.status_code, 200)
        self.assertIn("Иван Петров", page7.text)
        self.assertIn("Пётр Сидоров", page7.text)
        self.assertTrue(
            "433.33" in page7.text or "433,33" in page7.text,
            "итог за период 433.33 не отображён в отчёте",
        )
        # Валидация параметра days (Query ge=1, le=90).
        self.assertEqual(self.client.get("/report", params={"days": 0}).status_code, 422)
        self.assertEqual(self.client.get("/report", params={"days": 91}).status_code, 422)

    def test_clients_validation(self):
        # Пустое имя / только пробелы / отсутствует поле — ошибка через ?err=.
        for payload in ({"name": "", "phone": ""}, {"name": "   ", "phone": "123"}, {}):
            response = self.client.post("/clients", data=payload)
            self.assertRedirect(response, "/clients", "err")
        with SessionLocal() as db:
            self.assertEqual(db.query(Client).count(), 0)

        # Валидное имя с пробелами по краям — обрезается.
        response = self.client.post(
            "/clients", data={"name": "  Анна Смирнова  ", "phone": " 79998887766 "}
        )
        self.assertRedirect(response, "/clients", "ok")
        with SessionLocal() as db:
            client = db.query(Client).one()
            self.assertEqual(client.name, "Анна Смирнова")
            self.assertEqual(client.phone, "79998887766")

        # Слишком длинное имя.
        response = self.client.post(
            "/clients", data={"name": "Я" * 121, "phone": ""}
        )
        self.assertRedirect(response, "/clients", "err")
        with SessionLocal() as db:
            self.assertEqual(db.query(Client).count(), 1)

    def test_pcs_validation(self):
        invalid_payloads = [
            {"number": "0", "price_per_hour": "500", "note": ""},
            {"number": "-1", "price_per_hour": "500", "note": ""},
            {"number": "abc", "price_per_hour": "500", "note": ""},
            {"number": "", "price_per_hour": "500", "note": ""},
            {"number": "1", "price_per_hour": "-1", "note": ""},
            {"number": "1", "price_per_hour": "abc", "note": ""},
            {"number": "1", "price_per_hour": "nan", "note": ""},
            {"number": "1", "price_per_hour": "inf", "note": ""},
            {},
        ]
        for payload in invalid_payloads:
            response = self.client.post("/pcs", data=payload)
            self.assertRedirect(response, "/pcs", "err")
        with SessionLocal() as db:
            self.assertEqual(db.query(PC).count(), 0)

        # Валидный ПК с нулевой ценой (price >= 0 допустим).
        response = self.client.post(
            "/pcs",
            data={"number": "1", "price_per_hour": "0", "note": "  бесплатный  "},
        )
        self.assertRedirect(response, "/pcs", "ok")

        # Дубликат номера.
        response = self.client.post(
            "/pcs", data={"number": "1", "price_per_hour": "500", "note": "дубль"}
        )
        self.assertRedirect(response, "/pcs", "err", contains="уже существует")

        # Второй ПК с дробной ценой.
        response = self.client.post(
            "/pcs", data={"number": "2", "price_per_hour": "350.5", "note": "i7"}
        )
        self.assertRedirect(response, "/pcs", "ok")

        with SessionLocal() as db:
            pcs = db.query(PC).order_by(PC.number).all()
            self.assertEqual(
                [
                    (pc.number, pc.price_per_hour, pc.note, pc.is_active)
                    for pc in pcs
                ],
                [
                    (1, 0.0, "бесплатный", True),
                    (2, 350.5, "i7", True),
                ],
            )

    # ---------- авторизация администратора ----------

    def test_public_home_shows_only_active_pc_statuses(self):
        client_id = self.add_client("Секретный Клиент", "79991112233")
        pc1 = self.add_pc(1, 500, "VIP-заметка")
        pc2 = self.add_pc(2, 300, "заметка-2")
        pc3 = self.add_pc(3, 200, "заметка-3")
        self.start_session(client_id, pc2, "активная")
        self.assertRedirect(self.client.post(f"/pcs/{pc3}/toggle"), "/pcs", "ok")
        with SessionLocal() as db:
            token = db.get(PC, pc1).agent_token
        self.assertTrue(token)

        anon = TestClient(app, follow_redirects=False)
        page = anon.get("/")
        self.assertEqual(page.status_code, 200, page.text[:500])
        html = page.text
        for fragment in (
            "Свободно ПК",
            "Занято ПК",
            "Активные ПК",
            "ПК-1",
            "ПК-2",
            "свободен",
            "занят",
            "Вход",
        ):
            self.assertIn(fragment, html)
        for label, number in (("Свободно ПК", 1), ("Занято ПК", 1), ("Активные ПК", 2)):
            self.assertRegex(
                html,
                rf"{label}</div>\s*<div class=\"stat-num\">{number}</div>",
                f"неверный счётчик {label}",
            )

        # Публично не показываются клиенты, выручка, цены, примечания, токены,
        # кнопки управления и выключенный ПК-3.
        for hidden in (
            "Секретный Клиент",
            "79991112233",
            "Выручка",
            "VIP-заметка",
            "заметка-2",
            "заметка-3",
            "₽",
            token,
            "ПК-3",
            "выключен",
            "Добавить",
            "Завершить",
            "Клиенты",
            "Отчёт",
        ):
            self.assertNotIn(hidden, html, f"публичная страница не должна содержать {hidden!r}")

    def test_admin_routes_require_login_and_protect_posts(self):
        client_id = self.add_client("Иван Петров")
        pc_id = self.add_pc(1, 500, "i5")
        session_id = self.start_session(client_id, pc_id, "активная")
        anon = TestClient(app, follow_redirects=False)

        # GET админ-страниц без входа → /login?err=...&next=<исходный путь>.
        for path, expected_next in (
            ("/clients", "/clients"),
            ("/pcs", "/pcs"),
            ("/report", "/report"),
            ("/report?days=7", "/report?days=7"),
        ):
            response = anon.get(path)
            query = self.assertRedirect(response, "/login", "err", contains="Требуется вход")
            self.assertEqual(query.get("next"), [expected_next])
            login_page = TestClient(app, follow_redirects=True).get(response.headers["location"])
            self.assertIn("Вход для администратора", login_page.text)

        # POST без входа ничего не меняет и тоже ведёт на вход.
        posts = (
            ("/clients", {"name": "Аноним", "phone": ""}),
            ("/pcs", {"number": "99", "price_per_hour": "100", "note": "аноним"}),
            ("/start", {"client_id": client_id, "pc_id": pc_id, "note": "аноним"}),
            (f"/pcs/{pc_id}/toggle", {}),
            (f"/pcs/{pc_id}/delete", {}),
            (f"/sessions/{session_id}/end", {}),
            (f"/clients/{client_id}/delete", {}),
        )
        for path, payload in posts:
            response = anon.post(path, data=payload)
            query = self.assertRedirect(response, "/login", "err", contains="Требуется вход")
            self.assertEqual(query.get("next"), ["/"], f"POST {path}: next должен вести на /")

        with SessionLocal() as db:
            clients = db.query(Client).all()
            pcs = db.query(PC).all()
            sessions = db.query(ClientSession).all()
            self.assertEqual([c.name for c in clients], ["Иван Петров"])
            self.assertEqual([(p.number, p.is_active) for p in pcs], [(1, True)])
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0].id, session_id)
            self.assertIsNone(sessions[0].ended_at)

        # Страница входа доступна анониму и не содержит админ-данных.
        login_page = anon.get("/login", params={"next": "/pcs"})
        self.assertEqual(login_page.status_code, 200)
        for fragment in (
            'action="/login"',
            'name="username"',
            'name="password"',
            'name="next"',
            'value="/pcs"',
            "Вход для администратора",
            "Статус ПК",
        ):
            self.assertIn(fragment, login_page.text)
        self.assertNotIn("Выручка сегодня", login_page.text)
        self.assertNotIn("Добавить клиента", login_page.text)

    def test_admin_login_session_and_logout(self):
        anon = TestClient(app, follow_redirects=False)

        # Неверный пароль: ошибка, cookie не выдаётся, next сохраняется.
        wrong = anon.post(
            "/login",
            data={"username": ADMIN_USERNAME, "password": "wrong", "next": "/pcs"},
        )
        query = self.assertRedirect(wrong, "/login", "err", contains="Неверный логин или пароль")
        self.assertEqual(query.get("next"), ["/pcs"])
        self.assertIsNone(anon.cookies.get("admin_session"))
        self.assertRedirect(anon.get("/clients"), "/login", "err")

        # Верный пароль: cookie сессии и возврат на next.
        good = anon.post(
            "/login",
            data={
                "username": ADMIN_USERNAME,
                "password": ADMIN_PASSWORD,
                "next": "/pcs",
            },
        )
        self.assertRedirect(good, "/pcs", "ok")
        cookie_value = anon.cookies.get("admin_session")
        self.assertTrue(cookie_value)
        set_cookie = good.headers.get("set-cookie", "").lower()
        self.assertIn("httponly", set_cookie)
        self.assertIn("samesite=lax", set_cookie)
        self.assertIn("path=/", set_cookie)
        self.assertIn("max-age=", set_cookie)

        # Админ-страницы доступны, дашборд полный, в навигации — «Выйти».
        for path in ("/", "/clients", "/pcs", "/report"):
            response = anon.get(path)
            self.assertEqual(response.status_code, 200, f"{path}: {response.text[:300]}")
        dashboard = anon.get("/").text
        for fragment in (
            "Выручка сегодня",
            "Новая сессия",
            "Клиенты",
            "Компьютеры",
            "Отчёт",
            "Администратор: admin",
            "Выйти",
        ):
            self.assertIn(fragment, dashboard)
        self.assertNotIn("Вход для администратора", dashboard)

        # Уже вошедшего /login возвращает на next.
        self.assertRedirect(anon.get("/login", params={"next": "/clients"}), "/clients")

        # Подделанная cookie не принимается.
        tampered = TestClient(app, follow_redirects=False)
        tampered.cookies.set("admin_session", cookie_value + "tamper")
        self.assertRedirect(tampered.get("/clients"), "/login", "err")

        # Выход: cookie удалена, снова публичная страница и закрытые админ-страницы.
        logout = anon.post("/logout")
        self.assertRedirect(logout, "/", "ok")
        self.assertIsNone(anon.cookies.get("admin_session"))
        self.assertRedirect(anon.get("/clients"), "/login", "err")
        public = anon.get("/")
        self.assertEqual(public.status_code, 200)
        self.assertIn("Вход", public.text)
        self.assertNotIn("Выручка сегодня", public.text)

    def test_login_safe_next_against_open_redirect(self):
        anon = TestClient(app, follow_redirects=False)
        for bad_next in (
            "//evil.example",
            "https://evil.example/path",
            "/\\evil.example",
            "javascript:alert(1)",
            "/login?next=/pcs",
        ):
            response = anon.post(
                "/login",
                data={
                    "username": ADMIN_USERNAME,
                    "password": ADMIN_PASSWORD,
                    "next": bad_next,
                },
            )
            self.assertRedirect(response, "/", "ok")
            anon.cookies.clear()

        # Локальный next с query сохраняется (например, период отчёта).
        response = anon.post(
            "/login",
            data={
                "username": ADMIN_USERNAME,
                "password": ADMIN_PASSWORD,
                "next": "/report?days=14",
            },
        )
        query = self.assertRedirect(response, "/report", "ok")
        self.assertEqual(query.get("days"), ["14"])

    # ---------- предоплаченные сессии и авто-завершение ----------

    def test_prepaid_session_validation_and_start_fields(self):
        client_id = self.add_client("Иван Петров")
        pc_id = self.add_pc(1, 500, "i5")

        # Некорректное оплаченное время — ошибка, сессия не создаётся.
        for bad in ("0", "-5", "abc", "1.5", "10081"):
            response = self.client.post(
                "/start",
                data={"client_id": client_id, "pc_id": pc_id, "prepaid_minutes": bad},
            )
            self.assertRedirect(response, "/", "err", contains="Оплаченное время")
        with SessionLocal() as db:
            self.assertEqual(db.query(ClientSession).count(), 0)

        # Предоплата 90 минут при 500 ₽/ч: стоимость 750 ₽, окончание +90 мин.
        response = self.client.post(
            "/start",
            data={
                "client_id": client_id,
                "pc_id": pc_id,
                "note": "на 90 минут",
                "prepaid_minutes": "90",
            },
        )
        query = self.assertRedirect(response, "/", "ok", contains="Оплачено 90 мин")
        self.assertIn("750.00", query["ok"][0])
        with SessionLocal() as db:
            session = db.query(ClientSession).one()
            self.assertEqual(session.prepaid_minutes, 90)
            self.assertEqual(session.prepaid_cost, 750.0)
            self.assertIsNone(session.cost, "итоговая стоимость появится при завершении")
            self.assertIsNotNone(session.planned_end_at)
            self.assertEqual(
                session.planned_end_at - session.started_at,
                timedelta(minutes=90),
            )
            self.assertEqual(session.hourly_rate, 500.0)

        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        for fragment in ("предоплата 90 мин", "750.00", "Оплачено, мин", "осталось"):
            self.assertIn(fragment, dashboard.text)
        self.assertNotIn("≈ ₽", dashboard.text, "для предоплаты не должно быть оценки")

    def test_prepaid_session_auto_ends_on_expiry(self):
        client_id = self.add_client("Иван Петров")
        pc_id = self.add_pc(1, 600, "i5")
        response = self.client.post(
            "/start",
            data={"client_id": client_id, "pc_id": pc_id, "prepaid_minutes": "30"},
        )
        self.assertRedirect(response, "/", "ok", contains="Оплачено 30 мин")
        with SessionLocal() as db:
            session = db.query(ClientSession).one()
            session_id = session.id
            token = db.get(PC, pc_id).agent_token
            self.assertEqual(session.prepaid_cost, 300.0)
            # Имитируем, что 30 оплаченных минут истекли 5 секунд назад.
            planned_end = datetime.now() - timedelta(seconds=5)
            session.planned_end_at = planned_end
            session.started_at = planned_end - timedelta(minutes=30)
            db.commit()

        # Любой HTTP-запрос (здесь — дашборд) запускает middleware авто-завершения.
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertNotIn("Завершить", dashboard.text, "сессия должна была завершиться сама")
        self.assertIn("300.00", dashboard.text, "выручка за сегодня должна учесть предоплату")

        with SessionLocal() as db:
            session = db.get(ClientSession, session_id)
            self.assertIsNotNone(session.ended_at, "сессия не завершена автоматически")
            self.assertEqual(session.ended_at, planned_end)
            self.assertEqual(session.cost, 300.0)
            self.assertEqual(session.prepaid_cost, 300.0)

        # Повторный вызов идемпотентен.
        self.assertEqual(main_module.end_expired_sessions(), 0)
        with SessionLocal() as db:
            session = db.get(ClientSession, session_id)
            self.assertEqual(session.ended_at, planned_end)
            self.assertEqual(session.cost, 300.0)

        # Агент после авто-завершения получает should_unlock=False.
        state = self.client.get(
            "/api/agent/state",
            headers={"X-Agent-Token": token},
        )
        self.assertEqual(state.status_code, 200, state.text[:300])
        payload = state.json()
        self.assertIs(payload["session_active"], False)
        self.assertIs(payload["should_unlock"], False)
        self.assertIsNone(payload["session"])

        # Публичный экран: ПК снова свободен.
        anon = TestClient(app, follow_redirects=False)
        public = anon.get("/")
        self.assertEqual(public.status_code, 200)
        for fragment in ("ПК-1", "свободен"):
            self.assertIn(fragment, public.text)
        self.assertNotIn("занят", public.text)
        self.assertRegex(
            public.text,
            r"Свободно ПК</div>\s*<div class=\"stat-num\">1</div>",
        )
        self.assertRegex(
            public.text,
            r"Занято ПК</div>\s*<div class=\"stat-num\">0</div>",
        )

        # Отчёт: завершённая предоплаченная сессия с оплаченной стоимостью.
        report = self.client.get("/report", params={"days": 7})
        self.assertEqual(report.status_code, 200)
        self.assertIn("300.00", report.text)
        self.assertIn("предоплата 30 мин", report.text)

    def test_prepaid_session_manual_early_end_keeps_prepaid_cost(self):
        client_id = self.add_client("Иван Петров")
        pc_id = self.add_pc(1, 300, "i5")
        response = self.client.post(
            "/start",
            data={"client_id": client_id, "pc_id": pc_id, "prepaid_minutes": "120"},
        )
        self.assertRedirect(response, "/", "ok", contains="Оплачено 120 мин")
        with SessionLocal() as db:
            session = db.query(ClientSession).one()
            session_id = session.id
            planned_end = session.planned_end_at
            self.assertEqual(session.prepaid_cost, 600.0)

        response = self.client.post(f"/sessions/{session_id}/end")
        query = self.assertRedirect(response, "/", "ok", contains="досрочно")
        self.assertIn("600.00", query["ok"][0])
        self.assertIn("оплачено 120 мин", query["ok"][0])
        with SessionLocal() as db:
            session = db.get(ClientSession, session_id)
            self.assertIsNotNone(session.ended_at)
            self.assertLess(session.ended_at, planned_end, "досрочное окончание — по факту")
            self.assertEqual(session.cost, 600.0, "предоплата не пересчитывается")
            self.assertEqual(session.prepaid_cost, 600.0)
            self.assertEqual(session.prepaid_minutes, 120)

        # Повторное завершение идемпотентно.
        self.assertRedirect(
            self.client.post(f"/sessions/{session_id}/end"),
            "/",
            "ok",
            contains="уже завершена",
        )
        report = self.client.get("/report", params={"days": 7})
        self.assertIn("600.00", report.text)
        self.assertIn("предоплата 120 мин", report.text)

    def test_legacy_schema_migration_adds_prepaid_columns(self):
        client_id = self.add_client("Иван Петров")
        pc_id = self.add_pc(1, 500, "i5")
        old_started = datetime.now() - timedelta(hours=1)
        old_ended = datetime.now()
        with engine.begin() as connection:
            connection.execute(text("DROP INDEX IF EXISTS ix_sessions_planned_end_at"))
            for column in ("prepaid_minutes", "planned_end_at", "prepaid_cost"):
                connection.execute(text(f"ALTER TABLE sessions DROP COLUMN {column}"))
            connection.execute(
                text(
                    "INSERT INTO sessions "
                    "(client_id, pc_id, started_at, ended_at, cost, note, hourly_rate) "
                    "VALUES (:c, :p, :s, :e, 8.33, 'старая сессия', 500)"
                ),
                {"c": client_id, "p": pc_id, "s": old_started, "e": old_ended},
            )

        before = {c["name"] for c in sa_inspect(engine).get_columns("sessions")}
        for column in ("prepaid_minutes", "planned_end_at", "prepaid_cost"):
            self.assertNotIn(column, before)

        init_db()

        after = {c["name"] for c in sa_inspect(engine).get_columns("sessions")}
        for column in ("prepaid_minutes", "planned_end_at", "prepaid_cost"):
            self.assertIn(column, after)
        indexes = {i["name"] for i in sa_inspect(engine).get_indexes("sessions")}
        self.assertIn("ix_sessions_planned_end_at", indexes)
        with SessionLocal() as db:
            old = db.query(ClientSession).filter(ClientSession.note == "старая сессия").one()
            self.assertIsNone(old.prepaid_minutes)
            self.assertIsNone(old.planned_end_at)
            self.assertIsNone(old.prepaid_cost)
            self.assertEqual(old.cost, 8.33)
            self.assertEqual(old.hourly_rate, 500.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
