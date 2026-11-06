# Shared implementation for the Windows deployment commands. Importing this module
# performs no installation, selection, config write, or daemon operation.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# In-process native launch binding. The C# source is compiled lazily by
# Initialize-NexusNativeLaunch on the first Start; importing this module performs
# no compilation and no native call.
$script:NexusNativeLaunchSource = @'
using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

namespace WorkflowyNexus.Native
{
    internal static class NativeMethods
    {
        internal const uint DETACHED_PROCESS = 0x00000008;
        internal const uint CREATE_NEW_PROCESS_GROUP = 0x00000200;
        internal const uint CREATE_SUSPENDED = 0x00000004;
        internal const uint CREATE_UNICODE_ENVIRONMENT = 0x00000400;
        internal const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
        internal const uint STARTF_USESTDHANDLES = 0x00000100;

        internal const uint GENERIC_READ = 0x80000000;
        internal const uint GENERIC_WRITE = 0x40000000;
        internal const uint FILE_READ_DATA = 0x00000001;
        internal const uint FILE_APPEND_DATA = 0x00000004;
        internal const uint FILE_READ_ATTRIBUTES = 0x00000080;
        internal const uint SYNCHRONIZE = 0x00100000;
        internal const uint DELETE = 0x00010000;
        internal const uint FILE_SHARE_READ = 0x00000001;
        internal const uint FILE_SHARE_WRITE = 0x00000002;
        internal const uint FILE_SHARE_DELETE = 0x00000004;
        internal const uint OPEN_EXISTING = 3;
        internal const uint CREATE_NEW = 1;
        internal const uint FILE_ATTRIBUTE_NORMAL = 0x00000080;
        internal const uint INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF;

        internal const uint WAIT_OBJECT_0 = 0x00000000;
        internal const uint WAIT_TIMEOUT = 0x00000102;
        internal const uint DUPLICATE_SAME_ACCESS = 0x00000002;
        internal const uint PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002;
        internal const int FileRenameInfo = 3;

        internal static readonly IntPtr INVALID_HANDLE_VALUE = new IntPtr(-1);

        [StructLayout(LayoutKind.Sequential)]
        internal struct SECURITY_ATTRIBUTES
        {
            public int nLength;
            public IntPtr lpSecurityDescriptor;
            public int bInheritHandle;
        }

        [StructLayout(LayoutKind.Sequential)]
        internal struct STARTUPINFOEXW
        {
            public int cb;
            public IntPtr lpReserved;
            public IntPtr lpDesktop;
            public IntPtr lpTitle;
            public int dwX;
            public int dwY;
            public int dwXSize;
            public int dwYSize;
            public int dwXCountChars;
            public int dwYCountChars;
            public int dwFillAttribute;
            public int dwFlags;
            public short wShowWindow;
            public short cbReserved2;
            public IntPtr lpReserved2;
            public IntPtr hStdInput;
            public IntPtr hStdOutput;
            public IntPtr hStdError;
            public IntPtr lpAttributeList;
        }

        [StructLayout(LayoutKind.Sequential)]
        internal struct PROCESS_INFORMATION
        {
            public IntPtr hProcess;
            public IntPtr hThread;
            public uint dwProcessId;
            public uint dwThreadId;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        internal static extern IntPtr CreateFileW(string lpFileName, uint dwDesiredAccess, uint dwShareMode,
            ref SECURITY_ATTRIBUTES lpSecurityAttributes, uint dwCreationDisposition, uint dwFlagsAndAttributes,
            IntPtr hTemplateFile);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool CloseHandle(IntPtr hObject);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool DuplicateHandle(IntPtr hSourceProcessHandle, IntPtr hSourceHandle,
            IntPtr hTargetProcessHandle, out IntPtr lpTargetHandle, uint dwDesiredAccess,
            [MarshalAs(UnmanagedType.Bool)] bool bInheritHandle, uint dwOptions);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool CreateProcessW(string lpApplicationName, StringBuilder lpCommandLine,
            IntPtr lpProcessAttributes, IntPtr lpThreadAttributes,
            [MarshalAs(UnmanagedType.Bool)] bool bInheritHandles, uint dwCreationFlags, IntPtr lpEnvironment,
            string lpCurrentDirectory, ref STARTUPINFOEXW lpStartupInfo,
            out PROCESS_INFORMATION lpProcessInformation);

        [DllImport("kernel32.dll", SetLastError = true)]
        internal static extern uint ResumeThread(IntPtr hThread);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool TerminateProcess(IntPtr hProcess, uint uExitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        internal static extern uint WaitForSingleObject(IntPtr hHandle, uint dwMilliseconds);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool GetExitCodeProcess(IntPtr hProcess, out uint lpExitCode);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool SetFileInformationByHandle(IntPtr hFile, int fileInformationClass,
            IntPtr lpFileInformation, uint dwBufferSize);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool MoveFileExW(string lpExistingFileName, string lpNewFileName, uint dwFlags);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        internal static extern uint GetFileAttributesW(string lpFileName);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool InitializeProcThreadAttributeList(IntPtr lpAttributeList, int dwAttributeCount,
            int dwFlags, ref IntPtr lpSize);

        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        internal static extern bool UpdateProcThreadAttribute(IntPtr lpAttributeList, uint dwFlags, IntPtr attribute,
            IntPtr lpValue, IntPtr cbSize, IntPtr lpPreviousValue, IntPtr lpReturnSize);

        [DllImport("kernel32.dll")]
        internal static extern void DeleteProcThreadAttributeList(IntPtr lpAttributeList);

        [DllImport("kernel32.dll")]
        internal static extern IntPtr GetCurrentProcess();
    }

    /// <summary>
    /// The live descriptor for one detached daemon started by
    /// <see cref="NexusNativeLauncher.Start"/>. It mirrors the written launch/handle
    /// contract of workflowy_mcp.daemon_launch: HasExited asks WaitForSingleObject
    /// first (an exit code of 259 is never treated as "still running" by itself),
    /// there is no deadline and no kill, and Dispose closes the observation handle
    /// only, which does not affect the running daemon.
    /// </summary>
    public sealed class NexusNativeDaemon : IDisposable
    {
        private readonly object _sync = new object();
        private IntPtr _process;
        private readonly int _id;
        private bool _hasExited;
        private bool _exitCodeRead;
        private int _exitCode;

        internal NexusNativeDaemon(IntPtr process, uint processId, string logPath, string loggingError)
        {
            _process = process;
            _id = unchecked((int)processId);
            LogPath = logPath;
            LoggingError = loggingError;
        }

        public int Id { get { return _id; } }

        public string LogPath { get; private set; }

        public string LoggingError { get; private set; }

        public bool HasExited
        {
            get
            {
                lock (_sync)
                {
                    if (_hasExited) { return true; }
                    if (_process == IntPtr.Zero || _process == NativeMethods.INVALID_HANDLE_VALUE) { return false; }
                    uint wait = NativeMethods.WaitForSingleObject(_process, 0);
                    if (wait == NativeMethods.WAIT_TIMEOUT) { return false; }
                    if (wait != NativeMethods.WAIT_OBJECT_0)
                    {
                        throw new Win32Exception(Marshal.GetLastWin32Error(),
                            "WaitForSingleObject failed with " + wait);
                    }
                    _hasExited = true;
                    ReadExitCodeLocked();
                    return true;
                }
            }
        }

