from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import relationship

try:  # запуск как пакета: uvicorn app.main:app из корня проекта
    from .database import Base
except ImportError:  # запуск как плоского модуля: sys.path содержит каталог app/
    from database import Base


class Client(Base):
    __tablename__ = "clients"

    id = Column(Integer, primary_key=True)
    name = Column(String(120), nullable=False)
    phone = Column(String(40), default="")
    created_at = Column(DateTime, default=datetime.now)

    sessions = relationship("ClientSession", back_populates="client")


class PC(Base):
    __tablename__ = "pcs"
    # Токен агента уникален. В PostgreSQL и SQLite обычный уникальный индекс
    # допускает сколько угодно строк с NULL (ПК, которым токен ещё не выдан).
    __table_args__ = (
        Index("uq_pcs_agent_token", "agent_token", unique=True),
    )

    id = Column(Integer, primary_key=True)
    number = Column(Integer, nullable=False, unique=True)
    note = Column(String(200), default="")
    price_per_hour = Column(Float, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)

    # --- Агент клиентского ПК ---
    # agent_token — секретный токен, которым агент авторизуется в
    # GET /api/agent/state (заголовок X-Agent-Token).
    agent_token = Column(String(64), nullable=True)
    # last_seen_at — время последнего успешного опроса состояния агентом.
    last_seen_at = Column(DateTime, nullable=True)
    # agent_version — версия агента, которую он сообщил о себе.
    agent_version = Column(String(40), nullable=True)
    # agent_locked — состояние экрана: True = заблокирован, False = разблокирован,
    # None = агенту ещё ничего не известно (не подключался).
    agent_locked = Column(Boolean, nullable=True)

    sessions = relationship("ClientSession", back_populates="pc")


class ClientSession(Base):
    __tablename__ = "sessions"
    # На одном ПК не может быть двух активных сессий одновременно.
    # Частичный уникальный индекс защищает правило и при одновременных запросах.
    __table_args__ = (
        Index("ix_sessions_planned_end_at", "planned_end_at"),
        Index(
            "uq_sessions_active_pc",
            "pc_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
            sqlite_where=text("ended_at IS NULL"),
        ),
    )

    id = Column(Integer, primary_key=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    pc_id = Column(Integer, ForeignKey("pcs.id"), nullable=False)
    started_at = Column(DateTime, default=datetime.now, nullable=False)
    ended_at = Column(DateTime, nullable=True)
    cost = Column(Float, nullable=True)
    note = Column(String(200), default="")
    # Снимок цены ПК за час на момент старта сессии: изменение цены ПК
    # после старта не меняет расчёт стоимости. NULL — старые записи,
    # для них при завершении используется текущая цена ПК.
    hourly_rate = Column(Float, nullable=True)
    # --- Предоплаченное время ---
    # NULL — обычная сессия без предоплаты (завершается вручную).
    # prepaid_minutes — сколько минут оплачено заранее;
    # planned_end_at — плановое окончание (started_at + prepaid_minutes),
    # по достижении которого сессия завершается автоматически;
    # prepaid_cost — зафиксированная стоимость предоплаты (снимок на старте).
    prepaid_minutes = Column(Integer, nullable=True)
    planned_end_at = Column(DateTime, nullable=True)
    prepaid_cost = Column(Float, nullable=True)

    client = relationship("Client", back_populates="sessions")
    pc = relationship("PC", back_populates="sessions")
