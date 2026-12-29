@echo off
setlocal EnableExtensions
rem Computer Club client agent launcher (run from this folder).
rem Usage: run_agent.cmd [client_agent.py options]
rem Default config: agent\config.json next to client_agent.py.
rem Examples:
rem   run_agent.cmd
rem   run_agent.cmd --once
rem   run_agent.cmd --headless --poll-interval 1
rem   run_agent.cmd --config D:\Agent\config.json

set "AGENT_DIR=%~dp0"
set "PYTHON=python"
if exist "%AGENT_DIR%..\.venv\Scripts\python.exe" set "PYTHON=%AGENT_DIR%..\.venv\Scripts\python.exe"
set "AGENT_SCRIPT=%AGENT_DIR%client_agent.py"

if not exist "%AGENT_SCRIPT%" (
  echo [agent] client_agent.py not found in "%AGENT_DIR%"
  exit /b 1
)

if "%~1"=="" (
  if not exist "%AGENT_DIR%config.json" (
    echo [agent] Config not found: "%AGENT_DIR%config.json"
    echo [agent] Copy config.example.json to config.json and fill in server_url, pc_number and agent_token.
    echo [agent] Or pass options directly: run_agent.cmd --server http://127.0.0.1:8000 --pc 1 --token TOKEN
    exit /b 2
  )
)

"%PYTHON%" "%AGENT_SCRIPT%" %*
exit /b %ERRORLEVEL%
