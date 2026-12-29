"""Подключение к базе данных приложения.

DATABASE_URL берётся из переменных окружения, а если её нет — из файла
.env в корне проекта (рядом с каталогом app/). По умолчанию используется
локальный PostgreSQL: postgresql+psycopg2://club:club123@127.0.0.1:5432/clubdb.
Для тестов поддерживается sqlite:///... (см. smoke_test_app.py).
"""
import os
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import declarative_base, sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# .env читается из корня проекта; уже заданные переменные окружения
# (например, DATABASE_URL для тестов) имеют приоритет.
load_dotenv(PROJECT_ROOT / ".env")

DEFAULT_DATABASE_URL = "postgresql+psycopg2://club:club123@127.0.0.1:5432/clubdb"
DATABASE_URL = os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL)


def _make_engine(url: str):
    """Создать движок SQLAlchemy (SQLite — с поддержкой потоков TestClient)."""
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        # TestClient выполняет запросы в отдельном потоке.
        kwargs["connect_args"] = {"check_same_thread": False}
    return create_engine(url, **kwargs)


engine = _make_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


def init_db() -> None:
    """Создать недостающие таблицы и колонки при старте приложения."""
    Base.metadata.create_all(bind=engine)
    _ensure_legacy_schema()


# Колонки агента клиентского ПК, появившиеся в таблице pcs позже остальных.
# DDL общий для PostgreSQL и SQLite: оба понимают VARCHAR, TIMESTAMP, BOOLEAN.
_PC_AGENT_COLUMNS = (
    ("agent_token", "VARCHAR(64)"),
    ("last_seen_at", "TIMESTAMP"),
    ("agent_version", "VARCHAR(40)"),
    ("agent_locked", "BOOLEAN"),
)


def _ensure_legacy_schema() -> None:
    """Лёгкая миграция для уже существующих БД.

    create_all не меняет существующие таблицы, поэтому недостающие колонки
    досоздаём через идемпотентный ALTER TABLE:
      * sessions.hourly_rate (снимок цены за час) + частичный уникальный
        индекс uq_sessions_active_pc «одна активная сессия на ПК»;
      * pcs.agent_token / last_seen_at / agent_version / agent_locked + уникальный
        индекс uq_pcs_agent_token (NULL допускается многократно).
    Для новых БД всё уже создаётся через create_all.
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "sessions" in tables:
        _ensure_sessions_schema(inspector)
    if "pcs" in tables:
        _ensure_pcs_schema()


def _ensure_sessions_schema(inspector) -> None:
    """Досоздать колонки sessions (ставка, предоплата) и индексы."""
    columns = {column["name"] for column in inspector.get_columns("sessions")}
    if "hourly_rate" not in columns:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE sessions ADD COLUMN hourly_rate FLOAT")
            )
    # Предоплаченные сессии (появились позже): для старых БД досоздаём
    # nullable-колонки; существующие сессии остаются обычными (NULL).
    for name, ddl_type in (
        ("prepaid_minutes", "INTEGER"),
        ("planned_end_at", "TIMESTAMP"),
        ("prepaid_cost", "FLOAT"),
    ):
        if name in columns:
            continue
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(f"ALTER TABLE sessions ADD COLUMN {name} {ddl_type}")
                )
        except SQLAlchemyError:
            # Параллельный старт уже добавил колонку — проверяем ниже.
            columns = {
                column["name"] for column in inspect(engine).get_columns("sessions")
            }
            if name not in columns:
                raise
        columns.add(name)
    index_names = {index["name"] for index in inspector.get_indexes("sessions")}
    if "uq_sessions_active_pc" not in index_names:
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_sessions_active_pc "
                        "ON sessions (pc_id) WHERE ended_at IS NULL"
                    )
                )
        except SQLAlchemyError:
            # В старой БД могли остаться дубли активных сессий: не мешаем
            # запуску приложения — логическая проверка в /start работает.
            pass
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_sessions_planned_end_at "
                    "ON sessions (planned_end_at)"
                )
            )
    except SQLAlchemyError:
        pass


def _ensure_pcs_schema() -> None:
    """Досоздать колонки агента и уникальный индекс токена в pcs.

    Повторный вызов безопасен: уже существующие колонки пропускаются,
    индекс создаётся через CREATE UNIQUE INDEX IF NOT EXISTS.
    """
    columns = {column["name"] for column in inspect(engine).get_columns("pcs")}
    for name, ddl_type in _PC_AGENT_COLUMNS:
        if name in columns:
            continue
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(f"ALTER TABLE pcs ADD COLUMN {name} {ddl_type}")
                )
        except SQLAlchemyError:
            # Параллельный старт другого процесса уже добавил колонку —
            # проверяем ниже, что она действительно на месте.
            columns = {
                column["name"] for column in inspect(engine).get_columns("pcs")
            }
            if name not in columns:
                raise
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_pcs_agent_token "
                    "ON pcs (agent_token)"
                )
            )
    except SQLAlchemyError:
        # В старой БД теоретически могли оказаться дубли токенов: не мешаем
        # запуску приложения, токены всё равно назначаются только через API.
        pass
