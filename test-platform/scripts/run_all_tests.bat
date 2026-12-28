@echo off
REM ============================================================
REM  Test Platform - 一键全量测试脚本（Windows）
REM  作用：找到 venv -> 跑 pytest（生成 coverage + JUnit + HTML 报告）
REM  用法：双击本文件，或在 test-platform\scripts\ 下执行 run_all_tests.bat
REM
REM  venv 的查找顺序：已激活的 venv > 环境变量 RAGPY_VENV 指向的目录 > 仓库根目录下的 venv
REM ============================================================

setlocal enabledelayedexpansion
set "ROOT=%~dp0..\.."
set "BACKEND=%ROOT%\backend"
cd /d "%BACKEND%"

echo [1/3] 查找虚拟环境...
if defined VIRTUAL_ENV goto venv_ready
set "VENV=%ROOT%\venv"
if defined RAGPY_VENV set "VENV=%RAGPY_VENV%"
if exist "%VENV%\Scripts\activate.bat" (
    call "%VENV%\Scripts\activate.bat"
    goto venv_ready
)
echo     [!] 未找到 venv (找过 %VENV%)。可以设置环境变量 RAGPY_VENV 指向 venv 目录，本次使用 PATH 上的 python

:venv_ready
if defined VIRTUAL_ENV echo     venv: %VIRTUAL_ENV%

echo [2/3] 运行 pytest...
REM 这里故意不传目录和 -m：用例范围与默认排除项 (fuzz / demo / slow / load) 都由 backend\pytest.ini 决定。
REM 命令行再传一个 -m 会把 ini 里的表达式整个覆盖掉，等于把 fuzz 和 demo 又打开。
python -m pytest --maxfail=5 --tb=short -q
set "PYTEST_EXIT=%ERRORLEVEL%"

echo [3/3] 报告:
echo   - JUnit:    backend\reports\test-results.xml
echo   - Coverage: backend\reports\coverage.xml
echo   - HTML:     backend\htmlcov\index.html
echo.
echo ================================
echo  pytest 退出码: %PYTEST_EXIT%
echo ================================
exit /b %PYTEST_EXIT%
