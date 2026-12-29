import asyncio
import base64
import hashlib
import hmac
import logging
import math
import os
import secrets
import threading
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

try:  # запуск как пакета: uvicorn app.main:app из корня проекта
    from .database import Base, SessionLocal, engine, init_db
    from .models import Client, ClientSession, PC
except ImportError:  # запуск как плоского модуля: sys.path содержит каталог app/
    from database import Base, SessionLocal, engine, init_db
    from models import Client, ClientSession, PC

MAX_NAME_LEN = 120
MAX_PHONE_LEN = 40
MAX_NOTE_LEN = 200
# --- Предоплаченные сессии и авто-завершение ---
# Максимальная предоплата — 7 суток; период фоновой проверки — 2 секунды.
MAX_PREPAID_MINUTES = 7 * 24 * 60
AUTO_END_INTERVAL = 2
_auto_end_lock = threading.Lock()
logger = logging.getLogger("computer_club")

# --- Агент клиентских ПК ---
# Длина токена агента (secrets.token_urlsafe(24) -> 32 символа) и версия.
AGENT_TOKEN_BYTES = 24
MAX_AGENT_VERSION_LEN = 40
AGENT_POLL_INTERVAL = 2
AGENT_ONLINE_SECONDS = 15
AGENT_UNAUTHORIZED_DETAIL = "Неверный или отсутствующий токен агента"
AGENT_LOCKED_TRUE = frozenset({"1", "true", "yes", "on"})
AGENT_LOCKED_FALSE = frozenset({"0", "false", "no", "off"})

# --- Авторизация администратора ---
# Логин/пароль администратора задаются в .env (ADMIN_USERNAME / ADMIN_PASSWORD).
# Значения по умолчанию — для локального запуска и быстрого старта; на сервере
# пароль стоит сменить в .env и перезапустить службу.
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")
SESSION_COOKIE_NAME = "admin_session"
SESSION_MAX_AGE = 12 * 60 * 60  # 12 часов
# Секрет подписи cookie: из SESSION_SECRET, иначе выводится из логина/пароля
# (смена пароля автоматически завершает старые сессии; после перезапуска
# приложения вход сохраняется).
SESSION_SECRET = os.getenv("SESSION_SECRET") or hashlib.sha256(
    f"computer-club-admin:{ADMIN_USERNAME}:{ADMIN_PASSWORD}".encode("utf-8")
).hexdigest()
ADMIN_UNAUTHORIZED_DETAIL = "Требуется вход администратора"


def generate_agent_token() -> str:
    """Сгенерировать новый секретный токен агента для ПК."""
    return secrets.token_urlsafe(AGENT_TOKEN_BYTES)


def ensure_agent_tokens() -> int:
    """Назначить токены всем ПК, у которых их ещё нет (миграция старых БД).

    Идемпотентна и безопасна при импорте/тестах: уже выданные токены не
    меняются, поэтому настроенные агенты не перестают авторизоваться.
    Возвращает количество ПК, которым токен был назначен.
    """
    generated = 0
    with SessionLocal() as db:
        pcs = db.query(PC).filter(PC.agent_token.is_(None)).order_by(PC.id).all()
        if not pcs:
            return 0
        taken = {
            row[0]
            for row in db.query(PC.agent_token)
            .filter(PC.agent_token.isnot(None))
            .all()
        }
        for pc in pcs:
            token = generate_agent_token()
            while token in taken:  # практически недостижимо, но гарантируем уникальность
                token = generate_agent_token()
            taken.add(token)
            pc.agent_token = token
            generated += 1
        db.commit()
    return generated


# Создание таблиц (и лёгкая миграция старых БД) при старте приложения,
# затем выдача токенов агента уже существующим ПК.
init_db()
ensure_agent_tokens()


