@echo off
cd /d "%~dp0"
set "PY=python"
if exist ..\bridge\python_path.txt set /p PY=<..\bridge\python_path.txt
:loop
"%PY%" quantis_vps.py run
echo Manager stopped. Restarting in 10 seconds (close this window to quit)...
timeout /t 10 >nul
goto loop
