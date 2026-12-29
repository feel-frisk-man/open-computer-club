@echo off
setlocal
title Computer Club Agent Setup
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_agent.ps1" -Interactive %*
set "RC=%ERRORLEVEL%"
echo.
pause
endlocal & exit /b %RC%
