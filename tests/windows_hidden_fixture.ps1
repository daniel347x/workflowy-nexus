<# Shared TEST-ONLY Windows process owner. Never dot-source from production.
   CREATE_SUSPENDED lets the parent persist identity before the first child
   instruction; STARTF_USESHOWWINDOW/SW_HIDE applies before console creation.
   All standard handles are files, not long-lived WSL pipes. #>
$global:NexusFixtureOwnedHandles = @{}
if (-not ('NexusFixtureNative' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
public static class NexusFixtureNative {
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)]
    public struct Startup {
        public int cb; public string reserved, desktop, title;
        public int x,y,xSize,ySize,xChars,yChars,fill,flags;
        public short show, reservedSize; public IntPtr reservedBytes,input,output,error;
    }
    [StructLayout(LayoutKind.Sequential)]
    public struct Info { public IntPtr process, thread; public int pid, tid; }
    [StructLayout(LayoutKind.Sequential)]
    public struct Security { public int length; public IntPtr descriptor; public int inherit; }
    [StructLayout(LayoutKind.Sequential)]
    public struct StartupEx { public Startup basic; public IntPtr attributes; }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateProcess(string app, StringBuilder line, IntPtr pa, IntPtr ta,
        bool inherit, uint flags, IntPtr env, string cwd, ref StartupEx startup, out Info info);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool InitializeProcThreadAttributeList(IntPtr list, int count, int flags, ref IntPtr size);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool UpdateProcThreadAttribute(IntPtr list, uint flags, IntPtr attribute, IntPtr value,
        IntPtr size, IntPtr previous, IntPtr returned);
    [DllImport("kernel32.dll")] static extern void DeleteProcThreadAttributeList(IntPtr list);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr CreateFile(string path, uint access, uint sharing, ref Security sa,
        uint disposition, uint attrs, IntPtr template);
    [DllImport("kernel32.dll", SetLastError=true)] public static extern uint ResumeThread(IntPtr thread);
    [DllImport("kernel32.dll")] public static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll", SetLastError=true)] public static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("kernel32.dll", SetLastError=true)] public static extern bool GetProcessTimes(IntPtr h, out long created, out long exited, out long kernel, out long user);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool QueryFullProcessImageName(IntPtr h, int flags, StringBuilder image, ref int size);
    [DllImport("kernel32.dll", SetLastError=true)] public static extern bool TerminateProcess(IntPtr h, uint code);
    [DllImport("kernel32.dll")] public static extern uint WaitForSingleObject(IntPtr h, uint ms);
    [DllImport("kernel32.dll")] public static extern bool GetExitCodeProcess(IntPtr h, out uint code);
    [DllImport("ntdll.dll")] public static extern int NtResumeProcess(IntPtr handle);
    [DllImport("kernel32.dll")] public static extern IntPtr GetConsoleWindow();
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindow callback, IntPtr arg);
    public delegate bool EnumWindow(IntPtr hwnd, IntPtr arg);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out int pid);
    public static Info Start(string exe, string line, string cwd, string stdout, string stderr, string desktop) {
        Security sa = new Security { length=Marshal.SizeOf<Security>(), inherit=1 };
        IntPtr input=IntPtr.Zero, output=IntPtr.Zero, error=IntPtr.Zero, attributes=IntPtr.Zero, handles=IntPtr.Zero;
        try {
            input=CreateFile("NUL", 0x80000000, 3, ref sa, 3, 0x80, IntPtr.Zero);
            output=CreateFile(stdout, 0x40000000, 3, ref sa, 2, 0x80, IntPtr.Zero);
            error=CreateFile(stderr, 0x40000000, 3, ref sa, 2, 0x80, IntPtr.Zero);
            if(input==new IntPtr(-1)||output==new IntPtr(-1)||error==new IntPtr(-1))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            Startup si=new Startup { cb=Marshal.SizeOf<StartupEx>(), flags=0x101, show=0,
                input=input, output=output, error=error, desktop=desktop };
            // Inherit ONLY these three file handles. Otherwise an unrelated
            // inheritable WSL interop pipe can keep the short bootstrap alive
            // until its long-running controller/daemon exits.
            IntPtr size=IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero,1,0,ref size);
            attributes=Marshal.AllocHGlobal(size);
            if(!InitializeProcThreadAttributeList(attributes,1,0,ref size))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            handles=Marshal.AllocHGlobal(3*IntPtr.Size);
            Marshal.WriteIntPtr(handles,0,input); Marshal.WriteIntPtr(handles,IntPtr.Size,output);
            Marshal.WriteIntPtr(handles,2*IntPtr.Size,error);
            if(!UpdateProcThreadAttribute(attributes,0,new IntPtr(0x20002),handles,
                new IntPtr(3*IntPtr.Size),IntPtr.Zero,IntPtr.Zero))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            StartupEx sx=new StartupEx {basic=si,attributes=attributes};
            Info info;
            // SUSPENDED | NEW_CONSOLE | NEW_PROCESS_GROUP. Not pythonw and not
            // DETACHED_PROCESS: console semantics remain available to tests.
            if(!CreateProcess(exe,new StringBuilder(line),IntPtr.Zero,IntPtr.Zero,true,
                0x4|0x10|0x200|0x80000,IntPtr.Zero,cwd,ref sx,out info))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            return info;
        } finally {
            if(attributes!=IntPtr.Zero) {DeleteProcThreadAttributeList(attributes);Marshal.FreeHGlobal(attributes);}
            if(handles!=IntPtr.Zero) Marshal.FreeHGlobal(handles);
            foreach(IntPtr h in new[]{input,output,error})
                if(h!=IntPtr.Zero && h!=new IntPtr(-1)) CloseHandle(h);
        }
    }
    public static string Image(IntPtr h) {
        StringBuilder b=new StringBuilder(32768); int n=b.Capacity;
        if(!QueryFullProcessImageName(h,0,b,ref n)) throw new Win32Exception(Marshal.GetLastWin32Error());
        return b.ToString();
    }
    public static long Created(IntPtr h) {
        long c,e,k,u;
        if(!GetProcessTimes(h,out c,out e,out k,out u)) throw new Win32Exception(Marshal.GetLastWin32Error());
        return c;
    }
    public static int[] VisibleWindows(int[] ids) {
        var result=new System.Collections.Generic.List<int>();
        EnumWindows((h,a)=>{int pid;GetWindowThreadProcessId(h,out pid);
            if(Array.IndexOf(ids,pid)>=0 && IsWindowVisible(h)) result.Add(pid);return true;},IntPtr.Zero);
        return result.ToArray();
    }
}
'@
}

