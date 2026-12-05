@echo off
rem Shared first-run bootstrap for the FreeProxyAPI portable Windows archive.
rem It creates a private virtual environment below %FP_HOME% and installs the
rem bundled wheel, so the user needs neither Python nor administrator rights.
setlocal EnableExtensions EnableDelayedExpansion

if not defined FREEPROXY_MODULE set "FREEPROXY_MODULE=freeproxy.up"

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"

if not defined FP_HOME set "FP_HOME=%LOCALAPPDATA%\FreeProxyAPI"
if not exist "%FP_HOME%" mkdir "%FP_HOME%" >nul 2>nul
if not exist "%FP_HOME%" goto :home_error
if not exist "%FP_HOME%\secrets" mkdir "%FP_HOME%\secrets" >nul 2>nul

if /I not "%ROOT%"=="%FP_HOME%" (
  if not exist "%FP_HOME%\config" if exist "%ROOT%\config" xcopy "%ROOT%\config" "%FP_HOME%\config" /E /I /Y >nul
)
if not exist "%FP_HOME%\.env.example" if exist "%ROOT%\.env.example" copy /Y "%ROOT%\.env.example" "%FP_HOME%\.env.example" >nul

if not defined FP_PROVIDERS_FILE set "FP_PROVIDERS_FILE=%FP_HOME%\config\providers.json"
if not defined FP_AUTH_STORE_PATH set "FP_AUTH_STORE_PATH=%FP_HOME%\secrets\tokens.json"
if not defined FP_AUTH_BROWSER_DIR set "FP_AUTH_BROWSER_DIR=%FP_HOME%\secrets\browser"
if not defined PLAYWRIGHT_BROWSERS_PATH (
  if exist "%ROOT%\ms-playwright" (
    set "PLAYWRIGHT_BROWSERS_PATH=%ROOT%\ms-playwright"
  ) else (
    set "PLAYWRIGHT_BROWSERS_PATH=%FP_HOME%\ms-playwright"
  )
)

rem Prefer a bundled uv, then a per-user install, then PATH.
set "UV_EXE="
if exist "%ROOT%\uv.exe" set "UV_EXE=%ROOT%\uv.exe"
if not defined UV_EXE if exist "%USERPROFILE%\.local\bin\uv.exe" set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
if not defined UV_EXE for %%I in (uv.exe) do if not "%%~$PATH:I"=="" set "UV_EXE=%%~$PATH:I"
if not defined UV_EXE (
  echo FreeProxyAPI: uv was not found; downloading it to "%USERPROFILE%\.local\bin" ...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; irm https://astral.sh/uv/install.ps1 | iex"
  if errorlevel 1 goto :uv_error
  set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
)
if not exist "%UV_EXE%" goto :uv_error

set "VENV=%FP_HOME%\venv"
set "PYTHON=%VENV%\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo FreeProxyAPI: creating the portable Python environment ...
  "%UV_EXE%" venv "%VENV%" --python 3.12
  if errorlevel 1 goto :setup_error
)

set "WHEEL="
for %%W in ("%ROOT%\freeproxyapi-*.whl") do if exist "%%~fW" set "WHEEL=%%~fW"
if not defined WHEEL goto :wheel_error

set "STAMP=%VENV%\.freeproxy-wheel"
set "HAVE="
if exist "%STAMP%" set /p HAVE=<"%STAMP%"
if /I not "%HAVE%"=="%WHEEL%" (
  echo FreeProxyAPI: installing the gateway; the first run may take a few minutes ...
  "%UV_EXE%" pip install --python "%PYTHON%" --reinstall "%WHEEL%"
  if errorlevel 1 goto :setup_error
  >"%STAMP%" echo(!WHEEL!
)

if defined FREEPROXY_BROWSER (
  echo FreeProxyAPI: installing Chromium for Qwen into "%PLAYWRIGHT_BROWSERS_PATH%" ...
  "%PYTHON%" -m playwright install chromium
  if errorlevel 1 goto :setup_error
  echo FreeProxyAPI: Chromium installed.
  exit /b 0
)

cd /d "%FP_HOME%"
if errorlevel 1 goto :home_error
"%PYTHON%" -m %FREEPROXY_MODULE% %*
exit /b %ERRORLEVEL%

:home_error
echo FreeProxyAPI: cannot create "%FP_HOME%". Set FP_HOME to a writable directory.
exit /b 1
:uv_error
echo FreeProxyAPI: could not obtain uv. Install it from https://docs.astral.sh/uv/ and retry.
exit /b 1
:wheel_error
echo FreeProxyAPI: the wheel is missing next to the launcher. Re-extract the archive.
exit /b 1
:setup_error
echo FreeProxyAPI: setting up the portable environment failed.
exit /b 1