        public int ExitCode
        {
            get
            {
                lock (_sync)
                {
                    if (!_hasExited)
                    {
                        throw new InvalidOperationException("The daemon process is still running; there is no exit code yet.");
                    }
                    ReadExitCodeLocked();
                    return _exitCode;
                }
            }
        }

        public void Refresh()
        {
            if (!HasExited) { return; }
        }

        private void ReadExitCodeLocked()
        {
            if (_exitCodeRead) { return; }
            if (_process == IntPtr.Zero)
            {
                throw new ObjectDisposedException("NexusNativeDaemon");
            }
            uint code;
            if (!NativeMethods.GetExitCodeProcess(_process, out code))
            {
                throw new Win32Exception(Marshal.GetLastWin32Error(), "GetExitCodeProcess failed");
            }
            _exitCode = unchecked((int)code);
            _exitCodeRead = true;
        }

        public void Dispose()
        {
            lock (_sync)
            {
                if (_process != IntPtr.Zero && _process != NativeMethods.INVALID_HANDLE_VALUE)
                {
                    NativeMethods.CloseHandle(_process);
                }
                _process = IntPtr.Zero;
            }
        }
    }

    /// <summary>
    /// In-process CreateProcessW binding for the detached NEXUS daemon. The launch
    /// sequence is launch contract v1 in workflowy_mcp.daemon_launch:
    /// one append-only file opened before resume, DETACHED|NEW_PROCESS_GROUP|
    /// SUSPENDED|UNICODE_ENV|EXTENDED_STARTUP, STARTF_USESTDHANDLES with an exact
    /// three-handle inherit list (NUL stdin and the two output handles), a
    /// pending-name to actual-PID rename through SetFileInformationByHandle, a
    /// noninherited DELETE rename handle closed before resume, and a read-lifetime
    /// handle duplicated noninheritable into the suspended child. Storage failures
    /// are diagnostic entries, never a refusal to start.
    /// </summary>
    public static class NexusNativeLauncher
    {
        public static NexusNativeDaemon Start(string applicationPath, string[] argv, string workingDirectory,
            string logDirectory, string initialLoggingError = null)
        {
            if (string.IsNullOrEmpty(applicationPath)) { throw new ArgumentNullException("applicationPath"); }
            if (argv == null || argv.Length == 0)
            {
                throw new ArgumentException("argv must start with the logical interpreter path.", "argv");
            }
            if (string.IsNullOrEmpty(workingDirectory)) { throw new ArgumentNullException("workingDirectory"); }

            List<string> loggingErrors = new List<string>();
            if (!string.IsNullOrEmpty(initialLoggingError)) { loggingErrors.Add(initialLoggingError); }
            List<IntPtr> ownedHandles = new List<IntPtr>();
            IntPtr nulHandle = IntPtr.Zero;
            IntPtr logHandle = IntPtr.Zero;
            IntPtr stderrHandle = IntPtr.Zero;
            IntPtr renameHandle = IntPtr.Zero;
            IntPtr processHandle = IntPtr.Zero;
            IntPtr threadHandle = IntPtr.Zero;
            IntPtr environmentBlock = IntPtr.Zero;
            IntPtr attributeList = IntPtr.Zero;
            GCHandle pinnedHandleArray = default(GCHandle);
            bool attributeListInitialized = false;
            bool processCreated = false;
            bool resumed = false;
            bool deletePendingOnFailure = false;
            string pendingPath = null;
            string logPath = null;

            try
            {
                NativeMethods.SECURITY_ATTRIBUTES inheritable = MakeSecurityAttributes(1);
                NativeMethods.SECURITY_ATTRIBUTES nonInheritable = MakeSecurityAttributes(0);

                nulHandle = OpenNul(NativeMethods.GENERIC_READ, inheritable);
                if (nulHandle == NativeMethods.INVALID_HANDLE_VALUE)
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "open NUL stdin failed");
                }
                ownedHandles.Add(nulHandle);

                if (!string.IsNullOrEmpty(logDirectory))
                {
                    try
                    {
                        Directory.CreateDirectory(logDirectory);
                    }
                    catch (Exception directoryError)
                    {
                        loggingErrors.Add("log open: " + logDirectory + ": " + directoryError.Message);
                    }

                    if (Directory.Exists(logDirectory))
                    {
                        string nonce = NewNonce();
                        pendingPath = Path.Combine(logDirectory, "workflowy-mcp-server-pending-" + nonce + ".log.tmp");
                        IntPtr candidate = NativeMethods.CreateFileW(
                            pendingPath,
                            NativeMethods.FILE_APPEND_DATA | NativeMethods.SYNCHRONIZE | NativeMethods.FILE_READ_ATTRIBUTES,
                            NativeMethods.FILE_SHARE_READ | NativeMethods.FILE_SHARE_WRITE | NativeMethods.FILE_SHARE_DELETE,
                            ref inheritable, NativeMethods.CREATE_NEW, NativeMethods.FILE_ATTRIBUTE_NORMAL, IntPtr.Zero);
                        if (candidate != NativeMethods.INVALID_HANDLE_VALUE)
                        {
                            logHandle = candidate;
                            ownedHandles.Add(logHandle);
                            logPath = pendingPath;
                            deletePendingOnFailure = true;
                        }
                        else
                        {
                            loggingErrors.Add("log open: " + pendingPath + ": " + LastError());
                            pendingPath = null;
                        }
                    }
                }
                else if (string.IsNullOrEmpty(initialLoggingError))
                {
                    loggingErrors.Add("log open: log directory unresolved; starting with NUL output");
                }

                IntPtr stdoutHandle = logHandle;
                if (stdoutHandle == IntPtr.Zero)
                {
                    stdoutHandle = OpenNul(NativeMethods.GENERIC_WRITE, inheritable);
                    if (stdoutHandle == NativeMethods.INVALID_HANDLE_VALUE)
                    {
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "open NUL stdout failed");
                    }
                    ownedHandles.Add(stdoutHandle);
                }

                if (!NativeMethods.DuplicateHandle(NativeMethods.GetCurrentProcess(), stdoutHandle,
                        NativeMethods.GetCurrentProcess(), out stderrHandle, 0, true,
                        NativeMethods.DUPLICATE_SAME_ACCESS))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "duplicate stderr handle failed");
                }
                ownedHandles.Add(stderrHandle);

                if (logHandle != IntPtr.Zero)
                {
                    renameHandle = NativeMethods.CreateFileW(pendingPath,
                        NativeMethods.DELETE | NativeMethods.SYNCHRONIZE | NativeMethods.FILE_READ_ATTRIBUTES,
                        NativeMethods.FILE_SHARE_READ | NativeMethods.FILE_SHARE_WRITE | NativeMethods.FILE_SHARE_DELETE,
                        ref nonInheritable, NativeMethods.OPEN_EXISTING, NativeMethods.FILE_ATTRIBUTE_NORMAL,
                        IntPtr.Zero);
                    if (renameHandle == NativeMethods.INVALID_HANDLE_VALUE)
                    {
                        renameHandle = IntPtr.Zero;
                        loggingErrors.Add("log rename handle: " + LastError());
                    }
                    else
                    {
                        ownedHandles.Add(renameHandle);
                    }
                }

                IntPtr stdinHandle = nulHandle;
                IntPtr stderrStream = stderrHandle;

                environmentBlock = BuildEnvironmentBlock(argv[0]);

