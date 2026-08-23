@echo off
REM ============================================================
REM  locust 一键压测脚本（Windows）
REM  用法:
REM    run_load.bat [scenario] [users] [spawn_rate] [run_time]
REM
REM  示例:
REM    run_load.bat                          REM 默认: mixed, 50 users, 5/s, 30s
REM    run_load.bat health 100 10 60s        REM health 场景, 100 用户, 10/s, 60s
REM    run_load.bat rag 30 3 120s             REM RAG 链路, 30 用户, 3/s, 2 分钟
REM
REM  前提: app 已在 http://localhost:8000 跑起来
REM ============================================================

setlocal

REM ---- 参数解析 ----
set SCENARIO=%~1
if "%SCENARIO%"=="" set SCENARIO=mixed
set USERS=%~2
if "%USERS%"=="" set USERS=50
set SPAWN_RATE=%~3
if "%SPAWN_RATE%"=="" set SPAWN_RATE=5
set RUN_TIME=%~4
if "%RUN_TIME%"=="" set RUN_TIME=30s

REM ---- 路径 ----
set LOAD_DIR=%~dp0
set REPO_ROOT=%LOAD_DIR%..\..
set VENV_PY=%REPO_ROOT%\venv\Scripts\python.exe
set VENV_LOCUST=%REPO_ROOT%\venv\Scripts\locust.exe
set REPORT_DIR=%REPO_ROOT%\backend\reports

REM ---- 检查 venv ----
if not exist "%VENV_LOCUST%" (
    echo [ERROR] locust 未安装. 在 venv 里跑:
    echo     %VENV_PY% -m pip install locust
    exit /b 1
)

REM ---- 确保 reports 目录存在 ----
if not exist "%REPORT_DIR%" mkdir "%REPORT_DIR%"

REM ---- 时间戳 ----
for /f "tokens=2 delims==" %%a in ('wmic OS Get localdatetime /value 2^>nul') do set "dt=%%a"
set TS=%dt:~0,8%_%dt:~8,6%
set HTML_REPORT=%REPORT_DIR%\locust_%SCENARIO%_%TS%.html
set CSV_PREFIX=%REPORT_DIR%\locust_%SCENARIO%_%TS%

REM ---- 构造命令 ----
set HOST=http://localhost:8000
set COMMON_ARGS=-f "%LOAD_DIR%locustfile.py" --host %HOST% --headless
set LOAD_ARGS=--users %USERS% --spawn-rate %SPAWN_RATE% --run-time %RUN_TIME%

REM --tags 处理（mixed 不传 --tags）
set TAG_ARGS=
if /I not "%SCENARIO%"=="mixed" set TAG_ARGS=--tags %SCENARIO%

echo ============================================================
echo  locust 压测启动
echo  场景:      %SCENARIO%
echo  并发用户:  %USERS%
echo  启动速率:  %SPAWN_RATE%/s
echo  持续时间:  %RUN_TIME%
echo  目标:      %HOST%
echo  HTML 报告: %HTML_REPORT%
echo ============================================================

"%VENV_LOCUST%" %COMMON_ARGS% %LOAD_ARGS% %TAG_ARGS% ^
    --html "%HTML_REPORT%" ^
    --csv "%CSV_PREFIX%"

REM ---- 检查退出码 ----
if errorlevel 1 (
    echo.
    echo [FAIL] locust 退出码 %errorlevel%
    echo   常见原因:
    echo     1. app 未启动 - 检查 http://localhost:8000/health/liveness
    echo     2. DB/Redis 未就绪 - docker-compose up -d postgres redis
    echo     3. tag 不存在 - 检查 locustfile.py 和 scenarios/
    exit /b %errorlevel%
)

echo.
echo [OK] 压测完成
echo   HTML 报告: %HTML_REPORT%
echo   CSV  文件: %CSV_PREFIX%_stats.csv / _failures.csv / _stats_history.csv
endlocal
