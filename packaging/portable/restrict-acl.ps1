<#
.SYNOPSIS
    Protect the portable data directory and all existing descendants.

.DESCRIPTION
    Existing protected child ACLs are reset to the current user, SYSTEM, and
    Administrators. Pre-existing hard links are checked and handled: hard-linked
    ACL marker entries are unlinked and the v2 marker is recreated, hard-linked
    regular files strictly inside venv/ or uv-cache/ are replaced by independent
    copies with the original attributes and timestamps while the shared object
    and outside links stay untouched, and all other hard-linked files fail
    closed. Unreadable or
    unopenable children fail closed before any root ACL write; concurrent
    replacement during a run is outside this script's guarantee. Regular data
    files are copied, never rewritten in place.
    Reparse points anywhere in the data path or below it are rejected so an ACL
    walk cannot escape FP_HOME. Owners outside the current user, SYSTEM and
    Administrators are repaired to the current user or rejected. Every
    invocation repairs the root and all existing descendants through verified
    file handles; the v2 marker records the script/path fingerprint and is
    rewritten on every run.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Path
)

$ErrorActionPreference = 'Stop'

if (-not ('FreeproxyFsNative' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using Microsoft.Win32.SafeHandles;

public sealed class FreeproxyWin32Exception : IOException
{
    public int Win32Error { get; private set; }

    public FreeproxyWin32Exception(string message, int win32Error) : base(message)
    {
        Win32Error = win32Error;
    }
}

public sealed class FreeproxyTempFile
{
    public FreeproxyVerifiedHandle Handle;
    public string Name;
    public string Path;
    public bool Created;
}

public sealed class FreeproxyVerifiedHandle : IDisposable
{
    private SafeFileHandle handle;

    public string FinalPath { get; private set; }
    public bool IsDirectory { get; private set; }
    public uint FileAttributes { get; private set; }
    public uint VolumeSerialNumber { get; private set; }
    public uint FileIndexHigh { get; private set; }
    public uint FileIndexLow { get; private set; }
    public uint NumberOfLinks { get; private set; }
    public long CreationTime { get; private set; }
    public long LastAccessTime { get; private set; }
    public long LastWriteTime { get; private set; }

    private FreeproxyVerifiedHandle(
        SafeFileHandle h,
        string finalPath,
        bool isDirectory,
        uint fileAttributes,
        uint volumeSerialNumber,
        uint fileIndexHigh,
        uint fileIndexLow,
        uint numberOfLinks,
        long creationTime,
        long lastAccessTime,
        long lastWriteTime
    )
    {
        handle = h;
        FinalPath = finalPath;
        IsDirectory = isDirectory;
        FileAttributes = fileAttributes;
        VolumeSerialNumber = volumeSerialNumber;
        FileIndexHigh = fileIndexHigh;
        FileIndexLow = fileIndexLow;
        NumberOfLinks = numberOfLinks;
        CreationTime = creationTime;
        LastAccessTime = lastAccessTime;
        LastWriteTime = lastWriteTime;
    }

    public void Dispose()
    {
        if (handle != null)
        {
            handle.Dispose();
            handle = null;
        }
    }

    public byte[] ReadSecurityDescriptor()
    {
        IntPtr owner;
        IntPtr group;
        IntPtr dacl;
        IntPtr sacl;
        IntPtr sd;
        uint flags = FreeproxyFsNative.OWNER_SECURITY_INFORMATION |
            FreeproxyFsNative.GROUP_SECURITY_INFORMATION |
            FreeproxyFsNative.DACL_SECURITY_INFORMATION;
        uint err = FreeproxyFsNative.GetSecurityInfo(
            handle,
            FreeproxyFsNative.SE_FILE_OBJECT,
            flags,
            out owner,
            out group,
            out dacl,
            out sacl,
            out sd
        );
        if (err != 0)
        {
            throw new IOException("GetSecurityInfo failed (Win32 error " + err + ").");
        }
        try
        {
            uint length = FreeproxyFsNative.GetSecurityDescriptorLength(sd);
            byte[] bytes = new byte[length];
            Marshal.Copy(sd, bytes, 0, (int)length);
            return bytes;
        }
        finally
        {
            FreeproxyFsNative.LocalFree(sd);
        }
    }

    public void WriteSecurityDescriptor(byte[] descriptor, bool includeOwner)
    {
        if (descriptor == null || descriptor.Length == 0)
        {
            throw new IOException("Empty security descriptor.");
        }
        GCHandle pin = GCHandle.Alloc(descriptor, GCHandleType.Pinned);
        IntPtr emptyAcl = IntPtr.Zero;
        try
        {
            IntPtr sd = pin.AddrOfPinnedObject();
            ushort control;
            uint revision;
            if (!FreeproxyFsNative.GetSecurityDescriptorControl(sd, out control, out revision))
            {
                int err = Marshal.GetLastWin32Error();
                throw new IOException("GetSecurityDescriptorControl failed (Win32 error " + err + ").");
            }
            uint info = FreeproxyFsNative.DACL_SECURITY_INFORMATION;
            if ((control & FreeproxyFsNative.SE_DACL_PROTECTED) != 0)
            {
                info |= FreeproxyFsNative.PROTECTED_DACL_SECURITY_INFORMATION;
            }
            else
            {
                info |= FreeproxyFsNative.UNPROTECTED_DACL_SECURITY_INFORMATION;
            }
            IntPtr pOwner = IntPtr.Zero;
            if (includeOwner)
            {
                bool ownerDefaulted;
                if (!FreeproxyFsNative.GetSecurityDescriptorOwner(sd, out pOwner, out ownerDefaulted) ||
                    pOwner == IntPtr.Zero)
                {
                    int err = Marshal.GetLastWin32Error();
                    throw new IOException("GetSecurityDescriptorOwner failed (Win32 error " + err + ").");
                }
                info |= FreeproxyFsNative.OWNER_SECURITY_INFORMATION;
            }
            bool daclPresent;
            IntPtr pDacl;
            bool daclDefaulted;
            if (!FreeproxyFsNative.GetSecurityDescriptorDacl(
                sd,
                out daclPresent,
                out pDacl,
                out daclDefaulted
            ))
            {
                int err = Marshal.GetLastWin32Error();
                throw new IOException("GetSecurityDescriptorDacl failed (Win32 error " + err + ").");
            }
            if (!daclPresent || pDacl == IntPtr.Zero)
            {
                const int emptyAclSize = 16;
                emptyAcl = Marshal.AllocHGlobal(emptyAclSize);
                if (!FreeproxyFsNative.InitializeAcl(emptyAcl, (uint)emptyAclSize, 2))
                {
                    int err = Marshal.GetLastWin32Error();
                    throw new IOException("InitializeAcl failed (Win32 error " + err + ").");
                }
                pDacl = emptyAcl;
            }
            uint setError = FreeproxyFsNative.SetSecurityInfo(
                handle,
                FreeproxyFsNative.SE_FILE_OBJECT,
                info,
                pOwner,
                IntPtr.Zero,
                pDacl,
                IntPtr.Zero
            );
            if (setError != 0)
            {
                throw new IOException("SetSecurityInfo failed (Win32 error " + setError + ").");
            }
        }
        finally
        {
            if (emptyAcl != IntPtr.Zero)
            {
                Marshal.FreeHGlobal(emptyAcl);
            }
            pin.Free();
        }
    }

    public void WriteOwner(string sid)
    {
        IntPtr pSid;
        if (!FreeproxyFsNative.ConvertStringSidToSidW(sid, out pSid))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException("ConvertStringSidToSidW failed (Win32 error " + err + ").");
        }
        try
        {
            uint setError = FreeproxyFsNative.SetSecurityInfo(
                handle,
                FreeproxyFsNative.SE_FILE_OBJECT,
                FreeproxyFsNative.OWNER_SECURITY_INFORMATION,
                pSid,
                IntPtr.Zero,
                IntPtr.Zero,
                IntPtr.Zero
            );
            if (setError != 0)
            {
                throw new IOException("SetSecurityInfo owner failed (Win32 error " + setError + ").");
            }
        }
        finally
        {
            FreeproxyFsNative.LocalFree(pSid);
        }
    }

    public byte[] ReadAllBytes()
    {
        long position;
        if (!FreeproxyFsNative.SetFilePointerEx(handle, 0L, out position, 0))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException("SetFilePointerEx failed (Win32 error " + err + ").");
        }
        MemoryStream memory = new MemoryStream();
        byte[] buffer = new byte[4096];
        while (true)
        {
            uint read;
            if (!FreeproxyFsNative.ReadFile(handle, buffer, (uint)buffer.Length, out read, IntPtr.Zero))
            {
                int err = Marshal.GetLastWin32Error();
                throw new IOException("ReadFile failed (Win32 error " + err + ").");
            }
            if (read == 0)
            {
                break;
            }
            memory.Write(buffer, 0, (int)read);
        }
        return memory.ToArray();
    }

    public void WriteAllBytes(byte[] data)
    {
        if (data == null)
        {
            data = new byte[0];
        }
        long position;
        if (!FreeproxyFsNative.SetFilePointerEx(handle, 0L, out position, 0))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException("SetFilePointerEx failed (Win32 error " + err + ").");
        }
        if (!FreeproxyFsNative.SetEndOfFile(handle))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException("SetEndOfFile failed (Win32 error " + err + ").");
        }
        if (data.Length > 0)
        {
            uint written;
            if (!FreeproxyFsNative.WriteFile(
                handle,
                data,
                (uint)data.Length,
                out written,
                IntPtr.Zero
            ))
            {
                int err = Marshal.GetLastWin32Error();
                throw new IOException("WriteFile failed (Win32 error " + err + ").");
            }
            if (written != (uint)data.Length)
            {
                throw new IOException("WriteFile wrote only " + written + " of " + data.Length + " bytes.");
            }
        }
        if (!FreeproxyFsNative.FlushFileBuffers(handle))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException("FlushFileBuffers failed (Win32 error " + err + ").");
        }
    }

    // Rename only this directory entry in place with FILE_RENAME_INFO. The
    // file object and its attributes stay untouched. The target is a full
    // path because FileRenameInfo treats relative names as process-relative.
    public void RenameEntry(string newFullPath)
    {
        if (IsDirectory)
        {
            throw new IOException("Cannot rename a directory entry here.");
        }
        if (String.IsNullOrEmpty(newFullPath) ||
            newFullPath.IndexOf('\\') < 0 ||
            newFullPath.IndexOf('/') >= 0)
        {
            throw new IOException("Invalid rename target path.");
        }
        byte[] nameBytes = Encoding.Unicode.GetBytes(newFullPath);
        int header = IntPtr.Size == 8 ? 20 : 12;
        int lengthOffset = IntPtr.Size == 8 ? 16 : 8;
        byte[] buffer = new byte[header + nameBytes.Length + 2];
        Buffer.BlockCopy(
            BitConverter.GetBytes((uint)nameBytes.Length),
            0,
            buffer,
            lengthOffset,
            4
        );
        Buffer.BlockCopy(nameBytes, 0, buffer, header, nameBytes.Length);
        if (!FreeproxyFsNative.SetFileInformationByHandle(
            handle,
            FreeproxyFsNative.FILE_RENAME_INFO,
            buffer,
            (uint)buffer.Length
        ))
        {
            int err = Marshal.GetLastWin32Error();
            throw new FreeproxyWin32Exception(
                "SetFileInformationByHandle (FileRenameInfo) failed (Win32 error " +
                err + ").",
                err
            );
        }
    }

    // Remove only this directory entry with FILE_DISPOSITION_INFO_EX. The
    // shared file object (attributes, timestamps, content, SDDL) is untouched;
    // the ignore-read-only flag avoids clearing ReadOnly on outside links.
    public void UnlinkEntryOnCloseIgnoringReadOnly()
    {
        if (IsDirectory)
        {
            throw new IOException("Cannot delete a directory on close.");
        }
        byte[] disposition = BitConverter.GetBytes(
            FreeproxyFsNative.FILE_DISPOSITION_FLAG_DELETE |
                FreeproxyFsNative.FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE
        );
        if (!FreeproxyFsNative.SetFileInformationByHandle(
            handle,
            FreeproxyFsNative.FILE_DISPOSITION_INFO_EX,
            disposition,
            (uint)disposition.Length
        ))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException(
                "SetFileInformationByHandle (FileDispositionInfoEx) failed (Win32 error " +
                err + ")."
            );
        }
    }

    public void ApplyBasicInfo(
        uint attributes,
        long creationTime,
        long lastAccessTime,
        long lastWriteTime
    )
    {
        byte[] buffer = new byte[40];
        Buffer.BlockCopy(BitConverter.GetBytes(creationTime), 0, buffer, 0, 8);
        Buffer.BlockCopy(BitConverter.GetBytes(lastAccessTime), 0, buffer, 8, 8);
        Buffer.BlockCopy(BitConverter.GetBytes(lastWriteTime), 0, buffer, 16, 8);
        Buffer.BlockCopy(BitConverter.GetBytes(attributes), 0, buffer, 32, 4);
        if (!FreeproxyFsNative.SetFileInformationByHandle(
            handle,
            FreeproxyFsNative.FILE_BASIC_INFO,
            buffer,
            (uint)buffer.Length
        ))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException(
                "SetFileInformationByHandle (FileBasicInfo) failed (Win32 error " + err + ")."
            );
        }
    }

    public void CopyTo(FreeproxyVerifiedHandle destination)
    {
        if (destination == null)
        {
            throw new IOException("Copy destination is missing.");
        }
        long position;
        if (!FreeproxyFsNative.SetFilePointerEx(handle, 0L, out position, 0))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException("SetFilePointerEx failed (Win32 error " + err + ").");
        }
        if (!FreeproxyFsNative.SetFilePointerEx(destination.handle, 0L, out position, 0))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException("SetFilePointerEx failed (Win32 error " + err + ").");
        }
        if (!FreeproxyFsNative.SetEndOfFile(destination.handle))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException("SetEndOfFile failed (Win32 error " + err + ").");
        }
        byte[] buffer = new byte[1048576];
        while (true)
        {
            uint read;
            if (!FreeproxyFsNative.ReadFile(handle, buffer, (uint)buffer.Length, out read, IntPtr.Zero))
            {
                int err = Marshal.GetLastWin32Error();
                throw new IOException("ReadFile failed (Win32 error " + err + ").");
            }
            if (read == 0)
            {
                break;
            }
            int remaining = (int)read;
            while (remaining > 0)
            {
                uint written;
                if (!FreeproxyFsNative.WriteFile(
                    destination.handle,
                    buffer,
                    (uint)remaining,
                    out written,
                    IntPtr.Zero
                ))
                {
                    int err = Marshal.GetLastWin32Error();
                    throw new IOException("WriteFile failed (Win32 error " + err + ").");
                }
                if (written == 0)
                {
                    throw new IOException("WriteFile wrote 0 bytes.");
                }
                remaining -= (int)written;
                if (remaining > 0)
                {
                    Buffer.BlockCopy(buffer, (int)written, buffer, 0, remaining);
                }
            }
        }
        if (!FreeproxyFsNative.FlushFileBuffers(destination.handle))
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException("FlushFileBuffers failed (Win32 error " + err + ").");
        }
    }

    internal static FreeproxyVerifiedHandle Open(
        string path,
        string expectedParentFinal,
        string expectedName,
        uint desiredAccess,
        uint creationDisposition,
        bool requireDirectory,
        bool requireFile,
        bool allowMissing,
        bool shareDelete
    )
    {
        bool created;
        return Open(
            path,
            expectedParentFinal,
            expectedName,
            desiredAccess,
            creationDisposition,
            requireDirectory,
            requireFile,
            allowMissing,
            shareDelete,
            IntPtr.Zero,
            out created
        );
    }

    internal static FreeproxyVerifiedHandle Open(
        string path,
        string expectedParentFinal,
        string expectedName,
        uint desiredAccess,
        uint creationDisposition,
        bool requireDirectory,
        bool requireFile,
        bool allowMissing,
        bool shareDelete,
        IntPtr lpSecurityAttributes,
        out bool created
    )
    {
        created = false;
        uint shareMode = FreeproxyFsNative.FILE_SHARE_READ | FreeproxyFsNative.FILE_SHARE_WRITE;
        if (shareDelete)
        {
            shareMode |= FreeproxyFsNative.FILE_SHARE_DELETE;
        }
        SafeFileHandle h = FreeproxyFsNative.CreateFileW(
            path,
            desiredAccess,
            shareMode,
            lpSecurityAttributes,
            creationDisposition,
            FreeproxyFsNative.FILE_FLAG_BACKUP_SEMANTICS |
                FreeproxyFsNative.FILE_FLAG_OPEN_REPARSE_POINT,
            IntPtr.Zero
        );
        if (h.IsInvalid)
        {
            int err = Marshal.GetLastWin32Error();
            h.Dispose();
            if (allowMissing && (err == FreeproxyFsNative.ERROR_FILE_NOT_FOUND ||
                err == FreeproxyFsNative.ERROR_PATH_NOT_FOUND))
            {
                return null;
            }
            throw new FreeproxyWin32Exception(
                "Cannot open '" + path + "' (Win32 error " + err + ").",
                err
            );
        }
        created = creationDisposition == FreeproxyFsNative.CREATE_NEW;
        try
        {
            FreeproxyFsNative.BY_HANDLE_FILE_INFORMATION info;
            if (!FreeproxyFsNative.GetFileInformationByHandle(h, out info))
            {
                int err = Marshal.GetLastWin32Error();
                throw new IOException("GetFileInformationByHandle failed (Win32 error " + err + ").");
            }
            bool isDirectory = (info.FileAttributes & FreeproxyFsNative.FILE_ATTRIBUTE_DIRECTORY) != 0;
            bool isReparse = (info.FileAttributes & FreeproxyFsNative.FILE_ATTRIBUTE_REPARSE_POINT) != 0;
            if (isReparse)
            {
                throw new IOException(
                    "Refusing reparse point (symbolic link or junction): " + path
                );
            }
            if (requireDirectory && !isDirectory)
            {
                throw new IOException("Expected a directory: " + path);
            }
            if (requireFile && isDirectory)
            {
                throw new IOException("Expected a file: " + path);
            }
            string finalPath = FreeproxyFsNative.GetFinalPath(h, path);
            if (!String.IsNullOrEmpty(expectedParentFinal))
            {
                if (String.IsNullOrEmpty(expectedName) ||
                    expectedName.IndexOf('\\') >= 0 ||
                    expectedName.IndexOf('/') >= 0)
                {
                    throw new IOException("Invalid child name for '" + path + "'.");
                }
                string expected = FreeproxyFsNative.NormalizePath(
                    Path.Combine(expectedParentFinal, expectedName)
                );
                if (!String.Equals(finalPath, expected, StringComparison.OrdinalIgnoreCase))
                {
                    throw new IOException(
                        "Child path resolves elsewhere (reparse point, symbolic link or junction, " +
                        "or alias): " + path + " -> " + finalPath
                    );
                }
            }
            long creationTime = ((long)info.CreationTime.dwHighDateTime << 32) |
                info.CreationTime.dwLowDateTime;
            long lastAccessTime = ((long)info.LastAccessTime.dwHighDateTime << 32) |
                info.LastAccessTime.dwLowDateTime;
            long lastWriteTime = ((long)info.LastWriteTime.dwHighDateTime << 32) |
                info.LastWriteTime.dwLowDateTime;
            FreeproxyVerifiedHandle result = new FreeproxyVerifiedHandle(
                h,
                finalPath,
                isDirectory,
                info.FileAttributes,
                info.VolumeSerialNumber,
                info.FileIndexHigh,
                info.FileIndexLow,
                info.NumberOfLinks,
                creationTime,
                lastAccessTime,
                lastWriteTime
            );
            h = null;
            return result;
        }
        catch
        {
            if (h != null)
            {
                h.Dispose();
            }
            throw;
        }
    }
}

