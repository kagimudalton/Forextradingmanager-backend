@echo off
cd /d "%~dp0"
:loop
python quantis_bridge.py
echo Bridge stopped. Restarting in 10 seconds (close this window to quit)...
timeout /t 10 >nul
goto loop