                StringBuilder commandLine = new StringBuilder();
                for (int index = 0; index < argv.Length; index++)
                {
                    if (index > 0) { commandLine.Append(' '); }
                    commandLine.Append(QuoteArgument(argv[index]));
                }

                List<IntPtr> inheritedHandleList = new List<IntPtr>();
                AddInheritedHandle(inheritedHandleList, stdinHandle);
                AddInheritedHandle(inheritedHandleList, stdoutHandle);
                AddInheritedHandle(inheritedHandleList, stderrStream);
                IntPtr[] inheritedHandles = inheritedHandleList.ToArray();
                bool extendedStartup = inheritedHandles.Length > 0;

                IntPtr attributeSize = IntPtr.Zero;
                if (extendedStartup)
                {
                    NativeMethods.InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref attributeSize);
                    if (attributeSize == IntPtr.Zero)
                    {
                        throw new Win32Exception(Marshal.GetLastWin32Error(),
                            "InitializeProcThreadAttributeList could not size its attribute list");
                    }
                    attributeList = Marshal.AllocHGlobal(attributeSize);
                    if (!NativeMethods.InitializeProcThreadAttributeList(attributeList, 1, 0, ref attributeSize))
                    {
                        throw new Win32Exception(Marshal.GetLastWin32Error(),
                            "InitializeProcThreadAttributeList failed");
                    }
                    attributeListInitialized = true;
                    pinnedHandleArray = GCHandle.Alloc(inheritedHandles, GCHandleType.Pinned);
                    if (!NativeMethods.UpdateProcThreadAttribute(attributeList, 0,
                            new IntPtr(unchecked((int)NativeMethods.PROC_THREAD_ATTRIBUTE_HANDLE_LIST)),
                            pinnedHandleArray.AddrOfPinnedObject(),
                            new IntPtr(inheritedHandles.Length * IntPtr.Size), IntPtr.Zero, IntPtr.Zero))
                    {
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "UpdateProcThreadAttribute failed");
                    }
                }

                NativeMethods.STARTUPINFOEXW startup = new NativeMethods.STARTUPINFOEXW();
                startup.cb = extendedStartup
                    ? Marshal.SizeOf(typeof(NativeMethods.STARTUPINFOEXW))
                    : Marshal.SizeOf(typeof(NativeMethods.STARTUPINFOEXW)) - IntPtr.Size;
                startup.dwFlags = unchecked((int)NativeMethods.STARTF_USESTDHANDLES);
                startup.hStdInput = stdinHandle;
                startup.hStdOutput = stdoutHandle;
                startup.hStdError = stderrStream;
                startup.lpAttributeList = extendedStartup ? attributeList : IntPtr.Zero;

                uint creationFlags = NativeMethods.DETACHED_PROCESS | NativeMethods.CREATE_NEW_PROCESS_GROUP |
                    NativeMethods.CREATE_SUSPENDED | NativeMethods.CREATE_UNICODE_ENVIRONMENT;
                if (extendedStartup) { creationFlags |= NativeMethods.EXTENDED_STARTUPINFO_PRESENT; }

                NativeMethods.PROCESS_INFORMATION processInfo;
                if (!NativeMethods.CreateProcessW(applicationPath, commandLine, IntPtr.Zero, IntPtr.Zero,
                        extendedStartup, creationFlags, environmentBlock, workingDirectory, ref startup,
                        out processInfo))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error(),
                        "CreateProcessW failed for " + applicationPath);
                }

                processCreated = true;
                processHandle = processInfo.hProcess;
                threadHandle = processInfo.hThread;
                ownedHandles.Add(threadHandle);
                deletePendingOnFailure = false;

                if (logHandle != IntPtr.Zero)
                {
                    string pidName = processInfo.dwProcessId.ToString(CultureInfo.InvariantCulture);
                    string canonicalName = "workflowy-mcp-server-" + pidName + ".log";
                    string canonicalPath = Path.Combine(logDirectory, canonicalName);

                    bool collisionCleared = true;
                    if (renameHandle != IntPtr.Zero && FileAttributesExist(canonicalPath))
                    {
                        string closedName = "workflowy-mcp-server-" + pidName + ".closed-" + UtcStamp() + "-" +
                            NewNonce() + ".log";
                        if (!NativeMethods.MoveFileExW(canonicalPath, Path.Combine(logDirectory, closedName), 0))
                        {
                            collisionCleared = false;
                            loggingErrors.Add("log PID binding: " + canonicalPath + ": " + LastError());
                        }
                    }

                    if (collisionCleared && renameHandle != IntPtr.Zero)
                    {
                        int renameError;
                        if (RenameFileHandle(renameHandle, canonicalPath, out renameError))
                        {
                            logPath = canonicalPath;
                        }
                        else
                        {
                            loggingErrors.Add("log PID binding: " + pendingPath + " -> " + canonicalPath + ": " +
                                new Win32Exception(renameError).Message);
                        }
                    }
                    CloseTracked(ref renameHandle, ownedHandles);

                    IntPtr lifetime = NativeMethods.CreateFileW(logPath,
                        NativeMethods.FILE_READ_DATA | NativeMethods.SYNCHRONIZE | NativeMethods.FILE_READ_ATTRIBUTES,
                        NativeMethods.FILE_SHARE_READ | NativeMethods.FILE_SHARE_WRITE,
                        ref nonInheritable, NativeMethods.OPEN_EXISTING, NativeMethods.FILE_ATTRIBUTE_NORMAL,
                        IntPtr.Zero);
                    if (lifetime == NativeMethods.INVALID_HANDLE_VALUE)
                    {
                        loggingErrors.Add("log lifetime handle: " + LastError());
                    }
                    else
                    {
                        IntPtr childLifetime;
                        if (!NativeMethods.DuplicateHandle(NativeMethods.GetCurrentProcess(), lifetime, processHandle,
                                out childLifetime, 0, false, NativeMethods.DUPLICATE_SAME_ACCESS))
                        {
                            loggingErrors.Add("log lifetime handle: " + LastError());
                        }
                        NativeMethods.CloseHandle(lifetime);
                    }
                }

                uint resumeResult = NativeMethods.ResumeThread(threadHandle);
                if (resumeResult == 0xFFFFFFFF)
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error(), "ResumeThread failed");
                }
                resumed = true;
                CloseTracked(ref threadHandle, ownedHandles);

                string loggingError = loggingErrors.Count == 0 ? null : string.Join("; ", loggingErrors.ToArray());
                NexusNativeDaemon daemon = new NexusNativeDaemon(processHandle, processInfo.dwProcessId, logPath,
                    loggingError);
                processHandle = IntPtr.Zero;
                return daemon;
            }
            catch
            {
                if (processCreated && processHandle != IntPtr.Zero)
                {
                    try
                    {
                        if (!resumed)
                        {
                            // Only an owned process that never executed, not a
                            // running-daemon termination or readiness policy.
                            if (!NativeMethods.TerminateProcess(processHandle, 1))
                                throw new Win32Exception(Marshal.GetLastWin32Error(), "unstarted process cleanup failed");
                            if (NativeMethods.WaitForSingleObject(processHandle, 0xFFFFFFFF) != NativeMethods.WAIT_OBJECT_0)
                                throw new Win32Exception(Marshal.GetLastWin32Error(), "unstarted process cleanup wait failed");
                            deletePendingOnFailure = true;
                            if (logPath != null) { pendingPath = logPath; }
                        }
                    }
                    finally
                    {
                        NativeMethods.CloseHandle(processHandle);
                        processHandle = IntPtr.Zero;
                    }
                }
                throw;
            }
            finally
            {
                if (pinnedHandleArray.IsAllocated) { pinnedHandleArray.Free(); }
                if (attributeList != IntPtr.Zero)
                {
                    if (attributeListInitialized) { NativeMethods.DeleteProcThreadAttributeList(attributeList); }
                    Marshal.FreeHGlobal(attributeList);
                }
                if (environmentBlock != IntPtr.Zero) { Marshal.FreeHGlobal(environmentBlock); }
                foreach (IntPtr handle in ownedHandles)
                {
                    if (handle != IntPtr.Zero && handle != NativeMethods.INVALID_HANDLE_VALUE)
                    {
                        NativeMethods.CloseHandle(handle);
                    }
                }
                if (deletePendingOnFailure && pendingPath != null)
                {
                    try { File.Delete(pendingPath); }
                    catch { }
                }
            }
        }

        private static NativeMethods.SECURITY_ATTRIBUTES MakeSecurityAttributes(int inherit)
        {
            NativeMethods.SECURITY_ATTRIBUTES attributes = new NativeMethods.SECURITY_ATTRIBUTES();
            attributes.nLength = Marshal.SizeOf(typeof(NativeMethods.SECURITY_ATTRIBUTES));
            attributes.lpSecurityDescriptor = IntPtr.Zero;
            attributes.bInheritHandle = inherit;
            return attributes;
        }

        private static IntPtr OpenNul(uint access, NativeMethods.SECURITY_ATTRIBUTES inheritable)
        {
            return NativeMethods.CreateFileW("NUL", access,
                NativeMethods.FILE_SHARE_READ | NativeMethods.FILE_SHARE_WRITE, ref inheritable,
                NativeMethods.OPEN_EXISTING, NativeMethods.FILE_ATTRIBUTE_NORMAL, IntPtr.Zero);
        }

        private static void AddInheritedHandle(List<IntPtr> handles, IntPtr handle)
        {
            if (handle == IntPtr.Zero || handle == NativeMethods.INVALID_HANDLE_VALUE) { return; }
            if (!handles.Contains(handle)) { handles.Add(handle); }
        }

        private static IntPtr BuildEnvironmentBlock(string venvPythonPath)
        {
            SortedDictionary<string, string> entries =
                new SortedDictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (DictionaryEntry entry in Environment.GetEnvironmentVariables())
            {
                string name = (string)entry.Key;
                if (string.Equals(name, "__PYVENV_LAUNCHER__", StringComparison.OrdinalIgnoreCase)) { continue; }
                entries[name] = (string)entry.Value;
            }
            entries["__PYVENV_LAUNCHER__"] = venvPythonPath;

            StringBuilder block = new StringBuilder();
            foreach (KeyValuePair<string, string> entry in entries)
            {
                block.Append(entry.Key);
                block.Append('=');
                block.Append(entry.Value);
                block.Append('\0');
            }
            block.Append('\0');
            return Marshal.StringToHGlobalUni(block.ToString());
        }

        private static string QuoteArgument(string value)
        {
            if (value == null) { return "\"\""; }
            if (value.Length == 0) { return "\"\""; }

            bool needsQuotes = false;
            for (int index = 0; index < value.Length; index++)
            {
                char current = value[index];
                if (current == ' ' || current == '\t' || current == '\n' || current == '\v' || current == '"')
                {
                    needsQuotes = true;
                    break;
                }
            }
            if (!needsQuotes) { return value; }

            StringBuilder quoted = new StringBuilder();
            quoted.Append('"');
            int backslashes = 0;
            for (int index = 0; index < value.Length; index++)
            {
                char current = value[index];
                if (current == '\\')
                {
                    backslashes++;
                    continue;
                }
                if (current == '"')
                {
                    quoted.Append('\\', backslashes * 2 + 1);
                    quoted.Append('"');
                    backslashes = 0;
                    continue;
                }
                if (backslashes > 0)
                {
                    quoted.Append('\\', backslashes);
                    backslashes = 0;
                }
                quoted.Append(current);
            }
            if (backslashes > 0) { quoted.Append('\\', backslashes * 2); }
            quoted.Append('"');
            return quoted.ToString();
        }

        private static bool FileAttributesExist(string path)
        {
            return NativeMethods.GetFileAttributesW(path) != NativeMethods.INVALID_FILE_ATTRIBUTES;
        }

        private static bool RenameFileHandle(IntPtr renameHandle, string fileName, out int error)
        {
            // Copy UTF-16 code units verbatim, including a filesystem surrogate;
            // an encoder's replacement fallback would name a different file.
            char[] nameChars = fileName.ToCharArray();
            int nameByteCount = checked(nameChars.Length * 2);
            int nameOffset = IntPtr.Size == 8 ? 20 : 4 + IntPtr.Size + 4;
            int structSize = IntPtr.Size == 8 ? 24 : 16;
            // The counted length excludes NUL, but Win32's DOS-to-NT path
            // conversion consumes a terminated string. Keep that WCHAR inside
            // the allocation rather than depending on the following heap bytes.
            int bufferSize = Math.Max(structSize, nameOffset + nameByteCount + sizeof(char));
            IntPtr buffer = Marshal.AllocHGlobal(bufferSize);
            try
            {
                Marshal.Copy(new byte[bufferSize], 0, buffer, bufferSize);
                if (IntPtr.Size == 8)
                {
                    Marshal.WriteInt32(buffer, 16, nameByteCount);
                }
                else
                {
                    Marshal.WriteInt32(buffer, 8, nameByteCount);
                }
                Marshal.Copy(nameChars, 0, new IntPtr(buffer.ToInt64() + nameOffset), nameChars.Length);
                bool renamed = NativeMethods.SetFileInformationByHandle(renameHandle, NativeMethods.FileRenameInfo,
                    buffer, (uint)bufferSize);
                error = renamed ? 0 : Marshal.GetLastWin32Error();
                return renamed;
            }
            finally
            {
                Marshal.FreeHGlobal(buffer);
            }
        }

        private static void CloseTracked(ref IntPtr handle, List<IntPtr> ownedHandles)
        {
            if (handle != IntPtr.Zero && handle != NativeMethods.INVALID_HANDLE_VALUE)
            {
                ownedHandles.Remove(handle);
                NativeMethods.CloseHandle(handle);
            }
            handle = IntPtr.Zero;
        }

        private static string NewNonce()
        {
            return Guid.NewGuid().ToString("N");
        }

        private static string UtcStamp()
        {
            return DateTime.UtcNow.ToString("yyyyMMdd'T'HHmmssffffff'Z'", CultureInfo.InvariantCulture);
        }

        private static string LastError()
        {
            return new Win32Exception(Marshal.GetLastWin32Error()).Message;
        }
    }
}
'@