async def _auto_end_loop() -> None:
    """Фоновая проверка истёкших предоплаченных сессий (каждые 2 секунды)."""
    while True:
        try:
            await asyncio.to_thread(end_expired_sessions)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка автоматического завершения сессий")
        await asyncio.sleep(AUTO_END_INTERVAL)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Запуск/остановка фонового цикла автоматического завершения сессий."""
    try:
        await asyncio.to_thread(end_expired_sessions)
    except Exception:
        logger.exception("Ошибка автоматического завершения сессий при старте")
    task = asyncio.create_task(_auto_end_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Computer Club", lifespan=lifespan)
BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.middleware("http")
async def auto_end_sessions_middleware(request: Request, call_next):
    """Перед обработкой запроса завершить истёкшие предоплаченные сессии.

    Дублирует фоновый цикл и гарантирует актуальность статусов ПК даже при
    прямом обращении к странице/API (в т.ч. при опросе агента).
    """
    path = request.url.path
    if path != "/health" and not path.startswith("/static/"):
        try:
            await asyncio.to_thread(end_expired_sessions)
        except Exception:
            logger.exception("Ошибка автоматического завершения сессий")
    return await call_next(request)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def redirect(
    url: str,
    ok: str | None = None,
    err: str | None = None,
    **extra: str | None,
) -> RedirectResponse:
    """303-редирект с флеш-сообщением в query-параметрах (?ok=... / ?err=...).

    Шаблоны читают сообщения из request.query_params.
    Дополнительные параметры (например, next=/pcs) добавляются в query.
    """
    params: dict[str, str] = {}
    if ok:
        params["ok"] = ok
    if err:
        params["err"] = err
    for key, value in extra.items():
        if value:
            params[key] = str(value)
    if params:
        separator = "&" if "?" in url else "?"
        url = f"{url}{separator}{urlencode(params)}"
    return RedirectResponse(url, status_code=303)


def _session_signature(payload: str) -> str:
    """Подпись payload cookie сессии администратора (HMAC-SHA256)."""
    return hmac.new(
        SESSION_SECRET.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def create_admin_session(username: str | None = None) -> str:
    """Создать подписанное значение cookie сессии администратора."""
    user = ADMIN_USERNAME if username is None else username
    expires = int(datetime.now().timestamp()) + SESSION_MAX_AGE
    payload = f"{user}|{expires}"
    return f"{payload}|{_session_signature(payload)}"


def verify_admin_session(token: str | None) -> str | None:
    """Проверить cookie сессии: подпись, срок действия и имя администратора."""
    if not token:
        return None
    parts = str(token).split("|")
    if len(parts) != 3:
        return None
    user, expires_raw, signature = parts
    payload = f"{user}|{expires_raw}"
    if not hmac.compare_digest(signature, _session_signature(payload)):
        return None
    try:
        expires = int(expires_raw)
    except (TypeError, ValueError):
        return None
    if expires < int(datetime.now().timestamp()):
        return None
    if not hmac.compare_digest(user.encode("utf-8"), ADMIN_USERNAME.encode("utf-8")):
        return None
    return user


def current_admin(request: Request) -> str | None:
    """Имя администратора из cookie запроса или None для анонима."""
    return verify_admin_session(request.cookies.get(SESSION_COOKIE_NAME))


def is_admin(request: Request) -> bool:
    """Вошедший администратор? Используется в маршрутах и шаблонах."""
    return current_admin(request) is not None


def check_admin_credentials(username: str, password: str) -> bool:
    """Сравнить логин/пароль администратора за постоянное время."""
    user_ok = hmac.compare_digest(
        str(username).strip().encode("utf-8"),
        ADMIN_USERNAME.encode("utf-8"),
    )
    password_ok = hmac.compare_digest(
        str(password).encode("utf-8"),
        ADMIN_PASSWORD.encode("utf-8"),
    )
    return user_ok and password_ok


def check_basic_admin(authorization: str | None) -> str | None:
    """Проверить HTTP Basic с логином/паролем администратора (для установщика)."""
    auth = str(authorization or "").strip()
    if not auth:
        return None
    scheme, separator, credentials = auth.partition(" ")
    if not separator or scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(credentials.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    username, sep, password = decoded.partition(":")
    if not sep:
        return None
    if check_admin_credentials(username, password):
        return ADMIN_USERNAME
    return None


def safe_next_url(next_url: str | None) -> str:
    """Безопасный локальный адрес возврата после входа (без open redirect)."""
    candidate = str(next_url or "/").strip()
    if (
        not candidate.startswith("/")
        or candidate.startswith("//")
        or "\\" in candidate
        or "\r" in candidate
        or "\n" in candidate
    ):
        return "/"
    if candidate == "/login" or candidate.startswith("/login?"):
        return "/"
    return candidate


def admin_guard(request: Request) -> RedirectResponse | None:
    """Если администратор не вошёл — вернуть редирект на /login, иначе None."""
    if is_admin(request):
        return None
    next_path = "/"
    if request.method == "GET":
        next_path = request.url.path
        if request.url.query:
            next_path = f"{next_path}?{request.url.query}"
    return redirect(
        "/login",
        err=ADMIN_UNAUTHORIZED_DETAIL,
        next=next_path,
    )


def compute_cost(price_per_hour: float, started_at: datetime, ended_at: datetime) -> float:
    """Стоимость: прайс за час, пропорционально минутам, минимум 1 минута."""
    minutes = max(int((ended_at - started_at).total_seconds() // 60), 1)
    return round(minutes / 60 * price_per_hour, 2)


def end_expired_sessions(now: datetime | None = None) -> int:
    """Автоматически завершить предоплаченные сессии, время которых истекло.

    Для каждой активной сессии с planned_end_at <= now:
      * ended_at = planned_end_at (окончание ровно в оплаченное время);
      * cost = зафиксированная предоплата prepaid_cost (для старых записей
        без снимка — расчёт по hourly_rate/цене ПК за оплаченные минуты).
    Идемпотентна: повторный вызов не меняет уже завершённые сессии.
    Возвращает количество завершённых сессий. Используется фоновым циклом,
    middleware перед запросами и тестами.
    """
    moment = now or datetime.now()
    finished = 0
    with _auto_end_lock:
        with SessionLocal() as db:
            expired = (
                db.query(ClientSession)
                .options(joinedload(ClientSession.pc))
                .filter(
                    ClientSession.ended_at.is_(None),
                    ClientSession.planned_end_at.isnot(None),
                    ClientSession.planned_end_at <= moment,
                )
                .order_by(ClientSession.planned_end_at, ClientSession.id)
                .all()
            )
            for session in expired:
                planned_end = session.planned_end_at
                if planned_end is None or session.ended_at is not None:
                    continue
                rate = session.hourly_rate
                if rate is None:
                    rate = session.pc.price_per_hour if session.pc is not None else 0.0
                cost = session.prepaid_cost
                if cost is None:
                    cost = compute_cost(rate, session.started_at, planned_end)
                    session.prepaid_cost = cost
                session.ended_at = planned_end
                session.cost = round(float(cost), 2)
                finished += 1
            if finished:
                db.commit()
                logger.info(
                    "Автоматически завершено предоплаченных сессий: %d", finished
                )
    return finished


def format_duration(delta: timedelta) -> str:
    total = max(int(delta.total_seconds()), 0)
    h, rem = divmod(total, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}ч {m}м"
    return f"{m}м {sec}с"


templates.env.filters["duration"] = format_duration
templates.env.globals["is_admin"] = is_admin
templates.env.globals["current_admin"] = current_admin


def extract_agent_token(x_agent_token: str | None, authorization: str | None) -> str:
    """Достать токен агента: X-Agent-Token, иначе Authorization: Bearer <token>.

    Если заголовок X-Agent-Token передан (непустой), он имеет приоритет;
    Authorization используется только как fallback.
    """
    token = str(x_agent_token or "").strip()
    if token:
        return token
    auth = str(authorization or "").strip()
    if not auth:
        return ""
    scheme, separator, credentials = auth.partition(" ")
    if separator and scheme.lower() == "bearer":
        return credentials.strip()
    return ""


def parse_agent_locked(value: str | None) -> bool | None:
    """Разобрать query-параметр locked: True/False, невалидное значение -> None."""
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized in AGENT_LOCKED_TRUE:
        return True
    if normalized in AGENT_LOCKED_FALSE:
        return False
    return None


@app.get("/health")
def health():
    """Проверка работоспособности приложения (для скриптов/мониторинга)."""
    return {"status": "ok"}


@app.get("/api/agent/state")
def agent_state(
    x_agent_token: str | None = Header(default=None, alias="X-Agent-Token"),
    authorization: str | None = Header(default=None),
    version: str | None = Query(default=None),
    locked: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """Состояние ПК для агента блокировки экрана.

    Агент опрашивает этот endpoint с токеном своего ПК. Активная игровая
    сессия означает авторизацию: should_unlock=True (экран разблокировать),
    нет сессии — should_unlock=False (экран заблокировать). Сам агент
    сообщает версию и текущее состояние экрана (locked), которые сохраняются
    в PCs для отображения на странице /pcs.
    """
    token = extract_agent_token(x_agent_token, authorization)
    pc = None
    if token:
        pc = db.query(PC).filter(PC.agent_token == token).first()
    if pc is None:
        # Отсутствующий/неверный токен — именно 401 (не 422 от валидации).
        raise HTTPException(
            status_code=401,
            detail=AGENT_UNAUTHORIZED_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )

    now = datetime.now()
    pc.last_seen_at = now
    version_clean = str(version or "").strip()[:MAX_AGENT_VERSION_LEN]
    if version_clean:
        pc.agent_version = version_clean
    locked_flag = parse_agent_locked(locked)
    if locked_flag is not None:
        pc.agent_locked = locked_flag
    db.commit()

    # Активная сессия этого ПК (она может быть только одна — см. индекс
    # uq_sessions_active_pc; order_by — страховка для старых БД).
    active = (
        db.query(ClientSession)
        .options(joinedload(ClientSession.client))
        .filter(ClientSession.pc_id == pc.id, ClientSession.ended_at.is_(None))
        .order_by(ClientSession.started_at.desc(), ClientSession.id.desc())
        .first()
    )

    session_payload = None
    if active is not None:
        session_payload = {
            "id": active.id,
            "client_id": active.client_id,
            "client_name": active.client.name if active.client is not None else "",
            "started_at": active.started_at.isoformat(),
            "note": active.note or "",
            "hourly_rate": active.hourly_rate,
        }

    session_active = active is not None
    return {
        "pc_id": pc.id,
        "pc_number": pc.number,
        "pc_note": pc.note or "",
        "is_active": bool(pc.is_active),
        "session_active": session_active,
        "should_unlock": session_active,
        "session": session_payload,
        "server_time": datetime.now().isoformat(timespec="seconds"),
        "poll_interval": AGENT_POLL_INTERVAL,
    }


@app.get("/api/agent/pcs")
def agent_pcs(
    request: Request,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Список ПК и токенов агентов для интерактивного установщика.

    Доступен администратору: по cookie входа с сайта или по HTTP Basic
    (логин/пароль администратора — для мастера agent/install_agent.ps1).
    Отдаёт номер ПК, примечание, токен агента, активность/занятость и статус
    связи, чтобы не копировать токен вручную.
    """
    if current_admin(request) is None and check_basic_admin(authorization) is None:
        raise HTTPException(
            status_code=401,
            detail=ADMIN_UNAUTHORIZED_DETAIL,
            headers={"WWW-Authenticate": 'Basic realm="Computer Club Admin"'},
        )
    ensure_agent_tokens()
    now = datetime.now()
    pcs = db.query(PC).order_by(PC.number).all()
    busy_ids = {
        row[0]
        for row in db.query(ClientSession.pc_id)
        .filter(ClientSession.ended_at.is_(None))
        .distinct()
        .all()
    }
    items = []
    for pc in pcs:
        online = bool(
            pc.last_seen_at is not None
            and (now - pc.last_seen_at).total_seconds() <= AGENT_ONLINE_SECONDS
        )
        items.append(
            {
                "pc_id": pc.id,
                "pc_number": pc.number,
                "note": pc.note or "",
                "agent_token": pc.agent_token,
                "is_active": bool(pc.is_active),
                "is_busy": pc.id in busy_ids,
                "session_active": pc.id in busy_ids,
                "online": online,
                "agent_locked": pc.agent_locked,
                "last_seen_at": (
                    pc.last_seen_at.isoformat() if pc.last_seen_at is not None else None
                ),
                "agent_version": pc.agent_version,
            }
        )
    return {
        "pcs": items,
        "server_time": now.isoformat(timespec="seconds"),
    }


