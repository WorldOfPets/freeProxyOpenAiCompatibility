@echo off
setlocal
cd /d "%~dp0"
set "FP_DEMO_WRAPPED=1"
title FreeProxyAPI Gateway (demo)
where uv >nul 2>&1
if errorlevel 1 goto :try_python
call uv run freeproxy-demo
set "FP_DEMO_EXIT=%ERRORLEVEL%"
goto :finished

:try_python
where python >nul 2>&1
if errorlevel 1 goto :missing
call python -m freeproxy.demo
set "FP_DEMO_EXIT=%ERRORLEVEL%"
goto :finished

:missing
echo Neither uv nor python was found. Install uv: https://docs.astral.sh/uv/ 1>&2
pause >nul
exit /b 1

:finished
if "%FP_DEMO_EXIT%"=="0" (
    echo Gateway stopped.
) else (
    echo Demo gateway failed with exit code %FP_DEMO_EXIT%. 1>&2
)
if exist "opencode.jsonc.normal-backup-*" (
    echo.
    echo To restore your normal OpenCode config, pick a backup by modification time:
    echo   dir /o:-d opencode.jsonc.normal-backup-*
    echo   copy ^<chosen-backup^> opencode.jsonc
)
echo.
echo Press any key to close this window.
pause >nul
exit /b %FP_DEMO_EXIT%
