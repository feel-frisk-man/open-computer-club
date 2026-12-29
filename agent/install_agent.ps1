<#
.SYNOPSIS
    ComputerClubAgent locker installer for a Windows client PC.

.DESCRIPTION
    Copies agent_core.py and client_agent.py to the install directory, creates config.json,
    configures autostart at user logon (scheduled task or Startup shortcut), checks the
    server connection and starts the agent.
    Run from the agent folder (agent_core.py and client_agent.py must be next to this script).
    Administrator rights are recommended for ProgramData install and scheduled task
    registration; without them a Startup shortcut is used.

.PARAMETER ServerUrl
    Club server URL, http:// or https://, e.g. http://192.168.1.100:8000.
    Required for installation.

.PARAMETER PcNumber
    PC number in the web app (integer >= 1). Required for installation.

.PARAMETER AgentToken
    PC token from the /pcs page of the web app (ASCII: letters, digits, '-' and '_').
    Required for installation. Cyrillic/spaces are not allowed (HTTP header).

.PARAMETER AdminPin
    Admin PIN for local unlock. Default 1234.
    config.json stores only the SHA-256 (hex) of the UTF-8 PIN string.

.PARAMETER InstallDir
    Install directory. Default C:\ProgramData\ComputerClubAgent.

.PARAMETER PythonPath
    Path to python.exe (Python 3.11+ with tkinter). Auto-detected when omitted.

.PARAMETER RunAsUser
    User to autostart for (DOMAIN\User). If omitted, the agent starts at logon of ANY
    user on this PC (AtLogOn trigger without UserId + "Users" group / Common Startup),
    so new accounts work without reinstalling the agent.

.PARAMETER DisableTaskManager
    Additionally disable Task Manager for all users (DisableTaskMgr=1 in HKLM and HKCU).
    By default Task Manager is ALLOWED: the agent process is protected from termination
    by non-admin users via DACL.

.PARAMETER AllowTaskManager
    Explicitly allow Task Manager and clear any previous DisableTaskMgr=1
    (this is the default mode; the flag is kept for compatibility).

.PARAMETER NoStart
    Do not start the agent immediately after installation.

.PARAMETER SkipCheck
    Skip server connectivity check (client_agent.py --once).

.PARAMETER Uninstall
    Remove the agent: processes, scheduled task, Startup shortcut, directory, DisableTaskMgr.
    All options except InstallDir and RunAsUser are optional for uninstall.
    If -RunAsUser was used at install, pass it to uninstall to remove that user's
    Startup shortcut.

.PARAMETER InstallPython
    Deprecated: Python is now installed automatically when missing (kept for
    compatibility).

.PARAMETER SkipPythonInstall
    Do not try to install Python automatically when Python 3.11+ is not found;
    fail with instructions instead (useful for offline/controlled PCs).

.PARAMETER Interactive
    Interactive setup wizard: asks for server URL, shows the PC list with tokens
    (via /api/agent/pcs; if the server requires it, asks for the server admin
    username/password - HTTP Basic), lets you choose a PC, PIN, directory,
    Task Manager mode and start option. Enabled automatically when
    install_agent.ps1 / .cmd is run without required options.

.PARAMETER NonInteractive
    Do not run the wizard when required options are missing - fail validation
    (for scripts/automation). Explicit -Interactive has priority.

.PARAMETER Help
    Show help. -h also works.

.EXAMPLE
    .\install_agent.cmd
    Interactive wizard (double-click works too).

.EXAMPLE
    .\install_agent.ps1 -Interactive
    Interactive wizard with prompts.

.EXAMPLE
    .\install_agent.cmd -ServerUrl http://192.168.1.100:8000 -PcNumber 1 -AgentToken "PASTE_TOKEN_FROM_PCS" -AdminPin "2468"

.EXAMPLE
    .\install_agent.ps1 -ServerUrl http://192.168.1.100:8000 -PcNumber 2 -AgentToken "PASTE_TOKEN_FROM_PCS" -NoStart -SkipCheck

.EXAMPLE
    .\install_agent.ps1 -Uninstall

.NOTES
    Requires Windows PowerShell 5.1+ or PowerShell 7+.