@app.get("/login")
def login_page(request: Request, next: str = "/"):
    """Страница входа администратора (уже вошедшего возвращает на next)."""
    target = safe_next_url(next)
    if is_admin(request):
        return redirect(target)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"next": target},
    )


@app.post("/login")
def login(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
):
    """Проверить логин/пароль администратора и выдать HttpOnly-cookie сессии."""
    target = safe_next_url(next)
    if not check_admin_credentials(username, password):
        return redirect(
            "/login",
            err="Неверный логин или пароль",
            next=target,
        )
    response = redirect(target, ok="Вы вошли как администратор")
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_admin_session(),
        max_age=SESSION_MAX_AGE,
        path="/",
        httponly=True,
        samesite="lax",
        secure=(request.url.scheme == "https"),
    )
    return response


@app.post("/logout")
def logout():
    """Выйти из режима администратора (удалить cookie сессии)."""
    response = redirect("/", ok="Вы вышли из режима администратора")
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return response


@app.get("/")
def index(request: Request, db: Session = Depends(get_db)):
    now = datetime.now()
    busy_pc_ids = {
        row[0]
        for row in db.query(ClientSession.pc_id)
        .filter(ClientSession.ended_at.is_(None))
        .distinct()
        .all()
    }
    pcs = db.query(PC).order_by(PC.number).all()
    # Свободные/занятые/активные считаем только по активным (включённым) ПК.
    active_pcs = [pc for pc in pcs if pc.is_active]
    total_pcs = len(active_pcs)
    busy_pcs = sum(1 for pc in active_pcs if pc.id in busy_pc_ids)
    free_pcs = total_pcs - busy_pcs

    if not is_admin(request):
        # Публичный экран: только активные ПК и их статус (свободен/занят),
        # без клиентов, выручки, цен, примечаний, токенов и форм управления.
        public_pcs = [
            {"number": pc.number, "is_busy": pc.id in busy_pc_ids}
            for pc in active_pcs
        ]
        return templates.TemplateResponse(
            request,
            "public.html",
            {
                "public_pcs": public_pcs,
                "free_pcs": free_pcs,
                "busy_pcs": busy_pcs,
                "total_pcs": total_pcs,
                "now": now,
            },
        )

    active = (
        db.query(ClientSession)
        .filter(ClientSession.ended_at.is_(None))
        .options(joinedload(ClientSession.client), joinedload(ClientSession.pc))
        .order_by(ClientSession.started_at)
        .all()
    )
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_total = round(
        float(
            db.query(func.coalesce(func.sum(ClientSession.cost), 0))
            .filter(
                ClientSession.ended_at.isnot(None),
                ClientSession.ended_at >= today_start,
            )
            .scalar()
            or 0
        ),
        2,
    )
    today_sessions = (
        db.query(ClientSession)
        .filter(
            ClientSession.ended_at.isnot(None),
            ClientSession.ended_at >= today_start,
        )
        .count()
    )
    clients = db.query(Client).order_by(Client.name).all()

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "active": active,
            "now": now,
            "today_total": today_total,
            "today_sessions": today_sessions,
            "free_pcs": free_pcs,
            "busy_pcs": busy_pcs,
            "total_pcs": total_pcs,
            "clients": clients,
            "pcs": pcs,
            "busy_pc_ids": busy_pc_ids,
        },
    )


