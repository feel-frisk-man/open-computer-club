@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_agent.ps1" %*
exit /b %ERRORLEVEL%