#>
[CmdletBinding()]
param(
    [string]$ServerUrl,
    [int]$PcNumber = 0,
    [string]$AgentToken,
    [string]$AdminPin = '1234',
    [string]$InstallDir = 'C:\ProgramData\ComputerClubAgent',
    [string]$PythonPath,
    [string]$RunAsUser,
    [switch]$DisableTaskManager,
    [switch]$AllowTaskManager,
    [switch]$Interactive,
    [switch]$NonInteractive,
    [switch]$NoStart,
    [switch]$SkipCheck,
    [switch]$Uninstall,
    [switch]$InstallPython,
    [switch]$SkipPythonInstall,
    [Alias('h', '?')]
    [switch]$Help
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$script:TaskName = 'ComputerClubAgent'
$script:ShortcutName = 'ComputerClubAgent.lnk'
$script:PolicyKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Policies\System'
$script:MachinePolicyKey = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Policies\System'
$script:PolicyValueName = 'DisableTaskMgr'
$script:DefaultInstallDir = 'C:\ProgramData\ComputerClubAgent'
$script:KeepPinHash = ''

function Fail {
    param([string]$Message)
    Write-Host ''
    Write-Host ("ERROR: {0}" -f $Message) -ForegroundColor Red
    exit 1
}

function Write-Step {
    param([string]$Message)
    Write-Host ''
    Write-Host ("== {0}" -f $Message) -ForegroundColor Cyan
}

function Show-Usage {
    $lines = @(
        'Computer club locker agent installer (ComputerClubAgent)',
        '',
        'Usage:',
    '  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install_agent.ps1 -ServerUrl <URL> -PcNumber <N> -AgentToken <TOKEN> [options]',
    '  .\install_agent.cmd -ServerUrl <URL> -PcNumber <N> -AgentToken <TOKEN> [options]',
        '  .\install_agent.ps1 -Uninstall [-InstallDir <path>] [-RunAsUser <user>]',
        '',
        'Required install options:',
        '  -ServerUrl <URL>          Club server URL (http:// or https://), e.g. http://192.168.1.100:8000',
        '  -PcNumber <N>             PC number in the web app (integer >= 1)',
    '  -AgentToken <TOKEN>       PC token from /pcs (ASCII: letters, digits, - and _)',
        '',
        'Optional options:',
        '  -AdminPin <PIN>           Admin unlock PIN (default 1234; SHA-256 is stored in config)',
        '  -InstallDir <path>        Install directory (default C:\ProgramData\ComputerClubAgent)',
        '  -PythonPath <path>        Path to python.exe (3.11+ with tkinter); auto-detect otherwise',
        '  -RunAsUser <DOMAIN\User>  Autostart only for this user (default: any user)',
        '  -DisableTaskManager       Also disable Task Manager for all users (default: allowed)',
        '  -AllowTaskManager         Allow Task Manager and clear DisableTaskMgr (default)',
        '  -NoStart                  Do not start the agent immediately after install',
        '  -SkipCheck                Skip server connectivity check (client_agent.py --once)',
        '  -InstallPython            Deprecated: Python is installed automatically when missing',
        '  -SkipPythonInstall        Do not auto-install Python when missing (fail with instructions)',
        '  -Interactive              Interactive setup wizard (default when run without required options; asks server admin login if required)',
        '  -NonInteractive           Do not ask; fail on missing options (for scripts)',
        '  -Uninstall                Remove agent (processes, task, shortcut, directory, DisableTaskMgr)',
        '  -Help, -h                 Show this help',
        '',
        'Examples:',
    '  .\install_agent.cmd                                      # interactive wizard (double-click too)',
    '  .\install_agent.ps1 -Interactive                         # wizard with prompts',
    '  .\install_agent.cmd -ServerUrl http://192.168.1.100:8000 -PcNumber 1 -AgentToken "PASTE_TOKEN_FROM_PCS" -AdminPin "2468"',
    '  .\install_agent.ps1 -ServerUrl http://127.0.0.1:8000 -PcNumber 2 -AgentToken "PASTE_TOKEN_FROM_PCS" -InstallDir "C:\ClubAgent" -NoStart -SkipCheck',
        '  .\install_agent.ps1 -Uninstall',
        '',
        'Full help: Get-Help .\install_agent.ps1 -Full'
    )
    Write-Host ($lines -join [Environment]::NewLine)
}

function Get-ObjectProperty {
    param($Object, [string]$Name, $Default = '')
    if ($null -ne $Object) {
        $property = $Object.PSObject.Properties[$Name]
        if ($null -ne $property) { return $property.Value }
    }
    return $Default
}

function Read-WithDefault {
    param([string]$Prompt, [string]$Default = '')
    $suffix = ''
    if (-not [string]::IsNullOrEmpty($Default)) { $suffix = ' [' + $Default + ']' }
    $answer = Read-Host ($Prompt + $suffix)
    if ($null -eq $answer) { return $Default }
    $answer = $answer.Trim()
    if ([string]::IsNullOrEmpty($answer)) { return $Default }
    return $answer
}

function Read-YesNo {
    param([string]$Prompt, [bool]$DefaultYes = $true)
    $suffix = ' [y/N]'
    if ($DefaultYes) { $suffix = ' [Y/n]' }
    while ($true) {
        $answer = Read-Host ($Prompt + $suffix)
        if ($null -eq $answer -or [string]::IsNullOrWhiteSpace($answer)) { return $DefaultYes }
        $value = $answer.Trim().ToLowerInvariant()
        if ($value -in @('y', 'yes', '1', 'д', 'да')) { return $true }
        if ($value -in @('n', 'no', '0', 'н', 'нет', 'т')) { return $false }
        Write-Host '  Please answer y (yes) or n (no).' -ForegroundColor Yellow
    }
}

function Read-SecretValue {
    param([string]$Prompt)
    # При перенаправленном вводе (тесты/скрипты) Read-Host -AsSecureString
    # может не читать stdin — используем обычный Read-Host.
    if ([Console]::IsInputRedirected) {
        $value = Read-Host $Prompt
        if ($null -eq $value) { return '' }
        return $value.Trim()
    }
    $secure = Read-Host $Prompt -AsSecureString
    if ($null -eq $secure) { return '' }
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

function Normalize-ServerUrlInput {
    param([string]$Value)
    $text = ([string]$Value).Trim().Trim('"').Trim()
    if ([string]::IsNullOrWhiteSpace($text)) { return $null }
    if ($text -notmatch '^[A-Za-z][A-Za-z0-9+.-]*://') { $text = 'http://' + $text }
    $text = $text.TrimEnd('/')
    $uri = $null
    try { $uri = [System.Uri]$text } catch { return $null }
    if ($null -eq $uri -or -not $uri.IsAbsoluteUri -or ($uri.Scheme -ne 'http' -and $uri.Scheme -ne 'https') -or [string]::IsNullOrWhiteSpace($uri.Host)) {
        return $null
    }
    return $text
}

function Get-AgentPcList {
    param(
        [string]$BaseUrl,
        [string]$User = '',
        [string]$Password = ''
    )
    # Windows PowerShell 5.1 у Invoke-RestMethod/Invoke-WebRequest может
    # декодировать JSON без charset как Latin-1 (русские примечания ПК
    # превращаются в «Ð¡Ñ‚Ð°Ð½Ð´Ð°Ñ€Ñ‚»). Читаем сырые байты и декодируем UTF-8.
    # Сервер может требовать авторизацию администратора (HTTP Basic) для
    # /api/agent/pcs; результат возвращаем объектом с признаками Ok/Unauthorized.
    $result = @{ Items = @(); Ok = $false; Unauthorized = $false }
    try {
        $requestParams = @{
            Uri = ($BaseUrl + '/api/agent/pcs')
            UseBasicParsing = $true
            TimeoutSec = 8
            ErrorAction = 'Stop'
        }
        if (-not [string]::IsNullOrEmpty($User)) {
            $pair = $User + ':' + $Password
            $basic = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($pair))
            $requestParams['Headers'] = @{ Authorization = 'Basic ' + $basic }
        }
        $response = Invoke-WebRequest @requestParams
        $json = $null
        try {
            if ($null -ne $response.RawContentStream) {
                $response.RawContentStream.Position = 0
                $bytes = $response.RawContentStream.ToArray()
                $json = [System.Text.Encoding]::UTF8.GetString($bytes)
            }
        } catch { $json = $null }
        if ([string]::IsNullOrWhiteSpace($json)) { $json = [string]$response.Content }
        $parsed = $json | ConvertFrom-Json
        $rawPcs = Get-ObjectProperty -Object $parsed -Name 'pcs' -Default $null
        if ($null -ne $rawPcs) {
            $result.Items = @($rawPcs)
            $result.Ok = $true
            return $result
        }
    } catch {
        $statusCode = 0
        try {
            if ($null -ne $_.Exception.Response -and $null -ne $_.Exception.Response.StatusCode) {
                $statusCode = [int]$_.Exception.Response.StatusCode
            }
        } catch { $statusCode = 0 }
        if ($statusCode -eq 401) {
            $result.Unauthorized = $true
        } else {
            Write-Host ('  Failed to get PC list: ' + $_.Exception.Message) -ForegroundColor Yellow
        }
    }
    return $result
}

function ConvertTo-LatinText {
    param([string]$Text)
    # Transliterate Cyrillic (e.g. PC notes from the server) to Latin so the
    # installer console stays pure ASCII/Latin on any Windows code page.
    if ([string]::IsNullOrEmpty($Text)) { return '' }
    $from = 'абвгдеёжзийклмнопрстуфхцчшщъыьэюяАБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ'
    $to = @(
        'a','b','v','g','d','e','e','zh','z','i','y','k','l','m','n','o','p','r','s','t','u','f','kh','ts','ch','sh','shch','','y','','e','yu','ya',
        'A','B','V','G','D','E','E','Zh','Z','I','Y','K','L','M','N','O','P','R','S','T','U','F','Kh','Ts','Ch','Sh','Shch','','Y','','E','Yu','Ya'
    )
    $builder = New-Object System.Text.StringBuilder
    for ($i = 0; $i -lt $Text.Length; $i++) {
        $ch = $Text[$i]
        $index = $from.IndexOf($ch)
        if ($index -ge 0) {
            [void]$builder.Append($to[$index])
        } elseif ([int]$ch -lt 128) {
            [void]$builder.Append($ch)
        } else {
            [void]$builder.Append('?')
        }
    }
    return $builder.ToString()
}

function Invoke-InteractiveSetup {
    param(
        [string]$ServerUrl,
        [int]$PcNumber,
        [string]$AgentToken,
        [string]$AdminPin,
        [string]$InstallDir,
        [bool]$DisableTaskManager,
        [bool]$AllowTaskManager,
        [bool]$NoStart
    )

    Write-Host ''
    Write-Host '=== Interactive Computer Club Agent Setup ===' -ForegroundColor Cyan
    Write-Host 'Press Enter to accept the value in square brackets.'

    $existing = $null
    $existingConfigPath = Join-Path $script:DefaultInstallDir 'config.json'
    if (Test-Path -LiteralPath $existingConfigPath -PathType Leaf) {
        try {
            $existing = Get-Content -LiteralPath $existingConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
        } catch { $existing = $null }
    }

    # 1. Адрес сервера
    $defaultServer = ''
    if (-not [string]::IsNullOrWhiteSpace($ServerUrl)) { $defaultServer = $ServerUrl.Trim() }
    elseif ($null -ne $existing) { $defaultServer = [string](Get-ObjectProperty -Object $existing -Name 'server_url' -Default '') }
    if ([string]::IsNullOrWhiteSpace($defaultServer)) { $defaultServer = 'http://192.168.1.100:8000' }
    while ($true) {
        $answer = Read-WithDefault -Prompt 'Server URL (e.g. http://192.168.1.100:8000)' -Default $defaultServer
        $server = Normalize-ServerUrlInput -Value $answer
        if ($null -ne $server) { break }
        Write-Host '  Invalid URL. Example: http://192.168.1.100:8000' -ForegroundColor Yellow
    }

    # 2. Список ПК с сервера (токен подставляется автоматически)
    $pcList = @()
    Write-Host ''
    Write-Host ("Fetching PC list from {0} ..." -f $server) -ForegroundColor DarkGray
    $pcFetch = Get-AgentPcList -BaseUrl $server
    if ($pcFetch.Unauthorized) {
        Write-Host 'This server requires administrator login to show the PC list.' -ForegroundColor Yellow
        $serverUser = Read-WithDefault -Prompt 'Server admin username' -Default 'admin'
        $serverPassword = Read-SecretValue -Prompt 'Server admin password (Enter - default admin123)'
        if ([string]::IsNullOrEmpty($serverPassword)) { $serverPassword = 'admin123' }
        Write-Host ("Fetching PC list from {0} ..." -f $server) -ForegroundColor DarkGray
        $pcFetch = Get-AgentPcList -BaseUrl $server -User $serverUser -Password $serverPassword
        if (-not $pcFetch.Ok) {
            Write-Host '  Could not fetch the PC list with these credentials - enter PC number and token manually.' -ForegroundColor Yellow
        }
    }
    $pcList = @($pcFetch.Items)

    if ($pcList.Count -gt 0) {
        Write-Host ''
        Write-Host 'Available PCs on the server:' -ForegroundColor Cyan
        Write-Host '  PC      Status                         Note'
        foreach ($item in $pcList) {
            $num = [int](Get-ObjectProperty -Object $item -Name 'pc_number' -Default 0)
            $isActive = [bool](Get-ObjectProperty -Object $item -Name 'is_active' -Default $true)
            $isBusy = [bool](Get-ObjectProperty -Object $item -Name 'is_busy' -Default $false)
            $online = [bool](Get-ObjectProperty -Object $item -Name 'online' -Default $false)
            $status = 'free'
            if (-not $isActive) { $status = 'disabled' }
            elseif ($isBusy) { $status = 'busy' }
            if ($online) { $status = $status + ', agent online' }
            $note = ConvertTo-LatinText ([string](Get-ObjectProperty -Object $item -Name 'note' -Default ''))
            if ($note.Length -gt 42) { $note = $note.Substring(0, 39) + '...' }
            Write-Host ("  PC-{0,-4} {1,-30} {2}" -f $num, $status, $note)
        }
        $defaultPc = ''
        if ($PcNumber -ge 1) {
            $match = $pcList | Where-Object { [int](Get-ObjectProperty -Object $_ -Name 'pc_number' -Default 0) -eq $PcNumber } | Select-Object -First 1
            if ($null -ne $match) { $defaultPc = [string]$PcNumber }
        }
        if ([string]::IsNullOrEmpty($defaultPc) -and $null -ne $existing) {
            $defaultPc = [string](Get-ObjectProperty -Object $existing -Name 'pc_number' -Default '')
        }
        while ($true) {
            $answer = Read-WithDefault -Prompt 'PC number to install the agent on' -Default $defaultPc
            $chosen = $null
            if ($answer -match '^\d+$') {
                $chosen = $pcList | Where-Object { [int](Get-ObjectProperty -Object $_ -Name 'pc_number' -Default 0) -eq [int]$answer } | Select-Object -First 1
            }
            if ($null -ne $chosen) { break }
            Write-Host '  Enter a PC number from the list.' -ForegroundColor Yellow
        }
        $PcNumber = [int](Get-ObjectProperty -Object $chosen -Name 'pc_number' -Default 0)
        $AgentToken = ([string](Get-ObjectProperty -Object $chosen -Name 'agent_token' -Default '')).Trim()
        if ([string]::IsNullOrWhiteSpace($AgentToken)) {
            Write-Host ('  PC-' + $PcNumber + ' has no token on the server - enter it manually.') -ForegroundColor Yellow
            while ($true) {
                $answer = Read-WithDefault -Prompt 'Agent token (ASCII)' -Default ''
                if ($answer -match '^[\x21-\x7E]+$') { $AgentToken = $answer.Trim(); break }
                Write-Host '  Token must be an ASCII string without spaces.' -ForegroundColor Yellow
            }
        }
        Write-Host ("  Selected PC-{0}; agent token inserted automatically." -f $PcNumber) -ForegroundColor Green
    } else {
        Write-Host '  PC list unavailable (server is not running or old version) - enter PC number and token manually.' -ForegroundColor Yellow
        Write-Host '  Copy the PC token from the /pcs page of the web app.' -ForegroundColor Yellow
        $defaultPc = ''
        if ($PcNumber -ge 1) { $defaultPc = [string]$PcNumber }
        elseif ($null -ne $existing) { $defaultPc = [string](Get-ObjectProperty -Object $existing -Name 'pc_number' -Default '') }
        while ($true) {
            $answer = Read-WithDefault -Prompt 'PC number' -Default $defaultPc
            if ($answer -match '^\d+$' -and [int]$answer -ge 1) { $PcNumber = [int]$answer; break }
            Write-Host '  Enter an integer >= 1.' -ForegroundColor Yellow
        }
        $defaultToken = ''
        if (-not [string]::IsNullOrWhiteSpace($AgentToken)) { $defaultToken = $AgentToken.Trim() }
        elseif ($null -ne $existing) { $defaultToken = [string](Get-ObjectProperty -Object $existing -Name 'agent_token' -Default '') }
        while ($true) {
            $answer = Read-WithDefault -Prompt 'Agent token (ASCII, from /pcs page)' -Default $defaultToken
            if ($answer -match '^[\x21-\x7E]+$') { $AgentToken = $answer.Trim(); break }
            Write-Host '  Token must be an ASCII string without spaces (letters, digits, - and _).' -ForegroundColor Yellow
        }
    }

    # 3. PIN администратора
    $existingHash = ''
    if ($null -ne $existing) {
        $existingHash = [string](Get-ObjectProperty -Object $existing -Name 'admin_pin_sha256' -Default '')
    }
    $pinHint = 'Enter - default 1234'
    if ($existingHash -match '^[0-9a-fA-F]{64}$') { $pinHint = 'Enter - keep current PIN' }
    $pinEntered = Read-SecretValue -Prompt ('Admin PIN (' + $pinHint + ')')
    $keepPinHash = ''
    if ([string]::IsNullOrEmpty($pinEntered)) {
        if ($existingHash -match '^[0-9a-fA-F]{64}$') {
            $keepPinHash = $existingHash.ToLowerInvariant()
            $AdminPin = '1234'
        } else {
            $AdminPin = '1234'
        }
    } else {
        $AdminPin = $pinEntered
    }

    # 4. Каталог установки
    while ($true) {
        $answer = Read-WithDefault -Prompt 'Install directory' -Default $InstallDir
        $answer = $answer.Trim().Trim('"').Trim()
        if ([string]::IsNullOrWhiteSpace($answer)) { $answer = $script:DefaultInstallDir }
        if (-not [System.IO.Path]::IsPathRooted($answer)) {
            Write-Host '  An absolute path is required, e.g. C:\ProgramData\ComputerClubAgent' -ForegroundColor Yellow
            continue
        }
        try { $full = [System.IO.Path]::GetFullPath($answer) } catch {
            Write-Host '  Invalid path.' -ForegroundColor Yellow
            continue
        }
        $InstallDir = Resolve-InstallDir -Path $full
        break
    }

    # 5. Диспетчер задач и запуск
    $defaultDisable = [bool]$DisableTaskManager
    if ([bool]$AllowTaskManager) { $defaultDisable = $false }
    $disableTm = Read-YesNo -Prompt 'Disable Task Manager for all users? (default: allowed)' -DefaultYes $defaultDisable
    $startNow = Read-YesNo -Prompt 'Start the agent right after installation?' -DefaultYes (-not $NoStart)

    Write-Host ''
    Write-Host '--- Installation options ---' -ForegroundColor Cyan
    Write-Host ("  Server          : {0}" -f $server)
    Write-Host ("  PC              : PC-{0}" -f $PcNumber)
    $tokenHint = $AgentToken
    if ($tokenHint.Length -gt 10) { $tokenHint = $tokenHint.Substring(0, 8) + '...' + $tokenHint.Substring($tokenHint.Length - 4) }
    Write-Host ("  Token           : {0}" -f $tokenHint)
    if (-not [string]::IsNullOrEmpty($keepPinHash)) {
        Write-Host '  PIN             : keep current'
    } elseif ($AdminPin -eq '1234') {
        Write-Host '  PIN             : 1234 (default - consider changing it)'
    } else {
        Write-Host '  PIN             : set'
    }
    Write-Host ("  Install dir     : {0}" -f $InstallDir)
    if ($disableTm) { Write-Host '  Task Manager    : disable for all users' }
    else { Write-Host '  Task Manager    : allowed' }
    if ($startNow) { Write-Host '  Start now       : yes' } else { Write-Host '  Start now       : no' }
    Write-Host '  Autostart       : at logon of any user'
    Write-Host ''
    if (-not (Read-YesNo -Prompt 'Start installation?' -DefaultYes $true)) {
        Write-Host 'Installation cancelled.'
        return $null
    }
    return [pscustomobject]@{
        ServerUrl = $server
        PcNumber = $PcNumber
        AgentToken = $AgentToken
        AdminPin = $AdminPin
        KeepPinHash = $keepPinHash
        InstallDir = $InstallDir
        DisableTaskManager = $disableTm
        AllowTaskManager = (-not $disableTm)
        NoStart = (-not $startNow)
    }
}

function Get-DefaultRunAsUser {
    $domain = [Environment]::GetEnvironmentVariable('USERDOMAIN')
    $user = [Environment]::GetEnvironmentVariable('USERNAME')
    if (-not [string]::IsNullOrWhiteSpace($domain) -and -not [string]::IsNullOrWhiteSpace($user)) {
        return ("{0}\{1}" -f $domain, $user)
    }
    try {
        $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
        if ($identity -and -not [string]::IsNullOrWhiteSpace($identity.Name)) { return $identity.Name }
    } catch { }
    if (-not [string]::IsNullOrWhiteSpace($user)) { return $user }
    return ''
}

function Resolve-InstallDir {
    param([string]$Path)
    $value = $Path
    if ([string]::IsNullOrWhiteSpace($value)) { $value = $script:DefaultInstallDir }
    $value = $value.Trim().Trim('"').Trim()
    if ([string]::IsNullOrWhiteSpace($value)) { $value = $script:DefaultInstallDir }
    try {
        $full = [System.IO.Path]::GetFullPath($value)
    } catch {
        Fail ("Invalid -InstallDir path: {0}" -f $value)
    }
    while ($full.Length -gt 3 -and ($full.EndsWith('\') -or $full.EndsWith('/'))) {
        $full = $full.Substring(0, $full.Length - 1)
    }
    if ($full.Length -eq 2 -and $full[1] -eq ':') { $full += '\' }
    return $full
}

function Get-Sha256Hex {
    param([string]$Text)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text)
        $hash = $sha.ComputeHash($bytes)
        return ([System.BitConverter]::ToString($hash) -replace '-', '').ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
}

function Stop-AgentProcesses {
    param([string]$Directory)
    $stopped = 0
    $processes = @()
    try {
        $processes = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.CommandLine -and
            ($_.CommandLine.IndexOf($Directory, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -and
            ($_.CommandLine.IndexOf('client_agent.py', [System.StringComparison]::OrdinalIgnoreCase) -ge 0)
        })
    } catch {
        Write-Warning ("Failed to get process list: {0}" -f $_.Exception.Message)
    }
    foreach ($proc in $processes) {
        if ($proc.ProcessId -eq $PID) { continue }
        try {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop
            $stopped++
        } catch {
            Write-Warning ("Failed to stop process {0}: {1}" -f $proc.ProcessId, $_.Exception.Message)
        }
    }
    if ($stopped -gt 0) { Start-Sleep -Milliseconds 400 }
    return $stopped
}

function New-PythonResult {
    param([bool]$Valid, [string]$Exe, [string]$Version, [string]$Reason)
    return [pscustomobject]@{ Valid = $Valid; Exe = $Exe; Version = $Version; Reason = $Reason }
}

function Test-PythonCandidate {
    param([string]$Exe)
    if ([string]::IsNullOrWhiteSpace($Exe)) { return (New-PythonResult $false '' '' 'empty path') }
    $Exe = $Exe.Trim().Trim('"')
    if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) { return (New-PythonResult $false $Exe '' 'file not found') }

    # Внутри кода Python используем только одинарные кавычки: PowerShell 5.1 ломает
    # встроенные двойные кавычки при передаче аргументов во внешние программы.
    # Tcl() реально инициализирует Tcl (ищет init.tcl), а не только import:
    # так ловится «битая» установка, где tkinter импортируется, но Tcl не стартует.
    $probe = "import sys; print('VERSION %d.%d.%d' % (sys.version_info[0], sys.version_info[1], sys.version_info[2])); import tkinter; _tcl = tkinter.Tcl(); _tcl.eval('info patchlevel'); print('TKINTER OK')"
    $output = @()
    $exitCode = 1
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = @(& $Exe -c $probe 2>&1 | ForEach-Object { $_.ToString() })
        $exitCode = $LASTEXITCODE
    } catch {
        return (New-PythonResult $false $Exe '' ("failed to start: {0}" -f $_.Exception.Message))
    } finally {
        $ErrorActionPreference = $oldEap
    }

    $verLine = $output | Where-Object { $_ -match '^VERSION (\d+)\.(\d+)\.(\d+)\s*$' } | Select-Object -First 1
    if (-not $verLine) {
        $detail = $output | Where-Object { $_ -and $_.Trim().Length -gt 0 } | Select-Object -First 1
        $reason = 'failed to detect Python version'
        if ($detail) { $reason += (': ' + $detail.Trim()) }
        return (New-PythonResult $false $Exe '' $reason)
    }
    $null = $verLine -match '^VERSION (\d+)\.(\d+)\.(\d+)\s*$'
    $major = [int]$Matches[1]
    $minor = [int]$Matches[2]
    $patch = [int]$Matches[3]
    $ver = "{0}.{1}.{2}" -f $major, $minor, $patch
    if ($major -lt 3 -or ($major -eq 3 -and $minor -lt 11)) {
        return (New-PythonResult $false $Exe $ver ("version {0} < 3.11" -f $ver))
    }
    $tkLine = $output | Where-Object { $_ -match '^TKINTER OK\s*$' } | Select-Object -First 1
    if (-not $tkLine) {
        return (New-PythonResult $false $Exe $ver 'tkinter unavailable (install Python with Tcl/Tk)')
    }
    if ($exitCode -ne 0) {
        return (New-PythonResult $false $Exe $ver ("process exited with code {0}" -f $exitCode))
    }
    return (New-PythonResult $true $Exe $ver '')
}

function Add-PythonCandidate {
    param([System.Collections.ArrayList]$List, [hashtable]$Seen, [string]$Exe)
    if ([string]::IsNullOrWhiteSpace($Exe)) { return }
    $Exe = $Exe.Trim().Trim('"')
    if ([string]::IsNullOrWhiteSpace($Exe)) { return }
    if ($Seen.ContainsKey($Exe)) { return }
    $Seen[$Exe] = $true
    [void]$List.Add($Exe)
}

function Find-Python {
    param([string]$ExplicitPath)

    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        $explicit = $ExplicitPath.Trim().Trim('"')
        if ($explicit -match '(?i)pythonw\.exe$') {
            $sibling = Join-Path (Split-Path -Parent $explicit) 'python.exe'
            if (Test-Path -LiteralPath $sibling -PathType Leaf) { $explicit = $sibling }
        }
        $explicitResult = Test-PythonCandidate -Exe $explicit
        if ($explicitResult.Valid) { return $explicitResult }
        return (New-PythonResult $false $explicit '' ("specified -PythonPath is not suitable: {0}" -f $explicitResult.Reason))
    }

    $candidateList = New-Object System.Collections.ArrayList
    $seen = @{}

    # 1. py -3 (Python Launcher для Windows)
    $pyLauncher = Get-Command 'py.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pyLauncher) {
        $pyExe = ''
        $oldEap = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $out = @(& $pyLauncher.Source -3 -c 'import sys; print(sys.executable)' 2>$null)
            if ($LASTEXITCODE -eq 0) {
                $line = $out | Where-Object { $_ -and $_.ToString().Trim().Length -gt 0 } | Select-Object -Last 1
                if ($line) { $pyExe = $line.ToString().Trim() }
            }
        } catch {
            $pyExe = ''
        } finally {
            $ErrorActionPreference = $oldEap
        }
        Add-PythonCandidate -List $candidateList -Seen $seen -Exe $pyExe
    }

    # 2. python / python3 в PATH
    foreach ($name in @('python', 'python3')) {
        $commands = @(Get-Command -Name $name -CommandType Application -All -ErrorAction SilentlyContinue)
        foreach ($command in $commands) {
            if ($command -and $command.Source) {
                Add-PythonCandidate -List $candidateList -Seen $seen -Exe $command.Source
            }
        }
    }

    # 3. Типичные пути установки Python
    $roots = New-Object System.Collections.ArrayList
    $localAppData = [Environment]::GetFolderPath('LocalApplicationData')
    if (-not [string]::IsNullOrWhiteSpace($localAppData)) {
        [void]$roots.Add((Join-Path $localAppData 'Programs\Python'))
    }
    $programData = [Environment]::GetEnvironmentVariable('ProgramData')
    if (-not [string]::IsNullOrWhiteSpace($programData)) {
        # Портативный Python автоустановки: C:\ProgramData\Python312
        [void]$roots.Add($programData)
        [void]$roots.Add((Join-Path $programData 'Programs\Python'))
    }
    $programFiles = [Environment]::GetEnvironmentVariable('ProgramFiles')
    if (-not [string]::IsNullOrWhiteSpace($programFiles)) {
        [void]$roots.Add($programFiles)
    }
    $programFilesX86 = [Environment]::GetEnvironmentVariable('ProgramFiles(x86)')
    if (-not [string]::IsNullOrWhiteSpace($programFilesX86)) {
        [void]$roots.Add($programFilesX86)
    }
    $systemDrive = [Environment]::GetEnvironmentVariable('SystemDrive')
    if (-not [string]::IsNullOrWhiteSpace($systemDrive)) {
        [void]$roots.Add(($systemDrive.TrimEnd('\') + '\'))
    }
    foreach ($root in $roots) {
        if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
        $dirs = @(Get-ChildItem -LiteralPath $root -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue | Sort-Object Name -Descending)
        foreach ($dir in $dirs) {
            $exe = Join-Path $dir.FullName 'python.exe'
            if (Test-Path -LiteralPath $exe -PathType Leaf) {
                Add-PythonCandidate -List $candidateList -Seen $seen -Exe $exe
            }
        }
    }

    $reasons = New-Object System.Collections.ArrayList
    foreach ($candidate in $candidateList) {
        $result = Test-PythonCandidate -Exe $candidate
        if ($result.Valid) { return $result }
        [void]$reasons.Add(("{0}: {1}" -f $candidate, $result.Reason))
    }
    $reasonText = 'Python 3.11+ with tkinter not found.'
    if ($reasons.Count -gt 0) { $reasonText += (' Checked: ' + ($reasons -join '; ')) }
    return (New-PythonResult $false '' '' $reasonText)
}

function Find-Winget {
    $cmd = Get-Command 'winget.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    $localAppData = [Environment]::GetFolderPath('LocalApplicationData')
    if (-not [string]::IsNullOrWhiteSpace($localAppData)) {
        $candidate = Join-Path $localAppData 'Microsoft\WindowsApps\winget.exe'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    return $null
}

function Install-PythonWithWinget {
    $wingetExe = Find-Winget
    if (-not $wingetExe) {
        return (New-PythonResult $false '' '' 'winget not found. Install Python 3.11+ manually from https://www.python.org/downloads/ (with Tcl/Tk) or pass -PythonPath.')
    }
    Write-Host ("Python not found. Installing Python 3.12 via winget: {0}" -f $wingetExe) -ForegroundColor Yellow
    $code = 1
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        # Вывод winget перехватываем и печатаем через Write-Host: иначе строки
        # попадают в возвращаемое значение функции вместе с New-PythonResult,
        # и под StrictMode обращение к $wingetResult.Valid падает.
        $wingetOutput = @(& $wingetExe install --id Python.Python.3.12 -e --silent --accept-package-agreements --accept-source-agreements 2>&1 | ForEach-Object { $_.ToString() })
        $code = $LASTEXITCODE
        foreach ($line in $wingetOutput) {
            if (-not [string]::IsNullOrWhiteSpace($line)) {
                Write-Host ('  ' + $line.Trim()) -ForegroundColor DarkGray
            }
        }
    } catch {
        return (New-PythonResult $false '' '' ("failed to start winget: {0}" -f $_.Exception.Message))
    } finally {
        $ErrorActionPreference = $oldEap
    }
    Write-Host ("winget finished with code {0}. Searching for Python again..." -f $code) -ForegroundColor Yellow
    $found = Find-Python -ExplicitPath ''
    if ($found.Valid) { return $found }
    return (New-PythonResult $false '' '' ("Python not found after winget install (code {0}). {1}" -f $code, $found.Reason))
}

function Install-PythonPortable {
    # Portable Python 3.12 без MSI-установки в систему: официальный NuGet-пакет
    # python.org (stdlib, pip, pythonw.exe) + Tcl/Tk из tcltk.msi python.org,
    # распакованный через административный msiexec /a. Не зависит от реестра
    # Python и «битых» следов прошлых MSI-установок (ошибки 1603/0xc00000fd).
    $version = '3.12.10'
    $arch = 'amd64'
    if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { $arch = 'arm64' }
    elseif (-not [Environment]::Is64BitOperatingSystem) { $arch = 'x86' }
    if ($arch -ne 'amd64') {
        return (New-PythonResult $false '' '' ("portable Python package is for amd64 only (this PC: {0})" -f $arch))
    }
    $programData = [Environment]::GetEnvironmentVariable('ProgramData')
    if ([string]::IsNullOrWhiteSpace($programData)) { $programData = 'C:\ProgramData' }
    $targetDir = Join-Path $programData 'Python312'
    $stageDir = Join-Path ([System.IO.Path]::GetTempPath()) ('cc-python-portable-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    $zipPath = Join-Path $stageDir 'python.nupkg.zip'
    $tclMsi = Join-Path $stageDir 'tcltk.msi'
    $tclExtract = Join-Path $stageDir 'tcltk'
    $nupkgUrl = 'https://www.nuget.org/api/v2/package/python/' + $version
    $tclUrl = 'https://www.python.org/ftp/python/' + $version + '/amd64/tcltk.msi'
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        New-Item -ItemType Directory -Path $stageDir -Force -ErrorAction Stop | Out-Null
        try { [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12 } catch { }
        Write-Host ("Downloading Python {0} (portable package from nuget.org)..." -f $version) -ForegroundColor Yellow
        Write-Host ("  {0}" -f $nupkgUrl) -ForegroundColor DarkGray
        $client = New-Object System.Net.WebClient
        try {
            $client.Headers.Add('User-Agent', 'ComputerClubAgentInstaller/1.0')
            $client.DownloadFile($nupkgUrl, $zipPath)
        } finally {
            $client.Dispose()
        }
        if (-not (Test-Path -LiteralPath $zipPath -PathType Leaf)) { throw 'Python package was not downloaded' }
        if ((Get-Item -LiteralPath $zipPath).Length -lt 5000000) { throw 'downloaded Python package is too small' }
        Write-Host 'Downloading Tcl/Tk component (tcltk.msi from python.org)...' -ForegroundColor Yellow
        Write-Host ("  {0}" -f $tclUrl) -ForegroundColor DarkGray
        $client = New-Object System.Net.WebClient
        try {
            $client.Headers.Add('User-Agent', 'ComputerClubAgentInstaller/1.0')
            $client.DownloadFile($tclUrl, $tclMsi)
        } finally {
            $client.Dispose()
        }
        if (-not (Test-Path -LiteralPath $tclMsi -PathType Leaf)) { throw 'Tcl/Tk component was not downloaded' }
        if ((Get-Item -LiteralPath $tclMsi).Length -lt 1000000) { throw 'downloaded Tcl/Tk component is too small' }

        $pkgDir = Join-Path $stageDir 'pkg'
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::ExtractToDirectory($zipPath, $pkgDir)
        $toolsDir = Join-Path $pkgDir 'tools'
        if (-not (Test-Path -LiteralPath (Join-Path $toolsDir 'python.exe') -PathType Leaf)) { throw 'python.exe not found in Python package' }

        $msiexec = Join-Path $env:SystemRoot 'System32\msiexec.exe'
        $msiProcess = Start-Process -FilePath $msiexec -ArgumentList @('/a', ('"' + $tclMsi + '"'), '/qn', ('TARGETDIR="' + $tclExtract + '"')) -Wait -PassThru -ErrorAction Stop
        if ($msiProcess.ExitCode -ne 0) { throw ("Tcl/Tk extraction failed (msiexec exit code {0})" -f $msiProcess.ExitCode) }
        foreach ($required in @('DLLs\_tkinter.pyd', 'Lib\tkinter', 'tcl\tcl8.6\init.tcl', 'tcl\tk8.6')) {
            if (-not (Test-Path -LiteralPath (Join-Path $tclExtract $required))) { throw ("Tcl/Tk payload missing: {0}" -f $required) }
        }

        Write-Host ("Installing portable Python to {0} ..." -f $targetDir) -ForegroundColor Yellow
        if (Test-Path -LiteralPath $targetDir) {
            Remove-Item -LiteralPath $targetDir -Recurse -Force -ErrorAction Stop
        }
        New-Item -ItemType Directory -Path $targetDir -Force -ErrorAction Stop | Out-Null
        Get-ChildItem -LiteralPath $toolsDir -Force | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination $targetDir -Recurse -Force -ErrorAction Stop
        }
        foreach ($part in @('DLLs', 'Lib', 'libs', 'tcl')) {
            $sourcePart = Join-Path $tclExtract $part
            $destPart = Join-Path $targetDir $part
            if (-not (Test-Path -LiteralPath $destPart -PathType Container)) {
                New-Item -ItemType Directory -Path $destPart -Force -ErrorAction Stop | Out-Null
            }
            Get-ChildItem -LiteralPath $sourcePart -Force | ForEach-Object {
                Copy-Item -LiteralPath $_.FullName -Destination $destPart -Recurse -Force -ErrorAction Stop
            }
        }
        $candidate = Join-Path $targetDir 'python.exe'
        $check = Test-PythonCandidate -Exe $candidate
        if ($check.Valid) {
            Write-Host ("Portable Python installed: {0} (version {1})." -f $check.Exe, $check.Version) -ForegroundColor Green
            return $check
        }
        return (New-PythonResult $false $candidate '' ("portable Python installed but check failed: {0}" -f $check.Reason))
    } catch {
        return (New-PythonResult $false '' '' ("portable Python install failed: {0}" -f $_.Exception.Message))
    } finally {
        $ErrorActionPreference = $oldEap
        Remove-Item -LiteralPath $stageDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Install-PythonFromPythonOrg {
    # Download the official Python 3.12 installer (with Tcl/Tk) from python.org
    # and install silently. Works on fresh Windows Server where only the
    # WindowsApps python.exe stub exists and winget is not functional.
    $version = '3.12.10'
    $arch = 'amd64'
    if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { $arch = 'arm64' }
    elseif (-not [Environment]::Is64BitOperatingSystem) { $arch = 'x86' }
    $fileName = 'python-' + $version + '.exe'
    if ($arch -eq 'amd64') { $fileName = 'python-' + $version + '-amd64.exe' }
    elseif ($arch -eq 'arm64') { $fileName = 'python-' + $version + '-arm64.exe' }
    $url = 'https://www.python.org/ftp/python/' + $version + '/' + $fileName
    $installer = Join-Path ([System.IO.Path]::GetTempPath()) $fileName
    Write-Host ("Downloading Python {0} ({1}) from python.org..." -f $version, $arch) -ForegroundColor Yellow
    Write-Host ("  {0}" -f $url) -ForegroundColor DarkGray
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        try { [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12 } catch { }
        $client = New-Object System.Net.WebClient
        try {
            $client.Headers.Add('User-Agent', 'ComputerClubAgentInstaller/1.0')
            $client.DownloadFile($url, $installer)
        } finally {
            $client.Dispose()
        }
    } catch {
        return (New-PythonResult $false '' '' ("failed to download Python installer: {0}" -f $_.Exception.Message))
    } finally {
        $ErrorActionPreference = $oldEap
    }
    if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
        return (New-PythonResult $false '' '' 'downloaded Python installer not found')
    }
    $size = (Get-Item -LiteralPath $installer).Length
    if ($size -lt 10000000) {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
        return (New-PythonResult $false '' '' ("downloaded Python installer is too small ({0} bytes)" -f $size))
    }
    $attempts = @(
        @('/quiet', 'InstallAllUsers=0', 'PrependPath=1', 'Include_tcltk=1', 'Include_pip=1', 'Include_launcher=1', 'Include_test=0', 'Include_doc=0', 'Include_dev=0', 'Include_debug=0', 'Include_symbols=0', 'Shortcuts=0'),
        @('/quiet', 'InstallAllUsers=1', 'InstallLauncherAllUsers=1', 'PrependPath=1', 'Include_tcltk=1', 'Include_pip=1', 'Include_launcher=1', 'Include_test=0', 'Include_doc=0', 'Include_dev=0', 'Include_debug=0', 'Include_symbols=0', 'Shortcuts=0')
    )
    $lastCode = 1
    foreach ($installerArgs in $attempts) {
        Write-Host ("Installing Python {0} silently (with Tcl/Tk)..." -f $version) -ForegroundColor Yellow
        try {
            $oldEap = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            $process = Start-Process -FilePath $installer -ArgumentList $installerArgs -Wait -PassThru -ErrorAction Stop
            $lastCode = $process.ExitCode
        } catch {
            $lastCode = -1
            Write-Warning ("Failed to run Python installer: {0}" -f $_.Exception.Message)
        } finally {
            $ErrorActionPreference = $oldEap
        }
        Write-Host ("Python installer finished with code {0}. Searching for Python again..." -f $lastCode) -ForegroundColor Yellow
        $found = Find-Python -ExplicitPath ''
        if ($found.Valid) {
            Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
            return $found
        }
    }
    Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
    return (New-PythonResult $false '' '' ("Python not found after installer (exit code {0})." -f $lastCode))
}

function Install-PythonAutomatically {
    # 1. Portable-пакет: не зависит от MSI-реестра Python и работает даже после
    #    «битой» прошлой установки (1603 / Internal MSI error 0xc00000fd).
    $result = @(Install-PythonPortable) | Select-Object -Last 1
    if ([bool](Get-ObjectProperty -Object $result -Name 'Valid' -Default $false)) { return $result }
    Write-Warning ("Portable Python auto-install failed: {0}" -f (Get-ObjectProperty -Object $result -Name 'Reason' -Default 'unknown error'))

    # 2. Официальный установщик python.org (резерв; dev.msi исключён).
    Write-Host 'Trying official Python 3.12 installer from python.org...' -ForegroundColor Yellow
    $result = @(Install-PythonFromPythonOrg) | Select-Object -Last 1
    if ([bool](Get-ObjectProperty -Object $result -Name 'Valid' -Default $false)) { return $result }
    Write-Warning ("Python.org auto-install failed: {0}" -f (Get-ObjectProperty -Object $result -Name 'Reason' -Default 'unknown error'))

    # 3. winget — последний резерв.
    $winget = Find-Winget
    if ($winget) {
        Write-Host ("Trying winget fallback: {0}" -f $winget) -ForegroundColor Yellow
        $wingetResult = @(Install-PythonWithWinget) | Select-Object -Last 1
        if ([bool](Get-ObjectProperty -Object $wingetResult -Name 'Valid' -Default $false)) { return $wingetResult }
        Write-Warning ("winget fallback failed: {0}" -f (Get-ObjectProperty -Object $wingetResult -Name 'Reason' -Default 'unknown error'))
        if ($null -ne $wingetResult) { return $wingetResult }
    }
    return $result
}

function Get-CommonStartupDir {
    $dir = [Environment]::GetFolderPath('CommonStartup')
    if ([string]::IsNullOrWhiteSpace($dir)) {
        $programData = [Environment]::GetEnvironmentVariable('ProgramData')
        if (-not [string]::IsNullOrWhiteSpace($programData)) {
            $dir = Join-Path $programData 'Microsoft\Windows\Start Menu\Programs\StartUp'
        }
    }
    return $dir
}

function Get-StartupDirForUser {
    param([string]$User)
    $current = [Environment]::GetFolderPath('Startup')
    if ([string]::IsNullOrWhiteSpace($User)) { return (Get-CommonStartupDir) }
    $shortName = ($User -split '\\')[-1]
    if ([string]::IsNullOrWhiteSpace($shortName)) { return $current }
    $currentUser = [Environment]::GetEnvironmentVariable('USERNAME')
    if ($shortName -ieq $currentUser) { return $current }
    try {
        $profiles = @(Get-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\*' -ErrorAction Stop)
        foreach ($profile in $profiles) {
            $imagePath = $null
            if ($profile.PSObject.Properties['ProfileImagePath']) { $imagePath = $profile.ProfileImagePath }
            if ([string]::IsNullOrWhiteSpace($imagePath)) { continue }
            if ((Split-Path -Path ($imagePath.TrimEnd('\')) -Leaf) -ieq $shortName) {
                $candidate = Join-Path $imagePath 'AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup'
                if (Test-Path -LiteralPath $candidate -PathType Container) { return $candidate }
            }
        }
    } catch { }
    return $current
}

function Remove-StartupShortcuts {
    param([string]$User)
    $removed = 0
    $dirs = New-Object System.Collections.ArrayList
    $seen = @{}
    $candidates = @([Environment]::GetFolderPath('Startup'), (Get-StartupDirForUser -User $User), (Get-CommonStartupDir))
    foreach ($dir in $candidates) {
        if ([string]::IsNullOrWhiteSpace($dir)) { continue }
        if ($seen.ContainsKey($dir)) { continue }
        $seen[$dir] = $true
        [void]$dirs.Add($dir)
    }
    foreach ($dir in $dirs) {
        $link = Join-Path $dir $script:ShortcutName
        if (Test-Path -LiteralPath $link -PathType Leaf) {
            try {
                Remove-Item -LiteralPath $link -Force -ErrorAction Stop
                $removed++
            } catch {
                Write-Warning ("Failed to remove shortcut {0}: {1}" -f $link, $_.Exception.Message)
            }
        }
    }
    return $removed
}

function New-StartupShortcut {
    param([string]$User, [string]$TargetExe, [string]$Arguments, [string]$WorkingDirectory)
    $startupDir = Get-StartupDirForUser -User $User
    $link = Join-Path $startupDir $script:ShortcutName
    if (-not (Test-Path -LiteralPath $startupDir -PathType Container)) {
        New-Item -ItemType Directory -Path $startupDir -Force | Out-Null
    }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($link)
    $shortcut.TargetPath = $TargetExe
    $shortcut.Arguments = $Arguments
    $shortcut.WorkingDirectory = $WorkingDirectory
    $shortcut.Description = 'Computer Club locker agent'
    $shortcut.WindowStyle = 1
    $shortcut.Save()
    if (-not (Test-Path -LiteralPath $link -PathType Leaf)) {
        throw ("shortcut not created: {0}" -f $link)
    }
    return $link
}

function Remove-ScheduledTaskIfExists {
    $taskExisted = $false
    $removed = $false
    $getCmd = Get-Command 'Get-ScheduledTask' -ErrorAction SilentlyContinue
    $unregisterCmd = Get-Command 'Unregister-ScheduledTask' -ErrorAction SilentlyContinue
    if ($getCmd -and $unregisterCmd) {
        try {
            $task = Get-ScheduledTask -TaskName $script:TaskName -ErrorAction Stop
            if ($task) {
                $taskExisted = $true
                # В Windows PowerShell 5.1 у Unregister-ScheduledTask нет параметра -Force.
                Unregister-ScheduledTask -TaskName $script:TaskName -Confirm:$false -ErrorAction Stop
                $removed = $true
            }
        } catch {
            # Задание не найдено или не удалось удалить через модуль — попробуем schtasks ниже.
        }
    }
    if (-not $removed) {
        $schtasks = Get-Command 'schtasks.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($schtasks) {
            $oldEap = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                & $schtasks.Source /Query /TN $script:TaskName *> $null
                if ($LASTEXITCODE -eq 0) {
                    $taskExisted = $true
                    & $schtasks.Source /Delete /TN $script:TaskName /F *> $null
                    if ($LASTEXITCODE -eq 0) { $removed = $true }
                }
            } catch {
            } finally {
                $ErrorActionPreference = $oldEap
            }
        }
    }
    return [pscustomobject]@{ Existed = $taskExisted; Removed = $removed }
}

function Register-AgentTask {
    param([string]$PythonwExe, [string]$Arguments, [string]$WorkingDirectory, [string]$User)
    $action = New-ScheduledTaskAction -Execute $PythonwExe -Argument $Arguments -WorkingDirectory $WorkingDirectory
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -MultipleInstances Parallel
    if ([string]::IsNullOrWhiteSpace($User)) {
        # Любой пользователь: триггер без UserId + групповая учётная запись
        # «Пользователи» (S-1-5-32-545), задача выполняется в сессии вошедшего.
        $trigger = New-ScheduledTaskTrigger -AtLogOn
        $principal = New-ScheduledTaskPrincipal -GroupId 'S-1-5-32-545' -RunLevel Limited
    }
    else {
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
        $principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
    }
    Register-ScheduledTask -TaskName $script:TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
}

function Grant-UsersAccess {
    param([string]$TargetPath, [string]$Label)
    # Новые/другие пользователи (группа «Пользователи», S-1-5-32-545) должны
    # иметь возможность читать/запускать файлы (Python, каталог агента), даже
    # если они лежат в профиле установившего пользователя (C:\Users\ksdr\...).
    if ([string]::IsNullOrWhiteSpace($TargetPath)) { return $false }
    if (-not (Test-Path -LiteralPath $TargetPath)) { return $false }
    $icacls = Get-Command 'icacls.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $icacls) {
        Write-Warning ("icacls.exe not found - failed to grant Users access to {0}" -f $Label)
        return $false
    }
    $usersSid = '*S-1-5-32-545'
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $icacls.Source $TargetPath /grant ("{0}:(OI)(CI)RX" -f $usersSid) /T /C /Q *> $null
        if ($LASTEXITCODE -ne 0) {
            Write-Warning ("icacls: failed to grant read/execute to Users on {0} ({1}), code {2}" -f $Label, $TargetPath, $LASTEXITCODE)
            return $false
        }
        # Обход по родительским каталогам (например, C:\Users\ksdr\AppData\...):
        # grant только на проход (X), не раскрывая содержимое профиля.
        $parent = Split-Path -Parent $TargetPath
        while (-not [string]::IsNullOrWhiteSpace($parent) -and $parent -match '^[A-Za-z]:\\' -and $parent.Length -gt 3) {
            & $icacls.Source $parent /grant ("{0}:(X)" -f $usersSid) /C /Q *> $null
            $next = Split-Path -Parent $parent
            if ([string]::IsNullOrWhiteSpace($next) -or $next -eq $parent) { break }
            $parent = $next
        }
        return $true
    }
    catch {
        Write-Warning ("Failed to grant Users access to {0} ({1}): {2}" -f $Label, $TargetPath, $_.Exception.Message)
        return $false
    }
    finally {
        $ErrorActionPreference = $oldEap
    }
}

function Set-TaskManagerPolicy {
    # HKLM — для всех пользователей (включая новые учётные записи),
    # HKCU — для текущего (на случай если HKLM недоступен без прав администратора).
    $machineOk = $false
    $userOk = $false
    try {
        if (-not (Test-Path -LiteralPath $script:MachinePolicyKey)) {
            New-Item -Path $script:MachinePolicyKey -Force | Out-Null
        }
        New-ItemProperty -Path $script:MachinePolicyKey -Name $script:PolicyValueName -Value 1 -PropertyType DWord -Force | Out-Null
        $machineOk = $true
    } catch {
        Write-Warning ("Failed to write DisableTaskMgr=1 to HKLM (admin rights required): {0}" -f $_.Exception.Message)
    }
    try {
        if (-not (Test-Path -LiteralPath $script:PolicyKey)) {
            New-Item -Path $script:PolicyKey -Force | Out-Null
        }
        New-ItemProperty -Path $script:PolicyKey -Name $script:PolicyValueName -Value 1 -PropertyType DWord -Force | Out-Null
        $userOk = $true
    } catch {
        Write-Warning ("Failed to write DisableTaskMgr=1 to HKCU: {0}" -f $_.Exception.Message)
    }
    return [pscustomobject]@{ Machine = $machineOk; User = $userOk }
}

function Remove-TaskManagerPolicyIfOne {
    $removed = $false
    foreach ($path in @($script:PolicyKey, $script:MachinePolicyKey)) {
        if (-not (Test-Path -LiteralPath $path)) { continue }
        $item = Get-ItemProperty -Path $path -ErrorAction SilentlyContinue
        if ($null -eq $item) { continue }
        $property = $item.PSObject.Properties[$script:PolicyValueName]
        if ($null -eq $property) { continue }
        if ([int]$property.Value -eq 1) {
            Remove-ItemProperty -Path $path -Name $script:PolicyValueName -ErrorAction SilentlyContinue
            # Для HKCU ключ политик мог быть создан только нами — убрать, если опустел.
            # HKLM\...\Policies\System не удалять: там могут быть другие политики.
            if ($path -eq $script:PolicyKey) {
                try {
                    $key = Get-Item -LiteralPath $script:PolicyKey -ErrorAction Stop
                    if ($key.ValueCount -eq 0 -and $key.SubKeyCount -eq 0) {
                        Remove-Item -LiteralPath $script:PolicyKey -Force -ErrorAction SilentlyContinue
                    }
                } catch { }
            }
            $removed = $true
        }
    }
    return $removed
}

function Invoke-Uninstall {
    param([string]$Directory, [string]$User)

    Write-Host ''
    Write-Host '=== Removing ComputerClubAgent ===' -ForegroundColor Cyan
    Write-Host ("Install directory: {0}" -f $Directory)

    $failed = $false

    $stopped = Stop-AgentProcesses -Directory $Directory
    if ($stopped -gt 0) {
        Write-Host ("Agent processes: stopped {0}." -f $stopped) -ForegroundColor Green
    } else {
        Write-Host 'Agent processes: none running.'
    }

    $taskInfo = Remove-ScheduledTaskIfExists
    if ($taskInfo.Removed) {
        Write-Host ("Scheduled task ""{0}"": removed." -f $script:TaskName) -ForegroundColor Green
    } elseif ($taskInfo.Existed) {
        Write-Warning ("Failed to remove scheduled task ""{0}""." -f $script:TaskName)
        $failed = $true
    } else {
        Write-Host ("Scheduled task ""{0}"": not found." -f $script:TaskName)
    }

    $removedShortcuts = Remove-StartupShortcuts -User $User
    if ($removedShortcuts -gt 0) {
        Write-Host ("Startup shortcut ""{0}"": removed ({1})." -f $script:ShortcutName, $removedShortcuts) -ForegroundColor Green
    } else {
        Write-Host ("Startup shortcut ""{0}"": not found." -f $script:ShortcutName)
    }

    $policyRemoved = Remove-TaskManagerPolicyIfOne
    if ($policyRemoved) {
        Write-Host 'DisableTaskMgr (Task Manager block): cleared.' -ForegroundColor Green
    } else {
        Write-Host 'DisableTaskMgr: was not set to 1 (unchanged).'
    }

    if (Test-Path -LiteralPath $Directory) {
        $deleted = $false
        for ($attempt = 1; $attempt -le 3; $attempt++) {
            try {
                Remove-Item -LiteralPath $Directory -Recurse -Force -ErrorAction Stop
            } catch {
                Start-Sleep -Milliseconds 400
            }
            if (-not (Test-Path -LiteralPath $Directory)) { $deleted = $true; break }
        }
        if ($deleted) {
            Write-Host ("Install directory removed: {0}" -f $Directory) -ForegroundColor Green
        } else {
            Write-Warning ("Failed to remove install directory completely: {0}" -f $Directory)
            $failed = $true
        }
    } else {
        Write-Host ("Install directory not found (already removed): {0}" -f $Directory)
    }

    Write-Host ''
    if ($failed) {
        Write-Host 'Uninstall completed with warnings.' -ForegroundColor Yellow
        exit 1
    }
    Write-Host 'Agent removal complete.' -ForegroundColor Green
    exit 0
}

# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

$scriptDir = $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($scriptDir)) {
    $scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
}

if ($Help) {
    Show-Usage
    exit 0
}

$InstallDir = Resolve-InstallDir -Path $InstallDir

# Пустой $targetUser = автозапуск при входе ЛЮБОГО пользователя (группа
# «Пользователи» + триггер AtLogOn без UserId). Если задан -RunAsUser —
# только для указанного пользователя.
$targetUser = ''
if (-not [string]::IsNullOrWhiteSpace($RunAsUser)) { $targetUser = $RunAsUser.Trim() }

if ($Uninstall) {
    Invoke-Uninstall -Directory $InstallDir -User $targetUser
    exit 0
}

# --- Интерактивный мастер ---
# Запуск без обязательных параметров (или с -Interactive) включает мастер:
# адрес сервера -> список ПК с токенами -> выбор ПК -> PIN -> каталог -> опции.
$missingRequired = [string]::IsNullOrWhiteSpace($ServerUrl) -or [string]::IsNullOrWhiteSpace($AgentToken) -or ($PcNumber -lt 1)
$interactiveMode = $false
if ($Interactive) { $interactiveMode = $true }
elseif ($missingRequired -and -not $NonInteractive) { $interactiveMode = $true }

if ($interactiveMode) {
    $wizard = Invoke-InteractiveSetup -ServerUrl $ServerUrl -PcNumber $PcNumber -AgentToken $AgentToken -AdminPin $AdminPin -InstallDir $InstallDir -DisableTaskManager ([bool]$DisableTaskManager) -AllowTaskManager ([bool]$AllowTaskManager) -NoStart ([bool]$NoStart)
    if ($null -eq $wizard) { exit 0 }
    $ServerUrl = [string]$wizard.ServerUrl
    $PcNumber = [int]$wizard.PcNumber
    $AgentToken = [string]$wizard.AgentToken
    $AdminPin = [string]$wizard.AdminPin
    $script:KeepPinHash = [string]$wizard.KeepPinHash
    $InstallDir = [string]$wizard.InstallDir
    $DisableTaskManager = [bool]$wizard.DisableTaskManager
    $AllowTaskManager = [bool]$wizard.AllowTaskManager
    $NoStart = [bool]$wizard.NoStart
}

# --- Валидация параметров установки ---

if ([string]::IsNullOrWhiteSpace($ServerUrl)) {
    Fail 'Required option -ServerUrl is missing (e.g. http://192.168.1.100:8000).'
}
$serverUrlNormalized = $ServerUrl.Trim().Trim('"').Trim()
$uri = $null
try {
    $uri = [System.Uri]$serverUrlNormalized
} catch {
    Fail ("Invalid -ServerUrl: {0}. Use a URL like http://192.168.1.100:8000" -f $serverUrlNormalized)
}
if ($null -eq $uri -or -not $uri.IsAbsoluteUri -or ($uri.Scheme -ne 'http' -and $uri.Scheme -ne 'https') -or [string]::IsNullOrWhiteSpace($uri.Host)) {
    Fail ("Invalid -ServerUrl: {0}. Use a URL like http://192.168.1.100:8000 or https://..." -f $serverUrlNormalized)
}
$serverUrlNormalized = $serverUrlNormalized.TrimEnd('/')

if ($PcNumber -lt 1) {
    Fail 'Option -PcNumber is missing or invalid: an integer >= 1 is required.'
}

if ([string]::IsNullOrWhiteSpace($AgentToken)) {
    Fail 'Required option -AgentToken is missing (PC token from /pcs page of the web app).'
}
$agentToken = $AgentToken.Trim()
if ($agentToken -notmatch '^[\x21-\x7E]+$') {
    Fail ("Invalid -AgentToken: {0}. Token must be an ASCII string without spaces (letters, digits, '-' and '_') - copy it from the Agent column on /pcs." -f $agentToken)
}

if ([string]::IsNullOrEmpty($AdminPin)) {
    Fail 'Option -AdminPin cannot be empty (default is 1234).'
}

$sourceCore = Join-Path $scriptDir 'agent_core.py'
$sourceAgent = Join-Path $scriptDir 'client_agent.py'
if (-not (Test-Path -LiteralPath $sourceCore -PathType Leaf) -or -not (Test-Path -LiteralPath $sourceAgent -PathType Leaf)) {
    Fail ("Agent files not found next to the script ({0}): agent_core.py and client_agent.py are required." -f $scriptDir)
}

Write-Step 'Searching for Python 3.11+'

$python = Find-Python -ExplicitPath $PythonPath
if (-not $python.Valid -and -not $SkipPythonInstall) {
    Write-Host ("Python 3.11+ with tkinter not found: {0}" -f $python.Reason) -ForegroundColor Yellow
    Write-Host 'Trying to install Python 3.12 automatically (portable package from nuget.org + Tcl/Tk from python.org, with fallbacks)...' -ForegroundColor Yellow
    $python = @(Install-PythonAutomatically) | Select-Object -Last 1
}
if (-not $python.Valid) {
    $message = $python.Reason.Trim()
    if (-not $message.EndsWith('.')) { $message += '.' }
    if ($SkipPythonInstall) {
        $message += ' Install Python 3.11+ with Tcl/Tk manually from https://www.python.org/downloads/ (with Tcl/Tk) or pass -PythonPath.'
    } else {
        $message += ' Automatic Python installation failed; install Python 3.11+ with Tcl/Tk from https://www.python.org/downloads/ or pass -PythonPath.'
    }
    Fail $message
}
Write-Host ("Found Python: {0} (version {1}, tkinter available)." -f $python.Exe, $python.Version) -ForegroundColor Green
$pythonDir = Split-Path -Parent $python.Exe
if (Grant-UsersAccess -TargetPath $pythonDir -Label 'Python') {
    Write-Host ("Granted Users read/execute on Python: {0}" -f $pythonDir) -ForegroundColor Green
}

$pythonwExe = Join-Path (Split-Path -Parent $python.Exe) 'pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonwExe -PathType Leaf)) {
    Write-Warning ("pythonw.exe not found next to {0}; python.exe will be used for autostart and launch." -f $python.Exe)
    $pythonwExe = $python.Exe
}

# --- Установка файлов ---

Write-Step ("Installing to {0}" -f $InstallDir)

$stopped = Stop-AgentProcesses -Directory $InstallDir
if ($stopped -gt 0) {
    Write-Host ("Stopped previously running agent processes: {0}." -f $stopped)
}

try {
    if (-not (Test-Path -LiteralPath $InstallDir -PathType Container)) {
        New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    }
} catch {
    Fail ("Failed to create install directory {0}: {1}" -f $InstallDir, $_.Exception.Message)
}

$clientScript = Join-Path $InstallDir 'client_agent.py'
$coreScript = Join-Path $InstallDir 'agent_core.py'
try {
    Copy-Item -LiteralPath $sourceCore -Destination $coreScript -Force -ErrorAction Stop
    Copy-Item -LiteralPath $sourceAgent -Destination $clientScript -Force -ErrorAction Stop
} catch {
    Fail ("Failed to copy agent files to {0}: {1}" -f $InstallDir, $_.Exception.Message)
}
if (-not (Test-Path -LiteralPath $clientScript -PathType Leaf) -or -not (Test-Path -LiteralPath $coreScript -PathType Leaf)) {
    Fail ("Agent files not found in install directory after copy: {0}" -f $InstallDir)
}
Write-Host 'agent_core.py and client_agent.py copied.'
if (Grant-UsersAccess -TargetPath $InstallDir -Label 'agent directory') {
    Write-Host ("Granted Users read/execute on agent directory: {0}" -f $InstallDir) -ForegroundColor Green
} else {
    Write-Warning ("Failed to grant Users access to directory {0}; the agent may not start under another account." -f $InstallDir)
}

# --- Конфигурация ---

$configPath = Join-Path $InstallDir 'config.json'
# Один config.json — для всех пользователей; %LOCALAPPDATA% раскрывается
# агентом в профиль вошедшего пользователя (у каждого свой agent.log).
$logPathTemplate = '%LOCALAPPDATA%\ComputerClubAgent\agent.log'
$logPath = Join-Path $env:LOCALAPPDATA 'ComputerClubAgent\agent.log'
$pinHash = $script:KeepPinHash
if ([string]::IsNullOrEmpty($pinHash)) {
    $pinHash = Get-Sha256Hex -Text $AdminPin
}
$config = [ordered]@{
    server_url       = $serverUrlNormalized
    pc_number        = [int]$PcNumber
    agent_token      = $agentToken
    admin_pin_sha256 = $pinHash
    poll_interval    = 2.0
    request_timeout  = 5.0
    log_file         = $logPathTemplate
}
try {
    $json = $config | ConvertTo-Json -Depth 5
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($configPath, $json + [Environment]::NewLine, $utf8NoBom)
} catch {
    Fail ("Failed to write {0}: {1}" -f $configPath, $_.Exception.Message)
}
Write-Host ("Configuration written: {0}" -f $configPath)

# --- Проверка связи ---

if (-not $SkipCheck) {
    Write-Host ''
    Write-Host 'Checking server connection (client_agent.py --once)...' -ForegroundColor Cyan
    $checkExit = 1
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        # Запускаем --once через .NET Process с чтением stdout как UTF-8:
        # PowerShell 5.1 при перехвате вывода внешней программы использует
        # консольную кодировку, и кириллица из JSON (status_message) портится.
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $python.Exe
        $psi.Arguments = '"{0}" --config "{1}" --once' -f $clientScript, $configPath
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
        $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
        $checkProcess = [System.Diagnostics.Process]::Start($psi)
        $checkStdout = $checkProcess.StandardOutput.ReadToEnd()
        $checkStderr = $checkProcess.StandardError.ReadToEnd()
        $checkProcess.WaitForExit()
        $checkExit = $checkProcess.ExitCode
        foreach ($checkLine in ($checkStdout -split "`r?`n")) {
            if (-not [string]::IsNullOrWhiteSpace($checkLine)) {
                Write-Host (ConvertTo-LatinText $checkLine)
            }
        }
        if (-not [string]::IsNullOrWhiteSpace($checkStderr)) {
            Write-Host (ConvertTo-LatinText $checkStderr.Trim()) -ForegroundColor Yellow
        }
    } catch {
        $checkExit = 1
        Write-Warning ("Failed to run the check: {0}" -f $_.Exception.Message)
    } finally {
        $ErrorActionPreference = $oldEap
    }
    if ($checkExit -ne 0) {
        Write-Warning ("Connection check failed (code {0}). Installation continues." -f $checkExit)
        Write-Warning ("Check ServerUrl ({0}), agent token and server availability. Log: {1}" -f $serverUrlNormalized, $logPath)
    } else {
        Write-Host 'Connection check passed.' -ForegroundColor Green
    }
}