@app.post("/start")
def start_session(
    request: Request,
    client_id: str = Form(""),
    pc_id: str = Form(""),
    note: str = Form(""),
    prepaid_minutes: str = Form(""),
    db: Session = Depends(get_db),
):
    guard = admin_guard(request)
    if guard is not None:
        return guard
    prepaid_raw = str(prepaid_minutes or "").strip()
    prepaid: int | None = None
    if prepaid_raw:
        try:
            prepaid = int(prepaid_raw)
        except (TypeError, ValueError):
            return redirect("/", err="Оплаченное время должно быть целым числом минут")
        if prepaid < 1 or prepaid > MAX_PREPAID_MINUTES:
            return redirect(
                "/",
                err=(
                    f"Оплаченное время должно быть от 1 до "
                    f"{MAX_PREPAID_MINUTES} минут"
                ),
            )
    try:
        client_pk = int(str(client_id).strip())
        pc_pk = int(str(pc_id).strip())
    except (TypeError, ValueError):
        return redirect("/", err="Некорректные данные формы: выберите клиента и компьютер")

    client = db.get(Client, client_pk)
    if client is None:
        return redirect("/", err="Клиент не найден")

    pc = db.get(PC, pc_pk)
    if pc is None:
        return redirect("/", err="Компьютер не найден")
    pc_number = pc.number
    if not pc.is_active:
        return redirect("/", err=f"Компьютер ПК-{pc_number} выключен")
    busy = (
        db.query(ClientSession.id)
        .filter(ClientSession.pc_id == pc.id, ClientSession.ended_at.is_(None))
        .first()
    )
    if busy is not None:
        return redirect(
            "/",
            err=f"Компьютер ПК-{pc_number} уже занят: сначала завершите активную сессию",
        )

    started_at = datetime.now()
    rate = pc.price_per_hour
    planned_end_at = (
        started_at + timedelta(minutes=prepaid) if prepaid is not None else None
    )
    prepaid_cost = (
        compute_cost(rate, started_at, planned_end_at)
        if planned_end_at is not None
        else None
    )
    session = ClientSession(
        client_id=client.id,
        pc_id=pc.id,
        started_at=started_at,
        note=note.strip()[:MAX_NOTE_LEN],
        hourly_rate=rate,  # снимок цены на момент старта
        prepaid_minutes=prepaid,
        planned_end_at=planned_end_at,
        prepaid_cost=prepaid_cost,
    )
    db.add(session)
    try:
        db.commit()
    except IntegrityError:
        # Гонка одновременных стартов: частичный уникальный индекс
        # uq_sessions_active_pc не дал создать вторую активную сессию на ПК.
        db.rollback()
        return redirect(
            "/",
            err=f"Компьютер ПК-{pc_number} уже занят: сначала завершите активную сессию",
        )
    if planned_end_at is not None:
        return redirect(
            "/",
            ok=(
                f"Сессия начата: {client.name} — ПК-{pc_number}. "
                f"Оплачено {prepaid} мин (₽{prepaid_cost:.2f}) "
                f"до {planned_end_at.strftime('%H:%M')}"
            ),
        )
    return redirect("/", ok=f"Сессия начата: {client.name} — ПК-{pc_number}")


