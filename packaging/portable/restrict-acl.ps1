<#
.SYNOPSIS
    Protect the portable data directory and all existing descendants.

.DESCRIPTION
    Existing protected child ACLs are reset to the current user, SYSTEM, and
    Administrators. No files are removed or rewritten. Reparse points anywhere
    in the data path or below it are rejected so an ACL walk cannot escape
    FP_HOME. Owners outside the current user, SYSTEM and Administrators are
    repaired to the current user or rejected. Root and child DACLs are updated
    atomically in memory through .NET and then persisted once.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Path
)

$ErrorActionPreference = 'Stop'

if (-not ('FreeproxyLongPathNative' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class FreeproxyLongPathNative {
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern uint GetLongPathNameW(string lpszShortPath, StringBuilder lpszLongPath, uint cchBuffer);
}
'@
}

function Test-PrivateOwnerSid {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Sid
    )

    $current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    return ($Sid -eq $current) -or ($Sid -in @('S-1-5-18', 'S-1-5-32-544'))
}

function Test-MarkerOwnerAllowed {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Sid
    )

    return Test-PrivateOwnerSid -Sid $Sid
}

function Get-NormalizedFullPath {
    param([string]$Value)

    if ([string]::IsNullOrWhiteSpace($Value)) {
        return $null
    }
    $full = [System.IO.Path]::GetFullPath($Value)
    $root = [System.IO.Path]::GetPathRoot($full)
    if ([string]::IsNullOrEmpty($root)) {
        return $full.TrimEnd([char[]]@('\', '/'))
    }
    if ($full.Length -le $root.Length) {
        return $root
    }
    $trimmed = $full.TrimEnd([char[]]@('\', '/'))
    if ($trimmed.Length -lt $root.Length) {
        return $root
    }
    return $trimmed
}

function Get-CanonicalLongPath {
    param([string]$Value)

    $normalized = Get-NormalizedFullPath -Value $Value
    if ($null -eq $normalized) {
        return $null
    }
    $existing = $normalized
    $suffix = New-Object System.Collections.ArrayList
    while ($null -eq (Get-Item -LiteralPath $existing -Force -ErrorAction SilentlyContinue)) {
        $parent = [System.IO.Path]::GetDirectoryName($existing)
        if ([string]::IsNullOrEmpty($parent) -or $parent -eq $existing) {
            break
        }
        $leaf = [System.IO.Path]::GetFileName($existing)
        if ([string]::IsNullOrEmpty($leaf)) {
            break
        }
        $suffix.Insert(0, $leaf) | Out-Null
        $existing = $parent
    }
    $root = $existing
    $buffer = New-Object System.Text.StringBuilder 32768
    $length = [FreeproxyLongPathNative]::GetLongPathNameW(
        $existing,
        $buffer,
        [uint32]$buffer.Capacity
    )
    if ($length -gt 0 -and $length -lt $buffer.Capacity) {
        $candidate = $buffer.ToString(0, [int]$length)
        if (-not [string]::IsNullOrWhiteSpace($candidate)) {
            $root = $candidate
        }
    }
    foreach ($part in $suffix) {
        $root = Join-Path $root $part
    }
    return Get-NormalizedFullPath -Value $root
}

function Test-SameOrAncestorPath {
    param(
        [string]$Candidate,
        [string]$Protected
    )

    $c = Get-NormalizedFullPath -Value $Candidate
    $p = Get-NormalizedFullPath -Value $Protected
    if ($null -eq $c -or $null -eq $p) {
        return $false
    }
    if ([string]::Equals($c, $p, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    $separator = [System.IO.Path]::DirectorySeparatorChar
    $prefix = $c
    if (-not $prefix.EndsWith($separator)) {
        $prefix = $prefix + $separator
    }
    if ($p.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    $alternate = if ($separator -eq '\') { '/' } else { '\' }
    $altPrefix = $c.TrimEnd([char[]]@('\', '/')) + $alternate
    return $p.StartsWith($altPrefix, [System.StringComparison]::OrdinalIgnoreCase)
}

function Test-DangerousRootPath {
    param(
        [string]$Candidate,
        [string[]]$ProtectedPaths
    )

    if ([string]::IsNullOrWhiteSpace($Candidate)) {
        return $true
    }
    foreach ($protected in @($ProtectedPaths)) {
        if ([string]::IsNullOrWhiteSpace($protected)) {
            continue
        }
        if (Test-SameOrAncestorPath -Candidate $Candidate -Protected $protected) {
            return $true
        }
    }
    return $false
}

function Get-MarkerContent {
    param(
        [Parameter(Mandatory = $true)]
        [string]$OwnerSidValue,
        [Parameter(Mandatory = $true)]
        [string]$FullPath
    )

    return "private-acl-v2|$OwnerSidValue|$FullPath`n"
}

function Read-PrivateMarkerText {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LiteralPath
    )

    return [System.IO.File]::ReadAllText(
        $LiteralPath,
        [System.Text.UTF8Encoding]::new($false)
    )
}

function New-PrivateRootSecurity {
    param(
        [Parameter(Mandatory = $true)]
        [System.Security.Principal.SecurityIdentifier]$OwnerSid
    )

    $currentUserSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $security = New-Object System.Security.AccessControl.DirectorySecurity
    $security.SetOwner($OwnerSid)
    $security.SetAccessRuleProtection($true, $false)
    $inherit = [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor
        [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
    $propagation = [System.Security.AccessControl.PropagationFlags]::None
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    $full = [System.Security.AccessControl.FileSystemRights]::FullControl
    foreach ($sid in @(
        $currentUserSid,
        [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18'),
        [System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
    )) {
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            $sid,
            $full,
            $inherit,
            $propagation,
            $allow
        )
        $security.AddAccessRule($rule)
    }
    $currentRuleFound = $false
    $rules = $security.GetAccessRules(
        $true,
        $true,
        [System.Security.Principal.SecurityIdentifier]
    )
    foreach ($rule in $rules) {
        $sid = $rule.IdentityReference.Value
        if (-not (Test-PrivateOwnerSid -Sid $sid)) {
            throw "Unexpected SID $sid in the private root DACL."
        }
        if ($rule.AccessControlType -ne $allow) {
            throw 'The private root DACL must contain allow rules only.'
        }
        if ($sid -eq $currentUserSid.Value -and $rule.FileSystemRights -eq $full) {
            $currentRuleFound = $true
        }
    }
    if (-not $currentRuleFound) {
        throw 'The private root DACL is missing current user FullControl.'
    }
    return $security
}

# Allow dot-sourcing in tests without touching the filesystem.
if ($MyInvocation.InvocationName -eq '.') {
    return
}

$root = Get-Item -LiteralPath $Path -Force
if (-not $root.PSIsContainer) {
    throw "FP_HOME is not a directory: $Path"
}
if ($root.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
    throw "FP_HOME must not be a symbolic link or junction: $Path"
}

$fullPath = Get-CanonicalLongPath -Value $root.FullName
if ([string]::IsNullOrWhiteSpace($fullPath)) {
    throw "Cannot resolve the canonical path for FP_HOME: $Path"
}
$volumeRoot = [System.IO.Path]::GetPathRoot($fullPath)
$trimChars = [char[]]@('\', '/')
if ($fullPath.TrimEnd($trimChars) -eq $volumeRoot.TrimEnd($trimChars)) {
    throw 'FP_HOME must not be a drive or share root.'
}

$protectedPaths = @()
foreach ($envName in @('USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'TEMP', 'TMP')) {
    $value = [System.Environment]::GetEnvironmentVariable($envName)
    if (-not [string]::IsNullOrWhiteSpace($value)) {
        $canonical = Get-CanonicalLongPath -Value $value
        if (-not [string]::IsNullOrWhiteSpace($canonical)) {
            $protectedPaths += $canonical
        } else {
            $protectedPaths += $value
        }
    }
}
if (Test-DangerousRootPath -Candidate $fullPath -ProtectedPaths $protectedPaths) {
    throw "Refusing to change ACLs on a profile/app-data directory or its ancestor: $fullPath"
}

$systemRoot = $env:SystemRoot
if ([string]::IsNullOrWhiteSpace($systemRoot)) {
    throw 'SystemRoot is not set; refusing to run icacls without an absolute path.'
}
$icaclsPath = Join-Path $systemRoot 'System32\icacls.exe'
if (-not (Test-Path -LiteralPath $icaclsPath -PathType Leaf)) {
    throw "icacls.exe was not found at $icaclsPath"
}

$marker = Join-Path $fullPath '.freeproxy-acl-v2'
$ownerSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$allowedSidValues = @($ownerSid.Value, 'S-1-5-18', 'S-1-5-32-544')

function Assert-NoReparsePointsInPath {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LiteralPath
    )

    $current = [System.IO.Path]::GetFullPath($LiteralPath)
    while ($true) {
        $item = Get-Item -LiteralPath $current -Force
        if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            throw "Refusing path containing a symbolic link or junction: $current"
        }
        $parent = [System.IO.Path]::GetDirectoryName($current)
        if ([string]::IsNullOrEmpty($parent) -or $parent -eq $current) {
            break
        }
        $current = $parent
    }
}

Assert-NoReparsePointsInPath -LiteralPath $fullPath

function Invoke-Icacls {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$Arguments
    )

    if (-not (Test-Path -LiteralPath $icaclsPath -PathType Leaf)) {
        throw "icacls.exe is missing: $icaclsPath"
    }
    & $icaclsPath @Arguments | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "icacls failed for $($Arguments[0]) (exit code $LASTEXITCODE)"
    }
}

function Get-FileSystemAcl {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LiteralPath
    )

    $item = Get-Item -LiteralPath $LiteralPath -Force
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing reparse-point ACL target: $LiteralPath"
    }
    if ($item.PSIsContainer) {
        return [System.IO.Directory]::GetAccessControl($LiteralPath)
    }
    return [System.IO.File]::GetAccessControl($LiteralPath)
}

function Get-OwnerSidValue {
    param(
        [Parameter(Mandatory = $true)]
        [System.Security.AccessControl.FileSystemSecurity]$Acl
    )

    return $Acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
}

function Assert-PrivateOwner {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LiteralPath,
        [Parameter(Mandatory = $true)]
        [System.Security.AccessControl.FileSystemSecurity]$Acl
    )

    $owner = Get-OwnerSidValue -Acl $Acl
    if (-not (Test-PrivateOwnerSid -Sid $owner)) {
        throw "Owner SID $owner of $LiteralPath is not allowed (expected current user, SYSTEM or Administrators)."
    }
}

function Repair-PrivateOwner {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LiteralPath
    )

    $acl = Get-FileSystemAcl -LiteralPath $LiteralPath
    $owner = Get-OwnerSidValue -Acl $acl
    if (Test-PrivateOwnerSid -Sid $owner) {
        return
    }
    Invoke-Icacls @($LiteralPath, '/setowner', "*$($ownerSid.Value)")
    $updated = Get-FileSystemAcl -LiteralPath $LiteralPath
    $newOwner = Get-OwnerSidValue -Acl $updated
    if (-not (Test-PrivateOwnerSid -Sid $newOwner)) {
        throw "Could not repair owner of ${LiteralPath}: owner SID $newOwner is not allowed."
    }
}

function Assert-PrivateAcl {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LiteralPath
    )

    $acl = Get-FileSystemAcl -LiteralPath $LiteralPath
    Assert-PrivateOwner -LiteralPath $LiteralPath -Acl $acl
    $rules = $acl.GetAccessRules(
        $true,
        $true,
        [System.Security.Principal.SecurityIdentifier]
    )
    foreach ($rule in $rules) {
        $ruleSid = $rule.IdentityReference.Value
        if ($ruleSid -notin $allowedSidValues) {
            throw "Unexpected ACL SID $ruleSid on $LiteralPath."
        }
    }
}

function Set-PrivateRootAcl {
    Repair-PrivateOwner -LiteralPath $fullPath
    $existing = Get-FileSystemAcl -LiteralPath $fullPath
    Assert-PrivateOwner -LiteralPath $fullPath -Acl $existing
    $owner = $existing.GetOwner([System.Security.Principal.SecurityIdentifier])
    $security = New-PrivateRootSecurity -OwnerSid $owner
    # Persist once: the old DACL stays intact if building or applying fails.
    [System.IO.Directory]::SetAccessControl($fullPath, $security)
    Assert-PrivateAcl -LiteralPath $fullPath
}

function Set-InheritedPrivateAcl {
    param(
        [Parameter(Mandatory = $true)]
        [string]$LiteralPath
    )

    $item = Get-Item -LiteralPath $LiteralPath -Force
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing reparse-point ACL target: $LiteralPath"
    }
    $isDirectory = $item.PSIsContainer
    $acl = if ($isDirectory) {
        [System.IO.Directory]::GetAccessControl($LiteralPath)
    } else {
        [System.IO.File]::GetAccessControl($LiteralPath)
    }
    $owner = Get-OwnerSidValue -Acl $acl
    if (-not (Test-PrivateOwnerSid -Sid $owner)) {
        Repair-PrivateOwner -LiteralPath $LiteralPath
        $acl = if ($isDirectory) {
            [System.IO.Directory]::GetAccessControl($LiteralPath)
        } else {
            [System.IO.File]::GetAccessControl($LiteralPath)
        }
    }
    Assert-PrivateOwner -LiteralPath $LiteralPath -Acl $acl
    # Enable inheritance and drop explicit rules in memory, then persist once.
    $acl.SetAccessRuleProtection($false, $false)
    $explicitRules = @(
        $acl.GetAccessRules($true, $false, [System.Security.Principal.SecurityIdentifier])
    )
    foreach ($rule in $explicitRules) {
        $acl.RemoveAccessRuleSpecific($rule)
    }
    if ($isDirectory) {
        [System.IO.Directory]::SetAccessControl($LiteralPath, $acl)
    } else {
        [System.IO.File]::SetAccessControl($LiteralPath, $acl)
    }
    Assert-PrivateAcl -LiteralPath $LiteralPath
}

function Remove-LegacyMarker {
    $legacyMarker = Join-Path $fullPath '.freeproxy-acl-v1'
    if (Test-Path -LiteralPath $legacyMarker) {
        $legacyItem = Get-Item -LiteralPath $legacyMarker -Force
        if (-not $legacyItem.PSIsContainer -and
            -not ($legacyItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
            Remove-Item -LiteralPath $legacyMarker -Force -ErrorAction Stop
        }
    }
}

# A marker is trusted only when its owner is the current user, SYSTEM or
# Administrators, its content binds the current user SID, and it has no
# permissive ACEs. This prevents another writer in a shared FP_HOME from
# planting a marker to bypass the first-run recursive ACL repair.
if (Test-Path -LiteralPath $marker) {
    $markerItem = Get-Item -LiteralPath $marker -Force
    if ($markerItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing reparse-point ACL marker: $marker"
    }
    if ($markerItem.PSIsContainer) {
        throw "ACL marker is not a file: $marker"
    }
    $markerAcl = Get-FileSystemAcl -LiteralPath $marker
    $markerOwner = Get-OwnerSidValue -Acl $markerAcl
    $markerContent = Read-PrivateMarkerText -LiteralPath $marker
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
    $expectedMarker = Get-MarkerContent -OwnerSidValue $ownerSid.Value -FullPath $fullPath
    $markerIsTrusted = (Test-MarkerOwnerAllowed -Sid $markerOwner) -and $markerRulesArePrivate
    $markerIsTrusted = $markerIsTrusted -and ($markerContent -ceq $expectedMarker)
    if ($markerIsTrusted) {
        # Ensure the root and marker stay private on every invocation. Existing
        # descendants were normalized before this marker was written.
        Set-PrivateRootAcl
        Assert-PrivateAcl -LiteralPath $marker
        Remove-LegacyMarker
        exit 0
    }
}

Set-PrivateRootAcl

$pending = New-Object System.Collections.Stack
$pending.Push($fullPath)
while ($pending.Count -gt 0) {
    $directoryPath = [string]$pending.Pop()
    $directoryItem = Get-Item -LiteralPath $directoryPath -Force
    if ($directoryItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to change ACLs below FP_HOME containing reparse points: $directoryPath"
    }
    $entries = @(Get-ChildItem -LiteralPath $directoryItem.FullName -Force -ErrorAction Stop)
    foreach ($entry in $entries) {
        if ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            throw "Refusing to change ACLs below FP_HOME containing reparse points: $($entry.FullName)"
        }
        $entryItem = Get-Item -LiteralPath $entry.FullName -Force
        if ($entryItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            throw "Refusing to change ACLs below FP_HOME containing reparse points: $($entry.FullName)"
        }
        $entryPath = Get-CanonicalLongPath -Value $entryItem.FullName
        if ([string]::IsNullOrWhiteSpace($entryPath)) {
            throw "Cannot resolve the canonical child path below FP_HOME: $($entry.FullName)"
        }
        Set-InheritedPrivateAcl -LiteralPath $entryPath
        if ($entryItem.PSIsContainer) {
            $pending.Push($entryPath)
        }
    }
}

if (Test-Path -LiteralPath $marker) {
    $markerItem = Get-Item -LiteralPath $marker -Force
    if ($markerItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "Refusing reparse-point ACL marker: $marker"
    }
    if ($markerItem.PSIsContainer) {
        throw "ACL marker is not a file: $marker"
    }
    $markerOwner = Get-OwnerSidValue -Acl (Get-FileSystemAcl -LiteralPath $marker)
    if (-not (Test-MarkerOwnerAllowed -Sid $markerOwner)) {
        Remove-Item -LiteralPath $marker -Force
    }
}
[System.IO.File]::WriteAllText(
    $marker,
    (Get-MarkerContent -OwnerSidValue $ownerSid.Value -FullPath $fullPath),
    [System.Text.UTF8Encoding]::new($false)
)
Set-InheritedPrivateAcl -LiteralPath $marker
$markerAcl = Get-FileSystemAcl -LiteralPath $marker
$markerOwner = Get-OwnerSidValue -Acl $markerAcl
if (-not (Test-MarkerOwnerAllowed -Sid $markerOwner)) {
    throw "ACL marker owner is not allowed: $markerOwner"
}
Assert-PrivateAcl -LiteralPath $marker

Remove-LegacyMarker
