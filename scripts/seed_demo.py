r"""Идемпотентное наполнение рабочей БД демо-данными.

Запуск (из любой директории):
    .\.venv\Scripts\python.exe scripts\seed_demo.py

Что делает скрипт:
  * берёт DATABASE_URL из переменной окружения или из корневого .env
    (переменная окружения имеет приоритет);
  * при необходимости создаёт таблицы (Base.metadata.create_all);
  * добавляет 6 ПК (ПК-1..ПК-6) с ценами и примечаниями;
  * добавляет 3 демо-клиентов;
  * добавляет 2 завершённые демо-сессии (сегодня и вчера), чтобы дашборд
    и отчёт сразу были наглядными.

Повторный запуск безопасен и не создаёт дублей:
  * ПК ищется по уникальному номеру;
  * клиент ищется по телефону или имени;
  * демо-сессия ищется по служебной пометке «[демо]» в поле note.

Скрипт работает с той базой, на которую указывает DATABASE_URL. По умолчанию
это рабочая база clubdb из .env — тестовую clubdb_test он не трогает.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

# Корень проекта и каталог app добавляем в sys.path до импорта модулей
# приложения: скрипт должен запускаться из любой директории, а модели
# импортируются в «плоском» стиле (как в smoke_test_app.py).
ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
for _path in (ROOT, APP_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - на случай окружения без python-dotenv
    load_dotenv = None

# .env читаем явно из корня проекта; уже заданные переменные окружения
# (например, DATABASE_URL для другой БД) имеют приоритет.
if load_dotenv is not None:
    load_dotenv(ROOT / ".env")

from database import Base, SessionLocal, engine  # noqa: E402
from models import Client, ClientSession, PC  # noqa: E402

try:
    # init_db() из app/database.py создаёт недостающие таблицы и колонки
    # (включая лёгкую миграцию hourly_rate для старых БД).
    from database import init_db  # noqa: E402
except ImportError:  # pragma: no cover - совместимость со старыми версиями
    init_db = None

# ---------------------------------------------------------------------------
# Демо-данные
# ---------------------------------------------------------------------------

PC_SPECS = [
    {
        "number": 1,
        "price_per_hour": 500.0,
        "note": "Стандарт: Intel Core i5-12400F, 16 ГБ, NVIDIA RTX 3060",
    },
    {
        "number": 2,
        "price_per_hour": 400.0,
        "note": "Стандарт: Intel Core i5-10400F, 16 ГБ, NVIDIA GTX 1660 Super",
    },
    {
        "number": 3,
        "price_per_hour": 400.0,
        "note": "Стандарт: AMD Ryzen 5 3600, 16 ГБ, NVIDIA GTX 1660 Super",
    },
    {
        "number": 4,
        "price_per_hour": 600.0,
        "note": "Комфорт: Intel Core i5-13400F, 32 ГБ, NVIDIA RTX 4060",
    },
    {
        "number": 5,
        "price_per_hour": 600.0,
        "note": "Комфорт: AMD Ryzen 5 5600, 32 ГБ, NVIDIA RTX 4060",
    },
    {
        "number": 6,
        "price_per_hour": 800.0,
        "note": "VIP: Intel Core i7-13700K, 32 ГБ, NVIDIA RTX 4070 Ti",
    },
]

# Телефоны вымышленные, используются как ключ идемпотентности для клиентов.
CLIENT_SPECS = [
    {"name": "Алексей Смирнов", "phone": "79001000001"},
    {"name": "Мария Кузнецова", "phone": "79001000002"},
    {"name": "Дмитрий Волков", "phone": "79001000003"},
]

DEMO_NOTE_PREFIX = "[демо]"


def compute_cost(price_per_hour: float, started_at: datetime, ended_at: datetime) -> float:
    """Стоимость сессии — та же формула, что в app/main.py.

    Минуты: max(int(секунды // 60), 1), стоимость: round(минуты / 60 * цена, 2).
    """
    minutes = max(int((ended_at - started_at).total_seconds() // 60), 1)
    return round(minutes / 60 * price_per_hour, 2)


def build_demo_sessions(now: datetime) -> list[dict]:
    """Параметры демо-сессий относительно текущего момента.

    Первая сессия завершается сегодня (попадает в «выручку сегодня» и в отчёт),
    вторая — вчера вечером (заполняет календарь отчёта за несколько дней).
    """
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    ended_today = now - timedelta(minutes=20)
    if ended_today < today_start:
        # Первые 20 минут после полуночи: завершаем сессию «сейчас», чтобы
        # она всё равно попала в выручку за сегодня.
        ended_today = now
    started_today = ended_today - timedelta(minutes=90)

    yesterday = today_start - timedelta(days=1)
    ended_yesterday = yesterday.replace(hour=19, minute=30, second=0, microsecond=0)
    started_yesterday = ended_yesterday - timedelta(minutes=120)

    return [
        {
            "note": f"{DEMO_NOTE_PREFIX} Вечерняя сессия, 90 минут",
            "client_phone": CLIENT_SPECS[0]["phone"],
            "pc_number": 1,
            "started_at": started_today,
            "ended_at": ended_today,
        },
        {
            "note": f"{DEMO_NOTE_PREFIX} Дневная сессия, 120 минут",
            "client_phone": CLIENT_SPECS[1]["phone"],
            "pc_number": 2,
            "started_at": started_yesterday,
            "ended_at": ended_yesterday,
        },
    ]


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------


def _configure_streams() -> None:
    """Не даём консоли упасть на символах вне кодировки (например, «₽»)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def describe_database_url() -> str:
    """Строка подключения для вывода, без пароля."""
    try:
        return engine.url.render_as_string(hide_password=True)
    except Exception:
        return "(DATABASE_URL не отображается)"


def _has_hourly_rate() -> bool:
    """Есть ли в модели ClientSession снимок цены hourly_rate."""
    return hasattr(ClientSession, "hourly_rate")


# ---------------------------------------------------------------------------
# Наполнение
# ---------------------------------------------------------------------------


def seed(now: datetime | None = None) -> int:
    """Добавить демо-данные. Возвращает 0 при успехе, 1 при ошибке."""
    now = now or datetime.now()
    url = describe_database_url()
    print(f"База данных: {url}")

    try:
        # Таблицы создаются, только если их ещё нет; существующие данные не меняются.
        if init_db is not None:
            init_db()
        else:
            Base.metadata.create_all(bind=engine)
    except Exception as exc:
        print(f"Не удалось подключиться к базе данных или создать таблицы: {exc}")
        print("Проверьте, что служба postgresql-x64-18 запущена, а DATABASE_URL в .env корректен.")
        return 1

    stats = {
        "pcs_added": 0,
        "pcs_skipped": 0,
        "clients_added": 0,
        "clients_skipped": 0,
        "sessions_added": 0,
        "sessions_skipped": 0,
    }
    snapshot_supported = _has_hourly_rate()

    try:
        with SessionLocal() as db:
            # --- ПК ---
            print("\nПК:")
            pcs_by_number: dict[int, PC] = {}
            for spec in PC_SPECS:
                pc = db.query(PC).filter(PC.number == spec["number"]).first()
                if pc is None:
                    pc = PC(
                        number=spec["number"],
                        price_per_hour=float(spec["price_per_hour"]),
                        note=spec["note"],
                        is_active=True,
                    )
                    db.add(pc)
                    db.flush()  # нужен id для демо-сессий
                    stats["pcs_added"] += 1
                    print(f"  + ПК-{pc.number} ({pc.price_per_hour:.0f} руб./ч) — добавлен")
                else:
                    stats["pcs_skipped"] += 1
                    print(f"  = ПК-{pc.number} — уже существует, пропуск")
                pcs_by_number[pc.number] = pc

            # --- Клиенты ---
            print("\nКлиенты:")
            clients_by_phone: dict[str, Client] = {}
            for spec in CLIENT_SPECS:
                client = db.query(Client).filter(Client.phone == spec["phone"]).first()
                if client is None:
                    client = db.query(Client).filter(Client.name == spec["name"]).first()
                if client is None:
                    client = Client(name=spec["name"], phone=spec["phone"])
                    db.add(client)
                    db.flush()
                    stats["clients_added"] += 1
                    print(f"  + {client.name} ({client.phone}) — добавлен")
                else:
                    stats["clients_skipped"] += 1
                    print(f"  = {client.name} — уже существует, пропуск")
                clients_by_phone[spec["phone"]] = client

            # --- Завершённые демо-сессии ---
            print("\nДемо-сессии:")
            for spec in build_demo_sessions(now):
                exists = (
                    db.query(ClientSession)
                    .filter(ClientSession.note == spec["note"])
                    .first()
                )
                if exists is not None:
                    stats["sessions_skipped"] += 1
                    print(f"  = {spec['note']} — уже существует, пропуск")
                    continue

                pc = pcs_by_number[spec["pc_number"]]
                client = clients_by_phone[spec["client_phone"]]
                cost = compute_cost(pc.price_per_hour, spec["started_at"], spec["ended_at"])

                session_data = {
                    "client_id": client.id,
                    "pc_id": pc.id,
                    "started_at": spec["started_at"],
                    "ended_at": spec["ended_at"],
                    "cost": cost,
                    "note": spec["note"],
                }
                # Снимок цены на момент старта (новое поле hourly_rate).
                # Если модель ещё без него — работаем по старой схеме.
                if snapshot_supported:
                    session_data["hourly_rate"] = pc.price_per_hour

                db.add(ClientSession(**session_data))
                stats["sessions_added"] += 1
                print(
                    f"  + {spec['note']}: {client.name}, ПК-{pc.number}, "
                    f"{spec['started_at']:%d.%m.%Y %H:%M} - {spec['ended_at']:%H:%M}, "
                    f"{cost:.2f} руб."
                )

            db.commit()
    except Exception as exc:
        print(f"\nОшибка при добавлении демо-данных: {exc}")
        print("Изменения не сохранены (транзакция отменена).")
        return 1

    print("\nИтог:")
    print(f"  ПК:       добавлено {stats['pcs_added']}, уже было {stats['pcs_skipped']}")
    print(f"  Клиенты:  добавлено {stats['clients_added']}, уже было {stats['clients_skipped']}")
    print(f"  Сессии:   добавлено {stats['sessions_added']}, уже было {stats['sessions_skipped']}")
    print("\nГотово. Повторный запуск не создаёт дублей.")
    return 0


if __name__ == "__main__":
    _configure_streams()
    try:
        sys.exit(seed())
    except KeyboardInterrupt:
        print("\nПрервано пользователем.")
        sys.exit(130)