function Get-NexusDeploymentRoot([string]$DeploymentRoot) {
    if (-not $DeploymentRoot) { $DeploymentRoot = $env:WORKFLOWY_NEXUS_DEPLOYMENT_ROOT }
    if (-not $DeploymentRoot) { $DeploymentRoot = Join-Path $env:LOCALAPPDATA 'workflowy-nexus' }
    return [IO.Path]::GetFullPath($DeploymentRoot)
}

function Get-NexusProperty($Object, [string]$Name, $Default = $null) {
    if ($null -ne $Object -and $Object.PSObject.Properties.Name -contains $Name) {
        return $Object.$Name
    }
    return $Default
}

function Read-NexusJson([string]$Path) {
    return Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
}

function Write-NexusTextAtomically([string]$Path, [string]$Text) {
    $temporary = "$Path.$([Guid]::NewGuid().ToString('N')).tmp"
    try {
        [IO.File]::WriteAllText($temporary, $Text, [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temporary, $Path, [NullString]::Value) }
        else { [IO.File]::Move($temporary, $Path) }
    } finally {
        if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }
}

function Protect-NexusSource([string]$Text) {
    return $Text -replace '(?<=://)[^/@\s]+@', '***@'
}

function Set-NexusProcessEnvironment([string]$Name, $Value) {
    # PowerShell otherwise binds $null to an empty string; newer runtimes keep
    # that as a present-but-empty variable rather than restoring absence.
    if ($null -eq $Value) { [Environment]::SetEnvironmentVariable($Name, [NullString]::Value, 'Process') }
    else { [Environment]::SetEnvironmentVariable($Name, [string]$Value, 'Process') }
}

