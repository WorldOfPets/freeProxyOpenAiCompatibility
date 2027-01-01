@echo off
rem Shared first-run bootstrap for the FreeProxyAPI portable Windows archive.
rem It creates a private virtual environment below %FP_HOME% and installs the
rem bundled wheel, so the user needs neither Python nor administrator rights.
setlocal EnableExtensions

if not defined FREEPROXY_MODULE set "FREEPROXY_MODULE=freeproxy.up"

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"

if not defined FP_HOME if exist "%ROOT%\.fp-home" set /p FP_HOME=<"%ROOT%\.fp-home"
if not defined FP_HOME set "FP_HOME=%LOCALAPPDATA%\FreeProxyAPI"
if not exist "%FP_HOME%" mkdir "%FP_HOME%" >nul 2>nul
if not exist "%FP_HOME%" goto :home_error
for %%I in ("%FP_HOME%") do set "FP_HOME=%%~fI"
set "UV_CACHE_DIR=%FP_HOME%\uv-cache"
set "UV_PYTHON_INSTALL_DIR=%FP_HOME%\python"
set "UV_LINK_MODE=copy"
rem Restrict mutable portable data to this user (plus SYSTEM/Administrators).
if not defined SystemRoot goto :acl_error
set "PS_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%PS_EXE%" goto :acl_error
"%PS_EXE%" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%ROOT%\restrict-acl.ps1" -Path "%FP_HOME%"
if errorlevel 1 goto :acl_error
if not exist "%FP_HOME%\secrets" mkdir "%FP_HOME%\secrets" >nul 2>nul

if /I not "%ROOT%"=="%FP_HOME%" (
  if not exist "%FP_HOME%\config" if exist "%ROOT%\config" xcopy "%ROOT%\config" "%FP_HOME%\config" /E /I /Y >nul
  if not exist "%FP_HOME%\examples" if exist "%ROOT%\examples" xcopy "%ROOT%\examples" "%FP_HOME%\examples" /E /I /Y >nul
)
if not exist "%FP_HOME%\.env.example" if exist "%ROOT%\.env.example" copy /Y "%ROOT%\.env.example" "%FP_HOME%\.env.example" >nul

rem Python derives the providers file and auth paths from FP_HOME when they are
rem unset, so do not export portable defaults here: process variables win over
rem %FP_HOME%\.env and would make values configured there silently ignored.
rem
rem Playwright itself reads only the process environment. Honour an explicit
rem process override first, then a non-blank PLAYWRIGHT_BROWSERS_PATH from
rem %FP_HOME%\.env (parsed as one key=value line, never executed), and only
rem then fall back to the bundled or per-home browser directory.
if not defined PLAYWRIGHT_BROWSERS_PATH if exist "%FP_HOME%\.env" (
  for /f "usebackq tokens=1,* delims==" %%A in ("%FP_HOME%\.env") do (
    if /I "%%~A"=="PLAYWRIGHT_BROWSERS_PATH" if not "%%~B"=="" set "PLAYWRIGHT_BROWSERS_PATH=%%~B"
  )
)
if not defined PLAYWRIGHT_BROWSERS_PATH (
  if exist "%ROOT%\ms-playwright" (
    set "PLAYWRIGHT_BROWSERS_PATH=%ROOT%\ms-playwright"
  ) else (
    set "PLAYWRIGHT_BROWSERS_PATH=%FP_HOME%\ms-playwright"
  )
)

rem Prefer an explicit override; otherwise use the pinned bundled binary.
set "UV_EXE="
if defined FP_UV if exist "%FP_UV%" set "UV_EXE=%FP_UV%"
if not defined UV_EXE if exist "%ROOT%\uv.exe" set "UV_EXE=%ROOT%\uv.exe"
if not exist "%UV_EXE%" goto :uv_error
for %%I in ("%UV_EXE%") do set "UV_EXE=%%~fI"

set "VENV=%FP_HOME%\venv"
set "PYTHON=%VENV%\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo FreeProxyAPI: creating the portable Python environment ...
  "%UV_EXE%" venv "%VENV%" --python 3.12 --link-mode copy
  if errorlevel 1 goto :setup_error
)

set "WHEEL="
for %%W in ("%ROOT%\freeproxyapi-*.whl") do if exist "%%~fW" set "WHEEL=%%~fW"
if not defined WHEEL goto :wheel_error

echo FreeProxyAPI: checking the locked gateway dependencies ...
pushd "%ROOT%"
"%UV_EXE%" pip sync --require-hashes --only-binary=:all: --link-mode copy --python "%PYTHON%" requirements.txt
set "SETUP_ERROR=%ERRORLEVEL%"
popd
if not "%SETUP_ERROR%"=="0" goto :setup_error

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
echo FreeProxyAPI: bundled uv is missing or unusable. Re-extract the archive, or set FP_UV to a trusted uv executable.
exit /b 1
:acl_error
echo FreeProxyAPI: could not restrict permissions on "%FP_HOME%". Choose a writable NTFS directory, set SystemRoot and allow the PowerShell ACL script.
exit /b 1
:wheel_error
echo FreeProxyAPI: the wheel is missing next to the launcher. Re-extract the archive.
exit /b 1
:setup_error
echo FreeProxyAPI: setting up the portable environment failed.
exit /b 1