@app.post("/sessions/{session_id}/end")
def end_session(session_id: int, request: Request, db: Session = Depends(get_db)):
    guard = admin_guard(request)
    if guard is not None:
        return guard
    session = (
        db.query(ClientSession)
        .options(joinedload(ClientSession.pc))
        .filter(ClientSession.id == session_id)
        .first()
    )
    if session is None:
        return redirect("/", err="Сессия не найдена")
    if session.ended_at is not None:
        return redirect("/", ok="Сессия уже завершена")

    now = datetime.now()
    # Используем снимок цены на момент старта; для старых записей без
    # снимка (hourly_rate IS NULL) — текущую цену ПК.
    rate = session.hourly_rate
    if rate is None:
        rate = session.pc.price_per_hour if session.pc is not None else 0.0
    if session.prepaid_minutes and session.planned_end_at is not None:
        planned_end = session.planned_end_at
        cost = session.prepaid_cost
        if cost is None:
            cost = compute_cost(rate, session.started_at, planned_end)
            session.prepaid_cost = cost
        cost = round(float(cost), 2)
        if now >= planned_end:
            # Время уже вышло — окончание по плановому времени.
            session.ended_at = planned_end
        else:
            session.ended_at = now
        session.cost = cost
        db.commit()
        if now >= planned_end:
            return redirect(
                "/",
                ok=(
                    f"Сессия завершена. Стоимость: ₽{cost:.2f} "
                    f"(предоплата {session.prepaid_minutes} мин)"
                ),
            )
        return redirect(
            "/",
            ok=(
                f"Сессия завершена досрочно. Стоимость: ₽{cost:.2f} "
                f"(оплачено {session.prepaid_minutes} мин, "
                f"предоплата не пересчитывается)"
            ),
        )
    cost = compute_cost(rate, session.started_at, now)
    session.ended_at = now
    session.cost = cost
    db.commit()
    return redirect("/", ok=f"Сессия завершена. Стоимость: ₽{cost:.2f}")