function Invoke-NexusTool([string]$Executable, [string[]]$Arguments) {
    # Keep stderr OUT of machine-readable stdout (uv freeze reports its Python
    # selection on stderr). Read both concurrently so installers cannot block on
    # a full pipe. This helper is never used to launch the long-lived daemon.
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $Executable
    $info.UseShellExecute = $false
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($argument in $Arguments) { $info.ArgumentList.Add($argument) }
    $process = [Diagnostics.Process]::new()
    $process.StartInfo = $info
    try {
        $null = $process.Start()
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $process.WaitForExit()
        $text = Protect-NexusSource $stdout.GetAwaiter().GetResult().TrimEnd()
        $diagnostic = Protect-NexusSource $stderr.GetAwaiter().GetResult().TrimEnd()
        if ($process.ExitCode -ne 0) {
            throw "$([IO.Path]::GetFileName($Executable)) exited $($process.ExitCode): $diagnostic`n$text"
        }
        if ($diagnostic) { Write-Host $diagnostic }
        return $text
    } finally { $process.Dispose() }
}

function Get-NexusDesktopEntry([string]$DesktopConfigPath) {
    if (-not $DesktopConfigPath) { $DesktopConfigPath = Join-Path $env:APPDATA 'Claude\claude_desktop_config.json' }
    if (-not (Test-Path -LiteralPath $DesktopConfigPath)) { return $null }
    $servers = Get-NexusProperty (Read-NexusJson $DesktopConfigPath) 'mcpServers'
    return Get-NexusProperty $servers 'workflowy'
}

function Get-NexusLaunchSettings([string]$ApiKey, [string]$NexusConfig, [string]$DesktopConfigPath) {
    # Same API-key/config precedence as the original start script. Source is NOT
    # a launch setting: only the selected record chooses executable code.
    $desktop = $null
    try { $desktop = Get-NexusDesktopEntry $DesktopConfigPath }
    catch { Write-Host "Could not read Desktop settings ($($_.Exception.Message)); continuing without them." }
    $desktopEnv = Get-NexusProperty $desktop 'env'
    if (-not $ApiKey) { $ApiKey = $env:WORKFLOWY_API_KEY }
    if (-not $ApiKey) { $ApiKey = Get-NexusProperty $desktopEnv 'WORKFLOWY_API_KEY' }
    if (-not $NexusConfig) { $NexusConfig = $env:WORKFLOWY_NEXUS_CONFIG }
    if (-not $NexusConfig) { $NexusConfig = Get-NexusProperty $desktopEnv 'WORKFLOWY_NEXUS_CONFIG' }
    if (-not $ApiKey) {
        throw 'No Workflowy API key: pass -ApiKey, set WORKFLOWY_API_KEY, or keep it in the Desktop workflowy entry.'
    }
    return @{ WORKFLOWY_API_KEY = $ApiKey; WORKFLOWY_NEXUS_CONFIG = $NexusConfig }
}

function Get-NexusSelectedDeployment([string]$DeploymentRoot) {
    $root = Get-NexusDeploymentRoot $DeploymentRoot
    $path = Join-Path $root 'selected.json'
    if (-not (Test-Path -LiteralPath $path)) {
        throw "No selected NEXUS deployment at $path. Run Update-WorkflowyNexus.ps1 -Revision main (or a full commit SHA) once."
    }
    return Read-NexusJson $path
}

function Get-NexusGitSource([string]$Source, [string]$DesktopConfigPath) {
    if (-not $Source) { $Source = $env:WORKFLOWY_NEXUS_SOURCE }
    if (-not $Source) {
        $desktop = Get-NexusDesktopEntry $DesktopConfigPath
        $Source = Get-NexusProperty (Get-NexusProperty $desktop 'env') 'WORKFLOWY_NEXUS_SOURCE'
        if (-not $Source) {
            $arguments = @(Get-NexusProperty $desktop 'args' @())
            $index = [array]::IndexOf($arguments, '--from')
            if ($index -ge 0 -and $index + 1 -lt $arguments.Count) { $Source = $arguments[$index + 1] }
        }
    }
    if (-not $Source) { $Source = 'git+https://github.com/daniel347x/workflowy-nexus.git' }
    # The revision argument, not a stale @branch in an old host entry, decides.
    return ($Source -replace '^git\+', '' -replace '(\.git)@[^/#]+$', '$1')
}

function Resolve-NexusRevision([string]$Source, [string]$Revision) {
    if ($Revision -match '^[0-9a-fA-F]{40}$') { return $Revision.ToLowerInvariant() }
    if ($Revision -ne 'main') { throw 'Specify -Revision main or a full 40-hex commit SHA.' }
    # Exactly one remote main query. All subsequent install steps use this SHA.
    $remote = Invoke-NexusTool 'git' @('ls-remote', '--exit-code', $Source, 'refs/heads/main')
    if ($remote -notmatch '(?m)^([0-9a-f]{40})\s+refs/heads/main\s*$') {
        throw 'git ls-remote did not return one full main SHA.'
    }
    return $Matches[1]
}

function Get-NexusShimArguments($Entry) {
    $command = [string](Get-NexusProperty $Entry 'command' '')
    $arguments = @(Get-NexusProperty $Entry 'args' @())
    if (-not $command) { return $null }
    if ((Get-NexusProperty $Entry 'type' '') -in @('http', 'sse', 'remote')) { return $null }
    if ([IO.Path]::GetFileNameWithoutExtension($command) -in @('wsl', 'bash', 'sh')) { return $null }
    if ((Get-NexusProperty (Get-NexusProperty $Entry 'env') 'WORKFLOWY_MCP_TRANSPORT' '') -in @('http', 'stdio', 'streamable-http', 'streamable_http')) { return $null }
    for ($i = 0; $i -lt $arguments.Count; $i++) {
        if ($arguments[$i] -eq '--transport' -and $i + 1 -lt $arguments.Count -and $arguments[$i + 1] -ne 'shim') { return $null }
        if ($arguments[$i] -match '^--transport=(?!shim$)') { return $null }
    }
    $leaf = [IO.Path]::GetFileNameWithoutExtension($command)
    if ($leaf -in @('workflowy-mcp', 'workflowy-mcp-shim')) { return ,$arguments }
    for ($i = 0; $i -lt $arguments.Count; $i++) {
        if ($arguments[$i] -in @('workflowy-mcp', 'workflowy-mcp-shim') -or
            ($i -gt 0 -and $arguments[$i - 1] -eq '-m' -and $arguments[$i] -eq 'workflowy_mcp')) {
            if ($i + 1 -lt $arguments.Count) { return ,@($arguments[($i + 1)..($arguments.Count - 1)]) }
            return ,@()
        }
    }
    return $null
}

