@echo off
cd /d "%~dp0"
title FreeProxyAPI Gateway (demo)
echo Starting FreeProxyAPI from this repository folder...
echo Keep this window open while using OpenCode.
echo Demo mode: no account or API key is required.
echo.
set "FP_ALLOW_ANONYMOUS=true"
if not defined FP_DEMO_PROVIDER set "FP_DEMO_PROVIDER=true"
if not defined FP_CLIENT_DAILY_REQUESTS set "FP_CLIENT_DAILY_REQUESTS=5"
"%USERPROFILE%\.local\bin\uv.exe" run freeproxy
echo.
echo Gateway stopped. Press any key to close this window.
pause >nul
