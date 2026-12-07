@echo off
if not "%~1"=="" goto command
setlocal
cd /d "%~dp0"
if not exist "opsdesk-ui\dist\index.html" (
  call npm --prefix opsdesk-ui ci --no-audit --no-fund
  if errorlevel 1 exit /b 1
  call npm --prefix opsdesk-ui run build
  if errorlevel 1 exit /b 1
)
curl.exe --silent --fail --output NUL http://127.0.0.1:9419/opsdesk/
if not errorlevel 1 goto existing
echo Open http://127.0.0.1:9419/opsdesk/ once the server is ready.
call "%~dp0start.cmd" serve --port 9419
exit /b %ERRORLEVEL%

:existing
if exist "release_manifest.json" (
  powershell.exe -NoLogo -NoProfile -Command "try { $expected = (Get-Content -LiteralPath 'release_manifest.json' -Raw | ConvertFrom-Json).version; $health = Invoke-RestMethod -Uri 'http://127.0.0.1:9419/healthz' -TimeoutSec 3 -ErrorAction Stop; if ($expected -and $health.release -ceq $expected -and $health.status -eq 'ready') { exit 0 } } catch {}; exit 1"
  if errorlevel 1 (
    echo Port 9419 is serving a different or unverified OpsDesk release.
    echo Run OpsDesk.cmd serve --port 9429 to use this release on another port.
    exit /b 1
  )
)
start "" "http://127.0.0.1:9419/opsdesk/"
exit /b %ERRORLEVEL%

:command
call "%~dp0start.cmd" %*
