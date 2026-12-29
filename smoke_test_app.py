"""Смоук-тест приложения: TestClient + SQLite (запуск как плоский модуль main).

Запуск: .venv\\Scripts\\python.exe smoke_test_app.py
"""
import os
import sys
import tempfile
from datetime import timedelta

# Печать «✓» не должна падать на консоли с кодировкой cp1251.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.gettempdir(), "club_smoke_test.db"
)
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "admin123"
os.environ["SESSION_SECRET"] = "smoke-test-session-secret"
_db_file = os.environ["DATABASE_URL"].replace("sqlite:///", "")
if os.path.exists(_db_file):
    os.remove(_db_file)

# Плоский импорт: main.py лежит в каталоге app/ (проверяем fallback-импорты).
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "app"))

from fastapi.testclient import TestClient  # noqa: E402
from main import app  # noqa: E402
from database import SessionLocal  # noqa: E402
from models import Client, ClientSession, PC  # noqa: E402

client = TestClient(app, follow_redirects=True)
passed = []


def check(name: str, resp, expect_in: tuple[str, ...] = (), expect_not: tuple[str, ...] = ()):
    assert resp.status_code == 200, f"{name}: status={resp.status_code}\n{resp.text[:1500]}"
    for frag in expect_in:
        assert frag in resp.text, f"{name}: не найдено {frag!r}"
    for frag in expect_not:
        assert frag not in resp.text, f"{name}: не должно быть {frag!r}"
    passed.append(name)


def check_redirect(name: str, resp):
    assert resp.status_code in (200, 303, 307, 302), f"{name}: status={resp.status_code}"
    passed.append(name)


# 1. Публичная страница без входа: только статусы ПК и счётчики, без админ-данных.
check(
    "GET / (публичный статус без входа)",
    client.get("/"),
    ("Компьютерный клуб", "Свободно ПК", "Занято ПК", "Активные ПК", "Вход"),
    ("Выручка сегодня", "Новая сессия", "Клиенты", "Отчёт"),
)

# 2. Админ-страница без входа ведёт на форму входа.
check(
    "GET /clients без входа → вход",
    client.get("/clients"),
    ("Вход для администратора", "Логин", "Пароль"),
    ("Добавить клиента",),
)

# 3. Неверный пароль — ошибка, вход не выполнен.
check(
    "POST /login (неверный пароль)",
    client.post("/login", data={"username": "admin", "password": "wrong", "next": "/"}),
    ("Неверный логин или пароль", "Вход для администратора"),
    ("Выручка сегодня",),
)
check(
    "GET /clients после неудачного входа → вход",
    client.get("/clients"),
    ("Вход для администратора",),
    ("Добавить клиента",),
)

# 4. Вход администратора: полный дашборд и админ-навигация.
check(
    "POST /login (администратор)",
    client.post("/login", data={"username": "admin", "password": "admin123", "next": "/"}),
    ("Вы вошли как администратор", "Выручка сегодня", "Новая сессия", "Клиенты", "Выйти"),
    ("Вход для администратора",),
)

# 5. Добавление клиента.
r = client.post("/clients", data={"name": "Иван Петров", "phone": "79990000000"})
check_redirect("POST /clients", r)
check("GET /clients", client.get("/clients"), ("Иван Петров", "79990000000"))

# 6. Добавление ПК.
r = client.post("/pcs", data={"number": 1, "price_per_hour": "500", "note": "i5"})
check_redirect("POST /pcs", r)
check("GET /pcs", client.get("/pcs"), ("500", "i5"))

# 7. Старт сессии.
r = client.post("/start", data={"client_id": 1, "pc_id": 1, "note": "тест"})
check_redirect("POST /start", r)
check("GET / (активная сессия)", client.get("/"), ("Иван Петров", "Завершить"))

# 8. Публичная страница во время активной сессии: виден только занятый ПК,
#    без имени клиента и выручки.
anon = TestClient(app, follow_redirects=True)
check(
    "GET / (публичный статус: ПК занят)",
    anon.get("/"),
    ("ПК-1", "занят", "Занято ПК", "1"),
    ("Иван Петров", "Выручка сегодня", "Завершить", "500"),
)

# 9. Завершение сессии.
db = SessionLocal()
sid = db.query(ClientSession).filter(ClientSession.ended_at.is_(None)).first().id
db.close()
r = client.post(f"/sessions/{sid}/end")
check_redirect("POST /sessions/{id}/end", r)

