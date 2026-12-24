@echo off
REM ASCII-only on purpose: cmd.exe mis-parses UTF-8 Chinese in .bat files under
REM code page 936 (blocks break and spurious commands run). All Chinese messages
REM are printed by scripts\start_service.py instead.
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
title Juliang Engine Automation

echo ============================================
echo  Juliang Engine - one-click launcher (all-in-one)
echo  Check env/install -^> pull GitHub -^> build -^> push -^> start
echo ============================================
echo.

REM ---------- 1) locate Python (bundled runtime first) ----------
REM runtime\   = Python 3.12 for Windows 10/11
REM runtime38\ = Python 3.8 for Windows 7 (last Python supported there)
REM The portable package ships its own Python, so a machine with NO
REM Python/pip installed still works. System Python/winget is only a fallback.
set "PY="

REM Manual override for testing/troubleshooting: set JULIANG_FORCE_PY=38 or 312
if /i "%JULIANG_FORCE_PY%"=="38" if exist "%~dp0runtime38\python.exe" set "PY=%~dp0runtime38\python.exe"
if /i "%JULIANG_FORCE_PY%"=="312" if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"

REM Windows 7 reports version 6.1.x -> use the Python 3.8 runtime
if not defined PY (
  ver | "%SystemRoot%\System32\find.exe" "6.1." >nul
  if not errorlevel 1 if exist "%~dp0runtime38\python.exe" set "PY=%~dp0runtime38\python.exe"
)
REM Windows 8 (6.2.x) is not supported by Python 3.12 either -> Py3.8
if not defined PY (
  ver | "%SystemRoot%\System32\find.exe" "6.2." >nul
  if not errorlevel 1 if exist "%~dp0runtime38\python.exe" set "PY=%~dp0runtime38\python.exe"
)

if not defined PY if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY if exist "%~dp0runtime38\python.exe" set "PY=%~dp0runtime38\python.exe"
if defined PY (
  echo [env] Bundled runtime: %PY%
  goto :has_python
)
for %%C in (python py) do (
  if not defined PY (
    where %%C >nul 2>nul && set "PY=%%C"
  )
)
if defined PY goto :has_python

echo [env] Python not found; trying winget to install Python 3.12 ...
where winget >nul 2>nul
if errorlevel 1 goto :no_python
winget install --id Python.Python.3.12 -e --silent --accept-package-agreements --accept-source-agreements
echo.
echo [env] Install finished; re-detecting Python...
set "PY="
set "PATH=%LOCALAPPDATA%\Programs\Python\Python312;%LOCALAPPDATA%\Programs\Python\Python312\Scripts;%PATH%"
for %%C in (python py) do (
  if not defined PY (
    where %%C >nul 2>nul && set "PY=%%C"
  )
)
if defined PY goto :has_python

:no_python
echo.
echo [error] Python is not available.
echo         Install Python 3.10+ from https://www.python.org/downloads/
echo         (tick "Add python.exe to PATH"), then double-click start.bat again.
echo.
pause
exit /b 1

:has_python
echo [env] Python launcher: %PY%
REM Windows 7 + Py3.8 may lack the Universal C Runtime (KB2999226).
REM Only run the bundled installer on real Windows 7 (version 6.1).
ver | "%SystemRoot%\System32\find.exe" "6.1." >nul
if errorlevel 1 goto :ucrt_done
echo %PY% | "%SystemRoot%\System32\find.exe" /i "runtime38" >nul
if errorlevel 1 goto :ucrt_done
if exist "%SystemRoot%\System32\api-ms-win-crt-runtime-l1-1-0.dll" goto :ucrt_done
if not exist "%~dp0vc_redist.x64.exe" goto :ucrt_done
echo [env] Installing VC++ runtime (UCRT) for Windows 7 ...
start /wait "" "%~dp0vc_redist.x64.exe" /install /quiet /norestart
:ucrt_done
echo.

REM ---------- 2) bootstrap project code if this folder only contains the launcher ----------
if exist "%~dp0scripts\start_service.py" goto :code_ready

where git >nul 2>nul
if not errorlevel 1 goto :git_ready
echo [env] git not found; trying winget to install Git for Windows ...
where winget >nul 2>nul
if errorlevel 1 goto :no_git
winget install --id Git.Git -e --silent --accept-package-agreements --accept-source-agreements
set "PATH=%ProgramFiles%\Git\cmd;%ProgramFiles%\Git\bin;%PATH%"
where git >nul 2>nul
if errorlevel 1 goto :no_git

:git_ready
if not defined JULIANG_REPO_URL set "JULIANG_REPO_URL=https://github.com/18310597297/-.git"
echo [env] Project code not found in this folder; downloading from GitHub ...
echo       %JULIANG_REPO_URL%
git init
git remote add origin "%JULIANG_REPO_URL%" >nul 2>nul
git fetch origin
if errorlevel 1 goto :fetch_failed
git checkout -f -B main origin/main
if errorlevel 1 goto :checkout_failed
if not exist "%~dp0scripts\start_service.py" goto :checkout_failed
echo [env] Project code downloaded.
echo.
goto :code_ready

:no_git
echo [error] Project code is missing and git is not installed.
echo         Install Git for Windows first: https://git-scm.com/download/win
echo.
pause
exit /b 1

:fetch_failed
echo [error] git fetch failed. Check network / GitHub login and try again.
echo.
pause
exit /b 1

:checkout_failed
echo [error] git checkout failed \(scripts\start_service.py missing\).
echo.
pause
exit /b 1

:code_ready
echo.

REM ---------- 3) delegate to Python: env check/install + sync + validate + push + start ----------
"%PY%" -I scripts\start_service.py
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
  echo [done] Launcher finished ^(service stopped, or was already running^).
) else (
  echo [done] Startup script exited with code %RC%. See log above.
)
echo.
pause
exit /b %RC%
