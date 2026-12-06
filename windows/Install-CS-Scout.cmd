@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-CS-Scout.ps1"
set "CS_SCOUT_EXIT=%ERRORLEVEL%"
echo.
if not "%CS_SCOUT_EXIT%"=="0" (
  echo 安装失败，请查看上方提示信息。
) else (
  echo 安装已完成，请双击 Start-CS-Scout.cmd 启动。
)
pause
exit /b %CS_SCOUT_EXIT%