@app.get("/clients")
def clients_page(request: Request, db: Session = Depends(get_db)):
    guard = admin_guard(request)
    if guard is not None:
        return guard
    clients = (
        db.query(Client)
        .options(joinedload(Client.sessions))
        .order_by(Client.name)
        .all()
    )
    active_client_ids = {
        row[0]
        for row in db.query(ClientSession.client_id)
        .filter(ClientSession.ended_at.is_(None))
        .distinct()
        .all()
    }
    return templates.TemplateResponse(
        request,
        "clients.html",
        {"clients": clients, "active_client_ids": active_client_ids},
    )


@app.post("/clients")
def add_client(
    request: Request,
    name: str = Form(""),
    phone: str = Form(""),
    db: Session = Depends(get_db),
):
    guard = admin_guard(request)
    if guard is not None:
        return guard
    name = str(name).strip()
    if not name:
        return redirect("/clients", err="Имя клиента не может быть пустым")
    if len(name) > MAX_NAME_LEN:
        return redirect(
            "/clients", err=f"Имя клиента слишком длинное (максимум {MAX_NAME_LEN} символов)"
        )
    db.add(Client(name=name, phone=str(phone).strip()[:MAX_PHONE_LEN]))
    db.commit()
    return redirect("/clients", ok=f"Клиент «{name}» добавлен")


