@echo off
REM ============================================================
REM  LAN mode: run the backend on THIS Windows 10/11 machine and
REM  let a Windows 7 machine use it as a browser client only.
REM  The Win7 machine needs NO Python/pip -- only Chrome/Edge 109+.
REM  Keep this window open; it prints the LAN URL to open on Win7.
REM ============================================================
setlocal EnableExtensions
cd /d "%~dp0"

REM Bind to all interfaces so other computers can connect.
set "JULIANG_WEB_HOST=0.0.0.0"
if not defined JULIANG_WEB_PORT set "JULIANG_WEB_PORT=8765"

call "%~dp0start.bat"
exit /b %ERRORLEVEL%
