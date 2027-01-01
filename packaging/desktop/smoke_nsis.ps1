# Run only on a disposable Windows CI runner. Exercises the exact installer
# that will be uploaded, including startup, uninstall and failure paths.
$ErrorActionPreference = 'Stop'
$existing = Join-Path $env:LOCALAPPDATA 'FreeProxyAPI'
if ((Test-Path -LiteralPath (Join-Path $existing 'FreeProxyAPI.exe')) -or
    (Test-Path -LiteralPath (Join-Path $existing 'uninstall.exe')) -or
    (Test-Path -LiteralPath (Join-Path $existing 'data'))) {
    throw "Refusing to smoke-test over an existing FreeProxyAPI installation or data directory."
}

$ErrorActionPreference = 'Stop'
function Assert-True($condition, [string]$message) {
  if (-not $condition) { throw "Assertion failed: $message" }
}
function Get-PageMarker([string]$Path) {
  if (-not (Test-Path -LiteralPath $Path)) { return 'missing' }
  try { return (Get-Content -LiteralPath $Path -Raw -ErrorAction Stop).Trim() } catch { return 'unreadable' }
}
$installers = @(Get-ChildItem src-tauri/target/release/bundle/nsis/*-setup.exe -File)
Assert-True ($installers.Count -eq 1) "exactly one NSIS installer exists"
$installer = $installers[0]
$installDir = Join-Path $env:LOCALAPPDATA 'FreeProxyAPI'
$dataDir = Join-Path $installDir 'data'
$stagedZip = 'src-tauri/runtime/runtime.zip'
$install = Start-Process -FilePath $installer.FullName -ArgumentList '/S' -Wait -PassThru
Assert-True ($install.ExitCode -eq 0) "silent install exit code $($install.ExitCode)"
Assert-True (Test-Path (Join-Path $installDir 'FreeProxyAPI.exe')) "FreeProxyAPI.exe installed under %LOCALAPPDATA%\\FreeProxyAPI"
Assert-True (Test-Path (Join-Path $installDir 'uninstall.exe')) "uninstall.exe installed"
Assert-True (Test-Path (Join-Path $installDir 'restrict-acl.ps1')) "restrict-acl.ps1 resource installed"
$installedZip = Join-Path $installDir 'runtime.zip'
Assert-True (Test-Path $installedZip) "installed runtime.zip"
$expected = (Get-FileHash -Algorithm SHA256 $stagedZip).Hash
$actual = (Get-FileHash -Algorithm SHA256 $installedZip).Hash
Assert-True ($expected -eq $actual) "installed runtime.zip sha256 matches staged ($expected != $actual)"
Write-Host "installed runtime.zip sha256: $actual"
uv run python packaging/desktop/smoke_runtime.py $installedZip --relocate
Assert-True ($LASTEXITCODE -eq 0) "runtime smoke test passed"
Remove-Item Env:FP_HOME -ErrorAction SilentlyContinue
$pageMarker = Join-Path ([System.IO.Path]::GetTempPath()) ("freeproxy-page-" + [guid]::NewGuid().ToString('N') + '.txt')
$env:FREEPROXY_TEST_PAGE_MARKER = $pageMarker
$proc = $null
$relaunch = $null
try {
  $proc = Start-Process -FilePath (Join-Path $installDir 'FreeProxyAPI.exe') -PassThru
  $marker = Join-Path $dataDir '.freeproxy-acl-v2'
  $markerDeadline = (Get-Date).AddSeconds(90)
  $pageState = 'missing'
  while (-not $proc.HasExited -and (Get-Date) -lt $markerDeadline) {
    $pageState = Get-PageMarker $pageMarker
    if ((Test-Path -LiteralPath $marker) -and ($pageState -eq 'launcher')) { break }
    Start-Sleep -Milliseconds 500
  }
  $proc.Refresh()
  $appExited = $proc.HasExited
  $appMarkerMissing = -not (Test-Path -LiteralPath $marker)
  $pageState = Get-PageMarker $pageMarker
  if ($appExited -or $appMarkerMissing -or ($pageState -ne 'launcher')) {
    Write-Host "startup diagnostic: process exited=$appExited"
    Write-Host "startup diagnostic: page marker=$pageState"
    if ($appExited) {
      Write-Host "startup diagnostic: exit code=$($proc.ExitCode)"
    }
    Write-Host "ACL diagnostic: data directory contents:"
    if (Test-Path $dataDir) {
      Get-ChildItem -Force $dataDir | ForEach-Object { Write-Host "ACL: $($_.Name) [$($_.Attributes)]" }
    } else {
      Write-Host "ACL: data directory missing: $dataDir"
    }
    $aclScript = Join-Path $installDir 'restrict-acl.ps1'
    $aclPowerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $aclOutput = & $aclPowerShell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $aclScript -Path $dataDir 2>&1
    $aclExit = $LASTEXITCODE
    Write-Host "ACL manual run exit code: $aclExit"
    foreach ($line in @($aclOutput)) { Write-Host "ACL: $line" }
    if (Test-Path $marker) {
      Write-Host 'ACL marker appeared after manual run'
    } else {
      Write-Host 'ACL marker still missing after manual run'
    }
  }
  Assert-True (-not $appExited) "desktop process exited before launcher was ready (90s)"
  Assert-True (Test-Path $dataDir) "data directory created at $dataDir"
  Assert-True (-not $appMarkerMissing) "ACL marker created by the application in data directory"
  Assert-True ($pageState -eq 'launcher') "launcher page ready within 90s (page marker: $pageState)"
  $titleDeadline = (Get-Date).AddSeconds(15)
  $title = ''
  while ((Get-Date) -lt $titleDeadline) {
    $proc.Refresh()
    $title = $proc.MainWindowTitle
    if ($title -eq 'FreeProxyAPI') { break }
    Start-Sleep -Milliseconds 250
  }
  Assert-True ($title -eq 'FreeProxyAPI') "main window title is FreeProxyAPI (got '$title')"
  $allowedSids = @(
    ([System.Security.Principal.WindowsIdentity]::GetCurrent()).User.Value,
    'S-1-5-18',
    'S-1-5-32-544'
  )
  $aclTargets = @($dataDir, (Join-Path $dataDir '.freeproxy-acl-v2'))
  $runtimeDir = Join-Path $dataDir 'runtime'
  if (Test-Path $runtimeDir) { $aclTargets += $runtimeDir }
  foreach ($target in $aclTargets) {
    $acl = Get-Acl -LiteralPath $target
    $owner = $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    Assert-True ($allowedSids -contains $owner) "ACL owner not allowed on $target ($owner)"
    $rules = $acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])
    foreach ($rule in $rules) {
      $sid = $rule.IdentityReference.Value
      Assert-True ($allowedSids -contains $sid) "unexpected ACL SID $sid on $target"
    }
  }
  Write-Host 'ACL owner and access SIDs verified'
  & taskkill.exe /PID $proc.Id /T /F | Out-Null
  Assert-True ($proc.WaitForExit(15000)) "first launch process exited after taskkill"
  Start-Sleep -Seconds 2
  Remove-Item -LiteralPath $pageMarker -Force -ErrorAction SilentlyContinue
  $relaunch = Start-Process -FilePath (Join-Path $installDir 'FreeProxyAPI.exe') -PassThru
  $relaunchDeadline = (Get-Date).AddSeconds(60)
  $relaunchState = 'missing'
  while (-not $relaunch.HasExited -and (Get-Date) -lt $relaunchDeadline) {
    $relaunchState = Get-PageMarker $pageMarker
    if ($relaunchState -eq 'launcher') { break }
    Start-Sleep -Milliseconds 500
  }
  $relaunchExited = $relaunch.HasExited
  $relaunchState = Get-PageMarker $pageMarker
  Assert-True (-not $relaunchExited) "relaunch process exited before launcher was ready (60s)"
  Assert-True ($relaunchState -eq 'launcher') "relaunch with existing ACL marker reaches launcher within 60s (page marker: $relaunchState)"
  & taskkill.exe /PID $relaunch.Id /T /F | Out-Null
  Assert-True ($relaunch.WaitForExit(15000)) "relaunch process exited after taskkill"
} finally {
  foreach ($started in @($proc, $relaunch)) {
    if ($null -ne $started -and -not $started.HasExited) {
      & taskkill.exe /PID $started.Id /T /F | Out-Null
      $started.WaitForExit(15000) | Out-Null
    }
  }
  Remove-Item -LiteralPath $pageMarker -Force -ErrorAction SilentlyContinue
  Remove-Item Env:FREEPROXY_TEST_PAGE_MARKER -ErrorAction SilentlyContinue
}
$junctionRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("freeproxy-startup-" + [guid]::NewGuid().ToString('N'))
$junctionLink = Join-Path $junctionRoot 'link'
$junctionTarget = Join-Path $junctionRoot 'target'
$negProc = $null
$negMarker = $null
$negExited = $true
try {
  New-Item -ItemType Directory -Force -Path $junctionTarget | Out-Null
  & cmd.exe /c "mklink /J `"$junctionLink`" `"$junctionTarget`"" | Out-Null
  Assert-True ($LASTEXITCODE -eq 0) "junction created for FP_HOME"
  $negMarker = Join-Path ([System.IO.Path]::GetTempPath()) ("freeproxy-page-neg-" + [guid]::NewGuid().ToString('N') + '.txt')
  $env:FREEPROXY_TEST_PAGE_MARKER = $negMarker
  $env:FP_HOME = Join-Path $junctionLink 'data'
  $negProc = Start-Process -FilePath (Join-Path $installDir 'FreeProxyAPI.exe') -PassThru
  $negDeadline = (Get-Date).AddSeconds(60)
  $negPage = 'missing'
  $negTitle = ''
  while (-not $negProc.HasExited -and (Get-Date) -lt $negDeadline) {
    $negPage = Get-PageMarker $negMarker
    $negProc.Refresh()
    $negTitle = $negProc.MainWindowTitle
    if (($negPage -eq 'error') -and ($negTitle -like '*data_dir_link*')) { break }
    Start-Sleep -Milliseconds 500
  }
  $negPage = Get-PageMarker $negMarker
  $negProc.Refresh()
  $negTitle = $negProc.MainWindowTitle
  Assert-True (-not $negProc.HasExited) "junction startup process alive on error page"
  Assert-True ($negPage -eq 'error') "junction startup shows data-dir-error page (page marker: $negPage)"
  Assert-True ($negTitle -like '*data_dir_link*') "junction startup window title names data_dir_link (got '$negTitle')"
  Assert-True (-not (Test-Path -LiteralPath (Join-Path $junctionTarget 'data'))) "junction target data directory was not created"
} finally {
  if ($null -ne $negProc) {
    if (-not $negProc.HasExited) {
      & taskkill.exe /PID $negProc.Id /T /F | Out-Null
    }
    $negExited = $negProc.WaitForExit(15000)
  }
  if (Test-Path -LiteralPath $junctionLink) {
    & cmd.exe /c "rmdir `"$junctionLink`"" | Out-Null
  }
  Remove-Item Env:FP_HOME -ErrorAction SilentlyContinue
  Remove-Item Env:FREEPROXY_TEST_PAGE_MARKER -ErrorAction SilentlyContinue
  if (Test-Path -LiteralPath $junctionRoot) {
    Remove-Item -LiteralPath $junctionRoot -Recurse -Force -ErrorAction SilentlyContinue
  }
  if ($negMarker -and (Test-Path -LiteralPath $negMarker)) {
    Remove-Item -LiteralPath $negMarker -Force -ErrorAction SilentlyContinue
  }
}
Assert-True $negExited "junction startup process exited after taskkill"
$uninstaller = Join-Path $installDir 'uninstall.exe'
# The NSIS outer stub always exits 0; verify removal through state below.
$uninstall = Start-Process -FilePath $uninstaller -ArgumentList '/S' -Wait -PassThru
$deadline = (Get-Date).AddSeconds(60)
while (((Test-Path (Join-Path $installDir 'FreeProxyAPI.exe')) -or (Test-Path $uninstaller)) -and (Get-Date) -lt $deadline) {
  Start-Sleep -Milliseconds 500
}
Assert-True (-not (Test-Path (Join-Path $installDir 'FreeProxyAPI.exe'))) "FreeProxyAPI.exe removed after uninstall"
Assert-True (Test-Path $dataDir) "data directory preserved after uninstall"
$sentinel = Join-Path $installDir 'portable-sentinel.txt'
Set-Content -Path $sentinel -Value 'portable-data'
Assert-True (Test-Path $sentinel) "portable sentinel created"

$ErrorActionPreference = 'Stop'
function Assert-True($condition, [string]$message) {
  if (-not $condition) { throw "Assertion failed: $message" }
}
$installer = Get-ChildItem src-tauri/target/release/bundle/nsis/*-setup.exe -File | Select-Object -First 1
Assert-True ($null -ne $installer) "installer exists"
$installDir = Join-Path $env:LOCALAPPDATA 'FreeProxyAPI'
$dataDir = Join-Path $installDir 'data'
$fakeProcess = $null
try {
  $install = Start-Process -FilePath $installer.FullName -ArgumentList '/S' -Wait -PassThru
  Assert-True ($install.ExitCode -eq 0) "reinstall exit code $($install.ExitCode)"
  Assert-True (Test-Path (Join-Path $installDir 'FreeProxyAPI.exe')) "FreeProxyAPI.exe reinstalled"
  Assert-True (Test-Path (Join-Path $installDir 'delete-app-data.ps1')) "delete-app-data.ps1 resource installed"
  New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
  Set-Content -Path (Join-Path $dataDir 'delete-me.txt') -Value 'data'
  $fakeDir = Join-Path $dataDir 'runtime\python'
  New-Item -ItemType Directory -Force -Path $fakeDir | Out-Null
  $fakeExe = Join-Path $fakeDir 'fake-gateway.exe'
  Copy-Item (Join-Path $env:SystemRoot 'System32\ping.exe') $fakeExe -Force
  $fakeProcess = Start-Process -FilePath $fakeExe -ArgumentList '-n', '60', '127.0.0.1' -PassThru -WindowStyle Hidden
  Start-Sleep -Milliseconds 700
  Assert-True (-not $fakeProcess.HasExited) "fake process running from data directory"
  $uninstaller = Join-Path $installDir 'uninstall.exe'
  # The NSIS outer stub always exits 0; the polling loop and state asserts below verify removal.
  $uninstall = Start-Process -FilePath $uninstaller -ArgumentList '/S', '/DELETEAPPDATA' -Wait -PassThru
  $deadline = (Get-Date).AddSeconds(60)
  while (((Test-Path (Join-Path $installDir 'FreeProxyAPI.exe')) -or (Test-Path $uninstaller) -or (Test-Path $dataDir)) -and (Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 500
  }
  Assert-True ($null -eq (Get-Process -Id $fakeProcess.Id -ErrorAction SilentlyContinue)) "fake process stopped by delete-data helper"
  Assert-True (-not (Test-Path (Join-Path $installDir 'FreeProxyAPI.exe'))) "FreeProxyAPI.exe removed after delete-data uninstall"
  Assert-True (-not (Test-Path $dataDir)) "data directory removed by /DELETEAPPDATA"
  Assert-True (Test-Path $installDir) "parent install directory kept for portable data"
  Assert-True (Test-Path (Join-Path $installDir 'portable-sentinel.txt')) "portable sentinel preserved by /DELETEAPPDATA"
} finally {
  if ($null -ne $fakeProcess -and $null -ne (Get-Process -Id $fakeProcess.Id -ErrorAction SilentlyContinue)) {
    & taskkill.exe /PID $fakeProcess.Id /T /F | Out-Null
  }
  if (Test-Path -LiteralPath $dataDir) {
    Remove-Item -LiteralPath $dataDir -Recurse -Force -ErrorAction SilentlyContinue
  }
}

$ErrorActionPreference = 'Stop'
function Assert-True($condition, [string]$message) {
  if (-not $condition) { throw "Assertion failed: $message" }
}
$installer = Get-ChildItem src-tauri/target/release/bundle/nsis/*-setup.exe -File | Select-Object -First 1
Assert-True ($null -ne $installer) "installer exists"
$installDir = Join-Path $env:LOCALAPPDATA 'FreeProxyAPI'
$dataDir = Join-Path $installDir 'data'
$junction = Join-Path $dataDir 'link'
$tempRoot = [System.IO.Path]::GetTempPath()
$copyDir = Join-Path $tempRoot ("freeproxy-uninstall-" + [guid]::NewGuid().ToString('N'))
$targetDir = Join-Path $tempRoot ("freeproxy-junction-" + [guid]::NewGuid().ToString('N'))
try {
  $install = Start-Process -FilePath $installer.FullName -ArgumentList '/S' -Wait -PassThru
  Assert-True ($install.ExitCode -eq 0) "install exit code $($install.ExitCode)"
  Assert-True (Test-Path (Join-Path $installDir 'FreeProxyAPI.exe')) "FreeProxyAPI.exe installed"
  New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
  New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
  Set-Content -Path (Join-Path $targetDir 'outside.txt') -Value 'outside'
  Set-Content -Path (Join-Path $dataDir 'keep.txt') -Value 'keep'
  & cmd.exe /c "mklink /J `"$junction`" `"$targetDir`"" | Out-Null
  Assert-True ($LASTEXITCODE -eq 0) "junction created inside data directory"
  New-Item -ItemType Directory -Force -Path $copyDir | Out-Null
  $uninstallerCopy = Join-Path $copyDir 'uninstall.exe'
  Copy-Item (Join-Path $installDir 'uninstall.exe') $uninstallerCopy -Force
  # NSIS expects _?= last and unquoted; it takes the rest of the command line as the install dir.
  $failed = Start-Process -FilePath $uninstallerCopy -ArgumentList "/S /DELETEAPPDATA _?=$installDir" -Wait -PassThru
  Assert-True ($failed.ExitCode -eq 2) "delete-data failure exit code $($failed.ExitCode)"
  Assert-True (Test-Path (Join-Path $installDir 'FreeProxyAPI.exe')) "FreeProxyAPI.exe kept after failed delete-data uninstall"
  Assert-True (Test-Path (Join-Path $dataDir 'keep.txt')) "data kept after failed delete-data uninstall"
  Assert-True (Test-Path (Join-Path $targetDir 'outside.txt')) "junction target kept after failed delete-data uninstall"
  & cmd.exe /c "rmdir `"$junction`"" | Out-Null
  Assert-True ($LASTEXITCODE -eq 0) "junction removed"
  $retry = Start-Process -FilePath $uninstallerCopy -ArgumentList "/S /DELETEAPPDATA _?=$installDir" -Wait -PassThru
  Assert-True ($retry.ExitCode -eq 0) "delete-data uninstall copy exit code $($retry.ExitCode)"
  $deadline = (Get-Date).AddSeconds(60)
  while (((Test-Path (Join-Path $installDir 'FreeProxyAPI.exe')) -or (Test-Path $dataDir)) -and (Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 500
  }
  Assert-True (-not (Test-Path (Join-Path $installDir 'FreeProxyAPI.exe'))) "FreeProxyAPI.exe removed after delete-data uninstall"
  Assert-True (-not (Test-Path $dataDir)) "data directory removed by /DELETEAPPDATA"
} finally {
  if (Test-Path -LiteralPath $junction) {
    & cmd.exe /c "rmdir `"$junction`"" | Out-Null
  }
  if ((Test-Path -LiteralPath $dataDir) -and -not (Test-Path -LiteralPath $junction)) {
    Remove-Item -LiteralPath $dataDir -Recurse -Force -ErrorAction SilentlyContinue
  }
  if (Test-Path -LiteralPath $copyDir) {
    Remove-Item -LiteralPath $copyDir -Recurse -Force -ErrorAction SilentlyContinue
  }
  if (Test-Path -LiteralPath $targetDir) {
    Remove-Item -LiteralPath $targetDir -Recurse -Force -ErrorAction SilentlyContinue
  }
}
