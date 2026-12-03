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
