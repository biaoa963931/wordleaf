@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Wordleaf - local server (port 8765)

set "PY=C:\Users\ZiMing\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" (
  set "PY="
  for /f "delims=" %%P in ('where python 2^>nul') do if not defined PY set "PY=%%P"
)
if not exist "%PY%" (
  echo.
  echo Python 3.10+ was not found. Please install Python first.
  echo.
  pause
  exit /b 1
)

echo.
echo Starting Wordleaf ... http://127.0.0.1:8765/
echo Keep this window open while reading. Close it to stop the service.
echo.
"%PY%" server.py
if errorlevel 1 (
  echo.
  echo Wordleaf stopped with an error. See the message above.
  pause
)