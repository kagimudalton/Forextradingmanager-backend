@echo off
cd /d "%~dp0"
set "PY=python"
if exist python_path.txt set /p PY=<python_path.txt
:loop
"%PY%" quantis_bridge.py
echo Bridge stopped. Restarting in 10 seconds (close this window to quit)...
timeout /t 10 >nul
goto loop
