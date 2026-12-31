<#
.SYNOPSIS
    Stop processes running from the desktop data directory and delete it.

.DESCRIPTION
    Only the expected per-user desktop data directory is accepted. The path
    must not traverse reparse points and the tree must not contain reparse
    points. Processes whose executable image lives under the data directory
    (for example the detached gateway) are terminated, then the directory is
    removed with retries.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$DataDir,
    [ValidateRange(1, 2147483647)]
    [int]$StopTimeoutSeconds = 10
)

$ErrorActionPreference = 'Stop'

if (-not ('DeleteAppDataNative' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;
public static class DeleteAppDataNative {
    [StructLayout(LayoutKind.Sequential)]
    struct FILETIME {
        public uint dwLowDateTime;
        public uint dwHighDateTime;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct BY_HANDLE_FILE_INFORMATION {
        public uint FileAttributes;
        public FILETIME CreationTime;
        public FILETIME LastAccessTime;
        public FILETIME LastWriteTime;
        public uint VolumeSerialNumber;
        public uint FileSizeHigh;
        public uint FileSizeLow;
        public uint NumberOfLinks;
        public uint FileIndexHigh;
        public uint FileIndexLow;
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern uint GetLongPathNameW(string lpszShortPath, StringBuilder lpszLongPath, uint cchBuffer);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateFileW(string lpFileName, uint dwDesiredAccess, uint dwShareMode, IntPtr lpSecurityAttributes, uint dwCreationDisposition, uint dwFlagsAndAttributes, IntPtr hTemplateFile);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern uint GetFinalPathNameByHandleW(SafeFileHandle hFile, StringBuilder lpszFilePath, uint cchFilePath, uint dwFlags);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandle(SafeFileHandle hFile, out BY_HANDLE_FILE_INFORMATION lpFileInformation);
    static string Normalize(string value) {
        if (value == null) return null;
        string path = value.Trim();
        if (path.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase)) path = @"\\" + path.Substring(8);
        else if (path.StartsWith(@"\\?\", StringComparison.Ordinal)) path = path.Substring(4);
        try { path = Path.GetFullPath(path); } catch { }
        string root = null;
        try { root = Path.GetPathRoot(path); } catch { }
        if (root != null && path.Length <= root.Length) return root;
        string trimmed = path.TrimEnd(new char[] { '\\', '/' });
        if (root != null && trimmed.Length < root.Length) return root;
        return trimmed.Length == 0 ? path : trimmed;
    }
    static string GetFinalPath(SafeFileHandle h, string label) {
        int capacity = 32768;
        StringBuilder buffer = new StringBuilder(capacity);
        uint length = GetFinalPathNameByHandleW(h, buffer, (uint)capacity, 0);
        if (length == 0) {
            throw new IOException("GetFinalPathNameByHandleW failed for '" + label + "' (Win32 error " + Marshal.GetLastWin32Error() + ").");
        }
        if (length >= (uint)capacity) {
            capacity = (int)length + 1;
            buffer = new StringBuilder(capacity);
            length = GetFinalPathNameByHandleW(h, buffer, (uint)capacity, 0);
            if (length == 0 || length >= (uint)capacity) {
                throw new IOException("GetFinalPathNameByHandleW failed for '" + label + "' (Win32 error " + Marshal.GetLastWin32Error() + ").");
            }
        }
        return Normalize(buffer.ToString(0, (int)length));
    }
    public static string GetRealPathOrNull(string path) {
        SafeFileHandle h = CreateFileW(path, 0x80, 7, IntPtr.Zero, 3, 0x02000000, IntPtr.Zero);
        if (h.IsInvalid) { h.Dispose(); return null; }
        try {
            return GetFinalPath(h, path);
        } catch {
            return null;
        } finally {
            h.Dispose();
        }
    }
    // Returns null only when the directory does not exist; throws on reparse
    // points, non-directories and open/inspect errors.
    public static string GetVerifiedDirectoryRealPath(string path) {
        SafeFileHandle h = CreateFileW(path, 0x80, 7, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero);
        if (h.IsInvalid) {
            int err = Marshal.GetLastWin32Error();
            h.Dispose();
            if (err == 2 || err == 3) return null;
            throw new IOException("Cannot open '" + path + "' (Win32 error " + err + ").");
        }
        try {
            BY_HANDLE_FILE_INFORMATION info;
            if (!GetFileInformationByHandle(h, out info)) {
                throw new IOException("GetFileInformationByHandle failed for '" + path + "' (Win32 error " + Marshal.GetLastWin32Error() + ").");
            }
            if ((info.FileAttributes & 0x400) != 0) {
                throw new IOException("Refusing reparse point (symbolic link or junction): " + path);
            }
            if ((info.FileAttributes & 0x10) == 0) {
                throw new IOException("Expected a directory: " + path);
            }
            return GetFinalPath(h, path);
        } finally {
            h.Dispose();
        }
    }
}
'@
}

function Get-NormalizedPath {
    param([string]$Value)

    if ([string]::IsNullOrWhiteSpace($Value)) {
        return $null
    }
    $text = $Value.Trim()
    if ($text.StartsWith('\\?\UNC\', [System.StringComparison]::OrdinalIgnoreCase)) {
        $text = '\\' + $text.Substring(8)
    } elseif ($text.StartsWith('\\?\', [System.StringComparison]::Ordinal)) {
        $text = $text.Substring(4)
    }
    $full = [System.IO.Path]::GetFullPath($text)
    $root = [System.IO.Path]::GetPathRoot($full)
    $trimChars = [char[]]@('\', '/')
    if (-not [string]::IsNullOrEmpty($root) -and $full.Length -le $root.Length) {
        return $root
    }
    $trimmed = $full.TrimEnd($trimChars)
    if (-not [string]::IsNullOrEmpty($root) -and $trimmed.Length -lt $root.Length) {
        return $root
    }
    return $trimmed
}

function Get-LexicalLongPath {
    param([string]$Value)

    $normalized = Get-NormalizedPath -Value $Value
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
    $length = [DeleteAppDataNative]::GetLongPathNameW(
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
    return Get-NormalizedPath -Value $root
}

function Get-CanonicalPath {
    param([string]$Value)

    $normalized = Get-NormalizedPath -Value $Value
    if ($null -eq $normalized) {
        return $null
    }
    $realPath = [DeleteAppDataNative]::GetRealPathOrNull($normalized)
    if (-not [string]::IsNullOrWhiteSpace($realPath)) {
        return Get-NormalizedPath -Value $realPath
    }
    return Get-LexicalLongPath -Value $normalized
}

function Assert-NoReparseAncestors {
    param([string]$FullPath)

    $current = $FullPath
    while ($true) {
        $item = Get-Item -LiteralPath $current -Force -ErrorAction SilentlyContinue
        if ($null -ne $item -and
            ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
            throw "Refusing to delete data directory through a reparse point (symbolic link or junction): $current"
        }
        $parent = [System.IO.Path]::GetDirectoryName($current)
        if ([string]::IsNullOrEmpty($parent) -or $parent -eq $current) {
            break
        }
        $current = $parent
    }
}

function Assert-NoReparseTree {
    param([string]$RootPath)

    if (-not (Test-Path -LiteralPath $RootPath)) {
        return
    }
    $pending = New-Object System.Collections.Stack
    $pending.Push($RootPath)
    while ($pending.Count -gt 0) {
        $directory = [string]$pending.Pop()
        $item = Get-Item -LiteralPath $directory -Force
        if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            throw "Refusing to delete data directory containing a reparse point (symbolic link or junction): $directory"
        }
        $entries = @(Get-ChildItem -LiteralPath $directory -Force -ErrorAction Stop)
        foreach ($entry in $entries) {
            if ($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                throw "Refusing to delete data directory containing a reparse point (symbolic link or junction): $($entry.FullName)"
            }
            if ($entry.PSIsContainer) {
                $pending.Push($entry.FullName)
            }
        }
    }
}

function Get-ProcessesUnderPath {
    param([string]$Prefix)

    $result = @()
    try {
        $processes = @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop)
    } catch {
        $processes = @(Get-WmiObject -Class Win32_Process -ErrorAction Stop)
    }
    foreach ($process in $processes) {
        $executable = $process.ExecutablePath
        if ([string]::IsNullOrWhiteSpace($executable)) {
            continue
        }
        $canonicalExecutable = Get-CanonicalPath -Value $executable
        if ([string]::IsNullOrWhiteSpace($canonicalExecutable)) {
            $canonicalExecutable = Get-LexicalLongPath -Value $executable
        }
        if ($canonicalExecutable.StartsWith($Prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            $result += [pscustomobject]@{
                ProcessId = [int]$process.ProcessId
                ExecutablePath = [string]$canonicalExecutable
            }
        }
    }
    return $result
}

try {
    $localAppDataValue = [System.Environment]::GetEnvironmentVariable('LOCALAPPDATA')
    if ([string]::IsNullOrWhiteSpace($localAppDataValue)) {
        throw 'LOCALAPPDATA is not set.'
    }
    $localAppData = Get-LexicalLongPath -Value $localAppDataValue
    if ([string]::IsNullOrWhiteSpace($localAppData)) {
        throw 'LOCALAPPDATA path is invalid.'
    }
    $expected = Get-LexicalLongPath -Value (Join-Path $localAppData 'FreeProxyAPI\data')
    $requested = Get-LexicalLongPath -Value $DataDir
    if ([string]::IsNullOrWhiteSpace($requested) -or
        -not [string]::Equals(
            $expected,
            $requested,
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
        throw "Refusing to delete unexpected data directory: $DataDir"
    }
    Assert-NoReparseAncestors -FullPath $requested
    $verifiedReal = [DeleteAppDataNative]::GetVerifiedDirectoryRealPath($requested)
    if ([string]::IsNullOrWhiteSpace($verifiedReal)) {
        exit 0
    }
    $verifiedReal = Get-NormalizedPath -Value $verifiedReal
    $requestedNormalized = Get-NormalizedPath -Value $requested
    if (-not [string]::Equals(
        $requestedNormalized,
        $verifiedReal,
        [System.StringComparison]::OrdinalIgnoreCase
    )) {
        throw ("Refusing to delete data directory through a reparse point, symbolic link, " +
            "junction, or alias: $requested -> $verifiedReal")
    }
    if (-not (Test-Path -LiteralPath $requested)) {
        exit 0
    }
    Assert-NoReparseTree -RootPath $requested

    $prefix = $verifiedReal.TrimEnd([char[]]@('\', '/')) + '\'
    $systemRoot = [System.Environment]::GetEnvironmentVariable('SystemRoot')
    $taskkill = $null
    if (-not [string]::IsNullOrWhiteSpace($systemRoot)) {
        $taskkill = Join-Path $systemRoot 'System32\taskkill.exe'
    }

    # Start the stop timeout only after the first kill attempt so CIM/WMI
    # snapshot latency is not charged against the wait.
    $killDeadline = $null
    while ($true) {
        $processes = @(Get-ProcessesUnderPath -Prefix $prefix)
        if ($processes.Count -eq 0) {
            break
        }
        if ($null -ne $killDeadline -and (Get-Date) -ge $killDeadline) {
            $pids = @($processes | ForEach-Object { $_.ProcessId }) -join ','
            throw "Processes still running from data directory (PIDs $pids)."
        }
        foreach ($process in $processes) {
            if ($null -ne $taskkill -and (Test-Path -LiteralPath $taskkill -PathType Leaf)) {
                & $taskkill /PID $process.ProcessId /T /F 2>$null | Out-Null
            } else {
                try {
                    Stop-Process -Id $process.ProcessId -Force -ErrorAction Stop
                } catch {
                    # Re-checked on the next loop iteration.
                }
            }
        }
        if ($null -eq $killDeadline) {
            $killDeadline = (Get-Date).AddSeconds($StopTimeoutSeconds)
        }
        Start-Sleep -Milliseconds 300
    }

    if (-not (Test-Path -LiteralPath $requested)) {
        exit 0
    }
    $deleteDeadline = (Get-Date).AddSeconds(15)
    $lastError = $null
    while ($true) {
        Assert-NoReparseTree -RootPath $requested
        try {
            Remove-Item -LiteralPath $requested -Recurse -Force -ErrorAction Stop
            $lastError = $null
            break
        } catch {
            $message = $_.Exception.Message
            if ($message -match '(?i)reparse|symbolic link|junction') {
                throw
            }
            $lastError = $message
        }
        if (-not (Test-Path -LiteralPath $requested)) {
            break
        }
        if ((Get-Date) -ge $deleteDeadline) {
            break
        }
        Start-Sleep -Milliseconds 500
    }
    if (Test-Path -LiteralPath $requested) {
        throw "Could not delete data directory after retries: $lastError"
    }
    exit 0
} catch {
    $message = $_.Exception.Message
    Write-Output $message
    [Console]::Error.WriteLine($message)
    exit 1
}