@app.post("/clients/{client_id}/delete")
def delete_client(client_id: int, request: Request, db: Session = Depends(get_db)):
    guard = admin_guard(request)
    if guard is not None:
        return guard
    client = db.get(Client, client_id)
    if client is None:
        return redirect("/clients", err="Клиент не найден")
    active = (
        db.query(ClientSession.id)
        .filter(ClientSession.client_id == client.id, ClientSession.ended_at.is_(None))
        .first()
    )
    if active is not None:
        return redirect(
            "/clients",
            err=f"Нельзя удалить клиента «{client.name}»: у него есть активная сессия",
        )
    for session in list(client.sessions):
        db.delete(session)
    db.delete(client)
    db.commit()
    return redirect("/clients", ok=f"Клиент «{client.name}» и все его сессии удалены")


@app.get("/pcs")
def pcs_page(request: Request, db: Session = Depends(get_db)):
    guard = admin_guard(request)
    if guard is not None:
        return guard
    pcs = db.query(PC).order_by(PC.number).all()
    busy_pc_ids = {
        row[0]
        for row in db.query(ClientSession.pc_id)
        .filter(ClientSession.ended_at.is_(None))
        .distinct()
        .all()
    }
    # ПК считается онлайн, если агент успешно опрашивал сервер недавно (<= 15 с).
    now = datetime.now()
    agent_online_ids = {
        pc.id
        for pc in pcs
        if pc.last_seen_at is not None
        and (now - pc.last_seen_at).total_seconds() <= AGENT_ONLINE_SECONDS
    }
    return templates.TemplateResponse(
        request,
        "pcs.html",
        {
            "pcs": pcs,
            "busy_pc_ids": busy_pc_ids,
            "agent_online_ids": agent_online_ids,
        },
    )


@app.post("/pcs")
def add_pc(
    request: Request,
    number: str = Form(""),
    price_per_hour: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
):
    guard = admin_guard(request)
    if guard is not None:
        return guard
    try:
        pc_number = int(str(number).strip())
    except (TypeError, ValueError):
        return redirect("/pcs", err="Номер ПК должен быть целым числом")
    if pc_number < 1:
        return redirect("/pcs", err="Номер ПК должен быть не меньше 1")

    try:
        price = float(str(price_per_hour).strip().replace(",", "."))
    except (TypeError, ValueError):
        return redirect("/pcs", err="Цена должна быть числом")
    if not math.isfinite(price) or price < 0:
        return redirect("/pcs", err="Цена должна быть неотрицательным числом")

    if db.query(PC.id).filter(PC.number == pc_number).first() is not None:
        return redirect("/pcs", err=f"ПК с номером {pc_number} уже существует")

    pc = PC(
        number=pc_number,
        price_per_hour=price,
        note=str(note).strip()[:MAX_NOTE_LEN],
        is_active=True,
        agent_token=generate_agent_token(),  # токен для агента этого ПК
    )
    db.add(pc)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return redirect("/pcs", err=f"ПК с номером {pc_number} уже существует")
    return redirect("/pcs", ok=f"ПК-{pc_number} добавлен")


