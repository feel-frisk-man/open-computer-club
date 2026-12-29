<#
.SYNOPSIS
    Развёртывание приложения «Компьютерный клуб» на новом Linux-сервере по SSH.

.DESCRIPTION
    Скрипт запускается на Windows (PowerShell 5.1+), упаковывает проект в tar.gz,
    загружает архив на сервер по scp и запускает там deploy/deploy.sh от root
    (или через sudo). На сервере должны быть свежая Debian/Ubuntu/Kali, systemd,
    доступ в интернет и SSH-доступ с правами root/sudo.

.PARAMETER Server
    Адрес сервера (IP или домен). Обязательный параметр.

.PARAMETER User
    SSH-пользователь. По умолчанию root. Для непривилегированного пользователя
    нужен sudo без пароля (или TTY-ввод пароля).

.PARAMETER SshPort
    SSH-порт. По умолчанию 22.

.PARAMETER KeyPath
    Путь к приватному SSH-ключу (например, C:\Users\User\.ssh\id_ed25519).
    Если не указан, ssh использует ключи по умолчанию/агент.

.PARAMETER InstallDir
    Каталог установки на сервере. По умолчанию /opt/computer-club.

.PARAMETER AppUser
    Системный пользователь приложения. По умолчанию computerclub.

.PARAMETER DbName
    Имя рабочей БД. По умолчанию clubdb.

.PARAMETER DbUser
    Пользователь PostgreSQL. По умолчанию club.

.PARAMETER DbPassword
    Пароль БД. Если не указан: на первом деплое генерируется случайный,
    при повторном — берётся из существующего .env на сервере.

.PARAMETER AdminUser
    Логин администратора сайта (/login). По умолчанию admin; при повторном
    деплое берётся из существующего .env на сервере.

.PARAMETER AdminPassword
    Пароль администратора сайта. По умолчанию admin123; при повторном деплое
    берётся из существующего .env на сервере. Смените его после установки!

.PARAMETER AppPort
    Порт uvicorn. По умолчанию 8000.

.PARAMETER HttpPort
    Порт nginx. По умолчанию 80.

.PARAMETER ServerName
    server_name в nginx. По умолчанию _.

.PARAMETER NoNginx
    Не устанавливать nginx; uvicorn слушает 0.0.0.0:AppPort.

.PARAMETER Seed
    Наполнить БД демо-данными.

.PARAMETER WithTests
    Создать тестовую БД <DbName>_test и прогнать PostgreSQL-тесты.

.PARAMETER KeepArchive
    Не удалять локальный tar.gz после загрузки (для отладки).

.PARAMETER DryRun
    Только упаковать проект и показать план (без SSH/scp).

.EXAMPLE
    .\deploy\deploy.ps1 -Server 192.168.1.50 -User kali -KeyPath C:\Users\User\.ssh\id_ed25519

.EXAMPLE
    .\deploy\deploy.ps1 -Server 203.0.113.10 -User root -KeyPath C:\Users\User\.ssh\id_ed25519 -Seed -WithTests

.EXAMPLE
    .\deploy\deploy.ps1 -Server club.example.com -User deploy -HttpPort 8080 -NoNginx
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Server,

    [string]$User = "root",
    [int]$SshPort = 22,
    [string]$KeyPath = "",

    [string]$InstallDir = "/opt/computer-club",
    [string]$AppUser = "computerclub",
    [string]$DbName = "clubdb",
    [string]$DbUser = "club",
    [string]$DbPassword = "",
    [string]$AdminUser = "",
    [string]$AdminPassword = "",

    [int]$AppPort = 8000,
    [int]$HttpPort = 80,
    [string]$ServerName = "_",

    [switch]$NoNginx,
    [switch]$Seed,
    [switch]$WithTests,
    [switch]$KeepArchive,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot

function Write-Step {
    param([string]$Message)
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Message)
    Write-Host "    [OK] $Message" -ForegroundColor Green
}

function Quote-Sh {
    param([string]$Value)
    return "'" + $Value.Replace("'", "'\''") + "'"
}

# --- Проверка локальных инструментов ----------------------------------------
foreach ($tool in @("ssh.exe", "scp.exe", "tar.exe")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "Не найден $tool. Установите OpenSSH-клиент и tar (входят в Windows 10/11)."
    }
}
if ($AppPort -lt 1 -or $AppPort -gt 65535) { throw "Некорректный AppPort: $AppPort" }
if ($HttpPort -lt 1 -or $HttpPort -gt 65535) { throw "Некорректный HttpPort: $HttpPort" }
if ($KeyPath -ne "" -and -not (Test-Path -LiteralPath $KeyPath)) {
    throw "SSH-ключ не найден: $KeyPath"
}

$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$localArchive = Join-Path $env:TEMP ("computer-club-deploy-" + $stamp + ".tar.gz")
$remoteArchive = "/tmp/computer-club-deploy-" + $stamp + ".tar.gz"
$remoteDir = "/tmp/computer-club-deploy-" + $stamp
$target = "$User@$Server"