# --- Автозапуск ---

Write-Step 'Configuring autostart'

$taskArguments = '"{0}" --config "{1}"' -f $clientScript, $configPath
$autostartKind = 'none'
$autostartDetail = 'Autostart not configured.'
$taskRegistered = $false
$taskCmdlets = @('New-ScheduledTaskAction', 'New-ScheduledTaskTrigger', 'New-ScheduledTaskSettingsSet', 'New-ScheduledTaskPrincipal', 'Register-ScheduledTask')
$canRegisterTask = $true
foreach ($cmdletName in $taskCmdlets) {
    if (-not (Get-Command $cmdletName -ErrorAction SilentlyContinue)) { $canRegisterTask = $false }
}

if ($canRegisterTask) {
    try {
        Register-AgentTask -PythonwExe $pythonwExe -Arguments $taskArguments -WorkingDirectory $InstallDir -User $targetUser
        $taskRegistered = $true
        $autostartKind = 'task'
        if ([string]::IsNullOrWhiteSpace($targetUser)) {
            $autostartDetail = ("Scheduled task ""{0}"" (at logon of any user)" -f $script:TaskName)
        } else {
            $autostartDetail = ("Scheduled task ""{0}"" (at logon of user {1})" -f $script:TaskName, $targetUser)
        }
        # Убрать старый ярлык, чтобы не было дублей автозапуска.
        [void](Remove-StartupShortcuts -User $targetUser)
        Write-Host ("Scheduled task ""{0}"" registered." -f $script:TaskName) -ForegroundColor Green
    } catch {
        Write-Warning ("Failed to register scheduled task: {0}" -f $_.Exception.Message)
        $canRegisterTask = $false
    }
}

