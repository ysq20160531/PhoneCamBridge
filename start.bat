@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "PY=.venv\Scripts\python.exe"
set "NEED_VENV=0"

if not exist "%PY%" (
  set NEED_VENV=1
) else (
  "%PY%" -c "import sys" >nul 2>&1
  if errorlevel 1 set NEED_VENV=1
)

if "!NEED_VENV!"=="1" (
  echo [1/2] Checking Python on PATH...
  where python >nul 2>&1
  if errorlevel 1 (
    echo.
    echo [ERROR] Python not found.
    echo Install Python 3.10+ from python.org and check "Add python.exe to PATH".
    echo Then run this script again.
    pause
    exit /b 1
  )
  if exist ".venv" (
    echo Old virtual environment is broken, renaming it to .venv.broken
    if exist ".venv.broken" rmdir /s /q ".venv.broken"
    move ".venv" ".venv.broken" >nul
  )
  echo Creating virtual environment...
  python -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create virtual environment.
    pause
    exit /b 1
  )
)

".venv\Scripts\python.exe" -c "import tkinter" >nul 2>&1
if errorlevel 1 (
  echo [ERROR] This Python has no tkinter. Use python.org installer ^(tkinter is included^).
  pause
  exit /b 1
)

echo [2/2] Installing dependencies...
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt

echo [2/2] Checking firewall rules...
net session >nul 2>&1
if not errorlevel 1 (
  netsh advfirewall firewall delete rule name="PhoneCamBridge TCP 8080 8443" >nul 2>&1
  netsh advfirewall firewall delete rule name="PhoneCamBridge UDP 9999" >nul 2>&1
  netsh advfirewall firewall add rule name="PhoneCamBridge TCP 8080 8443" dir=in action=allow protocol=TCP localport=8080,8443 >nul 2>&1
  netsh advfirewall firewall add rule name="PhoneCamBridge UDP 9999" dir=in action=allow protocol=UDP localport=9999 >nul 2>&1
  echo Firewall rules ready.
) else (
  echo [WARN] Not admin: firewall rules not added automatically.
  echo Right-click start.bat - Run as administrator once to auto-configure.
)

echo.
echo Starting PhoneCamBridge...
".venv\Scripts\python.exe" phone_cam_bridge.py
pause