function Get-NexusShimConfigPaths([string]$DesktopConfigPath, [string[]]$ShimConfigPath) {
    if (-not $DesktopConfigPath) { $DesktopConfigPath = Join-Path $env:APPDATA 'Claude\claude_desktop_config.json' }
    $config = Get-NexusProperty (Get-NexusProperty (Get-NexusDesktopEntry $DesktopConfigPath) 'env') 'WORKFLOWY_NEXUS_CONFIG'
    $connectorCache = $null
    if ($config) {
        $parent = Split-Path -Parent $config
        if ($parent) { $connectorCache = Join-Path $parent 'mcp_servers_cache.json' }
    }
    # Explicit paths add to discovery; they do not accidentally omit Desktop.
    return @($DesktopConfigPath; (Join-Path $env:USERPROFILE '.claude.json');
        (Join-Path $env:USERPROFILE '.mcp.json'); $connectorCache; $ShimConfigPath) |
        Where-Object { $_ } | Select-Object -Unique
}

function Get-NexusShimConfigPlans($Deployment, [string[]]$Paths) {
    foreach ($path in $Paths) {
        if (-not (Test-Path -LiteralPath $path)) { continue }
        $original = [IO.File]::ReadAllText($path)
        $document = $original | ConvertFrom-Json
        $containers = @($document)
        $projects = Get-NexusProperty $document 'projects'
        if ($projects) { $containers += @($projects.PSObject.Properties | ForEach-Object { $_.Value }) }
        $changed = @()
        foreach ($container in $containers) {
            foreach ($key in @('mcpServers', 'servers')) {
                $servers = Get-NexusProperty $container $key
                if (-not $servers) { continue }
                foreach ($property in $servers.PSObject.Properties) {
                    $entry = $property.Value
                    $tail = Get-NexusShimArguments $entry
                    if ($null -eq $tail) { continue }
                    $oldArgs = @(Get-NexusProperty $entry 'args' @())
                    $index = [array]::IndexOf($oldArgs, '--from')
                    if ($index -ge 0 -and $index + 1 -lt $oldArgs.Count) {
                        # Keep private-source credentials where they already lived,
                        # so later explicit updates still work after removing uvx.
                        if (-not (Get-NexusProperty $entry 'env')) {
                            $entry | Add-Member -Force NoteProperty env ([pscustomobject]@{})
                        }
                        $entry.env | Add-Member -Force NoteProperty WORKFLOWY_NEXUS_SOURCE $oldArgs[$index + 1]
                    }
                    $entry | Add-Member -Force NoteProperty command $Deployment.shim_executable
                    $entry | Add-Member -Force NoteProperty args @($tail)
                    $changed += $property.Name
                }
            }
        }
        if ($changed.Count) {
            [pscustomobject]@{ path = [IO.Path]::GetFullPath($path); original = $original;
                text = ($document | ConvertTo-Json -Depth 100) + "`n"; entries = $changed }
        }
    }
}

function Select-NexusDeployment($Deployment, [string]$DeploymentRoot, [string[]]$ConfigPaths) {
    $root = Get-NexusDeploymentRoot $DeploymentRoot
    # Read/plan all sources before writing any. On an ordinary write failure,
    # restore changed configs; selection is published last, atomically.
    $plans = @(Get-NexusShimConfigPlans $Deployment $ConfigPaths)
    $written = @()
    try {
        foreach ($plan in $plans) {
            Write-NexusTextAtomically $plan.path $plan.text
            $written += $plan
        }
        $Deployment | Add-Member -Force NoteProperty selected_at ([DateTime]::UtcNow.ToString('o'))
        Write-NexusTextAtomically (Join-Path $root 'selected.json') (($Deployment | ConvertTo-Json -Depth 20) + "`n")
    } catch {
        $failure = $_
        foreach ($plan in $written) { Write-NexusTextAtomically $plan.path $plan.original }
        throw $failure
    }
    foreach ($plan in $plans) { Write-Host "Aligned shim source: $($plan.path) [$($plan.entries -join ', ')]" }
    return $Deployment
}

function Read-NexusPythonRuntime([string]$Directory) {
    $recordPath = Join-Path $Directory 'runtime.json'
    if (-not (Test-Path -LiteralPath $recordPath)) {
        throw "Python runtime at $Directory has no completed runtime.json; it was not changed."
    }
    $record = Read-NexusJson $recordPath
    return [pscustomobject]@{
        path = $Directory; interpreter = (Join-Path $Directory $record.interpreter_relative_path)
        version = $record.version; python_version = $record.python_version
    }
}

