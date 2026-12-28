@echo off
setlocal EnableExtensions EnableDelayedExpansion
REM ============================================================
REM  RAG-PY one-click launcher for Windows
REM  (ASCII only on purpose: cmd.exe mis-parses batch files that switch
REM   the code page, so all messages here are plain ASCII.)
REM
REM  Double-click this file, or run it from the repository root:
REM
REM    start.bat                 find/create venv -> install deps -> prepare .env
REM                              -> (PostgreSQL: start containers + migrate) -> run -> open browser
REM    start.bat --port 9000     use another port (default 8000)
REM    start.bat --dev           also install the test dependencies (pytest ...)
REM    start.bat --check         prepare + self-check only, do not start the server
REM    start.bat --no-browser    do not open the browser
REM    start.bat --reinstall     force pip install even if nothing changed
REM    start.bat --no-install    skip pip install
REM    start.bat --host 0.0.0.0  listen on all interfaces (default 127.0.0.1; see docs/operations.md)
REM
REM  Where the virtual environment lives:
REM    %RAGPY_VENV%  if the variable is set (existing directory is reused, missing one is created)
REM    .venv\        in the repository root otherwise
REM    Example (keep the environment off the system drive):  setx RAGPY_VENV D:\envs\rag-py
REM
REM  The first run downloads the runtime dependencies (backend\requirements.txt, about 100 MB;
REM  plus requirements-ml.txt when EMBEDDING_PROVIDER=local_model). Later runs skip pip install
REM  while the requirement files are unchanged (their SHA-256 is stored in
REM  %RAGPY_VENV%\.ragpy-requirements.sha256).
REM
REM  Messages are English because of a cmd.exe limitation; the Chinese manual is
REM  README.md -> "quick start" and docs\operations.md.
REM ============================================================

set "ROOT=%~dp0"
set "ROOT=%ROOT:~0,-1%"
set "BACKEND=%ROOT%\backend"
set "PY="
set "VENV="
set "VPY="
set "PORT=8000"
set "HOST=127.0.0.1"
set "DEV=0"
set "INSTALL=1"
set "REINSTALL=0"
set "BROWSER=1"
set "CHECK_ONLY=0"
set "NEED_ML=0"
set "USING_PG=0"

:parse
if "%~1"=="" goto parsed
if /i "%~1"=="--dev" (
    set "DEV=1"
) else if /i "%~1"=="--reinstall" (
    set "REINSTALL=1"
) else if /i "%~1"=="--no-install" (
    set "INSTALL=0"
) else if /i "%~1"=="--no-browser" (
    set "BROWSER=0"
) else if /i "%~1"=="--check" (
    set "CHECK_ONLY=1"
) else if /i "%~1"=="--port" (
    if "%~2"=="" goto usage
    set "PORT=%~2"
    shift
) else if /i "%~1"=="--host" (
    if "%~2"=="" goto usage
    set "HOST=%~2"
    shift
) else if /i "%~1"=="--help" (
    goto usage
) else if /i "%~1"=="/?" (
    goto usage
) else (
    echo [ERROR] unknown argument: %~1
    goto usage
)
shift
goto parse

:parsed
if not exist "%BACKEND%\app\main.py" (
    echo [ERROR] backend\app\main.py not found - run this script from the repository root: %ROOT%
    exit /b 1
)

echo.
echo ============================================================
echo   RAG-PY one-click start
echo   repository: %ROOT%
echo ============================================================

REM ---- 1) find Python (3.11 preferred, 3.12 is fine) ----
call :find_python
if not defined PY goto no_python
set "PYVER="
"%PY%" --version > "%TEMP%\ragpy_pyver.txt" 2>nul
set /p PYVER=<"%TEMP%\ragpy_pyver.txt"
set "PYVER=%PYVER:Python =%"

echo [1/6] Python %PYVER%: %PY%

REM ---- 2) find or create the virtual environment ----
call :find_venv
if errorlevel 1 exit /b 1
echo [2/6] virtual environment: %VENV%

REM ---- 3) backend\.env (copied from the template when missing); model deps? ----
call :prepare_env
if errorlevel 1 exit /b 1

