@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-CS-Scout.ps1"
set "CS_SCOUT_EXIT=%ERRORLEVEL%"
echo.
if not "%CS_SCOUT_EXIT%"=="0" echo CS-Scout 已停止（错误码 %CS_SCOUT_EXIT%）。
pause
exit /b %CS_SCOUT_EXIT%