public static class FreeproxyFsNative
{
    public const uint GENERIC_READ = 0x80000000;
    public const uint GENERIC_WRITE = 0x40000000;
    public const uint FILE_READ_ATTRIBUTES = 0x0080;
    public const uint READ_CONTROL = 0x00020000;
    public const uint WRITE_DAC = 0x00040000;
    public const uint WRITE_OWNER = 0x00080000;
    public const uint DELETE = 0x00010000;
    public const uint FILE_SHARE_READ = 0x1;
    public const uint FILE_SHARE_WRITE = 0x2;
    public const uint FILE_SHARE_DELETE = 0x4;
    public const uint CREATE_NEW = 1;
    public const uint OPEN_EXISTING = 3;
    public const uint FILE_FLAG_BACKUP_SEMANTICS = 0x02000000;
    public const uint FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000;
    public const uint FILE_ATTRIBUTE_DIRECTORY = 0x10;
    public const uint FILE_ATTRIBUTE_REPARSE_POINT = 0x400;
    public const int FILE_BASIC_INFO = 0;
    public const int FILE_RENAME_INFO = 3;
    public const int FILE_DISPOSITION_INFO_EX = 21;
    public const uint FILE_DISPOSITION_FLAG_DELETE = 0x1;
    public const uint FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE = 0x10;
    public const uint MOVEFILE_WRITE_THROUGH = 0x8;
    public const int ERROR_FILE_NOT_FOUND = 2;
    public const int ERROR_PATH_NOT_FOUND = 3;
    public const int ERROR_FILE_EXISTS = 80;
    public const int ERROR_ALREADY_EXISTS = 183;
    public const int SE_FILE_OBJECT = 1;
    public const uint OWNER_SECURITY_INFORMATION = 0x1;
    public const uint GROUP_SECURITY_INFORMATION = 0x2;
    public const uint DACL_SECURITY_INFORMATION = 0x4;
    public const uint UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000;
    public const uint PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000;
    public const ushort SE_DACL_PROTECTED = 0x1000;