REM ---- 4) install dependencies (only when the requirement files changed) ----
call :install_deps
if errorlevel 1 exit /b 1

REM ---- 5) database: PostgreSQL -> start containers + migrate; SQLite -> nothing to do ----
call :prepare_database
if errorlevel 1 exit /b 1

REM ---- 6) self check ----
call :self_check
if errorlevel 1 exit /b 1

if "%CHECK_ONLY%"=="1" (
    echo.
    echo Environment is ready ^(--check given, server not started^). Run start.bat again to start it.
    exit /b 0
)

echo.
echo ============================================================
echo   API docs : http://127.0.0.1:%PORT%/docs
echo   listening: http://%HOST%:%PORT%
echo   stop     : press Ctrl+C in this window
echo ============================================================
echo.
if "%BROWSER%"=="1" start "" /b cmd /c "ping -n 8 127.0.0.1 >nul & start http://127.0.0.1:%PORT%/docs"
"%VPY%" "%BACKEND%\start.py" --host %HOST% --port %PORT%
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" echo [ERROR] server exited with code %RC% - see the log above (port in use? bad .env?)
exit /b %RC%

REM ============================================================
REM  subroutines
REM ============================================================

:find_python
if defined RAGPY_PY if exist "%RAGPY_PY%" (set "PY=%RAGPY_PY%" & exit /b 0)
call :try_python "py" "-3.11"
if defined PY exit /b 0
call :try_python "py" "-3.12"
if defined PY exit /b 0
call :try_python "python" ""
exit /b 0

:try_python
%~1 %~2 -c "import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 13) else 1)" >nul 2>nul
if errorlevel 1 exit /b 0
for /f "delims=" %%p in ('%~1 %~2 -c "import sys; print(sys.executable)"') do set "PY=%%p"
exit /b 0

:no_python
echo [ERROR] Python 3.11 or 3.12 was not found.
echo         Install one from https://www.python.org/downloads/ (tick "Add python.exe to PATH"),
echo         or point the variable RAGPY_PY at an existing python.exe and run again.
exit /b 1

:find_venv
if defined RAGPY_VENV (
    set "VENV=%RAGPY_VENV%"
) else (
    set "VENV=%ROOT%\.venv"
)
if exist "%VENV%\Scripts\python.exe" goto venv_ready
echo       no virtual environment yet, creating %VENV%
"%PY%" -m venv "%VENV%"
if errorlevel 1 (
    echo [ERROR] could not create the virtual environment. Try another location: setx RAGPY_VENV D:\envs\rag-py
    exit /b 1
)
:venv_ready
set "VPY=%VENV%\Scripts\python.exe"
"%VPY%" -c "import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 13) else 1)"
if errorlevel 1 (
    echo [ERROR] the Python in %VENV% is not 3.11 / 3.12. Point RAGPY_VENV at another directory.
    exit /b 1
)
exit /b 0