if (-not $canRegisterTask) {
    # Резервный вариант: ярлык в папке Startup пользователя; старое задание убираем.
    $taskCleanup = Remove-ScheduledTaskIfExists
    if ($taskCleanup.Existed -and -not $taskCleanup.Removed) {
        Write-Warning ("Failed to remove old scheduled task ""{0}""." -f $script:TaskName)
    }
    try {
        $linkPath = New-StartupShortcut -User $targetUser -TargetExe $pythonwExe -Arguments $taskArguments -WorkingDirectory $InstallDir
        $autostartKind = 'shortcut'
        $autostartDetail = ("Startup shortcut: {0}" -f $linkPath)
        Write-Warning 'Scheduled task unavailable - fallback used: Startup folder shortcut.'
        Write-Host ("Startup shortcut created: {0}" -f $linkPath) -ForegroundColor Green
    } catch {
        Write-Warning ("Failed to create Startup shortcut: {0}" -f $_.Exception.Message)
        $autostartKind = 'none'
        $autostartDetail = 'Autostart not configured (create manually).'
    }
}

# --- Запрет Диспетчера задач ---

if ($DisableTaskManager -and -not $AllowTaskManager) {
    try {
        $policyResult = Set-TaskManagerPolicy
        if ($policyResult.Machine -and $policyResult.User) {
            Write-Host 'Task Manager disabled for all users (HKLM and HKCU ... Policies\System\DisableTaskMgr=1).' -ForegroundColor Green
        } elseif ($policyResult.Machine) {
            Write-Host 'Task Manager disabled for all users (HKLM ... DisableTaskMgr=1).' -ForegroundColor Green
        } elseif ($policyResult.User) {
            Write-Warning 'Task Manager disabled only for the current user (HKCU); admin rights are required for all users (HKLM).'
        } else {
            Write-Warning 'Failed to set DisableTaskMgr=1 (HKLM/HKCU).'
        }
    } catch {
        Write-Warning ("Failed to set DisableTaskMgr=1: {0}" -f $_.Exception.Message)
    }
} else {
    # По умолчанию Диспетчер задач разрешён; снимаем ранее установленный запрет.
    $policyCleared = Remove-TaskManagerPolicyIfOne
    if ($policyCleared) {
        Write-Host 'Task Manager allowed: previous DisableTaskMgr cleared (HKLM/HKCU).' -ForegroundColor Green
    } else {
        Write-Host 'Task Manager allowed (DisableTaskMgr is not set).' -ForegroundColor Green
    }
}

