<#
.SYNOPSIS
    Локальный запуск приложения «Компьютерный клуб».

.DESCRIPTION
    Скрипт проверяет службу PostgreSQL, наличие .venv и занятость порта,
    затем запускает uvicorn app.main:app. Работает из любой директории:
    все пути вычисляются от расположения скрипта ($PSScriptRoot).

.PARAMETER Port
    Порт HTTP-сервера. По умолчанию 8000.

.PARAMETER Reload
    Включить авто-перезагрузку uvicorn при изменении файлов (--reload).

.PARAMETER BindAddress
    Адрес прослушивания. По умолчанию 0.0.0.0 (доступ с клиентских ПК по IP
    этого ПК, например http://192.168.1.100:8000). Для доступа только с этого ПК
    укажите -BindAddress 127.0.0.1.

.PARAMETER ServiceName
    Имя службы PostgreSQL в Windows (по умолчанию postgresql-x64-18; если не
    найдена, скрипт попробует найти службу postgresql*).

.EXAMPLE
    .\run.ps1
    .\run.ps1 -Port 8010
    .\run.ps1 -Reload
#>
[CmdletBinding()]
param(
    [int]$Port = 8000,
    [switch]$Reload,
    [string]$BindAddress = "0.0.0.0",
    [string]$ServiceName = "postgresql-x64-18"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = $PSScriptRoot
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$MainPy = Join-Path $ProjectRoot "app\main.py"
$displayHost = if ($BindAddress -eq "0.0.0.0") { "127.0.0.1" } else { $BindAddress }

function Write-Step {
    param([string]$Message)
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Message)
    Write-Host "    [OK] $Message" -ForegroundColor Green
}

function Write-Note {
    param([string]$Message)
    Write-Host "    [!] $Message" -ForegroundColor Yellow
}

if ($Port -lt 1 -or $Port -gt 65535) {
    Write-Host "Некорректный порт: $Port. Допустимый диапазон: 1..65535." -ForegroundColor Red
    exit 1
}

Push-Location -LiteralPath $ProjectRoot
try {
    # 1. Служба PostgreSQL.
    Write-Step "Проверка службы PostgreSQL ($ServiceName)"
    $service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if (-not $service) {
        $detected = Get-Service -Name 'postgresql*' -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($detected) { $ServiceName = $detected.Name; $service = $detected }
    }
    if (-not $service) {
        Write-Note "Служба PostgreSQL не найдена ($ServiceName). Убедитесь, что PostgreSQL установлен, или запустите БД вручную."
    }
    elseif ($service.Status -eq "Running") {
        Write-Ok "Служба $ServiceName уже запущена"
    }
    else {
        Write-Host "    Служба остановлена (статус: $($service.Status)) — запускаю..." -ForegroundColor Yellow
        try {
            Start-Service -Name $ServiceName -ErrorAction Stop
            $service.WaitForStatus("Running", [TimeSpan]::FromSeconds(20))
            Write-Ok "Служба $ServiceName запущена"
        }
        catch {
            Write-Host ""
            Write-Host "Не удалось запустить службу '$ServiceName': $($_.Exception.Message)" -ForegroundColor Red
            Write-Host "Запустите PowerShell от имени администратора и выполните:" -ForegroundColor Yellow
            Write-Host "    Start-Service $ServiceName" -ForegroundColor Yellow
            Write-Host "Либо запустите PostgreSQL другим способом и повторите .\run.ps1" -ForegroundColor Yellow
            exit 1
        }
    }

    # 2. Виртуальное окружение и файлы приложения.
    Write-Step "Проверка окружения Python"
    if (-not (Test-Path -LiteralPath $Python)) {
        Write-Host "Не найден интерпретатор .venv: $Python" -ForegroundColor Red
        Write-Host "Создайте окружение и установите зависимости:" -ForegroundColor Yellow
        Write-Host "    python -m venv .venv" -ForegroundColor Yellow
        Write-Host "    .\.venv\Scripts\python.exe -m pip install -r requirements.txt" -ForegroundColor Yellow
        exit 1
    }
    if (-not (Test-Path -LiteralPath $MainPy)) {
        Write-Host "Не найден $MainPy — похоже, скрипт лежит не в корне проекта." -ForegroundColor Red
        exit 1
    }
    Write-Ok "Интерпретатор: $Python"

    # 3. Занятость порта.
    Write-Step "Проверка порта $Port"
    $ownerPid = $null
    try {
        $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop)
        if ($listeners.Count -gt 0) {
            $ownerPid = $listeners[0].OwningProcess
        }
    }
    catch {
        # Get-NetTCPConnection может быть недоступен (или не нашёл слушателей) —
        # проверяем возможность занять порт через TcpListener.
        try {
            $tcp = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Any, $Port)
            $tcp.Start()
            $tcp.Stop()
        }
        catch {
            $ownerPid = 0
        }
    }
    if ($null -ne $ownerPid) {
        $ownerDescription = "процесс не определён"
        if ($ownerPid -gt 0) {
            $ownerProcess = Get-Process -Id $ownerPid -ErrorAction SilentlyContinue
            if ($ownerProcess) {
                $ownerDescription = "$($ownerProcess.ProcessName) (PID $ownerPid)"
            }
            else {
                $ownerDescription = "PID $ownerPid"
            }
        }
        $busyUrl = "http://${displayHost}:${Port}"
        Write-Host "Порт $Port уже занят: $ownerDescription" -ForegroundColor Yellow
        Write-Host "Возможно, приложение уже запущено: $busyUrl" -ForegroundColor Yellow
        Write-Host "Остановите занявший порт процесс или выберите другой порт: .\run.cmd -Port 8010" -ForegroundColor Yellow
        exit 1
    }
    Write-Ok "Порт $Port свободен"

    # 4. Запуск uvicorn.
    $url = "http://${displayHost}:${Port}"
    Write-Host ""
    Write-Host ("=" * 62) -ForegroundColor DarkGray
    Write-Host "  Компьютерный клуб — локальный запуск" -ForegroundColor White
    Write-Host "  Приложение:        $url" -ForegroundColor Green
    Write-Host "  Проверка (health): $url/health" -ForegroundColor Green
    Write-Host "  Документация API:  $url/docs" -ForegroundColor Green
    if ($BindAddress -eq "0.0.0.0") {
        Write-Host "  Доступ по сети:    http://<IP-этого-ПК>:${Port}  (для клиентских ПК и ВМ)" -ForegroundColor Green
    }
    Write-Host "  Остановка:         Ctrl+C" -ForegroundColor DarkGray
    Write-Host ("=" * 62) -ForegroundColor DarkGray
    Write-Host ""

    $uvicornArgs = @("-m", "uvicorn", "app.main:app", "--host", $BindAddress, "--port", "$Port")
    if ($Reload) {
        $uvicornArgs += "--reload"
        Write-Host "Режим авто-перезагрузки включён (--reload)." -ForegroundColor DarkGray
        Write-Host ""
    }
    & $Python @uvicornArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
