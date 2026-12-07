@echo off
cd /d "%~dp0"
python token_monitor.py
if errorlevel 1 pause