function Get-NexusFixtureRegistrationCommand([string]$Phase) {
    $phaseText = $Phase.Replace("'","''")
    return @"
`$p=[Diagnostics.Process]::GetCurrentProcess(); `$d=Join-Path `$env:NEXUS_FIXTURE_SCRATCH 'process-records'; [IO.Directory]::CreateDirectory(`$d)|Out-Null; `$r=@{schema=1;lane_id=(Split-Path `$env:NEXUS_FIXTURE_SCRATCH -Leaf);phase='$phaseText';pid=`$PID;parent_pid=(Get-CimInstance Win32_Process -Filter "ProcessId=`$PID").ParentProcessId;creation_filetime=`$p.StartTime.ToUniversalTime().ToFileTimeUtc();executable=`$p.MainModule.FileName;base_executable=`$null;spawn_kind='hidden-inherited-native-child';port=0}; [IO.File]::WriteAllText((Join-Path `$d "`$PID-`$(`$r.creation_filetime).json"),(`$r|ConvertTo-Json));
"@
}

function Wait-NexusHiddenFixtureProcess($Record,[string]$Scratch,[int]$BudgetMs=60000) {
    $handle=$global:NexusFixtureOwnedHandles[[int]$Record.pid]
    if ([NexusFixtureNative]::WaitForSingleObject($handle,[uint32]$BudgetMs) -eq 258) {
        throw "test observation budget exceeded for $($Record.phase)"
    }
    [uint32]$code=0
    $null=[NexusFixtureNative]::GetExitCodeProcess($handle,[ref]$code)
    return @{ ExitCode=[int]$code;
        Output=[IO.File]::ReadAllText((Join-Path $Scratch "$($Record.phase).stdout.log"));
        Error=[IO.File]::ReadAllText((Join-Path $Scratch "$($Record.phase).stderr.log")) }
}

