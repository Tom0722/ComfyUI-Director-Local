@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
"%~dp0python_embeded\python.exe" -s -u "%~dp0cloud_director\launcher.py"
if errorlevel 1 pause
endlocal
