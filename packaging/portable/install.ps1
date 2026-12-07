<#
.SYNOPSIS
    Copy the portable FreeProxyAPI archive to %LOCALAPPDATA%\FreeProxyAPI.

.DESCRIPTION
    This is a per-user install: it never writes to Program Files and never asks
    for administrator rights.  The application files go to
    %LOCALAPPDATA%\FreeProxyAPI\app and the launchers keep their mutable data
    in %LOCALAPPDATA%\FreeProxyAPI.  Run it from the extracted ZIP.
#>
[CmdletBinding()]
param(
    [string]$Destination = (Join-Path $env:LOCALAPPDATA 'FreeProxyAPI')
)

$ErrorActionPreference = 'Stop'
$Destination = [System.IO.Path]::GetFullPath($Destination)
$source = Split-Path -Parent $MyInvocation.MyCommand.Path
$appDir = Join-Path $Destination 'app'

Write-Host "Installing FreeProxyAPI to $appDir"
New-Item -ItemType Directory -Force -Path $appDir | Out-Null
Copy-Item -Path (Join-Path $source '*') -Destination $appDir -Recurse -Force
[System.IO.File]::WriteAllText(
    (Join-Path $appDir '.fp-home'),
    $Destination + [Environment]::NewLine,
    [System.Text.UTF8Encoding]::new($false)
)

Write-Host ''
Write-Host 'Installed. Next steps:'
Write-Host "  1. Run: $appDir\freeproxy-up.cmd"
Write-Host '  2. Authenticate the web providers with freeproxy-auth.cmd'
Write-Host ''
Write-Host "Mutable files live in $Destination; no administrator rights were used."