    [StructLayout(LayoutKind.Sequential)]
    public struct FILETIME
    {
        public uint dwLowDateTime;
        public uint dwHighDateTime;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct SECURITY_ATTRIBUTES
    {
        public uint nLength;
        public IntPtr lpSecurityDescriptor;
        [MarshalAs(UnmanagedType.Bool)]
        public bool bInheritHandle;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct BY_HANDLE_FILE_INFORMATION
    {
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
    public static extern SafeFileHandle CreateFileW(
        string lpFileName,
        uint dwDesiredAccess,
        uint dwShareMode,
        IntPtr lpSecurityAttributes,
        uint dwCreationDisposition,
        uint dwFlagsAndAttributes,
        IntPtr hTemplateFile
    );

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool GetFileInformationByHandle(
        SafeFileHandle hFile,
        out BY_HANDLE_FILE_INFORMATION lpFileInformation
    );

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern uint GetFinalPathNameByHandleW(
        SafeFileHandle hFile,
        StringBuilder lpszFilePath,
        uint cchFilePath,
        uint dwFlags
    );

    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern uint GetSecurityInfo(
        SafeFileHandle handle,
        int ObjectType,
        uint SecurityInfo,
        out IntPtr ppsidOwner,
        out IntPtr ppsidGroup,
        out IntPtr ppDacl,
        out IntPtr ppSacl,
        out IntPtr ppSecurityDescriptor
    );

    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern uint SetSecurityInfo(
        SafeFileHandle handle,
        int ObjectType,
        uint SecurityInfo,
        IntPtr psidOwner,
        IntPtr psidGroup,
        IntPtr pDacl,
        IntPtr pSacl
    );

    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern bool GetSecurityDescriptorControl(
        IntPtr pSecurityDescriptor,
        out ushort pControl,
        out uint lpdwRevision
    );

    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern bool GetSecurityDescriptorOwner(
        IntPtr pSecurityDescriptor,
        out IntPtr pOwner,
        out bool bOwnerDefaulted
    );

    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern bool GetSecurityDescriptorDacl(
        IntPtr pSecurityDescriptor,
        out bool bDaclPresent,
        out IntPtr pDacl,
        out bool bDaclDefaulted
    );

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern bool ConvertStringSidToSidW(string StringSid, out IntPtr Sid);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern bool ConvertStringSecurityDescriptorToSecurityDescriptorW(
        string StringSecurityDescriptor,
        uint StringSDRevision,
        out IntPtr SecurityDescriptor,
        out uint SecurityDescriptorSize
    );

    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern bool InitializeAcl(IntPtr pAcl, uint nAclLength, uint dwAclRevision);

    [DllImport("advapi32.dll", SetLastError = true)]
    public static extern uint GetSecurityDescriptorLength(IntPtr pSecurityDescriptor);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern IntPtr LocalFree(IntPtr hMem);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool ReadFile(
        SafeFileHandle hFile,
        byte[] lpBuffer,
        uint nNumberOfBytesToRead,
        out uint lpNumberOfBytesRead,
        IntPtr lpOverlapped
    );

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool WriteFile(
        SafeFileHandle hFile,
        byte[] lpBuffer,
        uint nNumberOfBytesToWrite,
        out uint lpNumberOfBytesWritten,
        IntPtr lpOverlapped
    );

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetFilePointerEx(
        SafeFileHandle hFile,
        long liDistanceToMove,
        out long lpNewFilePointer,
        uint dwMoveMethod
    );

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetEndOfFile(SafeFileHandle hFile);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool FlushFileBuffers(SafeFileHandle hFile);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetFileInformationByHandle(
        SafeFileHandle hFile,
        int FileInformationClass,
        byte[] lpFileInformation,
        uint dwBufferSize
    );

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern bool MoveFileExW(
        string lpExistingFileName,
        string lpNewFileName,
        uint dwFlags
    );

    public static string NormalizePath(string value)
    {
        if (value == null)
        {
            return null;
        }
        string path = value.Trim();
        if (path.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase))
        {
            path = @"\\" + path.Substring(8);
        }
        else if (path.StartsWith(@"\\?\", StringComparison.Ordinal))
        {
            path = path.Substring(4);
        }
        try
        {
            path = Path.GetFullPath(path);
        }
        catch
        {
        }
        string root = null;
        try
        {
            root = Path.GetPathRoot(path);
        }
        catch
        {
        }
        if (root != null && path.Length <= root.Length)
        {
            return root;
        }
        string trimmed = path.TrimEnd(new char[] { '\\', '/' });
        if (root != null && trimmed.Length < root.Length)
        {
            return root;
        }
        if (trimmed.Length == 0)
        {
            return path;
        }
        return trimmed;
    }

    public static string GetFinalPath(SafeFileHandle handle, string label)
    {
        int capacity = 32768;
        StringBuilder buffer = new StringBuilder(capacity);
        uint length = GetFinalPathNameByHandleW(handle, buffer, (uint)capacity, 0);
        if (length == 0)
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException(
                "GetFinalPathNameByHandleW failed for '" + label + "' (Win32 error " + err + ")."
            );
        }
        if (length >= (uint)capacity)
        {
            capacity = (int)length + 1;
            buffer = new StringBuilder(capacity);
            length = GetFinalPathNameByHandleW(handle, buffer, (uint)capacity, 0);
            if (length == 0 || length >= (uint)capacity)
            {
                int err = Marshal.GetLastWin32Error();
                throw new IOException(
                    "GetFinalPathNameByHandleW failed for '" + label + "' (Win32 error " + err + ")."
                );
            }
        }
        return NormalizePath(buffer.ToString(0, (int)length));
    }

    public static string GetRealPathOrNull(string path)
    {
        SafeFileHandle h = CreateFileW(
            path,
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            IntPtr.Zero,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
            IntPtr.Zero
        );
        if (h.IsInvalid)
        {
            h.Dispose();
            return null;
        }
        try
        {
            return GetFinalPath(h, path);
        }
        catch
        {
            return null;
        }
        finally
        {
            h.Dispose();
        }
    }

    public static FreeproxyVerifiedHandle OpenAcl(
        string path,
        string expectedParentFinal,
        string expectedName,
        bool requireDirectory,
        bool requireFile
    )
    {
        // A GENERIC_READ request without DELETE and without FILE_SHARE_DELETE
        // pins the directory: rename/delete opens need DELETE and conflict with
        // this share mode. A concurrent Rust guard holding GENERIC_READ with
        // FILE_SHARE_READ|FILE_SHARE_WRITE remains compatible.
        return FreeproxyVerifiedHandle.Open(
            path,
            expectedParentFinal,
            expectedName,
            GENERIC_READ | READ_CONTROL | WRITE_DAC | WRITE_OWNER | FILE_READ_ATTRIBUTES,
            OPEN_EXISTING,
            requireDirectory,
            requireFile,
            false,
            false
        );
    }

    public static FreeproxyVerifiedHandle OpenPinnedDirectory(
        string path,
        string expectedParentFinal,
        string expectedName
    )
    {
        return OpenPinnedDirectory(path, expectedParentFinal, expectedName, false);
    }

    private static FreeproxyVerifiedHandle OpenPinnedDirectory(
        string path,
        string expectedParentFinal,
        string expectedName,
        bool includeWriteAccess
    )
    {
        uint access = GENERIC_READ | READ_CONTROL | FILE_READ_ATTRIBUTES;
        if (includeWriteAccess)
        {
            access |= WRITE_DAC | WRITE_OWNER;
        }
        return FreeproxyVerifiedHandle.Open(
            path,
            expectedParentFinal,
            expectedName,
            access,
            OPEN_EXISTING,
            true,
            false,
            false,
            false
        );
    }

    private static FreeproxyVerifiedHandle OpenPinnedChild(
        FreeproxyVerifiedHandle probe,
        string path,
        string expectedParentFinal,
        string expectedName,
        bool includeWriteAccess
    )
    {
        FreeproxyVerifiedHandle pinned = OpenPinnedDirectory(
            path,
            expectedParentFinal,
            expectedName,
            includeWriteAccess
        );
        try
        {
            if (pinned.IsDirectory != probe.IsDirectory ||
                pinned.VolumeSerialNumber != probe.VolumeSerialNumber ||
                pinned.FileIndexHigh != probe.FileIndexHigh ||
                pinned.FileIndexLow != probe.FileIndexLow)
            {
                throw new IOException("Child changed while scanning: " + path);
            }
            return pinned;
        }
        catch
        {
            pinned.Dispose();
            throw;
        }
    }

    public static FreeproxyVerifiedHandle TryOpenMarker(
        string path,
        string expectedParentFinal,
        string expectedName
    )
    {
        return FreeproxyVerifiedHandle.Open(
            path,
            expectedParentFinal,
            expectedName,
            GENERIC_READ | GENERIC_WRITE | READ_CONTROL | WRITE_DAC | WRITE_OWNER |
                DELETE | FILE_READ_ATTRIBUTES,
            OPEN_EXISTING,
            false,
            true,
            true,
            true
        );
    }

    public static FreeproxyVerifiedHandle CreateMarker(
        string path,
        string expectedParentFinal,
        string expectedName
    )
    {
        return FreeproxyVerifiedHandle.Open(
            path,
            expectedParentFinal,
            expectedName,
            GENERIC_READ | GENERIC_WRITE | READ_CONTROL | WRITE_DAC | WRITE_OWNER |
                DELETE | FILE_READ_ATTRIBUTES,
            CREATE_NEW,
            false,
            true,
            false,
            true
        );
    }

    // Create a new sibling file with a protected DACL (current user, SYSTEM,
    // Administrators FullControl) supplied through SECURITY_ATTRIBUTES at
    // creation time, so a broad parent directory cannot leak access before any
    // later ACL write. A CREATE_NEW collision retries a fresh random name so
    // cleanup never touches a pre-existing file.
    public static FreeproxyTempFile CreatePrivateTemp(string expectedParentFinal)
    {
        if (String.IsNullOrEmpty(expectedParentFinal))
        {
            throw new IOException("Temporary repair parent path is missing.");
        }
        string currentUserSid = WindowsIdentity.GetCurrent().User.Value;
        string sddl = "D:P(A;;FA;;;" + currentUserSid + ")(A;;FA;;;SY)(A;;FA;;;BA)";
        IntPtr sd = IntPtr.Zero;
        uint sdSize;
        if (!ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, out sd, out sdSize) ||
            sd == IntPtr.Zero)
        {
            int err = Marshal.GetLastWin32Error();
            throw new IOException(
                "ConvertStringSecurityDescriptorToSecurityDescriptorW failed (Win32 error " +
                err + ")."
            );
        }
        IntPtr saPtr = IntPtr.Zero;
        try
        {
            SECURITY_ATTRIBUTES sa = new SECURITY_ATTRIBUTES();
            sa.nLength = (uint)Marshal.SizeOf(typeof(SECURITY_ATTRIBUTES));
            sa.lpSecurityDescriptor = sd;
            sa.bInheritHandle = false;
            saPtr = Marshal.AllocHGlobal((int)sa.nLength);
            Marshal.StructureToPtr(sa, saPtr, false);
            for (int attempt = 0; attempt < 64; attempt++)
            {
                string name = ".fp-" + Guid.NewGuid().ToString("N").Substring(0, 8) + ".tmp";
                string path = NormalizePath(Path.Combine(expectedParentFinal, name));
                FreeproxyTempFile temp = new FreeproxyTempFile();
                temp.Name = name;
                temp.Path = path;
                try
                {
                    temp.Handle = FreeproxyVerifiedHandle.Open(
                        path,
                        expectedParentFinal,
                        name,
                        GENERIC_READ | GENERIC_WRITE | DELETE | FILE_READ_ATTRIBUTES,
                        CREATE_NEW,
                        false,
                        true,
                        false,
                        true,
                        saPtr,
                        out temp.Created
                    );
                    if (!temp.Created)
                    {
                        throw new IOException("Temporary repair file was not created: " + path);
                    }
                    if (temp.Handle.NumberOfLinks != 1)
                    {
                        throw new IOException("Temporary repair file is hard-linked: " + path);
                    }
                    return temp;
                }
                catch (FreeproxyWin32Exception ex)
                {
                    if (!temp.Created &&
                        (ex.Win32Error == ERROR_FILE_EXISTS ||
                            ex.Win32Error == ERROR_ALREADY_EXISTS) &&
                        attempt < 63)
                    {
                        continue;
                    }
                    throw;
                }
                catch
                {
                    if (temp.Handle != null)
                    {
                        temp.Handle.Dispose();
                        temp.Handle = null;
                    }
                    if (temp.Created)
                    {
                        try
                        {
                            RemoveVerifiedEntry(path, expectedParentFinal, name, null);
                        }
                        catch
                        {
                        }
                    }
                    throw;
                }
            }
            throw new IOException(
                "Cannot create a unique temporary repair file in '" + expectedParentFinal + "'."
            );
        }
        finally
        {
            if (saPtr != IntPtr.Zero)
            {
                Marshal.FreeHGlobal(saPtr);
            }
            if (sd != IntPtr.Zero)
            {
                LocalFree(sd);
            }
        }
    }

    public static void AssertIdentity(FreeproxyVerifiedHandle expected, string expectedPath)
    {
        if (expected == null)
        {
            throw new IOException("Expected handle is missing.");
        }
        if (String.IsNullOrEmpty(expectedPath))
        {
            throw new IOException("Expected path is missing.");
        }
        SafeFileHandle h = CreateFileW(
            expectedPath,
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            IntPtr.Zero,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            IntPtr.Zero
        );
        if (h.IsInvalid)
        {
            int err = Marshal.GetLastWin32Error();
            h.Dispose();
            throw new IOException(
                "Identity check cannot open '" + expectedPath + "' (Win32 error " + err + ")."
            );
        }
        try
        {
            BY_HANDLE_FILE_INFORMATION info;
            if (!GetFileInformationByHandle(h, out info))
            {
                int err = Marshal.GetLastWin32Error();
                throw new IOException(
                    "Identity check GetFileInformationByHandle failed on '" +
                    expectedPath + "' (Win32 error " + err + ")."
                );
            }
            if ((info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
            {
                throw new IOException(
                    "Identity check found a reparse point at: " + expectedPath
                );
            }
            bool isDirectory = (info.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0;
            if (isDirectory != expected.IsDirectory)
            {
                throw new IOException(
                    "Identity check found a different object type at: " + expectedPath
                );
            }
            if (info.VolumeSerialNumber != expected.VolumeSerialNumber ||
                info.FileIndexHigh != expected.FileIndexHigh ||
                info.FileIndexLow != expected.FileIndexLow)
            {
                throw new IOException(
                    "Identity check failed: '" + expectedPath +
                    "' no longer refers to the verified object."
                );
            }
        }
        finally
        {
            h.Dispose();
        }
    }

    private static bool IsMarkerName(string name)
    {
        return String.Equals(name, ".freeproxy-acl-v2", StringComparison.OrdinalIgnoreCase) ||
            String.Equals(name, ".freeproxy-acl-v1", StringComparison.OrdinalIgnoreCase);
    }

    // Missing entries throw: callers only unlink entries they just observed.
    private static void DeleteEntryOnly(
        string path,
        string expectedParentFinal,
        string expectedName
    )
    {
        FreeproxyVerifiedHandle entry = FreeproxyVerifiedHandle.Open(
            path,
            expectedParentFinal,
            expectedName,
            DELETE | FILE_READ_ATTRIBUTES,
            OPEN_EXISTING,
            false,
            true,
            false,
            true
        );
        try
        {
            entry.UnlinkEntryOnCloseIgnoringReadOnly();
        }
        finally
        {
            entry.Dispose();
        }
    }

    private static void RemoveVerifiedEntry(
        string path,
        string expectedParentFinal,
        string expectedName,
        FreeproxyVerifiedHandle expected
    )
    {
        RemoveEntry(
            path,
            expectedParentFinal,
            expectedName,
            expected != null ? expected.VolumeSerialNumber : 0,
            expected != null ? expected.FileIndexHigh : 0,
            expected != null ? expected.FileIndexLow : 0,
            expected != null
        );
    }

    private static void RemoveEntryByIdentity(
        string path,
        string expectedParentFinal,
        string expectedName,
        uint volumeSerialNumber,
        uint fileIndexHigh,
        uint fileIndexLow
    )
    {
        RemoveEntry(
            path,
            expectedParentFinal,
            expectedName,
            volumeSerialNumber,
            fileIndexHigh,
            fileIndexLow,
            true
        );
    }

    private static void RemoveEntry(
        string path,
        string expectedParentFinal,
        string expectedName,
        uint volumeSerialNumber,
        uint fileIndexHigh,
        uint fileIndexLow,
        bool verifyIdentity
    )
    {
        FreeproxyVerifiedHandle entry = FreeproxyVerifiedHandle.Open(
            path,
            expectedParentFinal,
            expectedName,
            DELETE | FILE_READ_ATTRIBUTES,
            OPEN_EXISTING,
            false,
            true,
            false,
            true
        );
        try
        {
            if (verifyIdentity &&
                (entry.VolumeSerialNumber != volumeSerialNumber ||
                 entry.FileIndexHigh != fileIndexHigh ||
                 entry.FileIndexLow != fileIndexLow))
            {
                throw new IOException("Entry changed identity before removal: " + path);
            }
            entry.UnlinkEntryOnCloseIgnoringReadOnly();
        }
        finally
        {
            entry.Dispose();
        }
    }

    private static bool IsRepairableHardLinkPath(string fileFinalPath, string rootFinal)
    {
        if (String.IsNullOrEmpty(fileFinalPath) || String.IsNullOrEmpty(rootFinal))
        {
            return false;
        }
        string normalizedRoot = NormalizePath(rootFinal);
        string separator = Path.DirectorySeparatorChar.ToString();
        string venvPrefix = normalizedRoot + separator + "venv" + separator;
        string cachePrefix = normalizedRoot + separator + "uv-cache" + separator;
        if (fileFinalPath.Length > venvPrefix.Length &&
            fileFinalPath.StartsWith(venvPrefix, StringComparison.OrdinalIgnoreCase))
        {
            return true;
        }
        return fileFinalPath.Length > cachePrefix.Length &&
            fileFinalPath.StartsWith(cachePrefix, StringComparison.OrdinalIgnoreCase);
    }

    // Rename the verified original entry aside to a unique backup name so the
    // target name is free without unlinking the original first.
    private static string RenameEntryToUniqueBackup(
        string path,
        string expectedParentFinal,
        string expectedName,
        FreeproxyVerifiedHandle expected
    )
    {
        FreeproxyVerifiedHandle entry = FreeproxyVerifiedHandle.Open(
            path,
            expectedParentFinal,
            expectedName,
            DELETE | FILE_READ_ATTRIBUTES,
            OPEN_EXISTING,
            false,
            true,
            false,
            true
        );
        try
        {
            if (expected != null &&
                (entry.VolumeSerialNumber != expected.VolumeSerialNumber ||
                 entry.FileIndexHigh != expected.FileIndexHigh ||
                 entry.FileIndexLow != expected.FileIndexLow))
            {
                throw new IOException("Entry changed identity before rename: " + path);
            }
            for (int attempt = 0; attempt < 64; attempt++)
            {
                string backupName =
                    ".fp-bak-" + Guid.NewGuid().ToString("N").Substring(0, 8) + ".tmp";
                string backupPath = NormalizePath(Path.Combine(expectedParentFinal, backupName));
                try
                {
                    entry.RenameEntry(backupPath);
                    return backupName;
                }
                catch (FreeproxyWin32Exception ex)
                {
                    if (ex.Win32Error != ERROR_ALREADY_EXISTS &&
                        ex.Win32Error != ERROR_FILE_EXISTS)
                    {
                        throw;
                    }
                }
            }
            throw new IOException("Cannot choose a unique backup name for '" + path + "'.");
        }
        finally
        {
            entry.Dispose();
        }
    }

    // Replace one hard-linked directory entry with an independent copy. The
    // original file object is only opened for reading with a verified identity
    // and is never modified. The copy is created under a unique sibling name
    // with a protected private DACL at creation time, receives the original
    // attributes and timestamps, then the original directory entry is renamed
    // aside, the copy is moved into place without replacing anything, the
    // installed copy is verified, and the backup entry is unlinked with
    // FileDispositionInfoEx (delete + ignore-read-only). A failed move or
    // failed post-install verification unlinks the unverified copy and
    // restores the backup; the shared object stays untouched and any failure
    // leaves the tree fail-closed before the root ACL write.
    private static void RepairHardLinkedFile(
        FreeproxyVerifiedHandle probe,
        string expectedParentFinal,
        string expectedName
    )
    {
        if (probe == null)
        {
            throw new IOException("Hard-linked file probe is missing.");
        }
        if (probe.IsDirectory)
        {
            throw new IOException("Expected a file for hard link repair: " + probe.FinalPath);
        }
        string targetPath = probe.FinalPath;
        string expectedPath = NormalizePath(Path.Combine(expectedParentFinal, expectedName));
        if (!String.Equals(targetPath, expectedPath, StringComparison.OrdinalIgnoreCase))
        {
            throw new IOException(
                "Hard-linked file path mismatch before repair: " + targetPath
            );
        }
        uint originalAttributes;
        long creationTime;
        long lastAccessTime;
        long lastWriteTime;
        FreeproxyVerifiedHandle source = FreeproxyVerifiedHandle.Open(
            targetPath,
            expectedParentFinal,
            expectedName,
            GENERIC_READ | FILE_READ_ATTRIBUTES,
            OPEN_EXISTING,
            false,
            true,
            false,
            true
        );
        FreeproxyTempFile tempFile = null;
        string backupName = null;
        bool backupActive = false;
        bool keepBackup = false;
        bool tempMoved = false;
        bool targetInstalled = false;
        bool tempIdentityCaptured = false;
        uint tempVolumeSerialNumber = 0;
        uint tempFileIndexHigh = 0;
        uint tempFileIndexLow = 0;
        try
        {
            try
            {
                if (source.VolumeSerialNumber != probe.VolumeSerialNumber ||
                    source.FileIndexHigh != probe.FileIndexHigh ||
                    source.FileIndexLow != probe.FileIndexLow)
                {
                    throw new IOException(
                        "Hard-linked file changed identity while repairing: " + targetPath
                    );
                }
                if (source.NumberOfLinks <= 1)
                {
                    return;
                }
                originalAttributes = source.FileAttributes;
                creationTime = source.CreationTime;
                lastAccessTime = source.LastAccessTime;
                lastWriteTime = source.LastWriteTime;
                tempFile = CreatePrivateTemp(expectedParentFinal);
                try
                {
                    source.CopyTo(tempFile.Handle);
                    tempFile.Handle.ApplyBasicInfo(
                        originalAttributes,
                        creationTime,
                        lastAccessTime,
                        lastWriteTime
                    );
                    tempVolumeSerialNumber = tempFile.Handle.VolumeSerialNumber;
                    tempFileIndexHigh = tempFile.Handle.FileIndexHigh;
                    tempFileIndexLow = tempFile.Handle.FileIndexLow;
                    tempIdentityCaptured = true;
                }
                finally
                {
                    tempFile.Handle.Dispose();
                    tempFile.Handle = null;
                }
            }
            finally
            {
                source.Dispose();
                source = null;
            }
            // Every handle on the entry is closed; rename only its directory
            // entry aside, leaving the shared object untouched.
            probe.Dispose();
            backupName = RenameEntryToUniqueBackup(
                targetPath,
                expectedParentFinal,
                expectedName,
                probe
            );
            backupActive = true;
            string backupPath = NormalizePath(Path.Combine(expectedParentFinal, backupName));
            if (!MoveFileExW(tempFile.Path, targetPath, MOVEFILE_WRITE_THROUGH))
            {
                int moveError = Marshal.GetLastWin32Error();
                if (!MoveFileExW(backupPath, targetPath, MOVEFILE_WRITE_THROUGH))
                {
                    int restoreError = Marshal.GetLastWin32Error();
                    keepBackup = true;
                    throw new IOException(
                        "Cannot install repaired file '" + targetPath +
                        "' (Win32 error " + moveError + "); original left at '" +
                        backupPath + "' (restore error " + restoreError + ")."
                    );
                }
                backupActive = false;
                throw new IOException(
                    "Cannot install repaired file '" + targetPath +
                    "' (Win32 error " + moveError + ")."
                );
            }
            tempMoved = true;
            FreeproxyVerifiedHandle verified = FreeproxyVerifiedHandle.Open(
                targetPath,
                expectedParentFinal,
                expectedName,
                FILE_READ_ATTRIBUTES,
                OPEN_EXISTING,
                false,
                true,
                false,
                true
            );
            try
            {
                if (!String.Equals(
                    verified.FinalPath,
                    expectedPath,
                    StringComparison.OrdinalIgnoreCase
                ))
                {
                    throw new IOException(
                        "Repaired file path mismatch: " + targetPath + " -> " +
                        verified.FinalPath
                    );
                }
                if (verified.NumberOfLinks != 1)
                {
                    throw new IOException(
                        "Repaired file still has " + verified.NumberOfLinks +
                        " hard links: " + targetPath
                    );
                }
                if (verified.FileAttributes != originalAttributes)
                {
                    throw new IOException(
                        "Repaired file attributes differ: " + targetPath
                    );
                }
            }
            finally
            {
                verified.Dispose();
            }
            targetInstalled = true;
            RemoveVerifiedEntry(backupPath, expectedParentFinal, backupName, probe);
            backupActive = false;
            backupName = null;
        }
        catch
        {
            if (tempFile != null && tempFile.Handle != null)
            {
                tempFile.Handle.Dispose();
                tempFile.Handle = null;
            }
            if (tempFile != null && !tempMoved && tempFile.Created)
            {
                try
                {
                    RemoveVerifiedEntry(
                        tempFile.Path,
                        expectedParentFinal,
                        tempFile.Name,
                        null
                    );
                }
                catch
                {
                }
            }
            if (backupActive && !keepBackup)
            {
                string backupPath = NormalizePath(Path.Combine(expectedParentFinal, backupName));
                if (!targetInstalled)
                {
                    if (tempMoved && tempIdentityCaptured)
                    {
                        // The installed copy did not pass verification:
                        // unlink only that copy (best effort, ignoring
                        // failures) before restoring the original entry.
                        try
                        {
                            RemoveEntryByIdentity(
                                targetPath,
                                expectedParentFinal,
                                expectedName,
                                tempVolumeSerialNumber,
                                tempFileIndexHigh,
                                tempFileIndexLow
                            );
                        }
                        catch
                        {
                        }
                    }
                    if (MoveFileExW(backupPath, targetPath, MOVEFILE_WRITE_THROUGH))
                    {
                        backupActive = false;
                    }
                }
                else
                {
                    try
                    {
                        RemoveVerifiedEntry(
                            backupPath,
                            expectedParentFinal,
                            backupName,
                            probe
                        );
                        backupActive = false;
                    }
                    catch
                    {
                    }
                }
            }
            throw;
        }
        finally
        {
            if (source != null)
            {
                source.Dispose();
            }
            if (tempFile != null && tempFile.Handle != null)
            {
                tempFile.Handle.Dispose();
            }
        }
    }

    // Pre-ACL scan: pre-existing hard links are checked and handled (marker
    // entries unlinked/recreated; hard-linked files strictly inside venv/ or
    // uv-cache/ replaced by copies; all other hard-linked files fail closed),
    // and unopenable children fail closed before any root ACL write. Concurrent
    // replacement during the run is outside this script's guarantee.
    public static void PrepareTree(FreeproxyVerifiedHandle rootHandle)
    {
        if (rootHandle == null)
        {
            throw new IOException("Root handle is missing.");
        }
        string rootFinal = NormalizePath(rootHandle.FinalPath);
        if (String.IsNullOrEmpty(rootFinal))
        {
            throw new IOException("Root path is missing.");
        }
        PrepareDirectory(rootHandle, rootFinal);
    }

    private static void PrepareDirectory(
        FreeproxyVerifiedHandle directoryHandle,
        string rootFinal
    )
    {
        string directoryPath = directoryHandle.FinalPath;
        AssertIdentity(directoryHandle, directoryPath);
        string[] entries = Directory.GetFileSystemEntries(directoryPath);
        foreach (string entryPath in entries)
        {
            string name = Path.GetFileName(entryPath);
            FreeproxyVerifiedHandle child = FreeproxyVerifiedHandle.Open(
                entryPath,
                directoryPath,
                name,
                FILE_READ_ATTRIBUTES,
                OPEN_EXISTING,
                false,
                false,
                false,
                true
            );
            try
            {
                if (!child.IsDirectory && child.NumberOfLinks != 1)
                {
                    if (IsMarkerName(name))
                    {
                        child.Dispose();
                        child = null;
                        DeleteEntryOnly(entryPath, directoryPath, name);
                        continue;
                    }
                    if (IsRepairableHardLinkPath(child.FinalPath, rootFinal))
                    {
                        RepairHardLinkedFile(child, directoryPath, name);
                        continue;
                    }
                    throw new IOException(
                        "Refusing hard-linked file in protected tree: " + entryPath
                    );
                }
                if (child.IsDirectory)
                {
                    FreeproxyVerifiedHandle probe = child;
                    child = null;
                    probe.Dispose();
                    FreeproxyVerifiedHandle pinned = OpenPinnedChild(
                        probe,
                        entryPath,
                        directoryPath,
                        name,
                        false
                    );
                    try
                    {
                        PrepareDirectory(pinned, rootFinal);
                    }
                    finally
                    {
                        pinned.Dispose();
                    }
                }
            }
            finally
            {
                if (child != null)
                {
                    child.Dispose();
                }
            }
        }
    }

    public static void NormalizeTree(FreeproxyVerifiedHandle rootHandle, string currentUserSid)
    {
        if (rootHandle == null)
        {
            throw new IOException("Root handle is missing.");
        }
        if (String.IsNullOrEmpty(currentUserSid))
        {
            throw new IOException("Current user SID is missing.");
        }
        NormalizeDirectory(rootHandle, currentUserSid);
    }

    private static void NormalizeDirectory(
        FreeproxyVerifiedHandle directoryHandle,
        string currentUserSid
    )
    {
        string directoryPath = directoryHandle.FinalPath;
        AssertIdentity(directoryHandle, directoryPath);
        string[] entries = Directory.GetFileSystemEntries(directoryPath);
        foreach (string entryPath in entries)
        {
            string name = Path.GetFileName(entryPath);
            FreeproxyVerifiedHandle child = FreeproxyVerifiedHandle.Open(
                entryPath,
                directoryPath,
                name,
                READ_CONTROL | WRITE_DAC | WRITE_OWNER | FILE_READ_ATTRIBUTES,
                OPEN_EXISTING,
                false,
                false,
                false,
                true
            );
            try
            {
                if (!child.IsDirectory && child.NumberOfLinks != 1)
                {
                    if (IsMarkerName(name))
                    {
                        child.Dispose();
                        child = null;
                        DeleteEntryOnly(entryPath, directoryPath, name);
                        continue;
                    }
                    throw new IOException(
                        "Refusing hard-linked file in protected tree: " + entryPath
                    );
                }
                if (child.IsDirectory)
                {
                    FreeproxyVerifiedHandle probe = child;
                    child = null;
                    probe.Dispose();
                    FreeproxyVerifiedHandle pinned = OpenPinnedChild(
                        probe,
                        entryPath,
                        directoryPath,
                        name,
                        true
                    );
                    try
                    {
                        NormalizeChildAcl(pinned, currentUserSid);
                        NormalizeDirectory(pinned, currentUserSid);
                    }
                    finally
                    {
                        pinned.Dispose();
                    }
                }
                else
                {
                    NormalizeChildAcl(child, currentUserSid);
                }
            }
            finally
            {
                if (child != null)
                {
                    child.Dispose();
                }
            }
        }
    }

    private static FileSystemSecurity CreateFileSystemSecurity(byte[] descriptor, bool isDirectory)
    {
        FileSystemSecurity security = isDirectory
            ? (FileSystemSecurity)new DirectorySecurity()
            : (FileSystemSecurity)new FileSecurity();
        security.SetSecurityDescriptorBinaryForm(descriptor);
        return security;
    }

    private static string GetOwnerSidValue(FileSystemSecurity security)
    {
        IdentityReference owner = security.GetOwner(typeof(SecurityIdentifier));
        SecurityIdentifier sid = owner as SecurityIdentifier;
        if (sid == null)
        {
            throw new IOException("Owner SID is missing.");
        }
        return sid.Value;
    }

    private static bool IsAllowedSid(string sid, string currentUserSid)
    {
        return String.Equals(sid, currentUserSid, StringComparison.OrdinalIgnoreCase) ||
            sid == "S-1-5-18" ||
            sid == "S-1-5-32-544";
    }

    private static bool HasPresentDacl(byte[] descriptor)
    {
        GCHandle pin = GCHandle.Alloc(descriptor, GCHandleType.Pinned);
        try
        {
            IntPtr sd = pin.AddrOfPinnedObject();
            bool present;
            IntPtr pDacl;
            bool defaulted;
            if (!GetSecurityDescriptorDacl(sd, out present, out pDacl, out defaulted))
            {
                return false;
            }
            return present && pDacl != IntPtr.Zero;
        }
        finally
        {
            pin.Free();
        }
    }

    private static bool IsPrivateChild(
        byte[] descriptor,
        FileSystemSecurity security,
        string currentUserSid
    )
    {
        if (!HasPresentDacl(descriptor))
        {
            return false;
        }
        if (security.AreAccessRulesProtected)
        {
            return false;
        }
        string owner = GetOwnerSidValue(security);
        if (!IsAllowedSid(owner, currentUserSid))
        {
            return false;
        }
        bool currentUserFullControl = false;
        int ruleCount = 0;
        foreach (AuthorizationRule rule in security.GetAccessRules(
            true,
            true,
            typeof(SecurityIdentifier)
        ))
        {
            ruleCount += 1;
            FileSystemAccessRule fsRule = rule as FileSystemAccessRule;
            if (fsRule == null)
            {
                return false;
            }
            SecurityIdentifier sid = fsRule.IdentityReference as SecurityIdentifier;
            if (sid == null || !IsAllowedSid(sid.Value, currentUserSid))
            {
                return false;
            }
            if (!fsRule.IsInherited)
            {
                return false;
            }
            if (fsRule.AccessControlType != AccessControlType.Allow)
            {
                return false;
            }
            if (String.Equals(sid.Value, currentUserSid, StringComparison.OrdinalIgnoreCase) &&
                (fsRule.FileSystemRights & FileSystemRights.FullControl) == FileSystemRights.FullControl)
            {
                currentUserFullControl = true;
            }
        }
        return ruleCount > 0 && currentUserFullControl;
    }

    private static void AssertPrivateChild(
        FreeproxyVerifiedHandle handle,
        string currentUserSid
    )
    {
        byte[] descriptor = handle.ReadSecurityDescriptor();
        FileSystemSecurity security = CreateFileSystemSecurity(descriptor, handle.IsDirectory);
        if (!HasPresentDacl(descriptor))
        {
            throw new IOException("DACL is missing on " + handle.FinalPath);
        }
        string owner = GetOwnerSidValue(security);
        if (!IsAllowedSid(owner, currentUserSid))
        {
            throw new IOException("Owner SID " + owner + " is not allowed on " + handle.FinalPath);
        }
        bool currentUserFullControl = false;
        foreach (AuthorizationRule rule in security.GetAccessRules(
            true,
            true,
            typeof(SecurityIdentifier)
        ))
        {
            FileSystemAccessRule fsRule = rule as FileSystemAccessRule;
            if (fsRule == null)
            {
                throw new IOException("Unexpected ACL rule on " + handle.FinalPath);
            }
            if (!fsRule.IsInherited)
            {
                throw new IOException("Explicit ACL rule on " + handle.FinalPath);
            }
            if (fsRule.AccessControlType != AccessControlType.Allow)
            {
                throw new IOException("Non-allow ACL rule on " + handle.FinalPath);
            }
            SecurityIdentifier sid = fsRule.IdentityReference as SecurityIdentifier;
            if (sid == null || !IsAllowedSid(sid.Value, currentUserSid))
            {
                throw new IOException("Unexpected ACL SID on " + handle.FinalPath);
            }
            if (String.Equals(sid.Value, currentUserSid, StringComparison.OrdinalIgnoreCase) &&
                (fsRule.FileSystemRights & FileSystemRights.FullControl) == FileSystemRights.FullControl)
            {
                currentUserFullControl = true;
            }
        }
        if (!currentUserFullControl)
        {
            throw new IOException("Current user FullControl is missing on " + handle.FinalPath);
        }
    }

    private static void NormalizeChildAcl(
        FreeproxyVerifiedHandle handle,
        string currentUserSid
    )
    {
        byte[] descriptor = handle.ReadSecurityDescriptor();
        FileSystemSecurity security = CreateFileSystemSecurity(descriptor, handle.IsDirectory);
        if (IsPrivateChild(descriptor, security, currentUserSid))
        {
            return;
        }
        string owner = GetOwnerSidValue(security);
        if (!IsAllowedSid(owner, currentUserSid))
        {
            handle.WriteOwner(currentUserSid);
        }
        security.SetAccessRuleProtection(false, false);
        List<FileSystemAccessRule> explicitRules = new List<FileSystemAccessRule>();
        foreach (AuthorizationRule rule in security.GetAccessRules(
            true,
            false,
            typeof(SecurityIdentifier)
        ))
        {
            FileSystemAccessRule fsRule = rule as FileSystemAccessRule;
            if (fsRule != null)
            {
                explicitRules.Add(fsRule);
            }
        }
        foreach (FileSystemAccessRule rule in explicitRules)
        {
            security.RemoveAccessRuleSpecific(rule);
        }
        handle.WriteSecurityDescriptor(security.GetSecurityDescriptorBinaryForm(), false);
        AssertPrivateChild(handle, currentUserSid);
    }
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
    $text = $Value.Trim()
    if ($text.StartsWith('\\?\UNC\', [System.StringComparison]::OrdinalIgnoreCase)) {
        $text = '\\' + $text.Substring(8)
    } elseif ($text.StartsWith('\\?\', [System.StringComparison]::Ordinal)) {
        $text = $text.Substring(4)
    }
    if ([string]::IsNullOrWhiteSpace($text)) {
        return $null
    }
    $full = [System.IO.Path]::GetFullPath($text)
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
    $length = [FreeproxyFsNative]::GetLongPathNameW(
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

function Test-SamePath {
    param(
        [string]$Left,
        [string]$Right
    )

    $leftPath = Get-NormalizedFullPath -Value $Left
    $rightPath = Get-NormalizedFullPath -Value $Right
    if ($null -eq $leftPath -or $null -eq $rightPath) {
        return $false
    }
    return [string]::Equals(
        $leftPath,
        $rightPath,
        [System.StringComparison]::OrdinalIgnoreCase
    )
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

function New-PrivateRepairTemp {
    param(
        [Parameter(Mandatory = $true)]
        [string]$ParentFinal
    )

    return [FreeproxyFsNative]::CreatePrivateTemp($ParentFinal)
}

# Allow dot-sourcing in tests without touching the filesystem.
if ($MyInvocation.InvocationName -eq '.') {
    return
}

$rootHandle = $null
try {
    $normalizedInput = Get-NormalizedFullPath -Value $Path
    if ([string]::IsNullOrWhiteSpace($normalizedInput)) {
        throw "FP_HOME path is invalid: $Path"
    }
    $lexicalLongPath = Get-CanonicalLongPath -Value $normalizedInput
    if ([string]::IsNullOrWhiteSpace($lexicalLongPath)) {
        throw "Cannot resolve the canonical path for FP_HOME: $Path"
    }
    $volumeRoot = [System.IO.Path]::GetPathRoot($lexicalLongPath)
    $trimChars = [char[]]@('\', '/')
    if ($lexicalLongPath.TrimEnd($trimChars) -eq $volumeRoot.TrimEnd($trimChars)) {
        throw 'FP_HOME must not be a drive or share root.'
    }

    $rootHandle = [FreeproxyFsNative]::OpenAcl(
        $lexicalLongPath,
        $null,
        $null,
        $true,
        $false
    )
    $fullPath = [FreeproxyFsNative]::NormalizePath($rootHandle.FinalPath)
    if (-not (Test-SamePath -Left $lexicalLongPath -Right $fullPath)) {
        throw ("FP_HOME resolves through a reparse point, symbolic link or junction, " +
            "or an alias (subst/mapped drive): $Path -> $fullPath")
    }
    $finalVolumeRoot = [System.IO.Path]::GetPathRoot($fullPath)
    if ($fullPath.TrimEnd($trimChars) -eq $finalVolumeRoot.TrimEnd($trimChars)) {
        throw 'FP_HOME must not be a drive or share root.'
    }

    $protectedPaths = @()
    foreach ($envName in @('USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'TEMP', 'TMP')) {
        $value = [System.Environment]::GetEnvironmentVariable($envName)
        if ([string]::IsNullOrWhiteSpace($value)) {
            continue
        }
        $canonical = Get-CanonicalLongPath -Value $value
        $realPath = $null
        if (-not [string]::IsNullOrWhiteSpace($canonical)) {
            $realPath = [FreeproxyFsNative]::GetRealPathOrNull($canonical)
        }
        if (-not [string]::IsNullOrWhiteSpace($realPath)) {
            $protectedPaths += $realPath
        } elseif (-not [string]::IsNullOrWhiteSpace($canonical)) {
            $protectedPaths += $canonical
        } else {
            $protectedPaths += $value
        }
    }
    if (Test-DangerousRootPath -Candidate $fullPath -ProtectedPaths $protectedPaths) {
        throw "Refusing to change ACLs on a profile/app-data directory or its ancestor: $fullPath"
    }

    $marker = Join-Path $fullPath '.freeproxy-acl-v2'
    $ownerSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $allowedSidValues = @($ownerSid.Value, 'S-1-5-18', 'S-1-5-32-544')

    function ConvertTo-FileSystemSecurity {
        param(
            [Parameter(Mandatory = $true)]
            [byte[]]$Descriptor,
            [bool]$IsDirectory
        )

        $security = if ($IsDirectory) {
            New-Object System.Security.AccessControl.DirectorySecurity
        } else {
            New-Object System.Security.AccessControl.FileSecurity
        }
        $security.SetSecurityDescriptorBinaryForm($Descriptor)
        return $security
    }

    function Get-OwnerSidValue {
        param(
            [Parameter(Mandatory = $true)]
            [System.Security.AccessControl.FileSystemSecurity]$Acl
        )

        return $Acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
    }

    function Assert-PrivateSecurity {
        param(
            [Parameter(Mandatory = $true)]
            [string]$Label,
            [Parameter(Mandatory = $true)]
            [System.Security.AccessControl.FileSystemSecurity]$Security,
            [bool]$RequireCurrentUserFullControl = $true
        )

        $owner = Get-OwnerSidValue -Acl $Security
        if (-not (Test-PrivateOwnerSid -Sid $owner)) {
            throw "Owner SID $owner of $Label is not allowed (expected current user, SYSTEM or Administrators)."
        }
        $currentFullControl = $false
        $fullRights = [System.Security.AccessControl.FileSystemRights]::FullControl
        $rules = $Security.GetAccessRules(
            $true,
            $true,
            [System.Security.Principal.SecurityIdentifier]
        )
        foreach ($rule in $rules) {
            $ruleSid = $rule.IdentityReference.Value
            if ($ruleSid -notin $allowedSidValues) {
                throw "Unexpected ACL SID $ruleSid on $Label."
            }
            if ($rule.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Allow -and
                $ruleSid -eq $ownerSid.Value -and
                $rule.FileSystemRights -eq $fullRights) {
                $currentFullControl = $true
            }
        }
        if ($RequireCurrentUserFullControl -and -not $currentFullControl) {
            throw "Current user FullControl is missing on $Label."
        }
    }

    function Set-HandlePrivateAcl {
        param(
            [Parameter(Mandatory = $true)]
            $Handle,
            [bool]$IsRoot
        )

        $descriptor = $Handle.ReadSecurityDescriptor()
        $security = ConvertTo-FileSystemSecurity -Descriptor $descriptor -IsDirectory $Handle.IsDirectory
        $owner = Get-OwnerSidValue -Acl $security
        if ($IsRoot) {
            if (Test-PrivateOwnerSid -Sid $owner) {
                $ownerObject = $security.GetOwner([System.Security.Principal.SecurityIdentifier])
            } else {
                $Handle.WriteOwner($ownerSid.Value)
                $ownerObject = [System.Security.Principal.SecurityIdentifier]::new($ownerSid.Value)
            }
            $newSecurity = New-PrivateRootSecurity -OwnerSid $ownerObject
            $Handle.WriteSecurityDescriptor($newSecurity.GetSecurityDescriptorBinaryForm(), $false)
            $verified = ConvertTo-FileSystemSecurity -Descriptor $Handle.ReadSecurityDescriptor() -IsDirectory $Handle.IsDirectory
            if (-not $verified.AreAccessRulesProtected) {
                throw "Root DACL is not protected: $($Handle.FinalPath)"
            }
        } else {
            if (-not (Test-PrivateOwnerSid -Sid $owner)) {
                $Handle.WriteOwner($ownerSid.Value)
            }
            $security.SetAccessRuleProtection($false, $false)
            $explicitRules = @(
                $security.GetAccessRules(
                    $true,
                    $false,
                    [System.Security.Principal.SecurityIdentifier]
                )
            )
            foreach ($rule in $explicitRules) {
                $security.RemoveAccessRuleSpecific($rule)
            }
            $Handle.WriteSecurityDescriptor($security.GetSecurityDescriptorBinaryForm(), $false)
            $verified = ConvertTo-FileSystemSecurity -Descriptor $Handle.ReadSecurityDescriptor() -IsDirectory $Handle.IsDirectory
        }
        Assert-PrivateSecurity -Label $Handle.FinalPath -Security $verified -RequireCurrentUserFullControl $true
    }

    function Set-PrivateMarker {
        param(
            [Parameter(Mandatory = $true)]
            [string]$MarkerPath,
            [Parameter(Mandatory = $true)]
            [string]$ExpectedParentFinal,
            [Parameter(Mandatory = $true)]
            [string]$MarkerName
        )

        $existing = $null
        $handle = $null
        try {
            $existing = [FreeproxyFsNative]::TryOpenMarker(
                $MarkerPath,
                $ExpectedParentFinal,
                $MarkerName
            )
            if ($null -ne $existing) {
                if ($existing.NumberOfLinks -ne 1) {
                    # Never write through or relabel a hard-linked marker; unlink it.
                    $existing.UnlinkEntryOnCloseIgnoringReadOnly()
                    $existing.Dispose()
                    $existing = $null
                } else {
                    $existingSecurity = ConvertTo-FileSystemSecurity -Descriptor $existing.ReadSecurityDescriptor() -IsDirectory $false
                    $existingOwner = Get-OwnerSidValue -Acl $existingSecurity
                    if (-not (Test-MarkerOwnerAllowed -Sid $existingOwner)) {
                        $existing.UnlinkEntryOnCloseIgnoringReadOnly()
                        $existing.Dispose()
                        $existing = $null
                    } else {
                        $handle = $existing
                        $existing = $null
                    }
                }
            }
            if ($null -eq $handle) {
                $handle = [FreeproxyFsNative]::CreateMarker(
                    $MarkerPath,
                    $ExpectedParentFinal,
                    $MarkerName
                )
            }
            if ($handle.NumberOfLinks -ne 1) {
                throw "Refusing to write ACL marker with $($handle.NumberOfLinks) hard links."
            }
            $content = Get-MarkerContent -OwnerSidValue $ownerSid.Value -FullPath $fullPath
            $encoding = [System.Text.UTF8Encoding]::new($false)
            $bytes = $encoding.GetBytes($content)
            $handle.WriteAllBytes($bytes)
            Set-HandlePrivateAcl -Handle $handle -IsRoot $false
            $stored = $encoding.GetString($handle.ReadAllBytes())
            if ($stored -cne $content) {
                throw 'ACL marker content verification failed.'
            }
            $verified = ConvertTo-FileSystemSecurity -Descriptor $handle.ReadSecurityDescriptor() -IsDirectory $false
            $markerOwner = Get-OwnerSidValue -Acl $verified
            if (-not (Test-MarkerOwnerAllowed -Sid $markerOwner)) {
                throw "ACL marker owner is not allowed: $markerOwner"
            }
            Assert-PrivateSecurity -Label $MarkerPath -Security $verified -RequireCurrentUserFullControl $true
        } finally {
            if ($null -ne $existing) {
                $existing.Dispose()
            }
            if ($null -ne $handle) {
                $handle.Dispose()
            }
        }
    }

    function Remove-LegacyMarker {
        param(
            [Parameter(Mandatory = $true)]
            [string]$ExpectedParentFinal
        )

        $legacyPath = Join-Path $ExpectedParentFinal '.freeproxy-acl-v1'
        $legacyHandle = $null
        try {
            $legacyHandle = [FreeproxyFsNative]::TryOpenMarker(
                $legacyPath,
                $ExpectedParentFinal,
                '.freeproxy-acl-v1'
            )
            if ($null -ne $legacyHandle) {
                $legacyHandle.UnlinkEntryOnCloseIgnoringReadOnly()
            }
        } finally {
            if ($null -ne $legacyHandle) {
                $legacyHandle.Dispose()
            }
        }
    }

    [FreeproxyFsNative]::AssertIdentity($rootHandle, $fullPath)
    # Pre-ACL scan of pre-existing hard links and unopenable children before
    # any ACL write: marker hard links are unlinked so changing a
    # directory DACL cannot propagate inherited ACEs to a victim through them,
    # hard-linked files strictly inside venv/ or uv-cache/ are replaced by
    # independent copies, and any other hard link or unopenable entry fails
    # closed before the root DACL write. Concurrent replacement during the run
    # is outside the guarantee of this script.
    [FreeproxyFsNative]::PrepareTree($rootHandle)
    [FreeproxyFsNative]::AssertIdentity($rootHandle, $fullPath)
    Set-HandlePrivateAcl -Handle $rootHandle -IsRoot $true
    [FreeproxyFsNative]::AssertIdentity($rootHandle, $fullPath)
    [FreeproxyFsNative]::NormalizeTree($rootHandle, $ownerSid.Value)
    [FreeproxyFsNative]::AssertIdentity($rootHandle, $fullPath)
    Set-PrivateMarker -MarkerPath $marker -ExpectedParentFinal $fullPath -MarkerName '.freeproxy-acl-v2'
    Remove-LegacyMarker -ExpectedParentFinal $fullPath
    [FreeproxyFsNative]::AssertIdentity($rootHandle, $fullPath)
} finally {
    if ($null -ne $rootHandle) {
        $rootHandle.Dispose()
    }
}