@app.post("/pcs/{pc_id}/toggle")
def toggle_pc(pc_id: int, request: Request, db: Session = Depends(get_db)):
    guard = admin_guard(request)
    if guard is not None:
        return guard
    pc = db.get(PC, pc_id)
    if pc is None:
        return redirect("/pcs", err="Компьютер не найден")
    has_active_session = (
        db.query(ClientSession.id)
        .filter(ClientSession.pc_id == pc.id, ClientSession.ended_at.is_(None))
        .first()
        is not None
    )
    if pc.is_active and has_active_session:
        return redirect(
            "/pcs",
            err=f"Нельзя выключить ПК-{pc.number}: на нём активная сессия",
        )
    pc.is_active = not pc.is_active
    db.commit()
    state = "включён" if pc.is_active else "выключен"
    return redirect("/pcs", ok=f"ПК-{pc.number} {state}")


@app.post("/pcs/{pc_id}/delete")
def delete_pc(pc_id: int, request: Request, db: Session = Depends(get_db)):
    """Удалить ПК. Нельзя, если на нём идёт активная сессия.

    Завершённые сессии этого ПК удаляются вместе с ним (как и у клиента);
    сессии других ПК и клиенты не затрагиваются.
    """
    guard = admin_guard(request)
    if guard is not None:
        return guard
    pc = db.get(PC, pc_id)
    if pc is None:
        return redirect("/pcs", err="Компьютер не найден")
    active = (
        db.query(ClientSession.id)
        .filter(
            ClientSession.pc_id == pc.id,
            ClientSession.ended_at.is_(None),
        )
        .first()
    )
    if active is not None:
        return redirect(
            "/pcs",
            err=f"Нельзя удалить ПК-{pc.number}: на нём активная сессия",
        )
    number = pc.number
    sessions = list(pc.sessions)
    for session in sessions:
        db.delete(session)
    db.delete(pc)
    db.commit()
    if sessions:
        return redirect("/pcs", ok=f"ПК-{number} и его сессии удалены")
    return redirect("/pcs", ok=f"ПК-{number} удалён")


@app.get("/report")
def report(
    request: Request,
    days: int = Query(7, ge=1, le=90),
    db: Session = Depends(get_db),
):
    guard = admin_guard(request)
    if guard is not None:
        return guard
    now = datetime.now()
    start_day = (now - timedelta(days=days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    rows = (
        db.query(
            func.date(ClientSession.ended_at).label("day"),
            func.count(ClientSession.id).label("sessions"),
            func.coalesce(func.sum(ClientSession.cost), 0).label("total"),
        )
        .filter(
            ClientSession.ended_at.isnot(None),
            ClientSession.ended_at >= start_day,
        )
        .group_by(func.date(ClientSession.ended_at))
        .order_by(func.date(ClientSession.ended_at))
        .all()
    )
    totals_by_day = {
        str(row.day): (int(row.sessions or 0), round(float(row.total or 0), 2))
        for row in rows
    }
    calendar = []
    for i in range(days):
        d = (now - timedelta(days=days - 1 - i)).date()
        sessions, total = totals_by_day.get(str(d), (0, 0.0))
        calendar.append((d, sessions, total))
    period_total = round(sum(total for _, _, total in calendar), 2)
    period_sessions = sum(int(sessions) for _, sessions, _ in calendar)

    top_rows = (
        db.query(Client, func.coalesce(func.sum(ClientSession.cost), 0).label("spent"))
        .join(ClientSession)
        .filter(
            ClientSession.ended_at.isnot(None),
            ClientSession.ended_at >= start_day,
        )
        .group_by(Client.id)
        .order_by(func.coalesce(func.sum(ClientSession.cost), 0).desc())
        .limit(5)
        .all()
    )
    top = [(client, round(float(spent or 0), 2)) for client, spent in top_rows]

    recent = (
        db.query(ClientSession)
        .options(joinedload(ClientSession.client), joinedload(ClientSession.pc))
        .filter(
            ClientSession.ended_at.isnot(None),
            ClientSession.ended_at >= start_day,
        )
        .order_by(ClientSession.ended_at.desc())
        .limit(50)
        .all()
    )
    return templates.TemplateResponse(
        request,
        "report.html",
        {
            "days": days,
            "calendar": calendar,
            "period_total": period_total,
            "top": top,
            "recent": recent,
            "period_sessions": period_sessions,
        },
    )
