<#
.SYNOPSIS
    Protect the portable data directory and all existing descendants.

.DESCRIPTION
    Existing protected child ACLs are reset to the current user, SYSTEM, and
    Administrators. No files are removed or rewritten. Reparse points are
    rejected so an ACL walk cannot escape FP_HOME.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Path
)

$ErrorActionPreference = 'Stop'
$root = Get-Item -LiteralPath $Path -Force
if (-not $root.PSIsContainer) {
    throw "FP_HOME is not a directory: $Path"
}
if ($root.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
    throw "FP_HOME must not be a symbolic link or junction: $Path"
}

$fullPath = [System.IO.Path]::GetFullPath($root.FullName)
$volumeRoot = [System.IO.Path]::GetPathRoot($fullPath)
$trimChars = [char[]]@('\', '/')
if ($fullPath.TrimEnd($trimChars) -eq $volumeRoot.TrimEnd($trimChars)) {
    throw 'FP_HOME must not be a drive or share root.'
}

$marker = Join-Path $fullPath '.freeproxy-acl-v1'
$ownerSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$allowedSids = @($ownerSid.Value, 'S-1-5-18', 'S-1-5-32-544')
$allowedSidValues = $allowedSids

function Invoke-Icacls {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$Arguments
    )

    & icacls.exe @Arguments | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "icacls failed for $($Arguments[0]) (exit code $LASTEXITCODE)"
    }
}

function Set-PrivateRootAcl {
    # Reset explicit ACEs, remove inherited entries, then grant only the
    # current user and the built-in system administrators.
    Invoke-Icacls @($fullPath, '/reset')
    $userGrant = '*{0}:(OI)(CI)F' -f $ownerSid.Value
    Invoke-Icacls @(
        $fullPath,
        '/inheritance:r',
        '/grant:r',
        $userGrant,
        '*S-1-5-18:(OI)(CI)F',
        '*S-1-5-32-544:(OI)(CI)F'
    )
    Invoke-Icacls @(
        $fullPath,
        '/remove:g',
        '*S-1-1-0',
        '*S-1-5-11',
        '*S-1-5-32-545'
    )
}

function Get-FileSystemAcl {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LiteralPath
    )

    $item = Get-Item -LiteralPath $LiteralPath -Force
    if ($item.PSIsContainer) {
        return [System.IO.Directory]::GetAccessControl($LiteralPath)
    }
    return [System.IO.File]::GetAccessControl($LiteralPath)
}

# A marker is trusted only if it was created by this account and has no
# permissive ACEs. This prevents another writer in a shared FP_HOME from
# planting a marker to bypass the first-run recursive ACL repair.
if (Test-Path -LiteralPath $marker) {
    $markerItem = Get-Item -LiteralPath $marker -Force
    if ($markerItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing reparse-point ACL marker: $marker"
    }
    $markerAcl = Get-FileSystemAcl -LiteralPath $marker
    $markerOwner = $markerAcl.GetOwner(
        [System.Security.Principal.SecurityIdentifier]
    ).Value
    $markerContent = Get-Content -LiteralPath $marker -Raw -ErrorAction Stop
    $markerRulesArePrivate = $true
    $markerRules = $markerAcl.GetAccessRules(
        $true,
        $true,
        [System.Security.Principal.SecurityIdentifier]
    )
    foreach ($rule in $markerRules) {
        $ruleSid = $rule.IdentityReference.Value
        if ($ruleSid -notin $allowedSidValues) {
            $markerRulesArePrivate = $false
            break
        }
    }
    $expectedMarker = "private-acl-v1|$($ownerSid.Value)|$fullPath`n"
    $markerIsTrusted = $markerOwner -eq $ownerSid.Value
    $markerIsTrusted = $markerIsTrusted -and $markerContent -ceq $expectedMarker
    $markerIsTrusted = $markerIsTrusted -and $markerRulesArePrivate
    if ($markerIsTrusted) {
        # Ensure the root itself remains private on every invocation. Existing
        # descendants were normalized before this marker was written.
        Set-PrivateRootAcl
        exit 0
    }
}

$children = @(Get-ChildItem -LiteralPath $fullPath -Force -Recurse -ErrorAction Stop)
$reparsePoints = @(
    $children | Where-Object {
        $_.Attributes -band [System.IO.FileAttributes]::ReparsePoint
    }
)
if ($reparsePoints.Count -gt 0) {
    throw "Refusing to change ACLs below FP_HOME containing reparse points: $($reparsePoints[0].FullName)"
}

Set-PrivateRootAcl
if ($children.Count -gt 0) {
    # Reset child ACLs recursively so even objects with inheritance disabled
    # receive the new private inheritable ACL. This changes permissions only.
    Invoke-Icacls @((Join-Path $fullPath '*'), '/reset', '/T', '/C')
}

[System.IO.File]::WriteAllText(
    $marker,
    "private-acl-v1|$($ownerSid.Value)|$fullPath`n",
    [System.Text.UTF8Encoding]::new($false)
)
