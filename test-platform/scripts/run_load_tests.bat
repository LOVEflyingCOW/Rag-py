@echo off
REM ============================================================
REM  Test Platform - 一键负载/并发测试脚本（Windows）
REM  作用：只跑 mark=load 的用例（默认被 pytest.ini 排除）
REM  venv 的查找顺序同 run_all_tests.bat
REM ============================================================

setlocal enabledelayedexpansion
set "ROOT=%~dp0..\.."
set "BACKEND=%ROOT%\backend"
cd /d "%BACKEND%"

if defined VIRTUAL_ENV goto venv_ready
set "VENV=%ROOT%\venv"
if defined RAGPY_VENV set "VENV=%RAGPY_VENV%"
if exist "%VENV%\Scripts\activate.bat" (
    call "%VENV%\Scripts\activate.bat"
    goto venv_ready
)
echo [!] 未找到 venv (找过 %VENV%)，使用 PATH 上的 python

:venv_ready
echo [Load Test] 仅执行 mark=load 的并发用例...
python -m pytest tests/load -m load --tb=short
set "EXIT=%ERRORLEVEL%"

echo.
echo 负载测试完成，退出码=%EXIT%
exit /b %EXIT%