:prepare_env
if exist "%BACKEND%\.env" goto env_exists
copy /y "%BACKEND%\.env.example" "%BACKEND%\.env" >nul
echo       backend\.env did not exist - copied from .env.example (SQLite + mock mode, runs out of the box)
:env_exists
set "PROVIDER="
set "DBURL="
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /i "EMBEDDING_PROVIDER= DATABASE_URL=" "%BACKEND%\.env"`) do (
    if /i "%%a"=="EMBEDDING_PROVIDER" set "PROVIDER=%%b"
    if /i "%%a"=="DATABASE_URL" set "DBURL=%%b"
)
if defined PROVIDER set "PROVIDER=%PROVIDER:"=%"
if defined DBURL set "DBURL=%DBURL:"=%"
if /i "%PROVIDER%"=="local_model" set "NEED_ML=1"
if /i "%DBURL:~0,10%"=="postgresql" set "USING_PG=1"
echo [3/6] config: backend\.env  (embedding provider: %PROVIDER%, database: %DBURL:~0,10%)
exit /b 0

:install_deps
set "REQS=requirements.txt"
if "%DEV%"=="1" set "REQS=%REQS% requirements-dev.txt"
if "%NEED_ML%"=="1" set "REQS=%REQS% requirements-ml.txt"
set "HASH="
pushd "%BACKEND%"
set "HASH="
"%VPY%" -c "import hashlib,sys; h=hashlib.sha256(); [h.update(open(p,'rb').read()) for p in sys.argv[1:]]; print(h.hexdigest())" %REQS% > "%TEMP%\ragpy_hash.txt"
set /p HASH=<"%TEMP%\ragpy_hash.txt"
popd
set "STAMP=%VENV%\.ragpy-requirements.sha256"
set "CURRENT="
if exist "%STAMP%" set /p CURRENT=<"%STAMP%"
if "%INSTALL%"=="0" (
    echo [4/6] skipping dependency installation ^(--no-install^)
    exit /b 0
)
if "%REINSTALL%"=="0" if "%CURRENT%"=="%HASH%" (
    echo [4/6] dependencies unchanged ^(%REQS%^), skipping pip install
    exit /b 0
)
echo [4/6] installing dependencies: %REQS%   (needs network the first time)
set "RC=0"
for %%r in (%REQS%) do (
    "%VPY%" -m pip install -r "%BACKEND%\%%r"
    if errorlevel 1 set "RC=1"
)
if not "%RC%"=="0" (
    echo [ERROR] dependency installation failed. Check the network / pip mirror, then run again.
    exit /b 1
)
> "%STAMP%" echo %HASH%
exit /b 0

:prepare_database
if "%USING_PG%"=="0" (
    echo [5/6] database: SQLite ^(tables are created on startup, no migration needed^)
    exit /b 0
)
pushd "%BACKEND%"
"%VPY%" -m app.migrate --status >nul 2>nul
if not errorlevel 1 (
    echo [5/6] database: PostgreSQL is reachable and up to date
    popd
    exit /b 0
)
popd
echo       PostgreSQL is not reachable or not migrated - trying docker compose (postgres + redis) ...
where docker >nul 2>nul
if errorlevel 1 goto no_docker
pushd "%ROOT%"
docker compose up -d postgres redis
if errorlevel 1 (
    popd
    echo [ERROR] docker compose up failed. Check DATABASE_URL in backend\.env and start that database yourself.
    exit /b 1
)
echo       waiting for PostgreSQL and Redis ...
for /l %%i in (1,1,40) do (
    docker compose exec -T postgres pg_isready -U rag_user -d rag_system >nul 2>nul && docker compose exec -T redis redis-cli ping >nul 2>nul && goto pg_ready
)
echo [ERROR] PostgreSQL / Redis did not become ready within 2 minutes: docker compose logs postgres
popd
exit /b 1
:pg_ready
popd
pushd "%BACKEND%"
"%VPY%" -m app.migrate
set "RC=%ERRORLEVEL%"
popd
if not "%RC%"=="0" (
    echo [ERROR] migration failed - see the output above.
    exit /b 1
)
echo [5/6] database: PostgreSQL started and migrated
exit /b 0

:no_docker
echo [ERROR] DATABASE_URL points at PostgreSQL but it is unreachable and docker is not installed.
echo         Install Docker Desktop and retry, or switch backend\.env to SQLite:
echo             DATABASE_URL=sqlite+aiosqlite:///./data/rag_system.db
exit /b 1

:self_check
pushd "%BACKEND%"
"%VPY%" -c "import app.main" >nul 2>nul
set "RC=%ERRORLEVEL%"
popd
if not "%RC%"=="0" (
    echo [ERROR] the application cannot be imported ^(missing dependencies or wrong Python version^).
    echo         Run  python -c "import app.main"  in %BACKEND% to see the real error.
    exit /b 1
)
echo [6/6] self-check passed: application imports
exit /b 0

:usage
echo usage: start.bat [--port PORT] [--host HOST] [--dev] [--reinstall] [--no-install] [--no-browser] [--check]
echo   environment variables: RAGPY_VENV (venv directory, default .venv in the repo)   RAGPY_PY (python.exe to use)
exit /b 1
