@echo off
REM ============================================================
REM  locust 一键压测脚本（Windows）
REM  用法:
REM    run_load.bat [scenario] [users] [spawn_rate] [run_time]
REM
REM  示例:
REM    run_load.bat                          REM 默认: mixed, 50 users, 5/s, 30s
REM    run_load.bat health 100 10 60s        REM health 场景, 100 用户, 10/s, 60s
REM    run_load.bat rag 30 3 120s            REM 检索链路, 30 用户, 3/s, 2 分钟
REM
REM  前提:
REM    1) app 已在 http://localhost:8000 跑起来，并且是用 RATE_LIMIT_ENABLED=false 启动的
REM       (注册/登录是匿名限流接口, 不关限流几十个并发用户几秒后全是 429)
REM    2) rag / chat 场景需要知识库: 设环境变量 LOAD_KB_ID 指向一个已上传文档的知识库；
REM       不设的话每个虚拟用户会自建一个
REM
REM  venv 的查找顺序: 已激活的 venv > 环境变量 RAGPY_VENV > 仓库根目录下的 venv > PATH 上的 locust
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
set REPORT_DIR=%REPO_ROOT%\backend\reports

REM ---- 定位 locust ----
set LOCUST_CMD=locust
if defined VIRTUAL_ENV (
    set "LOCUST_CMD=%VIRTUAL_ENV%\Scripts\locust.exe"
    goto locust_found
)
set "VENV=%REPO_ROOT%\venv"
if defined RAGPY_VENV set "VENV=%RAGPY_VENV%"
if exist "%VENV%\Scripts\locust.exe" (
    set "LOCUST_CMD=%VENV%\Scripts\locust.exe"
    goto locust_found
)
where locust >nul 2>nul
if errorlevel 1 (
    echo [ERROR] 未找到 locust。在 venv 里执行:
    echo     pip install -r backend\requirements-dev.txt
    echo     venv 不在仓库根目录时，请设置环境变量 RAGPY_VENV 指向它，或先激活 venv
    exit /b 1
)

:locust_found
if not exist "%REPORT_DIR%" mkdir "%REPORT_DIR%"

REM ---- 时间戳（用 PowerShell：新版 Windows 已经没有 wmic）----
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set TS=%%i
if "%TS%"=="" set TS=manual
set HTML_REPORT=%REPORT_DIR%\locust_%SCENARIO%_%TS%.html
set CSV_PREFIX=%REPORT_DIR%\locust_%SCENARIO%_%TS%

REM ---- 构造命令 ----
set HOST=http://localhost:8000
set COMMON_ARGS=-f "%LOAD_DIR%locustfile.py" --host %HOST% --headless
set LOAD_ARGS=--users %USERS% --spawn-rate %SPAWN_RATE% --run-time %RUN_TIME%
set TAG_ARGS=
if /I not "%SCENARIO%"=="mixed" set TAG_ARGS=--tags %SCENARIO%

echo ============================================================
echo  locust 压测启动
echo  场景:      %SCENARIO%
echo  并发用户:  %USERS%
echo  启动速率:  %SPAWN_RATE%/s
echo  持续时间:  %RUN_TIME%
echo  目标:      %HOST%  (被测服务需以 RATE_LIMIT_ENABLED=false 启动)
echo  HTML 报告: %HTML_REPORT%
echo ============================================================

"%LOCUST_CMD%" %COMMON_ARGS% %LOAD_ARGS% %TAG_ARGS% --html "%HTML_REPORT%" --csv "%CSV_PREFIX%"
set LOCUST_EXIT=%ERRORLEVEL%

if not "%LOCUST_EXIT%"=="0" (
    echo.
    echo [FAIL] locust 退出码 %LOCUST_EXIT%
    echo   常见原因:
    echo     1. app 未启动 - 检查 http://localhost:8000/health/liveness
    echo     2. 被限流 (失败详情里大量 429) - 用 RATE_LIMIT_ENABLED=false 重启 app
    echo     3. tag 不存在 - 检查 locustfile.py 和 scenarios/
    echo   失败详情: %CSV_PREFIX%_failures.csv
    exit /b %LOCUST_EXIT%
)

echo.
echo [OK] 压测完成
echo   HTML 报告: %HTML_REPORT%
echo   CSV  文件: %CSV_PREFIX%_stats.csv / _failures.csv / _stats_history.csv
echo   提示: locust 退出码为 0 不代表没有失败请求，请查看 _failures.csv
endlocal
