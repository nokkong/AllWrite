@echo off
cd /d "%~dp0"
set PYTHONUTF8=1
start "" pythonw.exe "%~dp0reminder.py"
