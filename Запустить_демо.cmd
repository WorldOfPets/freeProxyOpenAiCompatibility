@echo off
setlocal
cd /d "%~dp0"
title FreeProxyAPI Gateway (demo)
echo Starting FreeProxyAPI in demo mode from this repository folder...
echo Keep this window open while using OpenCode.
echo Demo mode: no account or API key is required.
echo Do not send secrets or personal data: prompts go to a public third-party service.
echo.
set "FP_HOST=127.0.0.1"
call :set_demo_default FP_DEMO_PROVIDER true
if /i "%FP_DEMO_PROVIDER%"=="true" goto :demo_extras
if /i "%FP_DEMO_PROVIDER%"=="1" goto :demo_extras
if /i "%FP_DEMO_PROVIDER%"=="yes" goto :demo_extras
if /i "%FP_DEMO_PROVIDER%"=="on" goto :demo_extras
goto :run
:demo_extras
call :set_demo_default FP_ALLOW_ANONYMOUS true
call :set_demo_default FP_ANONYMOUS_DAILY_REQUESTS 5
call :install_demo_config
if errorlevel 1 (
    echo Demo setup failed: OpenCode demo config was not installed. 1>&2
    pause >nul
    exit /b 1
)
:run
where uv >nul 2>&1
if errorlevel 1 (
    call "%USERPROFILE%\.local\bin\uv.exe" run freeproxy
) else (
    call uv run freeproxy
)
echo.
echo Gateway stopped. Press any key to close this window.
pause >nul
exit /b

:set_demo_default
rem %1 = variable name, %2 = value used only when neither the process
rem environment nor .env already defines the variable.
set "FP_DEFAULT_FOUND="
if defined %~1 set "FP_DEFAULT_FOUND=1"
if exist ".env" findstr /R /C:"^[ ]*%~1[ ]*=" ".env" >nul 2>&1 && set "FP_DEFAULT_FOUND=1"
if not defined FP_DEFAULT_FOUND set "%~1=%~2"
exit /b

:install_demo_config
rem OpenCode reads opencode.jsonc from the project root. Keep every config we
rem replace under a numbered backup so edits between demo runs are never lost.
if not exist "examples\opencode.demo.jsonc" (
    echo Demo OpenCode config not found: examples\opencode.demo.jsonc 1>&2
    exit /b 1
)
if not exist "opencode.jsonc" goto :copy_demo_config
fc /B "examples\opencode.demo.jsonc" "opencode.jsonc" >nul 2>&1
if not errorlevel 1 exit /b 0
set /a FP_BACKUP_INDEX=1
:find_backup
if not exist "opencode.jsonc.normal-backup-%FP_BACKUP_INDEX%" goto :copy_backup
set /a FP_BACKUP_INDEX+=1
goto :find_backup
:copy_backup
copy /Y "opencode.jsonc" "opencode.jsonc.normal-backup-%FP_BACKUP_INDEX%" >nul
if errorlevel 1 exit /b 1
echo Backed up the current OpenCode config to opencode.jsonc.normal-backup-%FP_BACKUP_INDEX%
:copy_demo_config
copy /Y "examples\opencode.demo.jsonc" "opencode.jsonc" >nul
if errorlevel 1 exit /b 1
echo Installed the demo OpenCode config as opencode.jsonc
exit /b 0
