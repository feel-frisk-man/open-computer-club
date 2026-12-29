#!/usr/bin/env bash
# =============================================================================
# deploy.sh — развёртывание приложения «Компьютерный клуб» на чистом Linux-сервере
# =============================================================================
# Поддерживаемые ОС: Debian 12+, Ubuntu 24.04+, Kali Linux (apt + systemd, Python 3.11+).
# Запуск на сервере от root (или пользователя с sudo):
#     sudo bash deploy/deploy.sh
#     sudo bash deploy/deploy.sh --seed --with-tests
#     sudo bash deploy/deploy.sh --http-port 8080 --no-nginx
#
# Скрипт идемпотентен: повторный запуск обновляет код и конфигурацию,
# не удаляя данные PostgreSQL. Полный список параметров: deploy.sh --help
# =============================================================================
set -Eeuo pipefail

ORIG_ARGS=("$@")

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"

APP_USER="computerclub"
APP_GROUP=""
INSTALL_DIR="/opt/computer-club"
SERVICE_NAME="computer-club"
NGINX_SITE_NAME="computer-club"
DB_NAME="clubdb"
DB_USER="club"
DB_PASSWORD=""
DB_HOST="127.0.0.1"
DB_PORT=""
ADMIN_USER=""
ADMIN_PASSWORD=""
SESSION_SECRET=""
APP_PORT="8000"
HTTP_PORT="80"
SERVER_NAME="_"
WITH_NGINX=1
WITH_TESTS=0
SEED=0
DRY_RUN=0
GENERATED_PASSWORD=0