function Get-NexusPythonRuntime([string]$DeploymentRoot, [string]$Version, [string]$UvPath) {
    $store = Join-Path $DeploymentRoot 'python'
    $directory = Join-Path $store $Version
    # A published runtime is immutable, including while its image is running.
    # In particular do not ask uv to install/find/upgrade an existing version.
    if (Test-Path -LiteralPath $directory) { return Read-NexusPythonRuntime $directory }
    $staging = Join-Path $store ('.install-' + [Guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Force -Path $staging
    $previous = [Environment]::GetEnvironmentVariable('UV_PYTHON_INSTALL_DIR', 'Process')
    try {
        Set-NexusProcessEnvironment 'UV_PYTHON_INSTALL_DIR' $staging
        $null = Invoke-NexusTool $UvPath @('--no-config', 'python', 'install', '--no-bin', '--no-registry', '--compile-bytecode', '--install-dir', $staging, $Version)
        $python = (Invoke-NexusTool $UvPath @('--no-config', 'python', 'find', '--managed-python', '--no-python-downloads', $Version)).Trim()
        $probe = @'
import json, os, sys
print(json.dumps({"version": ".".join(map(str, sys.version_info[:3])), "python_version": sys.version, "home": os.path.realpath(sys.base_prefix), "executable": os.path.realpath(sys.executable)}))
'@
        $identity = (Invoke-NexusTool $python @('-I', '-B', '-c', $probe)) | ConvertFrom-Json
        $directory = Join-Path $store $identity.version
        if (-not (Test-Path -LiteralPath $directory)) {
            $record = [pscustomobject]@{
                schema_version = 1; version = $identity.version; python_version = $identity.python_version
                interpreter_relative_path = [IO.Path]::GetRelativePath($identity.home, $identity.executable)
            }
            Write-NexusTextAtomically (Join-Path $identity.home 'runtime.json') (($record | ConvertTo-Json) + "`n")
            # Move only the physical, relocatable Python installation, not uv's
            # version aliases/junctions whose targets name the staging directory.
            # The completion record lands in the SAME atomic directory rename.
            try { [IO.Directory]::Move($identity.home, $directory) }
            catch { if (-not (Test-Path -LiteralPath $directory)) { throw } }
        }
        return Read-NexusPythonRuntime $directory
    } finally {
        Set-NexusProcessEnvironment 'UV_PYTHON_INSTALL_DIR' $previous
        if (Test-Path -LiteralPath $staging) {
            # uv leaves version aliases behind. Remove reparse points LINK-ONLY,
            # even when their old staging target has moved and is now dangling.
            foreach ($item in Get-ChildItem -LiteralPath $staging -Force) {
                if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                    Remove-Item -LiteralPath $item.FullName -Force
                } else { Remove-Item -LiteralPath $item.FullName -Recurse -Force }
            }
            Remove-Item -LiteralPath $staging -Force
        }
    }
}

function Install-NexusDeployment([string]$DeploymentRoot, [string]$Revision, [string]$Source,
    [string]$PythonVersion, [string]$UvPath = 'uv',
    [string]$DesktopConfigPath, [string[]]$ShimConfigPath) {
    $root = Get-NexusDeploymentRoot $DeploymentRoot
    # Full-SHA rollback/reselection needs neither git, uv, nor network.
    if ($Revision -notmatch '^[0-9a-fA-F]{40}$' -and $Revision -ne 'main') {
        throw 'Specify -Revision main or a full 40-hex commit SHA.'
    }
    $gitSource = $null
    if ($Revision -eq 'main') {
        $gitSource = Get-NexusGitSource $Source $DesktopConfigPath
        $commit = Resolve-NexusRevision $gitSource $Revision
    } else { $commit = $Revision.ToLowerInvariant() }
    $directory = Join-Path $root "deploy\$commit"
    $manifestPath = Join-Path $directory 'deployment.json'
    if (Test-Path -LiteralPath $manifestPath) {
        $deployment = Read-NexusJson $manifestPath
    } else {
        if (-not $gitSource) { $gitSource = Get-NexusGitSource $Source $DesktopConfigPath }
        $null = New-Item -ItemType Directory -Force -Path $directory
        if (-not $PythonVersion) {
            $selection = Join-Path $root 'selected.json'
            if (Test-Path -LiteralPath $selection) {
                $selectedVersion = Get-NexusProperty (Read-NexusJson $selection) 'python_version' ''
                if ($selectedVersion -match '^(\d+\.\d+\.\d+)') { $PythonVersion = $Matches[1] }
            }
            if (-not $PythonVersion) { $PythonVersion = '3.13.7' }
        }
        $environment = Join-Path $directory 'venv'
        $interpreter = Join-Path $environment 'Scripts\python.exe'
        $saved = @{}
        $overrides = @{
            UV_CACHE_DIR = (Join-Path $root 'install-cache'); UV_TOOL_DIR = (Join-Path $root 'install-tools')
            UV_TOOL_BIN_DIR = (Join-Path $root 'install-bin'); UV_PYTHON_INSTALL_DIR = (Join-Path $root 'python')
            UV_PYTHON_BIN_DIR = (Join-Path $root 'install-bin'); UV_LINK_MODE = 'copy'
            TEMP = (Join-Path $root 'install-tmp'); TMP = (Join-Path $root 'install-tmp')
        }
        foreach ($name in $overrides.Keys) {
            $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            Set-NexusProcessEnvironment $name $overrides[$name]
        }
        try {
            $null = New-Item -ItemType Directory -Force -Path $overrides.TEMP
            Write-Host "Installing NEXUS $commit into $directory"
            # One owned base image per fixed Python version, shared by commits:
            # future updates keep the executable path and its existing Allow.
            $runtime = Get-NexusPythonRuntime $root $PythonVersion $UvPath
            $python = $runtime.interpreter
            $null = Invoke-NexusTool $UvPath @('--no-config', 'venv', '--no-project', '--allow-existing', '--python', $python, '--no-python-downloads', $environment)
            try {
                $null = Invoke-NexusTool $UvPath @('--no-config', 'pip', 'install', '--python', $interpreter, '--link-mode', 'copy', '--compile-bytecode', "git+$gitSource@$commit")
            } catch {
                throw "Could not install NEXUS $commit using pinned Python $($runtime.version). Python was not changed automatically; a different version requires an explicit -PythonVersion. $($_.Exception.Message)"
            }
            # Export the ENTIRE installed set, including transitives. This is an
            # installation receipt, never re-resolved on start or reselection.
            $freeze = Invoke-NexusTool $UvPath @('--no-config', 'pip', 'freeze', '--python', $interpreter)
            $freeze = $freeze -replace '(?<=://)[^/@\s]+@', ''
            $lock = Join-Path $directory 'requirements.lock'
            Write-NexusTextAtomically $lock ($freeze + "`n")
            $null = Invoke-NexusTool $interpreter @('-I', '-m', 'workflowy_mcp', '--help')
            $probe = @'
import json, sys
import fastmcp, httpx, uvicorn, tree_sitter, tree_sitter_language_pack
from workflowy_mcp.daemon_identity import installed_identity
print(json.dumps({"commit": installed_identity().commit, "python_version": sys.version, "base_prefix": sys.base_prefix}))
'@
            $identity = (Invoke-NexusTool $interpreter @('-I', '-c', $probe)) | ConvertFrom-Json
            if ($identity.commit -ne $commit) { throw "Installed identity $($identity.commit) differs from chosen $commit." }
            $deployment = [pscustomobject][ordered]@{
                schema_version = 1; commit = $commit; environment_path = $environment
                interpreter = $interpreter; shim_executable = (Join-Path $environment 'Scripts\workflowy-mcp-shim.exe')
                python_runtime_path = $identity.base_prefix; python_version = $identity.python_version
                requirements_lock = $lock; requirements_sha256 = (Get-FileHash -LiteralPath $lock -Algorithm SHA256).Hash.ToLowerInvariant()
                source = (Protect-NexusSource $gitSource); installed_at = [DateTime]::UtcNow.ToString('o')
                uv_version = (Invoke-NexusTool $UvPath @('--version')).Trim()
            }
            Write-NexusTextAtomically $manifestPath (($deployment | ConvertTo-Json -Depth 20) + "`n")
        } finally {
            foreach ($name in $saved.Keys) { Set-NexusProcessEnvironment $name $saved[$name] }
        }
    }
    $paths = @(Get-NexusShimConfigPaths $DesktopConfigPath $ShimConfigPath)
    return Select-NexusDeployment $deployment $root $paths
}

function Test-NexusListener([string]$DialHost, [int]$Port) {
    $client = [Net.Sockets.TcpClient]::new()
    try { $client.Connect($DialHost, $Port); return $true }
    catch [Net.Sockets.SocketException] { return $false }
    finally { $client.Dispose() }
}

function Read-NexusFirewallEvidence([int]$Port) {
    # Isolate potentially slow CIM/NetSecurity reads. Eight seconds bounds only
    # this optional observation, never daemon startup/work or its result.
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = Join-Path $PSHOME 'pwsh.exe'
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($argument in @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File',
            (Join-Path $PSScriptRoot 'Read-WorkflowyNexusFirewall.ps1'), '-Port', [string]$Port)) {
        $info.ArgumentList.Add($argument)
    }
    $reader = [Diagnostics.Process]::new()
    $reader.StartInfo = $info
    try {
        $null = $reader.Start()
        $stdout = $reader.StandardOutput.ReadToEndAsync()
        $stderr = $reader.StandardError.ReadToEndAsync()
        if (-not $reader.WaitForExit(8000)) {
            # Only the exact owned read-only child, never the daemon or broker.
            try { $reader.Kill() } catch { }
            return [pscustomobject]@{ state = 'unknown' }
        }
        if ($reader.ExitCode -ne 0) { return [pscustomobject]@{ state = 'unknown' } }
        return ($stdout.GetAwaiter().GetResult() | ConvertFrom-Json)
    } catch { return [pscustomobject]@{ state = 'unknown' } }
    finally { $reader.Dispose() }
}

