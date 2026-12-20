@echo off
rem Starts the Highground Manager server, restarting it if it's already running, and opens the board.
cd /d "%~dp0"
rem Stop the server already listening on port 8765, so the current server.py is loaded.
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"
start "Highground Manager server" /min python server.py
rem Wait until the new server answers (up to about 10 seconds) before opening the board.
powershell -NoProfile -Command "for ($i = 0; $i -lt 20; $i++) { try { Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8765/api/board -TimeoutSec 1 | Out-Null; exit 0 } catch { Start-Sleep -Milliseconds 500 } }; exit 1"
if errorlevel 1 echo Highground Manager didn't start. Check the "Highground Manager server" window for errors.
start "" http://127.0.0.1:8765
