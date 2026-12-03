@echo off
rem classnote notes web UI launcher
rem Keep this file ASCII-only: cmd.exe parses .cmd with the console codepage,
rem so UTF-8 Chinese here would be mis-decoded and corrupt the script.
rem The Chinese UI text lives in server.py and is printed as UTF-8.

chcp 65001 >nul
set PYTHONIOENCODING=utf-8
title classnote
cd /d "%~dp0"

rem Repo layout: <repo>\classnote (core) + <repo>\classnote-webui (this folder)
set "ROOT=%~dp0..\classnote"
set "PY=%ROOT%\.venv\Scripts\python.exe"
set "PORT=8799"

if not exist "%PY%" goto :nopy
rem Do NOT require data\ here: a fresh clone has no data folder yet.
rem The core project is identified by its source, not by personal data.
if not exist "%ROOT%\src\summarize.py" goto :noroot

rem already running? just open the browser
netstat -an | findstr ":%PORT% " | findstr LISTENING >nul 2>&1
if %errorlevel%==0 (
  start "" "http://127.0.0.1:%PORT%/"
  timeout /t 2 >nul
  exit /b 0
)

"%PY%" "%~dp0server.py" --root "%ROOT%" --port %PORT% --open
if errorlevel 1 goto :failed
exit /b 0

:nopy
echo.
echo   Python venv not found:
echo     %PY%
echo.
echo   Prepare it once from the repo root:
echo     cd classnote
echo     python -m venv .venv
echo     .venv\Scripts\python.exe -m pip install -r requirements.txt
echo.
echo   Or run setup_env.ps1 inside the classnote folder.
echo.
pause
exit /b 1

:noroot
echo.
echo   Core project not found:
echo     %ROOT%\src\summarize.py
echo.
echo   This launcher expects the repo layout:
echo     classnote\          ^(core pipeline^)
echo     classnote-webui\    ^(this folder^)
echo.
pause
exit /b 1

:failed
echo.
echo   Failed to start. See the message above.
echo.
pause
exit /b 1
