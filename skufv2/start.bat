@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title SKUF AI  -  server
set PYTHONUNBUFFERED=1

set "VENV=%~dp0.venv"
if not exist "%VENV%\Scripts\python.exe" if exist "%~dp0..\.venv\Scripts\python.exe" set "VENV=%~dp0..\.venv"

if not exist "%VENV%\Scripts\python.exe" (
  where python >nul 2>nul
  if errorlevel 1 (
    echo.
    echo Python not found. Install Python 3.10+ from https://python.org
    echo During install, check "Add Python to PATH".
    echo.
    pause
    exit /b 1
  )
  echo [1/2] Creating virtual environment...
  python -m venv ".venv"
  if errorlevel 1 goto :fail
  set "VENV=%~dp0.venv"
)

if not exist "%VENV%\.deps_ok" (
  echo [2/2] Installing dependencies, this can take a minute...
  "%VENV%\Scripts\python.exe" -m pip install --upgrade pip --disable-pip-version-check -q
  "%VENV%\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements-local.txt
  if errorlevel 1 goto :fail
  echo ok> "%VENV%\.deps_ok"
)

echo.
echo   SKUF AI  -  запуск сервера
echo   Адрес:    http://127.0.0.1:5000/
echo   Остановка: Ctrl + C
echo.
"%VENV%\Scripts\python.exe" run.py
if errorlevel 1 goto :fail
exit /b 0

:fail
echo.
echo Что-то пошло не так. Проверь Python 3.10+ и текст ошибки выше.
pause
exit /b 1