# 10. Сессия завершена и учтена в дашборде (сегодня).
# Проверяем реальную формулу стоимости: минуты = max(int(sec // 60), 1),
# cost = round(минуты / 60 * ставка, 2). При 1 минуте и 500 ₽/ч = 8.33.
# Факт проверяем в БД и в HTML, а не по статусу ответа.
db = SessionLocal()
try:
    finished = db.get(ClientSession, sid)
    assert finished is not None and finished.ended_at is not None, "сессия не завершена в БД"
    elapsed = (finished.ended_at - finished.started_at).total_seconds()
    assert 0 <= elapsed < 60, f"сессия длилась {elapsed:.1f} с, ожидалась 1 минута"
    minutes = max(int(elapsed // 60), 1)
    expected_cost = round(minutes / 60 * 500, 2)
    assert expected_cost == 8.33, f"ожидаемая стоимость {expected_cost}, а не 8.33"
    assert finished.hourly_rate == 500, (
        f"снимок ставки не сохранён в сессии: hourly_rate={finished.hourly_rate!r}"
    )
    assert finished.cost == 8.33 and abs(finished.cost - expected_cost) < 1e-9, (
        f"стоимость в БД {finished.cost!r}, ожидалось {expected_cost!r}"
    )
finally:
    db.close()

r = client.get("/")
assert r.status_code == 200, f"GET /: status={r.status_code}"
assert "8.33" in r.text or "8,33" in r.text, "стоимость 8.33 не отображена на дашборде"
passed.append("GET / (после завершения сессии)")

# 11. Отчёт: завершённая сессия и её стоимость попали в отчёт.
r = client.get("/report", params={"days": 7})
check("GET /report?days=7", r, ("Иван Петров",))
assert "8.33" in r.text or "8,33" in r.text, "стоимость 8.33 не отображена в отчёте"

# 11a. Некорректное оплаченное время не создаёт сессию.
check(
    "POST /start (некорректная предоплата)",
    client.post(
        "/start",
        data={"client_id": 1, "pc_id": 1, "prepaid_minutes": "0"},
    ),
    ("Оплаченное время должно быть",),
)
db = SessionLocal()
try:
    assert db.query(ClientSession).filter(ClientSession.ended_at.is_(None)).count() == 0
finally:
    db.close()

# 11b. Предоплаченная сессия: сумма и время окончания фиксируются при старте.
r = client.post(
    "/start",
    data={
        "client_id": 1,
        "pc_id": 1,
        "note": "предоплата",
        "prepaid_minutes": "90",
    },
)
check_redirect("POST /start (предоплата 90 мин)", r)
db = SessionLocal()
try:
    prepaid = (
        db.query(ClientSession)
        .filter(ClientSession.ended_at.is_(None))
        .one()
    )
    assert prepaid.prepaid_minutes == 90, prepaid.prepaid_minutes
    assert prepaid.planned_end_at is not None
    delta = (prepaid.planned_end_at - prepaid.started_at).total_seconds()
    assert abs(delta - 90 * 60) < 1e-6, f"плановое окончание через {delta} с, а не 90 мин"
    assert prepaid.prepaid_cost == 750.0, prepaid.prepaid_cost
    assert prepaid.cost is None, "стоимость ещё не должна быть итоговой"
    prepaid_id = prepaid.id
    token = db.get(PC, 1).agent_token
finally:
    db.close()

check(
    "GET / (предоплаченная сессия)",
    client.get("/"),
    ("предоплата 90 мин", "750.00", "Оплачено, мин", "до "),
)
check(
    "GET / (публичный статус: предоплата, ПК занят)",
    anon.get("/"),
    ("ПК-1", "занят"),
    ("Иван Петров", "предоплата"),
)

# 11c. Имитируем истечение оплаченного времени: запрос агента должен
# автоматически завершить сессию (middleware) и вернуть should_unlock=False.
db = SessionLocal()
try:
    s = db.get(ClientSession, prepaid_id)
    s.started_at = s.started_at - timedelta(hours=2)
    s.planned_end_at = s.planned_end_at - timedelta(hours=2)
    db.commit()
finally:
    db.close()
agent_state = anon.get("/api/agent/state", headers={"X-Agent-Token": token})
assert agent_state.status_code == 200, agent_state.text[:500]
payload = agent_state.json()
assert payload["session_active"] is False and payload["should_unlock"] is False, payload
passed.append("GET /api/agent/state (авто-завершение по предоплате)")
db = SessionLocal()
try:
    finished_prepaid = db.get(ClientSession, prepaid_id)
    assert finished_prepaid.ended_at is not None, "предоплаченная сессия не завершена"
    assert finished_prepaid.ended_at == finished_prepaid.planned_end_at
    assert finished_prepaid.cost == 750.0, finished_prepaid.cost
finally:
    db.close()

check(
    "GET / (публичный статус: предоплата истекла)",
    anon.get("/"),
    ("ПК-1", "свободен"),
    ("занят",),
)
check(
    "GET /report?days=7 (предоплата)",
    client.get("/report", params={"days": 7}),
    ("750.00", "предоплата 90 мин"),
)

# 12. Тоггл ПК (сессия уже завершена).
r = client.post("/pcs/1/toggle")
check_redirect("POST /pcs/1/toggle", r)
db = SessionLocal()
try:
    assert db.get(PC, 1).is_active is False, "ПК не выключился после завершения сессии"
finally:
    db.close()

# 13. Удаление клиента (активных сессий нет — удаляются и завершённые сессии).
r = client.post("/clients/1/delete")
check_redirect("POST /clients/1/delete", r)
check("GET /clients (после удаления)", client.get("/clients"))
db = SessionLocal()
try:
    assert db.query(Client).count() == 0, "клиент не удалён из БД"
    assert db.query(ClientSession).count() == 0, "сессии клиента не удалены из БД"
finally:
    db.close()

# 14. Статика.
check("GET /static/style.css", client.get("/static/style.css"))

# 15. Выход: снова публичная страница, админ-страницы закрыты.
check(
    "POST /logout",
    client.post("/logout"),
    ("Свободно ПК", "Вход", "Вы вышли из режима администратора"),
    ("Выручка сегодня", "Выйти"),
)
check(
    "GET /clients после выхода → вход",
    client.get("/clients"),
    ("Вход для администратора",),
    ("Добавить клиента",),
)

# 16. POST без входа не меняет данные и ведёт на вход.
check(
    "POST /clients без входа → вход",
    client.post("/clients", data={"name": "Аноним"}),
    ("Вход для администратора", "Требуется вход администратора"),
    ("Добавить клиента",),
)
db = SessionLocal()
try:
    assert db.query(Client).count() == 0, "анонимный POST /clients изменил БД"
finally:
    db.close()

print(f"\nВсе проверки пройдены ({len(passed)}):")
for p in passed:
    print("  ✓", p)
print("SMOKE TEST PASSED")
