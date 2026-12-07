@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if "%~1"=="" goto workbench
if exist "requirements.lock.txt" (
  if defined OPSDESK_PYTHON (
    "%OPSDESK_PYTHON%" triage\release_bootstrap.py
  ) else (
    where.exe py.exe >nul 2>&1
    if errorlevel 1 (
      python triage\release_bootstrap.py
    ) else (
      py -3 triage\release_bootstrap.py
    )
  )
  if errorlevel 1 exit /b 1
) else if not exist ".venv\Scripts\python.exe" (
  python -m venv .venv
  if errorlevel 1 exit /b 1
  .venv\Scripts\python.exe -m pip install -r requirements.txt
  if errorlevel 1 exit /b 1
)
.venv\Scripts\python.exe -X utf8 -m triage %*
exit /b %ERRORLEVEL%

:workbench
call "%~dp0OpsDesk.cmd"
exit /b %ERRORLEVEL%