log()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
ok()   { printf '    \033[1;32m[OK]\033[0m %s\n' "$*"; }
warn() { printf '    \033[1;33m[!]\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mОШИБКА:\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<'USAGE'
Развёртывание приложения «Компьютерный клуб» на новом Linux-сервере с нуля.

Использование:
    sudo bash deploy/deploy.sh [параметры]

Что делает скрипт:
  1. Устанавливает системные пакеты (Python 3.11+, venv, pip, PostgreSQL, nginx, rsync).
  2. Запускает PostgreSQL, создаёт роль и базу данных приложения, настраивает pg_hba.
  3. Создаёт системного пользователя, копирует проект в /opt/computer-club.
  4. Создаёт .venv, устанавливает зависимости из requirements.txt.
  5. Генерирует .env с DATABASE_URL (пароль — случайный или из --db-password)
     и данными входа администратора (ADMIN_USERNAME/ADMIN_PASSWORD/SESSION_SECRET).
  6. Создаёт и запускает systemd-службу computer-club.
  7. Настраивает nginx как reverse proxy на порт 80 (если не указан --no-nginx).
  8. Открывает порт в активном файрволе (ufw/firewalld), если он есть.
  9. Проверяет /health и печатает итоговую информацию.

Параметры:
    --install-dir DIR       Каталог установки (по умолчанию: /opt/computer-club)
    --app-user USER         Системный пользователь приложения (по умолчанию: computerclub)
    --db-name NAME          Имя рабочей БД (по умолчанию: clubdb)
    --db-user USER          Пользователь PostgreSQL (по умолчанию: club)
    --db-password PASS      Пароль пользователя БД (по умолчанию: случайный 24 символа;
                            при повторном запуске берётся из существующего .env)
    --admin-user USER       Логин администратора сайта (по умолчанию: admin;
                            при повторном запуске берётся из существующего .env)
    --admin-password PASS   Пароль администратора сайта (по умолчанию: admin123;
                            при повторном запуске берётся из существующего .env;
                            допустимы латиница, цифры и _ . @ + -)
    --app-port PORT         Порт uvicorn (по умолчанию: 8000)
    --http-port PORT        Порт nginx (по умолчанию: 80)
    --server-name NAME      server_name в nginx (по умолчанию: _)
    --no-nginx              Не устанавливать nginx; uvicorn слушает 0.0.0.0:APP_PORT
    --seed                  Наполнить рабочую БД демо-данными (seed_demo.py)
    --with-tests            Создать тестовую БД <db-name>_test и прогнать unittest
    --dry-run               Показать план действий и выйти (ничего не меняя)
    -h, --help              Показать эту справку

Примеры:
    sudo bash deploy/deploy.sh
    sudo bash deploy/deploy.sh --seed --with-tests
    sudo bash deploy/deploy.sh --http-port 8080 --server-name club.example.com
    sudo bash deploy/deploy.sh --no-nginx --app-port 8000
    # повторное развёртывание (обновление кода, данные БД сохраняются):
    sudo bash deploy/deploy.sh
USAGE
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --install-dir)
            [[ $# -ge 2 ]] || die "Параметр --install-dir требует значение"
            INSTALL_DIR="$2"; shift 2 ;;
        --app-user)
            [[ $# -ge 2 ]] || die "Параметр --app-user требует значение"
            APP_USER="$2"; shift 2 ;;
        --db-name)
            [[ $# -ge 2 ]] || die "Параметр --db-name требует значение"
            DB_NAME="$2"; shift 2 ;;
        --db-user)
            [[ $# -ge 2 ]] || die "Параметр --db-user требует значение"
            DB_USER="$2"; shift 2 ;;
        --db-password)
            [[ $# -ge 2 ]] || die "Параметр --db-password требует значение"
            DB_PASSWORD="$2"; shift 2 ;;
        --admin-user)
            [[ $# -ge 2 ]] || die "Параметр --admin-user требует значение"
            ADMIN_USER="$2"; shift 2 ;;
        --admin-password)
            [[ $# -ge 2 ]] || die "Параметр --admin-password требует значение"
            ADMIN_PASSWORD="$2"; shift 2 ;;
        --app-port)
            [[ $# -ge 2 ]] || die "Параметр --app-port требует значение"
            APP_PORT="$2"; shift 2 ;;
        --http-port)
            [[ $# -ge 2 ]] || die "Параметр --http-port требует значение"
            HTTP_PORT="$2"; shift 2 ;;
        --server-name)
            [[ $# -ge 2 ]] || die "Параметр --server-name требует значение"
            SERVER_NAME="$2"; shift 2 ;;
        --no-nginx)
            WITH_NGINX=0; shift ;;
        --seed)
            SEED=1; shift ;;
        --with-tests)
            WITH_TESTS=1; shift ;;
        --dry-run)
            DRY_RUN=1; shift ;;
        -h|--help)
            usage; exit 0 ;;
        *)
            die "Неизвестный параметр: $1 (справка: --help)" ;;
    esac
done

APP_GROUP="$APP_USER"
INSTALL_DIR="${INSTALL_DIR%/}"
[[ -n "$INSTALL_DIR" ]] || INSTALL_DIR="/"

# ----------------------------- Валидация ------------------------------------
[[ "$INSTALL_DIR" == /* ]] || die "--install-dir должен быть абсолютным путём"
[[ "$INSTALL_DIR" != "/" ]] || die "--install-dir не может быть корнем /"
[[ "$INSTALL_DIR" != *[[:space:]]* ]] || die "--install-dir не должен содержать пробелы"
[[ "$APP_USER" =~ ^[a-z_][a-z0-9_-]*$ ]] || die "Некорректное имя пользователя: $APP_USER"
[[ "$DB_NAME" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "Некорректное имя БД: $DB_NAME (латиница, цифры, _)"
[[ "$DB_USER" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "Некорректное имя пользователя БД: $DB_USER"
if [[ -n "$ADMIN_USER" && ! "$ADMIN_USER" =~ ^[A-Za-z0-9_.@-]+$ ]]; then
    die "Некорректный --admin-user: $ADMIN_USER (латиница, цифры и _ . @ -)"
fi
if [[ -n "$ADMIN_PASSWORD" && ! "$ADMIN_PASSWORD" =~ ^[A-Za-z0-9_.@+-]+$ ]]; then
    die "Некорректный --admin-password: допустимы латиница, цифры и _ . @ + - (без пробелов)"
fi
[[ "$APP_PORT" =~ ^[0-9]+$ ]] && (( APP_PORT >= 1 && APP_PORT <= 65535 )) || die "Некорректный --app-port: $APP_PORT"
[[ "$HTTP_PORT" =~ ^[0-9]+$ ]] && (( HTTP_PORT >= 1 && HTTP_PORT <= 65535 )) || die "Некорректный --http-port: $HTTP_PORT"
[[ "$SERVER_NAME" =~ ^[A-Za-z0-9._*-]+$ ]] || die "Некорректный --server-name: $SERVER_NAME"
if (( WITH_NGINX )) && [[ "$APP_PORT" == "$HTTP_PORT" ]]; then
    die "--app-port и --http-port не должны совпадать при использовании nginx"
fi
[[ "$DB_NAME" != *"_test" ]] || die "--db-name не должен оканчиваться на _test (это имя для тестовой БД)"
for required in requirements.txt app/main.py app/models.py app/database.py smoke_test_app.py scripts/seed_demo.py; do
    [[ -f "$PROJECT_ROOT/$required" ]] || die "В проекте не найден файл $PROJECT_ROOT/$required"
done

if (( DRY_RUN )); then
    log "DRY-RUN: план развёртывания (изменения не вносятся)"
    cat <<EOF
  Проект-источник:      $PROJECT_ROOT
  Каталог установки:    $INSTALL_DIR
  Пользователь сервиса: $APP_USER
  Рабочая БД:           $DB_NAME (роль $DB_USER, пароль: $( [[ -n "$DB_PASSWORD" ]] && echo "задан" || echo "из .env или случайный" ))
  Администратор сайта:  ${ADMIN_USER:-admin} (пароль: $( [[ -n "$ADMIN_PASSWORD" ]] && echo "задан" || echo "из .env или admin123" ))
  uvicorn:              127.0.0.1:$APP_PORT (или 0.0.0.0:$APP_PORT при --no-nginx)
  nginx:                $( (( WITH_NGINX )) && echo "да, порт $HTTP_PORT, server_name $SERVER_NAME" || echo "нет (--no-nginx)" )
  systemd-служба:       $SERVICE_NAME.service
  Демо-данные:          $( (( SEED )) && echo "да" || echo "нет" )
  PostgreSQL-тесты:     $( (( WITH_TESTS )) && echo "да (БД ${DB_NAME}_test)" || echo "нет" )
  Файрвол:              порт $( (( WITH_NGINX )) && echo "$HTTP_PORT" || echo "$APP_PORT" )/tcp, если активен ufw/firewalld
EOF
    exit 0
fi

# ------------------------- Права root / ОС / система ------------------------
if [[ "${EUID}" -ne 0 ]]; then
    if command -v sudo >/dev/null 2>&1; then
        log "Нужны права root — перезапускаю скрипт через sudo..."
        exec sudo bash "$0" "${ORIG_ARGS[@]}"
    else
        die "Запустите скрипт от root (sudo недоступен)"
    fi
fi

[[ -r /etc/os-release ]] && . /etc/os-release || true
command -v apt-get >/dev/null 2>&1 || die "Поддерживаются Debian/Ubuntu/Kali (нужен apt-get). Текущая ОС: ${PRETTY_NAME:-неизвестно}"
command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]] || die "Нужен systemd (systemctl не работает). Скрипт рассчитан на обычный Linux-сервер с systemd."

log "ОС: ${PRETTY_NAME:-неизвестно}; установка в $INSTALL_DIR"

# --------------------------- Системные пакеты -------------------------------
export DEBIAN_FRONTEND=noninteractive
log "Установка системных пакетов (apt)..."
PACKAGES=(
    ca-certificates curl
    python3 python3-venv python3-pip python3-dev
    build-essential libpq-dev
    postgresql postgresql-contrib
    rsync
)
if (( WITH_NGINX )); then
    PACKAGES+=(nginx)
fi
apt-get update -y
apt-get install -y --no-install-recommends "${PACKAGES[@]}"
ok "Системные пакеты установлены"

PY_OK="$(python3 - <<'PY'
import sys
print("1" if sys.version_info >= (3, 11) else "0")
PY
)"
[[ "$PY_OK" == "1" ]] || die "Нужен Python 3.11+ (найден: $(python3 --version 2>&1)). На Ubuntu 22.04 установите python3.11 или используйте Ubuntu 24.04+/Debian 12+."

# ------------------------------ PostgreSQL ----------------------------------
log "Настройка PostgreSQL..."
systemctl enable --now postgresql >/dev/null 2>&1 || die "Не удалось запустить службу postgresql"
PG_READY=0
for _ in $(seq 1 30); do
    if runuser -u postgres -- pg_isready -q >/dev/null 2>&1; then
        PG_READY=1
        break
    fi
    sleep 1
done
(( PG_READY == 1 )) || die "PostgreSQL не запустился за 30 секунд (проверьте: systemctl status postgresql)"

DB_PORT="$(runuser -u postgres -- psql -d postgres -Atqc 'SHOW port;' | tr -d '[:space:]')"
[[ "$DB_PORT" =~ ^[0-9]+$ ]] || die "Не удалось определить порт PostgreSQL"
ok "PostgreSQL запущен (порт $DB_PORT)"

# Пароль БД: из параметра, из существующего .env (повторный деплой) или случайный.
ENV_FILE="$INSTALL_DIR/.env"
if [[ -z "$DB_PASSWORD" && -f "$ENV_FILE" ]]; then
    DB_PASSWORD="$(python3 - "$ENV_FILE" <<'PY'
import re
import sys
import urllib.parse
from pathlib import Path
try:
    text = Path(sys.argv[1]).read_text(encoding="utf-8")
except OSError:
    text = ""
match = re.search(r"^DATABASE_URL=postgresql[^:]*://[^:/@]+:([^@]*)@", text, re.M)
print(urllib.parse.unquote(match.group(1)) if match else "")
PY
)"
fi
if [[ -z "$DB_PASSWORD" ]]; then
    DB_PASSWORD="$(python3 - <<'PY'
import secrets
import string
alphabet = string.ascii_letters + string.digits
print("".join(secrets.choice(alphabet) for _ in range(24)))
PY
)"
    GENERATED_PASSWORD=1
fi
[[ -n "$DB_PASSWORD" ]] || die "Пароль БД пуст"

# Создание/обновление роли и рабочей БД (идемпотентно, данные сохраняются).
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d postgres \
    -v app_user="$DB_USER" -v app_password="$DB_PASSWORD" -v app_db="$DB_NAME" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN', :'app_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user') \gexec
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L', :'app_user', :'app_password') \gexec
SELECT format('CREATE DATABASE %I OWNER %I ENCODING %L', :'app_db', :'app_user', 'UTF8')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'app_db') \gexec
SELECT format('ALTER DATABASE %I OWNER TO %I', :'app_db', :'app_user') \gexec
SQL

TEST_DB_NAME="${DB_NAME}_test"
if (( WITH_TESTS )); then
    runuser -u postgres -- psql -v ON_ERROR_STOP=1 -d postgres \
        -v app_user="$DB_USER" -v app_db="$TEST_DB_NAME" <<'SQL'
SELECT format('CREATE DATABASE %I OWNER %I ENCODING %L', :'app_db', :'app_user', 'UTF8')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'app_db') \gexec
SELECT format('ALTER DATABASE %I OWNER TO %I', :'app_db', :'app_user') \gexec
SQL
    ok "Тестовая БД $TEST_DB_NAME готова"
fi

# Гарантируем правило TCP-подключения с 127.0.0.1 по паролю (scram-sha-256).
HBA_FILE="$(runuser -u postgres -- psql -d postgres -Atqc 'SHOW hba_file;' | tr -d '\r' | head -n 1)"
if [[ -n "$HBA_FILE" && -f "$HBA_FILE" ]]; then
    if ! grep -Eq '^[[:space:]]*host[[:space:]]+all[[:space:]]+all[[:space:]]+127\.0\.0\.1/32[[:space:]]+scram-sha-256' "$HBA_FILE"; then
        HBA_TMP="$(mktemp)"
        awk '
            BEGIN { done = 0 }
            /^[[:space:]]*host[[:space:]]/ && !done {
                print "host    all             all             127.0.0.1/32            scram-sha-256"
                done = 1
            }
            { print }
            END {
                if (!done) print "host    all             all             127.0.0.1/32            scram-sha-256"
            }
        ' "$HBA_FILE" > "$HBA_TMP"
        cat "$HBA_TMP" > "$HBA_FILE"
        rm -f "$HBA_TMP"
        runuser -u postgres -- psql -d postgres -Atqc 'SELECT pg_reload_conf();' >/dev/null
        ok "В pg_hba.conf добавлено правило host all all 127.0.0.1/32 scram-sha-256"
    else
        ok "pg_hba.conf уже разрешает подключение с 127.0.0.1 по паролю"
    fi
else
    warn "Не удалось найти pg_hba.conf — предполагаю, что TCP-подключение с 127.0.0.1 уже настроено"
fi

if ! PGPASSWORD="$DB_PASSWORD" psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" -Atqc 'SELECT 1;' 2>/dev/null | grep -qx '1'; then
    die "Не удалось подключиться к PostgreSQL по TCP ($DB_HOST:$DB_PORT, пользователь $DB_USER). Проверьте pg_hba.conf и пароль."
fi
ok "PostgreSQL готов: БД $DB_NAME, роль $DB_USER"

# --------------------- Пользователь, каталог, файлы -------------------------
log "Подготовка пользователя $APP_USER и каталога $INSTALL_DIR..."
if ! getent group "$APP_GROUP" >/dev/null 2>&1; then
    groupadd --system "$APP_GROUP"
    ok "Создана системная группа $APP_GROUP"
fi
install -d -m 0755 "$(dirname "$INSTALL_DIR")"
if ! id -u "$APP_USER" >/dev/null 2>&1; then
    NOLOGIN_BIN="$(command -v nologin || echo /usr/sbin/nologin)"
    useradd --system --gid "$APP_GROUP" --home-dir "$INSTALL_DIR" --create-home --shell "$NOLOGIN_BIN" "$APP_USER"
    ok "Создан системный пользователь $APP_USER"
else
    ok "Пользователь $APP_USER уже существует"
fi
install -d -m 0755 -o "$APP_USER" -g "$APP_GROUP" "$INSTALL_DIR"

SRC_REAL="$(cd "$PROJECT_ROOT" && pwd -P)"
DST_REAL="$(cd "$INSTALL_DIR" && pwd -P)"
if [[ "$SRC_REAL" != "$DST_REAL" ]]; then
    log "Копирование файлов проекта в $INSTALL_DIR..."
    rsync -a --delete \
        --exclude '.git/' \
        --exclude '.venv/' \
        --exclude '.env' \
        --exclude '__pycache__/' \
        --exclude '*.pyc' \
        --exclude '*.pyo' \
        --exclude '*.db' \
        --exclude '*.sqlite*' \
        --exclude '.tools/' \
        --exclude '.git-install/' \
        --exclude '.pytest_cache/' \
        --exclude '*.log' \
        --exclude '*.tmp' \
        "$PROJECT_ROOT/" "$INSTALL_DIR/"
    ok "Файлы приложения скопированы (данные и .env в $INSTALL_DIR сохранены)"
else
    ok "Скрипт запущен из каталога установки — копирование не требуется"
fi
chown -R "$APP_USER:$APP_GROUP" "$INSTALL_DIR"

# ------------------------ Виртуальное окружение -----------------------------
VENV_DIR="$INSTALL_DIR/.venv"
log "Установка Python-зависимостей в $VENV_DIR..."
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    (cd "$INSTALL_DIR" && runuser -u "$APP_USER" -- env HOME="$INSTALL_DIR" python3 -m venv "$VENV_DIR") || die "Не удалось создать venv (проверьте пакет python3-venv)"
fi
(
    cd "$INSTALL_DIR" && runuser -u "$APP_USER" -- env HOME="$INSTALL_DIR" \
        "$VENV_DIR/bin/python" -m pip install \
        --disable-pip-version-check --no-cache-dir -r "$INSTALL_DIR/requirements.txt"
) || die "Не удалось установить зависимости из requirements.txt (нужен доступ в интернет/PyPI)"
ok "Зависимости установлены"

log "Смоук-тест приложения (SQLite, рабочую БД не затрагивает)..."
if (cd "$INSTALL_DIR" && runuser -u "$APP_USER" -- env HOME="$INSTALL_DIR" "$VENV_DIR/bin/python" smoke_test_app.py); then
    ok "Смоук-тест пройден"
else
    die "Смоук-тест не пройден — исправьте ошибки и повторите развёртывание"
fi

# --------------- Логин/пароль администратора сайта --------------------------
if [[ -f "$ENV_FILE" ]]; then
    if [[ -z "$ADMIN_USER" ]]; then
        ADMIN_USER="$(python3 - "$ENV_FILE" <<'PY'
import re
import sys
from pathlib import Path
try:
    text = Path(sys.argv[1]).read_text(encoding="utf-8")
except OSError:
    text = ""
match = re.search(r"^ADMIN_USERNAME=(.*)$", text, re.M)
print(match.group(1).strip().strip('"').strip("'") if match else "")
PY
)"
    fi
    if [[ -z "$ADMIN_PASSWORD" ]]; then
        ADMIN_PASSWORD="$(python3 - "$ENV_FILE" <<'PY'
import re
import sys
from pathlib import Path
try:
    text = Path(sys.argv[1]).read_text(encoding="utf-8")
except OSError:
    text = ""
match = re.search(r"^ADMIN_PASSWORD=(.*)$", text, re.M)
print(match.group(1).strip().strip('"').strip("'") if match else "")
PY
)"
    fi
    if [[ -z "$SESSION_SECRET" ]]; then
        SESSION_SECRET="$(python3 - "$ENV_FILE" <<'PY'
import re
import sys
from pathlib import Path
try:
    text = Path(sys.argv[1]).read_text(encoding="utf-8")
except OSError:
    text = ""
match = re.search(r"^SESSION_SECRET=(.*)$", text, re.M)
print(match.group(1).strip().strip('"').strip("'") if match else "")
PY
)"
    fi
fi
[[ -n "$ADMIN_USER" ]] || ADMIN_USER="admin"
[[ -n "$ADMIN_PASSWORD" ]] || ADMIN_PASSWORD="admin123"
if [[ -z "$SESSION_SECRET" ]]; then
    SESSION_SECRET="$(python3 - <<'PY'
import secrets
print(secrets.token_hex(32))
PY
)"
fi

# --------------------------------- .env --------------------------------------
log "Запись конфигурации $ENV_FILE..."
URL_PASSWORD="$(python3 - "$DB_PASSWORD" <<'PY'
import sys
import urllib.parse
print(urllib.parse.quote(sys.argv[1], safe=""))
PY
)"
DATABASE_URL="postgresql+psycopg2://${DB_USER}:${URL_PASSWORD}@${DB_HOST}:${DB_PORT}/${DB_NAME}"
(
    umask 077
    cat > "$ENV_FILE" <<EOF
# Сгенерировано deploy/deploy.sh; локальная конфигурация приложения.
DATABASE_URL=${DATABASE_URL}
ADMIN_USERNAME=${ADMIN_USER}
ADMIN_PASSWORD=${ADMIN_PASSWORD}
SESSION_SECRET=${SESSION_SECRET}
EOF
)
chown "$APP_USER:$APP_GROUP" "$ENV_FILE"
chmod 600 "$ENV_FILE"
ok ".env создан (права 600, владелец $APP_USER)"

# ------------------------------ systemd -------------------------------------
BIND_HOST="127.0.0.1"
PROXY_ARGS="--proxy-headers --forwarded-allow-ips=127.0.0.1"
if (( ! WITH_NGINX )); then
    BIND_HOST="0.0.0.0"
    PROXY_ARGS=""
fi
log "Настройка systemd-службы $SERVICE_NAME..."
cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=Computer Club web application (FastAPI + PostgreSQL)
Documentation=file://${INSTALL_DIR}/README.md
After=network-online.target postgresql.service
Wants=network-online.target postgresql.service

[Service]
Type=simple
User=${APP_USER}
Group=${APP_GROUP}
WorkingDirectory=${INSTALL_DIR}
Environment=PYTHONUNBUFFERED=1
ExecStart=${VENV_DIR}/bin/python -m uvicorn app.main:app --host ${BIND_HOST} --port ${APP_PORT} ${PROXY_ARGS}
Restart=on-failure
RestartSec=3
TimeoutStopSec=15
KillSignal=SIGINT
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=read-only
ReadWritePaths=${INSTALL_DIR}
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
if ! systemctl restart "$SERVICE_NAME"; then
    journalctl -u "$SERVICE_NAME" -n 60 --no-pager || true
    die "Служба $SERVICE_NAME не запустилась (см. журнал выше)"
fi
sleep 2
if ! systemctl is-active --quiet "$SERVICE_NAME"; then
    journalctl -u "$SERVICE_NAME" -n 60 --no-pager || true
    die "Служба $SERVICE_NAME не запустилась (см. журнал выше)"
fi
ok "Служба $SERVICE_NAME запущена и добавлена в автозапуск"

# -------------------------------- nginx -------------------------------------
if (( WITH_NGINX )); then
    log "Настройка nginx (HTTP-порт $HTTP_PORT)..."
    NGINX_AVAIL="/etc/nginx/sites-available/${NGINX_SITE_NAME}"
    NGINX_ENABLED="/etc/nginx/sites-enabled/${NGINX_SITE_NAME}"
    cat > "$NGINX_AVAIL" <<EOF
# Сгенерировано deploy/deploy.sh
server {
    listen ${HTTP_PORT} default_server;
    server_name ${SERVER_NAME};

    access_log /var/log/nginx/${NGINX_SITE_NAME}.access.log;
    error_log  /var/log/nginx/${NGINX_SITE_NAME}.error.log;

    location / {
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 60s;
    }
}
EOF
    ln -sfn "$NGINX_AVAIL" "$NGINX_ENABLED"
    # Стандартная страница nginx не должна перехватывать default_server.
    rm -f /etc/nginx/sites-enabled/default
    nginx -t || die "Ошибка конфигурации nginx (см. вывод nginx -t)"
    systemctl enable nginx >/dev/null 2>&1 || true
    if ! systemctl restart nginx; then
        journalctl -u nginx -n 40 --no-pager || true
        die "Не удалось запустить nginx"
    fi
    ok "nginx настроен как reverse proxy на 127.0.0.1:${APP_PORT}"
else
    # При переходе на --no-nginx отключаем ранее созданный сайт nginx.
    NGINX_ENABLED="/etc/nginx/sites-enabled/${NGINX_SITE_NAME}"
    if [[ -L "$NGINX_ENABLED" || -f "$NGINX_ENABLED" ]]; then
        rm -f "$NGINX_ENABLED"
        if systemctl is-active --quiet nginx; then
            systemctl reload nginx || warn "nginx не перезагрузился после отключения сайта ${NGINX_SITE_NAME}"
        fi
        ok "Прежний сайт nginx ${NGINX_SITE_NAME} отключён (--no-nginx)"
    fi
fi

# -------------------------------- Файрвол -----------------------------------
PUBLIC_PORT="$APP_PORT"
if (( WITH_NGINX )); then PUBLIC_PORT="$HTTP_PORT"; fi
log "Проверка файрвола (порт ${PUBLIC_PORT}/tcp)..."
if command -v ufw >/dev/null 2>&1 && LC_ALL=C ufw status 2>/dev/null | grep -q '^Status: active'; then
    ufw allow "${PUBLIC_PORT}/tcp" >/dev/null || warn "Не удалось добавить правило ufw"
    ok "ufw: разрешён порт ${PUBLIC_PORT}/tcp"
fi
if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    firewall-cmd --permanent --add-port="${PUBLIC_PORT}/tcp" >/dev/null || true
    firewall-cmd --reload >/dev/null || true
    ok "firewalld: разрешён порт ${PUBLIC_PORT}/tcp"
fi
if ! command -v ufw >/dev/null 2>&1 && ! command -v firewall-cmd >/dev/null 2>&1; then
    warn "ufw/firewalld не найдены — убедитесь, что порт ${PUBLIC_PORT}/tcp открыт в облачном файрволе"
fi

# --------------------------- Тесты и демо-данные -----------------------------
if (( WITH_TESTS )); then
    log "PostgreSQL-тесты (тестовая БД $TEST_DB_NAME)..."
    if (cd "$INSTALL_DIR" && runuser -u "$APP_USER" -- env HOME="$INSTALL_DIR" \
        TEST_DATABASE_URL="postgresql+psycopg2://${DB_USER}:${URL_PASSWORD}@${DB_HOST}:${DB_PORT}/${TEST_DB_NAME}" \
        "$VENV_DIR/bin/python" -m unittest discover -s tests -v); then
        ok "PostgreSQL-тесты пройдены ($TEST_DB_NAME)"
    else
        die "PostgreSQL-тесты не пройдены"
    fi
fi

if (( SEED )); then
    log "Наполнение БД $DB_NAME демо-данными..."
    if (cd "$INSTALL_DIR" && runuser -u "$APP_USER" -- env HOME="$INSTALL_DIR" "$VENV_DIR/bin/python" scripts/seed_demo.py); then
        ok "Демо-данные добавлены (повторный запуск безопасен)"
    else
        die "Не удалось добавить демо-данные"
    fi
fi

# ------------------------------ Health-check --------------------------------
if (( WITH_NGINX )); then
    HEALTH_URL="http://127.0.0.1:${HTTP_PORT}/health"
else
    HEALTH_URL="http://127.0.0.1:${APP_PORT}/health"
fi
log "Проверка приложения: $HEALTH_URL..."
HEALTH_OK=0
for _ in $(seq 1 30); do
    if curl --noproxy '*' -fsS --max-time 3 "$HEALTH_URL" 2>/dev/null | grep -q '"status"[[:space:]]*:[[:space:]]*"ok"'; then
        HEALTH_OK=1
        break
    fi
    sleep 1
done
if (( HEALTH_OK == 0 )); then
    journalctl -u "$SERVICE_NAME" -n 80 --no-pager || true
    if (( WITH_NGINX )); then
        tail -n 40 "/var/log/nginx/${NGINX_SITE_NAME}.error.log" 2>/dev/null || true
    fi
    die "Приложение не ответило на $HEALTH_URL за 30 секунд"
fi
ok "Приложение отвечает: $HEALTH_URL → {\"status\":\"ok\"}"

# Проверяем и главную страницу: она обращается к БД и рендерит шаблоны.
if (( WITH_NGINX )); then
    LOCAL_BASE_URL="http://127.0.0.1:${HTTP_PORT}/"
else
    LOCAL_BASE_URL="http://127.0.0.1:${APP_PORT}/"
fi
if ! curl --noproxy '*' -fsS --max-time 5 "$LOCAL_BASE_URL" 2>/dev/null | grep -q 'Компьютерный клуб'; then
    journalctl -u "$SERVICE_NAME" -n 80 --no-pager || true
    if (( WITH_NGINX )); then
        tail -n 40 "/var/log/nginx/${NGINX_SITE_NAME}.error.log" 2>/dev/null || true
    fi
    die "Приложение отвечает на /health, но главная страница не открывается ($LOCAL_BASE_URL) — проверьте подключение к БД и .env"
fi
ok "Главная страница открывается: $LOCAL_BASE_URL"

# -------------------------------- Итог --------------------------------------
SERVER_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
[[ -n "${SERVER_IP:-}" ]] || SERVER_IP="<IP-сервера>"
if (( WITH_NGINX )); then
    if [[ "$HTTP_PORT" == "80" ]]; then
        APP_URL="http://${SERVER_IP}/"
    else
        APP_URL="http://${SERVER_IP}:${HTTP_PORT}/"
    fi
else
    APP_URL="http://${SERVER_IP}:${APP_PORT}/"
fi

printf '\n'
printf '======================================================================\n'
printf '  Развёртывание завершено успешно\n'
printf '======================================================================\n'
printf '  Приложение:        %s\n' "$APP_URL"
printf '  Health-check:      %s\n' "${APP_URL}health"
printf '  Каталог установки: %s\n' "$INSTALL_DIR"
printf '  Служба systemd:    %s.service\n' "$SERVICE_NAME"
printf '  Пользователь:      %s\n' "$APP_USER"
printf '  Администратор:     %s / %s (смените пароль в %s при необходимости)\n' "$ADMIN_USER" "$ADMIN_PASSWORD" "$ENV_FILE"
printf '  PostgreSQL:        %s@%s:%s/%s\n' "$DB_USER" "$DB_HOST" "$DB_PORT" "$DB_NAME"
printf '  Конфигурация:      %s (права 600)\n' "$ENV_FILE"
if (( GENERATED_PASSWORD )); then
    printf '  Пароль БД:         сгенерирован и сохранён в %s\n' "$ENV_FILE"
fi
if (( WITH_NGINX )); then
    printf '  Nginx:             /etc/nginx/sites-available/%s (порт %s)\n' "$NGINX_SITE_NAME" "$HTTP_PORT"
else
    printf '  Nginx:             не используется (uvicorn слушает 0.0.0.0:%s)\n' "$APP_PORT"
fi
printf '  Демо-данные:       %s\n' "$( (( SEED )) && echo "добавлены" || echo "не добавлялись (sudo -u $APP_USER $VENV_DIR/bin/python $INSTALL_DIR/scripts/seed_demo.py)" )"
printf '\n'
printf '  Полезные команды:\n'
printf '    systemctl status %s\n' "$SERVICE_NAME"
printf '    journalctl -u %s -f\n' "$SERVICE_NAME"
printf '    systemctl restart %s\n' "$SERVICE_NAME"
printf '    sudo bash %s/deploy/deploy.sh          # обновление/повторный деплой\n' "$INSTALL_DIR"
printf '    sudo bash %s/deploy/deploy.sh --seed   # добавить демо-данные\n' "$INSTALL_DIR"
printf '\n'
if [[ "$APP_URL" == *"<IP-сервера>"* ]]; then
    printf '  Откройте в браузере: http://%s%s\n' "<IP-сервера>" "$( (( WITH_NGINX )) && { [[ "$HTTP_PORT" == "80" ]] && echo "/" || echo ":$HTTP_PORT/"; } || echo ":$APP_PORT/" )"
fi
printf '  Для HTTPS выпустите сертификат Let'\''s Encrypt: apt-get install -y certbot python3-certbot-nginx && certbot --nginx -d <домен>\n'
printf '======================================================================\n'
