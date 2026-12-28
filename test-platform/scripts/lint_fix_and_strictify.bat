@echo off
REM ============================================================
REM  Test Platform · 本地 lint 一键脚本（Windows）
REM  作用：ruff format -> ruff check --fix -> 最终校验 (ruff check / ruff format --check / mypy)
REM  命令与 .github/workflows/ci.yml 的 lint Job 保持一致，本地通过 = CI 通过。
REM  前置：venv 里已按 backend/requirements-dev.txt 装好 ruff 和 mypy
REM  venv 的查找顺序：已激活的 venv > 环境变量 RAGPY_VENV > 仓库根目录下的 venv
REM ============================================================

setlocal enabledelayedexpansion
set "ROOT=%~dp0..\.."
set "VENV=%ROOT%\venv"
if defined RAGPY_VENV set "VENV=%RAGPY_VENV%"
set "RUFF=%VENV%\Scripts\ruff.exe"
set "PYTHON=%VENV%\Scripts\python.exe"
if defined VIRTUAL_ENV (
    set "RUFF=%VIRTUAL_ENV%\Scripts\ruff.exe"
    set "PYTHON=%VIRTUAL_ENV%\Scripts\python.exe"
)
if not exist "%RUFF%" (
    echo [ERROR] 未找到 ruff: %RUFF%
    echo         先在 venv 里执行: pip install -r backend\requirements-dev.txt
    echo         venv 不在仓库根目录时，请设置环境变量 RAGPY_VENV 指向它
    exit /b 1
)

cd /d "%ROOT%"

echo [1/4] ruff format (backend test-platform)...
"%RUFF%" format backend test-platform --config pyproject.toml

echo [2/4] ruff check --fix (只应用安全的自动修复)...
"%RUFF%" check backend test-platform --config pyproject.toml --fix

echo [3/4] 最终 ruff 校验...
"%RUFF%" check backend test-platform --config pyproject.toml
set "RUFF_FINAL=%ERRORLEVEL%"
"%RUFF%" format --check backend test-platform --config pyproject.toml
set "RUFF_FMT=%ERRORLEVEL%"
echo     ruff check 退出码=%RUFF_FINAL%  (期望 0)
echo     ruff format --check 退出码=%RUFF_FMT%  (期望 0)

echo [4/4] mypy (与 CI 相同的基线比较)...
"%PYTHON%" backend\scripts\typecheck.py
set "MYPY_FINAL=%ERRORLEVEL%"
echo     mypy 退出码=%MYPY_FINAL%  (期望 0)

echo.
echo ================================================
echo  最终结果:
echo    ruff check          = %RUFF_FINAL%
echo    ruff format --check = %RUFF_FMT%
echo    mypy                = %MYPY_FINAL%
echo ================================================
if not "%RUFF_FINAL%"=="0" goto failed
if not "%RUFF_FMT%"=="0" goto failed
if not "%MYPY_FINAL%"=="0" goto failed
echo.
echo === lint 全部通过 ===
exit /b 0

:failed
echo.
echo === 还有问题需要手动修 ===
echo   - ruff:   运行 ruff check backend test-platform --config pyproject.toml 查看清单
echo   - format: 运行 ruff format backend test-platform --config pyproject.toml
echo   - mypy:   运行 python backend\scripts\typecheck.py 查看超出基线的错误
exit /b 1