function Register-NexusFixtureCimProcess([int]$ProcessId,[string]$Scratch,[string]$Phase) {
    $handle=[NexusFixtureNative]::OpenProcess(0x101801,$false,$ProcessId)
    if ($handle -eq [IntPtr]::Zero) { throw 'cannot open own suspended CIM process' }
    $record=@{schema=1;lane_id=(Split-Path $Scratch -Leaf);phase=$Phase;pid=$ProcessId;parent_pid=(Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId").ParentProcessId;spawn_owner_pid=$PID;
        creation_filetime=[NexusFixtureNative]::Created($handle);executable=[NexusFixtureNative]::Image($handle);
        base_executable=$null;spawn_kind='CIM-suspended-CREATE_NO_WINDOW';port=0;before_resume=$true}
    try {
        Write-NexusFixtureRecord (Join-Path $Scratch 'owned-processes.jsonl') $record
        $global:NexusFixtureOwnedHandles[$ProcessId]=$handle
        if ([NexusFixtureNative]::NtResumeProcess($handle) -ne 0) { throw 'cannot resume own CIM process' }
        return $record
    } catch { $null=[NexusFixtureNative]::TerminateProcess($handle,1); throw }
}

function ConvertTo-NexusFixtureArgument([string]$Value) {
    # CommandLineToArgvW quoting, including trailing backslashes before quotes.
    return '"' + [regex]::Replace([regex]::Replace($Value, '(\\*)"', '$1$1\"'), '(\\+)$', '$1$1') + '"'
}

function Write-NexusFixtureRecord([string]$Ledger, $Record) {
    $line = ($Record | ConvertTo-Json -Compress -Depth 12) + "`n"
    $stream = [IO.File]::Open($Ledger, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)
    try { $bytes = [Text.Encoding]::UTF8.GetBytes($line); $stream.Write($bytes,0,$bytes.Length); $stream.Flush($true) }
    finally { $stream.Dispose() }
}

function Write-NexusFixtureArtifact([string]$Path,[string]$Phase,[string]$Scratch=$env:NEXUS_FIXTURE_SCRATCH) {
    Write-NexusFixtureRecord (Join-Path $Scratch 'fixture-artifacts.jsonl') @{
        phase=$Phase;path=$Path;sha256=(Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant() }
}

function Start-NexusHiddenFixtureProcess {
    param([string]$Executable, [string[]]$Arguments, [string]$WorkingDirectory,
        [string]$Scratch, [string]$Phase, [int]$Port=0, [string]$Desktop=$null)
    $line = ((@($Executable) + $Arguments | ForEach-Object { ConvertTo-NexusFixtureArgument $_ }) -join ' ')
    $ledger = Join-Path $Scratch 'owned-processes.jsonl'
    $previousPhase=$env:NEXUS_FIXTURE_PHASE
    try {
        $env:NEXUS_FIXTURE_PHASE=$Phase
        $native = [NexusFixtureNative]::Start($Executable,$line,$WorkingDirectory,
            (Join-Path $Scratch "$Phase.stdout.log"),(Join-Path $Scratch "$Phase.stderr.log"),$Desktop)
    } finally { $env:NEXUS_FIXTURE_PHASE=$previousPhase }
    try {
        $record = [ordered]@{ schema=1; lane_id=(Split-Path $Scratch -Leaf); phase=$Phase;
            pid=$native.pid; parent_pid=$PID; creation_filetime=[NexusFixtureNative]::Created($native.process);
            executable=[NexusFixtureNative]::Image($native.process); base_executable=$null;
            source_root=$env:NEXUS_RESTART_SOURCE_ROOT; port=$Port; spawn_kind='CreateProcessW-suspended-hidden-console';
            startup_show_window=0; startup_flags=257; desktop=$Desktop; before_resume=$true }
        Write-NexusFixtureRecord $ledger $record
        $global:NexusFixtureOwnedHandles[$native.pid] = $native.process
        if ([NexusFixtureNative]::ResumeThread($native.thread) -eq [uint32]::MaxValue) { throw 'ResumeThread failed' }
        return [pscustomobject]$record
    } catch {
        # Only the still-suspended exact process handle we just created.
        $null = [NexusFixtureNative]::TerminateProcess($native.process,1)
        throw
    } finally { $null = [NexusFixtureNative]::CloseHandle($native.thread) }
}

function Write-NexusFixtureDaemonIdentity([string]$Scratch,$Snapshot) {
    $record=Get-ChildItem -LiteralPath (Join-Path $Scratch 'process-records') -Filter '*.json' -File |
        ForEach-Object {Get-Content -LiteralPath $_.FullName -Raw|ConvertFrom-Json} |
        Where-Object {$_.pid -eq $Snapshot.pid}|Select-Object -First 1
    if (-not $record) {throw 'answering interpreter has no pre-import ownership record'}
    $record|Add-Member -NotePropertyName instance_id -NotePropertyValue $Snapshot.instance_id -Force
    $record|Add-Member -NotePropertyName commit -NotePropertyValue $Snapshot.daemon.commit -Force
    $record|Add-Member -NotePropertyName identity_observed_utc -NotePropertyValue ([DateTimeOffset]::UtcNow.ToString('o')) -Force
    Write-NexusFixtureRecord (Join-Path $Scratch 'owned-processes.jsonl') $record
}

function Open-NexusFixtureOwnedHandle($Record,[ref]$Lookup) {
    # Open first, then validate via THAT handle: PID reuse cannot redirect kill.
    $handle = [NexusFixtureNative]::OpenProcess(0x100001 -bor 0x1000,$false,[int]$Record.pid)
    if ($handle -eq [IntPtr]::Zero) {
        $errorCode=[Runtime.InteropServices.Marshal]::GetLastWin32Error()
        if ($null -ne $Lookup) { $Lookup.Value=if($errorCode -eq 87){'observed-exited-no-pid'}else{"unverified-open-error-$errorCode"} }
        return [IntPtr]::Zero
    }
    $state='unverified-query'
    try {
        if ([NexusFixtureNative]::Created($handle) -ne [long]$Record.creation_filetime) {
            $state='stale-creation-not-signalled'; return [IntPtr]::Zero
        }
        if ([NexusFixtureNative]::WaitForSingleObject($handle,0) -eq 0) {
            $state='observed-exited-same-creation'; return [IntPtr]::Zero
        }
        if ([NexusFixtureNative]::Image($handle) -ine [string]$Record.executable) {
            $state='stale-image-not-signalled'; return [IntPtr]::Zero
        }
        $state='matched-live'
        $answer = $handle; $handle = [IntPtr]::Zero; return $answer
    } catch {
        # A process can exit between opening and querying its image. No match
        # is no authority to signal; never turn an unavailable witness into kill.
        if ([NexusFixtureNative]::WaitForSingleObject($handle,0) -eq 0) { $state='observed-exited-during-query' }
        return [IntPtr]::Zero
    } finally {
        if ($null -ne $Lookup) { $Lookup.Value=$state }
        if ($handle -ne [IntPtr]::Zero) { $null = [NexusFixtureNative]::CloseHandle($handle) }
    }
}

function Invoke-NexusHiddenFixturePython {
    param([string]$Executable,[string[]]$Arguments,[string]$Scratch,[string]$Phase,[int]$BudgetSeconds=60)
    $env:NEXUS_FIXTURE_PHASE = $Phase
    $record = Start-NexusHiddenFixtureProcess -Executable $Executable -Arguments $Arguments `
        -WorkingDirectory $Scratch -Scratch $Scratch -Phase $Phase
    $handle = $global:NexusFixtureOwnedHandles[[int]$record.pid]
    if ([NexusFixtureNative]::WaitForSingleObject($handle,[uint32]($BudgetSeconds*1000)) -eq 258) {
        throw "native fixture observation budget exceeded in $Phase"
    }
    [uint32]$code = 0
    $null = [NexusFixtureNative]::GetExitCodeProcess($handle,[ref]$code)
    if ($code -ne 0) { throw "native fixture $Phase exited $code (see $Scratch)" }
    return Get-Content -LiteralPath (Join-Path $Scratch "$Phase.stdout.log") -Raw
}

function Test-NexusFixtureOwnershipRecord([string]$Scratch) {
    $process=[Diagnostics.Process]::GetCurrentProcess()
    $record=[pscustomobject]@{pid=$PID;creation_filetime=$process.StartTime.ToUniversalTime().ToFileTimeUtc();executable=$process.MainModule.FileName}
    $record.creation_filetime++
    $status=''
    $h=Open-NexusFixtureOwnedHandle $record ([ref]$status)
    if ($h -ne [IntPtr]::Zero -or $status -ne 'stale-creation-not-signalled') {throw 'stale creation record was accepted'}
    $record.creation_filetime--
    $record.executable+='-not-this-image'
    $imageStatus=''
    $h=Open-NexusFixtureOwnedHandle $record ([ref]$imageStatus)
    if ($h -ne [IntPtr]::Zero -or $imageStatus -ne 'stale-image-not-signalled') {throw 'stale image record was accepted'}
    Write-NexusFixtureRecord (Join-Path $Scratch 'ownership-checks.jsonl') @{
        pid=$PID;creation_mismatch=$status;image_mismatch=$imageStatus;controller_still_running=$true}
}

function Complete-NexusFixtureOwnedProcesses([string]$Scratch, [int[]]$Exclude=@()) {
    $ledger = Join-Path $Scratch 'owned-processes.jsonl'
    if (-not (Test-Path -LiteralPath $ledger)) { return }
    $rows = @(Get-Content -LiteralPath $ledger | ForEach-Object { $_ | ConvertFrom-Json })
    $records = Join-Path $Scratch 'process-records'
    if (Test-Path -LiteralPath $records) {
        $rows += @(Get-ChildItem -LiteralPath $records -Filter '*.json' -File |
            ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json })
    }
    $control=Join-Path $Scratch 'control.json'
    if (Test-Path -LiteralPath $control) {
        [IO.File]::WriteAllText((Join-Path $Scratch 'release-job'),'release')
        try {
            $url=(Get-Content -LiteralPath $control -Raw|ConvertFrom-Json).url
            $headers=@{Authorization='Bearer d2-native-fixture-bearer'}
            $current=Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers -TimeoutSec 2
            $record=$rows|Where-Object {$_.pid -eq $current.pid}|Select-Object -First 1
            if ($record) {
                $h=Open-NexusFixtureOwnedHandle $record
                if ($h -ne [IntPtr]::Zero) {
                    try {
                        $null=Invoke-RestMethod -Method Post -Uri "$url/_nexus/drain" -Headers $headers -ContentType 'application/json' `
                            -Body (@{protocol=1;expected_instance_id=$current.instance_id}|ConvertTo-Json) -TimeoutSec 2
                        $null=[NexusFixtureNative]::WaitForSingleObject($h,15000)
                    } finally {$null=[NexusFixtureNative]::CloseHandle($h)}
                }
            }
        } catch {} # An observer failure still sweeps only verified owned handles.
    }
    $visible = @([NexusFixtureNative]::VisibleWindows([int[]]@($rows.pid)))
    Write-NexusFixtureRecord (Join-Path $Scratch 'window-witnesses.jsonl') @{
        observed_utc=[DateTimeOffset]::UtcNow.ToString('o'); owned_pids=@($rows.pid); visible_owned_pids=$visible }
    $failures=[Collections.Generic.List[string]]::new()
    foreach ($record in $rows) {
        if ([int]$record.pid -in $Exclude) { continue }
        $outcome=''
        $handle = Open-NexusFixtureOwnedHandle $record ([ref]$outcome)
        if ($handle -ne [IntPtr]::Zero) {
            try {
                if ([NexusFixtureNative]::WaitForSingleObject($handle,0) -eq 258) {
                    if ([NexusFixtureNative]::TerminateProcess($handle,1) -and
                        [NexusFixtureNative]::WaitForSingleObject($handle,10000) -eq 0) {
                        $outcome = 'terminated-exact-owned-handle-test-cleanup'
                    } else { $outcome='unverified-termination-failed' }
                    # A forced test cleanup is useful evidence, NEVER a passing
                    # planned exit, even if every preceding assertion passed.
                    $failures.Add("forced cleanup pid $($record.pid): $outcome")
                } else { $outcome = 'observed-exited-before-cleanup' }
            } finally { $null = [NexusFixtureNative]::CloseHandle($handle) }
        }
        Write-NexusFixtureRecord (Join-Path $Scratch 'cleanup.jsonl') @{
            pid=$record.pid; creation_filetime=$record.creation_filetime; phase=$record.phase; outcome=$outcome }
        if ($outcome -like 'unverified-*') { $failures.Add("pid $($record.pid): $outcome") }
    }
    foreach ($handle in @($global:NexusFixtureOwnedHandles.Values)) { $null = [NexusFixtureNative]::CloseHandle($handle) }
    $global:NexusFixtureOwnedHandles.Clear()
    if ($visible.Count) { throw "owned visible Windows window detected: $visible" }
    if ($failures.Count) { throw ($failures -join '; ') }
}

# Witness the hidden controller/bootstrap's actual native console, including a
# conhost-owned HWND that EnumWindows-by-daemon-PID alone would otherwise miss.
if ($env:NEXUS_FIXTURE_SCRATCH -and (Test-Path -LiteralPath $env:NEXUS_FIXTURE_SCRATCH)) {
    Test-NexusFixtureOwnershipRecord $env:NEXUS_FIXTURE_SCRATCH
    $console=[NexusFixtureNative]::GetConsoleWindow()
    [int]$consoleOwner=0
    if ($console -ne [IntPtr]::Zero) { $null=[NexusFixtureNative]::GetWindowThreadProcessId($console,[ref]$consoleOwner) }
    $consoleVisible=($console -ne [IntPtr]::Zero -and [NexusFixtureNative]::IsWindowVisible($console))
    Write-NexusFixtureRecord (Join-Path $env:NEXUS_FIXTURE_SCRATCH 'console-witnesses.jsonl') @{
        pid=$PID;console_hwnd=$console.ToInt64();console_owner_pid=$consoleOwner;visible=$consoleVisible}
    if ($consoleVisible) {throw 'test controller has a visible console'}
}