function Write-NexusWslAccessNotice([int]$Port) {
    try {
        $evidence = Read-NexusFirewallEvidence $Port
        if ($evidence.state -in @('allowed', 'loopback')) { return }
        $line = if ($evidence.state -eq 'blocked') {
            "NEXUS: Windows Firewall may be blocking WSL agents; on the Windows desktop, click Allow on Python's network prompt."
        } else {
            "NEXUS: WSL access is unknown (no standing Allow or firewall evidence unavailable); check the Windows desktop for Python's network prompt and click Allow."
        }
    } catch {
        $line = "NEXUS: WSL access is unknown (firewall evidence unavailable); check the Windows desktop for Python's network prompt and click Allow."
    }
    # Host output reaches the existing detached stdout log; success-pipeline
    # output would be swallowed by the start entry point's $null assignment.
    Write-Host $line
}

function Initialize-NexusNativeLaunch {
    # Lazy: importing this module never compiles C#. The first Start compiles the
    # in-process binding once in this controller process.
    if ('WorkflowyNexus.Native.NexusNativeLauncher' -as [type]) { return }
    Add-Type -TypeDefinition $script:NexusNativeLaunchSource -Language CSharp
}

function Resolve-NexusLaunchLogDirectory([object]$Deployment) {
    # Same authority as broker_protocol.log_dir: an explicit WORKFLOWY_LOG_DIR,
    # resolved against the child's working directory when relative, then the
    # per-user default. A resolution failure is a diagnostic, never a refusal.
    $override = $env:WORKFLOWY_LOG_DIR
    try {
        if ($override) {
            $path = if ([IO.Path]::IsPathRooted($override)) { $override } else { Join-Path ([string]$Deployment.environment_path) $override }
            return [pscustomobject]@{ path = [IO.Path]::GetFullPath($path); error = $null }
        }
        $base = $env:LOCALAPPDATA
        if (-not $base) { $base = $env:XDG_STATE_HOME }
        if (-not $base) { $base = $env:XDG_CONFIG_HOME }
        if (-not $base) {
            $homePath = $env:USERPROFILE
            if (-not $homePath -and $env:HOMEPATH) { $homePath = "$($env:HOMEDRIVE)$($env:HOMEPATH)" }
            # Match ntpath.expanduser('~/.config'), including its literal-tilde
            # result when the Windows home variables are absent.
            $base = if ($homePath) { [IO.Path]::Combine($homePath, '.config') } else { '~/.config' }
        }
        $defaultPath = Join-Path $base 'workflowy-mcp\logs'
        if (-not [IO.Path]::IsPathRooted($defaultPath)) { $defaultPath = Join-Path ([string]$Deployment.environment_path) $defaultPath }
        return [pscustomobject]@{ path = [IO.Path]::GetFullPath($defaultPath); error = $null }
    } catch {
        return [pscustomobject]@{ path = $null; error = "log open: $($_.Exception.Message)" }
    }
}

function Get-NexusNativeLaunchPlan([object]$Deployment) {
    # The base console image is the actual interpreter; the venv path is the
    # logical argv[0] and the child-only __PYVENV_LAUNCHER__ value, so the one
    # process keeps the venv's prefix/site-packages/package identity.
    $log = Resolve-NexusLaunchLogDirectory $Deployment
    return [pscustomobject]@{
        application_path = [IO.Path]::GetFullPath((Join-Path $Deployment.python_runtime_path 'python.exe'))
        arguments = [string[]]@([string]$Deployment.interpreter, '-I', '-m', 'workflowy_mcp', '--transport', 'http')
        working_directory = [IO.Path]::GetFullPath([string]$Deployment.environment_path)
        log_directory = $log.path
        logging_error = $log.error
    }
}

function Start-NexusNativeDaemon([object]$Deployment) {
    Initialize-NexusNativeLaunch
    $plan = Get-NexusNativeLaunchPlan $Deployment
    return [WorkflowyNexus.Native.NexusNativeLauncher]::Start(
        [string]$plan.application_path,
        [string[]]$plan.arguments,
        [string]$plan.working_directory,
        [string]$plan.log_directory,
        [string]$plan.logging_error)
}

function Start-NexusSelectedDeployment([string]$DeploymentRoot, [string]$ApiKey,
    [string]$NexusConfig, [string]$DesktopConfigPath, [switch]$DryRun) {
    $deployment = Get-NexusSelectedDeployment $DeploymentRoot
    $settings = Get-NexusLaunchSettings $ApiKey $NexusConfig $DesktopConfigPath
    $port = 8766
    if ($env:WORKFLOWY_MCP_HTTP_PORT) { $port = [int]$env:WORKFLOWY_MCP_HTTP_PORT }
    $dialHost = $env:WORKFLOWY_MCP_HTTP_DIAL_HOST
    if (-not $dialHost) { $dialHost = '127.0.0.1' }
    Write-Host "Selected NEXUS: $($deployment.commit)"
    Write-Host "Interpreter: $($deployment.interpreter)"
    if ($DryRun) { Write-Host '(dry run: nothing started)'; return $deployment }
    if (Test-NexusListener $dialHost $port) {
        Write-Host "A listener already answers on ${dialHost}:$port. Nothing started; no version change requested."
        Write-NexusWslAccessNotice $port
        return $deployment
    }
    $saved = @{}
    $child = $null
    try {
        foreach ($name in $settings.Keys) {
            $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            Set-NexusProcessEnvironment $name $settings[$name]
        }
        # In-process native launch: the selected base interpreter, detached, with a
        # direct append-only log file. __PYVENV_LAUNCHER__ is set only in the
        # child's environment block; no separate console, capture process or pipe.
        $child = Start-NexusNativeDaemon $deployment
    } finally {
        foreach ($name in $saved.Keys) { Set-NexusProcessEnvironment $name $saved[$name] }
    }
    try {
        if ($child.LoggingError) { Write-Host "NEXUS logging: $($child.LoggingError)" }
        # No new launch deadline or drain policy. A failed child is a clear error;
        # accepted startup work may take as long as it needs.
        while (-not (Test-NexusListener $dialHost $port)) {
            $child.Refresh()
            if ($child.HasExited) {
                throw "NEXUS $($deployment.commit) exited $($child.ExitCode) before listening on ${dialHost}:$port (pid $($child.Id); log: $($child.LogPath))."
            }
            Start-Sleep -Milliseconds 250
        }
        $logPath = if ($child.LogPath) { $child.LogPath } else { 'NUL (no log file)' }
        Write-Host "NEXUS listener ready on ${dialHost}:$port (started pid $($child.Id); log: $logPath; commit $($deployment.commit))."
        Write-NexusWslAccessNotice $port
    } finally {
        # The descriptor owns only the observation handle; disposal never signals
        # or otherwise touches the serving daemon.
        $child.Dispose()
    }
    return $deployment
}

Export-ModuleMember -Function Get-NexusSelectedDeployment, Install-NexusDeployment, Start-NexusSelectedDeployment