$sshArgs = @("-p", "$SshPort", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15")
$scpArgs = @("-P", "$SshPort", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15")
if ($KeyPath -ne "") {
    $sshArgs += @("-i", $KeyPath)
    $scpArgs += @("-i", $KeyPath)
}

$deployExit = 1
try {
    # --- Упаковка проекта (без .git, .venv, .env, кэшей и БД) ----------------
    Write-Step "Упаковка проекта в архив"
    $excludeNames = @(".git", ".venv", ".env", ".tools", ".git-install", ".pytest_cache", ".tmp-pip")
    $items = Get-ChildItem -LiteralPath $ProjectRoot -Force | Where-Object {
        $_.Name -notin $excludeNames -and
        $_.Name -notmatch '^pip-' -and
        $_.Name -notmatch '\.(db|sqlite|sqlite3|log|tmp|tar\.gz)$'
    } | Select-Object -ExpandProperty Name
    if (-not ($items -contains "app") -or -not ($items -contains "deploy")) {
        throw "В $ProjectRoot не найдены каталоги app/ и deploy/ — проверьте расположение скрипта."
    }
    Push-Location -LiteralPath $ProjectRoot
    try {
        & tar.exe -czf $localArchive --exclude=__pycache__ --exclude=*.pyc --exclude=*.pyo --exclude=*.db @items
        if ($LASTEXITCODE -ne 0) { throw "tar.exe завершился с кодом $LASTEXITCODE" }
    }
    finally {
        Pop-Location
    }
    if (-not (Test-Path -LiteralPath $localArchive)) { throw "Архив не создан: $localArchive" }
    $archiveSizeMb = [math]::Round((Get-Item -LiteralPath $localArchive).Length / 1MB, 2)
    Write-Ok "Архив создан: $localArchive ($archiveSizeMb МБ)"

    # --- Параметры удалённого deploy.sh -------------------------------------
    $deployArgs = @(
        "--install-dir", (Quote-Sh $InstallDir),
        "--app-user", (Quote-Sh $AppUser),
        "--db-name", (Quote-Sh $DbName),
        "--db-user", (Quote-Sh $DbUser),
        "--app-port", "$AppPort",
        "--http-port", "$HttpPort",
        "--server-name", (Quote-Sh $ServerName)
    )
    if ($NoNginx) { $deployArgs += "--no-nginx" }
    if ($Seed) { $deployArgs += "--seed" }
    if ($WithTests) { $deployArgs += "--with-tests" }
    if ($DbPassword -ne "") { $deployArgs += @("--db-password", (Quote-Sh $DbPassword)) }
    if ($AdminUser -ne "") { $deployArgs += @("--admin-user", (Quote-Sh $AdminUser)) }
    if ($AdminPassword -ne "") { $deployArgs += @("--admin-password", (Quote-Sh $AdminPassword)) }
    $deployArgLine = $deployArgs -join " "

    if ($DryRun) {
        Write-Host ""
        Write-Host "DRY-RUN: архив готов, SSH/scp не выполняются." -ForegroundColor Yellow
        Write-Host "  Цель:            $target (порт SSH $SshPort)"
        Write-Host "  Удалённый архив: $remoteArchive"
        Write-Host "  deploy.sh:       bash deploy/deploy.sh $deployArgLine"
        if (-not $KeepArchive) {
            Write-Host "  (архив будет удалён; используйте -KeepArchive, чтобы сохранить)" -ForegroundColor DarkGray
        }
        $deployExit = 0
        return
    }

    # --- Проверка SSH --------------------------------------------------------
    Write-Step "Проверка SSH-подключения к $target (порт $SshPort)"
    & ssh.exe @sshArgs $target "echo connected"
    if ($LASTEXITCODE -ne 0) { throw "Не удалось подключиться по SSH к $target (код $LASTEXITCODE)" }
    Write-Ok "SSH-подключение работает"

    # --- Загрузка архива -----------------------------------------------------
    Write-Step "Загрузка архива на сервер ($remoteArchive)"
    & scp.exe @scpArgs $localArchive "${target}:${remoteArchive}"
    if ($LASTEXITCODE -ne 0) { throw "scp завершился с кодом $LASTEXITCODE" }
    Write-Ok "Архив загружен"

    # --- Запуск deploy.sh на сервере ----------------------------------------
    $remoteScript = @"
set -euo pipefail
REMOTE_DIR=$(Quote-Sh $remoteDir)
REMOTE_ARCHIVE=$(Quote-Sh $remoteArchive)
cleanup() { rm -rf "`$REMOTE_DIR" "`$REMOTE_ARCHIVE"; }
trap cleanup EXIT
rm -rf "`$REMOTE_DIR"
mkdir -p "`$REMOTE_DIR"
tar -xzf "`$REMOTE_ARCHIVE" -C "`$REMOTE_DIR"
if [ "`$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi
`$SUDO bash "`$REMOTE_DIR/deploy/deploy.sh" $deployArgLine
"@

    Write-Step "Развёртывание на сервере (deploy/deploy.sh)"
    $remoteScriptB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($remoteScript))
    & ssh.exe @sshArgs -t $target "echo $remoteScriptB64 | base64 -d | bash"
    $deployExit = $LASTEXITCODE
    if ($deployExit -ne 0) {
        throw "deploy/deploy.sh завершился с кодом $deployExit (см. вывод выше)"
    }
    Write-Ok "Развёртывание на сервере завершено"

    $portSuffix = ""
    if (-not $NoNginx -and $HttpPort -ne 80) { $portSuffix = ":$HttpPort" }
    if ($NoNginx) { $portSuffix = ":$AppPort" }
    Write-Host ""
    Write-Host "Готово. Приложение должно быть доступно: http://${Server}${portSuffix}/" -ForegroundColor Green
}
finally {
    if ($KeepArchive) {
        if (Test-Path -LiteralPath $localArchive) {
            Write-Host "Локальный архив сохранён: $localArchive" -ForegroundColor DarkGray
        }
    }
    elseif (Test-Path -LiteralPath $localArchive) {
        Remove-Item -LiteralPath $localArchive -Force -ErrorAction SilentlyContinue
    }
}
exit $deployExit