# --- Запуск сейчас ---

$started = $false
if ($NoStart) {
    Write-Host 'Agent launch skipped (-NoStart).'
} else {
    Write-Host ''
    Write-Host 'Starting the agent...' -ForegroundColor Cyan
    # If the scheduled task is registered, start IT: over SSH (session 0) a direct
    # Start-Process pythonw would run outside the interactive session. Fall back
    # to Start-Process if the task cannot be started or the process is absent.
    $startMethods = @()
    if ($taskRegistered) { $startMethods += 'task' }
    $startMethods += 'process'
    foreach ($method in $startMethods) {
        try {
            if ($method -eq 'task') {
                Start-ScheduledTask -TaskName $script:TaskName -ErrorAction Stop
            } else {
                $startArguments = @(('"{0}"' -f $clientScript), '--config', ('"{0}"' -f $configPath))
                Start-Process -FilePath $pythonwExe -ArgumentList $startArguments -WorkingDirectory $InstallDir -ErrorAction Stop
            }
        } catch {
            Write-Warning ("Failed to start the agent ({0}): {1}" -f $method, $_.Exception.Message)
            continue
        }
        $running = $false
        for ($attempt = 0; $attempt -lt 10; $attempt++) {
            Start-Sleep -Milliseconds 500
            try {
                $foundProcess = Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
                    $_.CommandLine -and
                    ($_.CommandLine.IndexOf($InstallDir, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -and
                    ($_.CommandLine.IndexOf('client_agent.py', [System.StringComparison]::OrdinalIgnoreCase) -ge 0)
                } | Select-Object -First 1
                if ($foundProcess) { $running = $true; break }
            } catch {
                $running = $true
                break
            }
        }
        if ($running) {
            $started = $true
            if ($method -eq 'task') {
                Write-Host 'Agent started via scheduled task (pythonw.exe, no console).' -ForegroundColor Green
            } else {
                Write-Host 'Agent started (pythonw.exe, no console).' -ForegroundColor Green
            }
            break
        }
        Write-Warning ("Agent process not found after launch method '{0}'." -f $method)
    }
    if (-not $started) {
        Write-Warning ("Agent process not found after launch. Check the log: {0}" -f $logPath)
    }
}

# --- Итог ---

Write-Host ''
Write-Host '=== Agent installation complete ===' -ForegroundColor Green
Write-Host ("  Python               : {0} ({1})" -f $python.Exe, $python.Version)
Write-Host ("  Install directory    : {0}" -f $InstallDir)
Write-Host ("  Configuration        : {0}" -f $configPath)
Write-Host ("  Autostart            : {0}" -f $autostartDetail)
if ($DisableTaskManager -and -not $AllowTaskManager) {
    Write-Host '  Task Manager         : disabled (DisableTaskMgr=1); process protected by DACL'
} else {
    Write-Host '  Task Manager         : allowed; process protected by DACL from non-admin users'
}
if ($NoStart) {
    Write-Host '  Start now            : skipped (-NoStart)'
} elseif ($started) {
    Write-Host '  Start now            : done'
}
Write-Host ("  Agent log            : {0}" -f $logPath)
Write-Host ("                         (in config.json: {0}; per-user)" -f $logPathTemplate)
Write-Host ''
Write-Host 'View the log:'
Write-Host ("  Get-Content '{0}' -Tail 50 -Wait" -f $logPath)
Write-Host ''
Write-Host 'Admin unlock:'
Write-Host '  On the lock screen press Ctrl+Alt+Shift+U and enter the admin PIN.'
if ([string]::IsNullOrEmpty($script:KeepPinHash) -and $AdminPin -eq '1234') {
    Write-Host '  WARNING: default PIN 1234 is in use - change it!' -ForegroundColor Yellow
    Write-Host '  To change PIN: reinstall the agent with -AdminPin <new PIN>.' -ForegroundColor Yellow
} else {
    Write-Host '  Admin PIN is set (only SHA-256 is stored in config.json).'
}
Write-Host ''
Write-Host 'Uninstall:'
if ($InstallDir -eq $script:DefaultInstallDir) {
    Write-Host ("  & '{0}' -Uninstall" -f (Join-Path $scriptDir 'install_agent.ps1'))
    Write-Host '  or install_agent.cmd -Uninstall'
}
else {
    Write-Host ("  & '{0}' -Uninstall -InstallDir '{1}'" -f (Join-Path $scriptDir 'install_agent.ps1'), $InstallDir)
    Write-Host ("  or install_agent.cmd -Uninstall -InstallDir `"{0}`"" -f $InstallDir)
}
Write-Host ''
exit 0
