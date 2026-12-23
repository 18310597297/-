@echo off
REM ASCII-only on purpose (cmd.exe code page safety).
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title Juliang Engine - Sync Check Start

set "PY="
if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY (
  for %%C in (python py) do (
    if not defined PY (
      where %%C >nul 2>nul && set "PY=%%C"
    )
  )
)
if not defined PY (
  echo [error] Python not found.
  pause
  exit /b 1
)

"%PY%" -I scripts\sync_check_start.py
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%
