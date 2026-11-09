<# Shared TEST-ONLY Windows process owner. Never dot-source from production.
   CREATE_SUSPENDED lets the parent persist identity before the first child
   instruction; STARTF_USESHOWWINDOW/SW_HIDE applies before console creation.
   Default standard handles are files, never WSL pipes. Native trees retain the
   admitted existing non-visible station/own desktop. Real-WMI candidates set
   initial desktop semantics through a read-back normalized parameter copy of
   an uninitialized suspended cmd before any execution; first-wrapper placement
   is required, not presumed. Command/environment/standard handles are preserved.
   No running/USER-connected target is relocated; product flags stay intact. #>
$global:NexusFixtureOwnedHandles = @{}
$global:NexusFixtureOwnedThreads = @{}
if(-not (Get-Variable NexusFixturePlacement -Scope Script -ErrorAction SilentlyContinue)) {$script:NexusFixturePlacement = $null}
if (-not ('NexusFixtureNative' -as [type])) {
    $nativeSource=@'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
public static class NexusFixtureNative {
    // Test ownership only: no limits, KILL_ON_JOB_CLOSE or group termination.
    // The WSL observer's native custodian retains this handle through the
    // final audit, even if a creator dies before writing its child ledger.
    static readonly System.Collections.Generic.Dictionary<string,IntPtr> jobs = new();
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
    [DllImport("KernelBase.dll",SetLastError=true)] static extern bool CompareObjectHandles(IntPtr first,IntPtr second);
    [DllImport("kernel32.dll", SetLastError=true)] public static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("kernel32.dll", SetLastError=true)] public static extern bool GetProcessTimes(IntPtr h, out long created, out long exited, out long kernel, out long user);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    public static extern bool QueryFullProcessImageName(IntPtr h, int flags, StringBuilder image, ref int size);
    [DllImport("kernel32.dll", SetLastError=true)] public static extern bool TerminateProcess(IntPtr h, uint code);
    [DllImport("kernel32.dll")] public static extern uint WaitForSingleObject(IntPtr h, uint ms);
    [DllImport("kernel32.dll",SetLastError=true)] public static extern bool GetExitCodeProcess(IntPtr h, out uint code);
    [DllImport("ntdll.dll")] public static extern int NtResumeProcess(IntPtr handle);
    [DllImport("kernel32.dll")] public static extern IntPtr GetConsoleWindow();
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr OpenJobObject(uint access, bool inherit, string name);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool IsProcessInJob(IntPtr process, IntPtr job, out bool member);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool QueryInformationJobObject(IntPtr job, int kind, IntPtr data, uint size, out uint returned);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindow callback, IntPtr arg);
    public delegate bool EnumWindow(IntPtr hwnd, IntPtr arg);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
    public static extern IntPtr CreateDesktop(string name,IntPtr device,IntPtr mode,uint flags,uint access,IntPtr security);
    [DllImport("user32.dll")] public static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
    public static extern IntPtr CreateWindowStation(string name,uint flags,uint access,IntPtr security);
    [DllImport("user32.dll",SetLastError=true)] public static extern bool SetProcessWindowStation(IntPtr station);
    [DllImport("user32.dll")] public static extern IntPtr GetProcessWindowStation();
    [DllImport("user32.dll")] public static extern bool CloseWindowStation(IntPtr station);
    [DllImport("user32.dll",SetLastError=true)] public static extern IntPtr GetThreadDesktop(uint tid);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
    static extern IntPtr OpenDesktop(string name,uint flags,bool inherit,uint access);
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
    static extern bool GetUserObjectInformation(IntPtr handle,int kind,IntPtr data,uint size,out uint needed);
    [DllImport("user32.dll",SetLastError=true)]
    static extern bool EnumDesktopWindows(IntPtr desktop,EnumWindow callback,IntPtr arg);
    [DllImport("user32.dll",SetLastError=true)] static extern bool SetThreadDesktop(IntPtr desktop);
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
    static extern IntPtr CreateWindowEx(uint extended,string windowClass,string title,uint style,
        int x,int y,int width,int height,IntPtr parent,IntPtr menu,IntPtr instance,IntPtr data);
    [DllImport("user32.dll",SetLastError=true)] static extern bool DestroyWindow(IntPtr window);
    [DllImport("kernel32.dll")] static extern uint GetCurrentProcessId();
    public static string ObjectName(IntPtr handle) {
        uint needed; GetUserObjectInformation(handle,2,IntPtr.Zero,0,out needed);
        IntPtr data=Marshal.AllocHGlobal((int)needed);
        try {
            if(!GetUserObjectInformation(handle,2,data,needed,out needed)) throw new Win32Exception(Marshal.GetLastWin32Error());
            return Marshal.PtrToStringUni(data);
        } finally {Marshal.FreeHGlobal(data);}
    }
    public static uint StationFlags(IntPtr station) {
        uint needed; IntPtr data=Marshal.AllocHGlobal(12);
        try {
            if(!GetUserObjectInformation(station,1,data,12,out needed)) throw new Win32Exception(Marshal.GetLastWin32Error());
            return (uint)Marshal.ReadInt32(data,8);
        } finally {Marshal.FreeHGlobal(data);}
    }
    [DllImport("advapi32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
    static extern bool ConvertStringSecurityDescriptorToSecurityDescriptor(string sddl,uint revision,out IntPtr sd,out uint size);
    [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr memory);
    public static IntPtr CreateDesktopWithDacl(string name,string sddl) {
        IntPtr sd; uint size;
        if(!ConvertStringSecurityDescriptorToSecurityDescriptor(sddl,1,out sd,out size)) throw new Win32Exception(Marshal.GetLastWin32Error());
        IntPtr security=Marshal.AllocHGlobal(Marshal.SizeOf<Security>());
        try {
            Marshal.StructureToPtr(new Security{length=Marshal.SizeOf<Security>(),descriptor=sd,inherit=0},security,false);
            IntPtr desktop=CreateDesktop(name,IntPtr.Zero,IntPtr.Zero,0,0xF01FF,security);
            if(desktop==IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
            return desktop;
        } finally {Marshal.FreeHGlobal(security);LocalFree(sd);}
    }
    public static IntPtr OpenOwnedDesktop(string name) {
        IntPtr desktop=OpenDesktop(name,0,false,0xF01FF);
        if(desktop==IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
        return desktop;
    }
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
    public static extern IntPtr OpenWindowStation(string name,bool inherit,uint access);
    public static object CheckThreadDesktop(int tid,IntPtr station,string expected,bool allowUninitialized=false) {
        // GetThreadDesktop reads the ACTUAL target thread, not STARTUPINFO.
        // SetThreadDesktop on our fresh witness thread can only succeed if the
        // returned target desktop belongs to the expected process station.
        IntPtr desktop=GetThreadDesktop((uint)tid);
        if(desktop==IntPtr.Zero) {
            int error=Marshal.GetLastWin32Error();
            // USER station/desktop connection is lazy. A suspended console
            // process can have no USER desktop yet (NULL/error 0). Record the
            // unavailable fact, NEVER call it actual placement. Its exact
            // token/owned station are checked before resume; the first wrapper
            // must supply the actual object/location witness before work.
            if(allowUninitialized && error==0) return new {available=false,target_tid=tid,error=error,
                reason="no USER desktop connection on sampled thread",target_not_relocated=true};
            throw new Win32Exception(error);
        }
        IntPtr previous=GetProcessWindowStation();object sample=null;Exception failure=null;
        if(!SetProcessWindowStation(station)) throw new Win32Exception(Marshal.GetLastWin32Error());
        try {
            IntPtr known=OpenOwnedDesktop(expected);
            try {
                if(!CompareObjectHandles(known,known)) throw new Exception("desktop-object comparison API unavailable for own handle");
                if(!CompareObjectHandles(desktop,known)) throw new Win32Exception(Marshal.GetLastWin32Error(),"WMI_DESKTOP_OBJECT_MISMATCH: actual target desktop is not the owned desktop object");
            } finally {CloseDesktop(known);}
            var thread=new System.Threading.Thread(()=>{
                try {
                    if(!SetThreadDesktop(desktop)) throw new Win32Exception(Marshal.GetLastWin32Error());
                    string actual=ObjectName(GetThreadDesktop(GetCurrentThreadId()));
                    if(actual!=expected) throw new Exception("actual target desktop name mismatch");
                    sample=new {available=true,target_tid=tid,actual_desktop=actual,station=ObjectName(station),
                        uoi_flags=StationFlags(station),same_owned_desktop_object=true,station_membership_verified=true,target_not_relocated=true};
                } catch(Exception error) {failure=error;}
            });
            thread.Name="nexus-fixture-target-desktop-witness";thread.Start();thread.Join();
            if(failure!=null) throw failure;
            return sample;
        } finally {if(!SetProcessWindowStation(previous)) throw new Win32Exception(Marshal.GetLastWin32Error());}
    }
    public static object AllDesktopWindows(IntPtr desktop,IntPtr station) {
        // EnumDesktopWindows returned FALSE/error 0 on the now-empty owned
        // desktop in the native before witness. Never call that zero windows.
        // A private invisible sentinel makes every sample nonempty and proves
        // that visibility is NOT a filter. It is included and identified in
        // the inventory, then destroyed by its own creating thread only.
        object sample=null; Exception failure=null;
        IntPtr previous=GetProcessWindowStation();
        if(!SetProcessWindowStation(station)) throw new Win32Exception(Marshal.GetLastWin32Error());
        try {
            if((StationFlags(station)&1)!=0) throw new Exception("fixture station became visible before window sample");
            var thread=new System.Threading.Thread(()=>{
                IntPtr sentinel=IntPtr.Zero;
                try {
                    if(!SetThreadDesktop(desktop)) throw new Win32Exception(Marshal.GetLastWin32Error());
                    string actual=ObjectName(GetThreadDesktop(GetCurrentThreadId()));
                    if(actual!=ObjectName(desktop)) throw new Exception("window witness thread outside own desktop");
                    sentinel=CreateWindowEx(0,"STATIC","Nexus fixture invisible enumeration sentinel",0,
                        0,0,1,1,IntPtr.Zero,IntPtr.Zero,IntPtr.Zero,IntPtr.Zero);
                    if(sentinel==IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
                    int owner;GetWindowThreadProcessId(sentinel,out owner);
                    if(owner!=GetCurrentProcessId() || IsWindowVisible(sentinel)) throw new Exception("invalid owned invisible sentinel");
                    bool found=false;
                    var rows=new System.Collections.Generic.List<object>();
                    if(!EnumDesktopWindows(desktop,(h,a)=>{int pid;GetWindowThreadProcessId(h,out pid);
                        bool plant=h==sentinel;found|=plant;
                        rows.Add(new {hwnd=h.ToInt64(),pid=pid,visible=IsWindowVisible(h),fixture_sentinel=plant});return true;},IntPtr.Zero))
                        throw new Win32Exception(Marshal.GetLastWin32Error());
                    if(!found) throw new Exception("invisible window sensitivity sentinel was not enumerated");
                    sample=new {windows=rows.ToArray(),enum_api_succeeded=true,includes_invisible=true,
                        sentinel_hwnd=sentinel.ToInt64(),sentinel_pid=owner,sentinel_seen=found,
                        sentinel_visible=false,actual_thread_desktop=actual};
                } catch(Exception error) {failure=error;}
                finally {
                    if(sentinel!=IntPtr.Zero && !DestroyWindow(sentinel)) failure=new Win32Exception(Marshal.GetLastWin32Error());
                }
            });
            thread.Name="nexus-fixture-window-sensitivity";
            thread.Start();thread.Join();
            if(failure!=null) throw failure;
            return sample;
        } finally {
            if(!SetProcessWindowStation(previous)) throw new Win32Exception(Marshal.GetLastWin32Error());
        }
    }
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out int pid);
    public static Info Start(string exe, string line, string cwd, string stdout, string stderr, string desktop, string jobName, bool consoleOutput=false, bool debug=false) {
        Security sa = new Security { length=Marshal.SizeOf<Security>(), inherit=1 };
        IntPtr input=IntPtr.Zero, output=IntPtr.Zero, error=IntPtr.Zero, attributes=IntPtr.Zero, handles=IntPtr.Zero, jobList=IntPtr.Zero;
        try {
            input=CreateFile("NUL", 0x80000000, 3, ref sa, 3, 0x80, IntPtr.Zero);
            output=CreateFile(stdout, 0x40000000, 3, ref sa, 2, 0x80, IntPtr.Zero);
            error=CreateFile(stderr, 0x40000000, 3, ref sa, 2, 0x80, IntPtr.Zero);
            if(input==new IntPtr(-1)||output==new IntPtr(-1)||error==new IntPtr(-1))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            // With consoleOutput only SW_HIDE is set: Windows initializes real
            // console std handles. The default remains exactly the file lane.
            Startup si=new Startup { cb=Marshal.SizeOf<StartupEx>(), flags=0x101, show=0,
                input=input, output=output, error=error, desktop=desktop };
            if(consoleOutput) si.flags=1;
            // Inherit ONLY these three file handles. Otherwise an unrelated
            // inheritable WSL interop pipe can keep the short bootstrap alive
            // until its long-running controller/daemon exits.
            IntPtr size=IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero,2,0,ref size);
            attributes=Marshal.AllocHGlobal(size);
            if(!InitializeProcThreadAttributeList(attributes,2,0,ref size))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            handles=Marshal.AllocHGlobal(3*IntPtr.Size);
            Marshal.WriteIntPtr(handles,0,input); Marshal.WriteIntPtr(handles,IntPtr.Size,output);
            Marshal.WriteIntPtr(handles,2*IntPtr.Size,error);
            if(!UpdateProcThreadAttribute(attributes,0,new IntPtr(0x20002),handles,
                new IntPtr(3*IntPtr.Size),IntPtr.Zero,IntPtr.Zero))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            jobList=Marshal.AllocHGlobal(IntPtr.Size);
            Marshal.WriteIntPtr(jobList,HoldJob(jobName));
            // PROC_THREAD_ATTRIBUTE_JOB_LIST: assignment is part of creation,
            // not a vulnerable CreateProcess -> AssignProcessToJobObject gap.
            if(!UpdateProcThreadAttribute(attributes,0,new IntPtr(0x2000D),jobList,
                new IntPtr(IntPtr.Size),IntPtr.Zero,IntPtr.Zero))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            StartupEx sx=new StartupEx {basic=si,attributes=attributes};
            Info info;
            // SUSPENDED | NEW_CONSOLE | NEW_PROCESS_GROUP, with DEBUG_PROCESS only
            // for an explicit public-create proof. Not pythonw/DETACHED here.
            if(!CreateProcess(exe,new StringBuilder(line),IntPtr.Zero,IntPtr.Zero,true,
                0x4|0x10|0x200|0x80000|(debug?1U:0U),IntPtr.Zero,cwd,ref sx,out info))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            return info;
        } finally {
            if(attributes!=IntPtr.Zero) {DeleteProcThreadAttributeList(attributes);Marshal.FreeHGlobal(attributes);}
            if(handles!=IntPtr.Zero) Marshal.FreeHGlobal(handles);
            if(jobList!=IntPtr.Zero) Marshal.FreeHGlobal(jobList);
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
    public static IntPtr HoldJob(string name) {
        if(jobs.TryGetValue(name,out IntPtr held)) return held;
        IntPtr job=CreateJobObject(IntPtr.Zero,name);
        if(job==IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
        jobs.Add(name,job);
        return job;
    }
    public static bool JobExists(string name) {
        IntPtr job=OpenJobObject(4,false,name);
        if(job!=IntPtr.Zero) {CloseHandle(job);return true;}
        int error=Marshal.GetLastWin32Error();
        if(error==2) return false;
        throw new Win32Exception(error);
    }
    public static void AssignJob(IntPtr process, string name) {
        IntPtr job=HoldJob(name);
        bool member;
        if(!IsProcessInJob(process,job,out member)) throw new Win32Exception(Marshal.GetLastWin32Error());
        if(!member && !AssignProcessToJobObject(job,process)) throw new Win32Exception(Marshal.GetLastWin32Error());
    }
    public static bool InJob(IntPtr process, string name) {
        IntPtr job=OpenJobObject(4,false,name);
        if(job==IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
        try {
            bool member;
            if(!IsProcessInJob(process,job,out member)) throw new Win32Exception(Marshal.GetLastWin32Error());
            return member;
        } finally {CloseHandle(job);}
    }
    public static int[] JobMembers(string name) {
        IntPtr job=OpenJobObject(4,false,name);
        if(job==IntPtr.Zero) throw new Win32Exception(Marshal.GetLastWin32Error());
        try {
            uint size=256;
            while(true) {
                IntPtr data=Marshal.AllocHGlobal((int)size);
                try {
                    uint returned;
                    if(QueryInformationJobObject(job,3,data,size,out returned)) {
                        int count=Marshal.ReadInt32(data,4);
                        int[] result=new int[count];
                        for(int i=0;i<count;i++) result[i]=Marshal.ReadIntPtr(data,8+i*IntPtr.Size).ToInt32();
                        return result;
                    }
                    int error=Marshal.GetLastWin32Error();
                    if(error!=234) throw new Win32Exception(error);
                } finally {Marshal.FreeHGlobal(data);}
                size*=2;
            }
        } finally {CloseHandle(job);}
    }
}
'@
    Add-Type -TypeDefinition ($nativeSource+[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'windows_wmi_fixture.cs')))
}

function Get-NexusFixtureRegistrationCommand([string]$Phase, [switch]$RecordParent, [switch]$ConsoleWitness) {
    $phaseText = $Phase.Replace("'","''")
    $scratchText = $env:NEXUS_FIXTURE_SCRATCH.Replace("'","''")
    $command = @"
`$ErrorActionPreference='Stop'; `$env:NEXUS_FIXTURE_SCRATCH='$scratchText'; `$env:NEXUS_FIXTURE_PHASE='$phaseText';
`$p=[Diagnostics.Process]::GetCurrentProcess(); `$d=Join-Path `$env:NEXUS_FIXTURE_SCRATCH 'process-records'; [IO.Directory]::CreateDirectory(`$d)|Out-Null; `$r=@{schema=1;lane_id=(Split-Path `$env:NEXUS_FIXTURE_SCRATCH -Leaf);phase='$phaseText';pid=`$PID;parent_pid=(Get-CimInstance Win32_Process -Filter "ProcessId=`$PID").ParentProcessId;creation_filetime=`$p.StartTime.ToUniversalTime().ToFileTimeUtc();executable=`$p.MainModule.FileName;base_executable=`$null;spawn_kind='hidden-inherited-native-child';port=0}; [IO.File]::WriteAllText((Join-Path `$d "`$PID-`$(`$r.creation_filetime).json"),(`$r|ConvertTo-Json));
"@
    if($RecordParent) {
        $command = "`$env:NEXUS_FIXTURE_CIM_CHAIN='1';`n"+$command
        $command += @'
$p=[Diagnostics.Process]::GetProcessById($r.parent_pid); $r=@{schema=1;lane_id=(Split-Path $env:NEXUS_FIXTURE_SCRATCH -Leaf);phase='CIM-cmd-parent';pid=$p.Id;parent_pid=$null;creation_filetime=$p.StartTime.ToUniversalTime().ToFileTimeUtc();executable=$p.MainModule.FileName;base_executable=$null;spawn_kind='CIM-hidden-cmd-recorded-by-first-wrapper-statement';port=0}; [IO.File]::WriteAllText((Join-Path $d "$($r.pid)-$($r.creation_filetime).json"),($r|ConvertTo-Json));
'@
        $command += "`n"
    }
    if($ConsoleWitness) {
        $command += @'
foreach($entry in @(Get-ChildItem Env:WORKFLOWY_*)){Remove-Item -LiteralPath "Env:$($entry.Name)"}
foreach($name in @('LOCALAPPDATA','APPDATA','USERPROFILE','HOME','XDG_CONFIG_HOME','XDG_STATE_HOME','XDG_DATA_HOME','XDG_CACHE_HOME')){[Environment]::SetEnvironmentVariable($name,(Join-Path $env:NEXUS_FIXTURE_SCRATCH $name),'Process')}
$env:TEMP=Join-Path $env:NEXUS_FIXTURE_SCRATCH 'temp';$env:TMP=$env:TEMP;$null=[IO.Directory]::CreateDirectory($env:TEMP)
'@
        $command += "`n"
        # Pin exact local helper/binding bytes before creation. Earlier token
        # experiments could not use the runner's WSL UNC reliably; keep first
        # wrapper dependencies local for the current initial-handle candidate.
        $support=Join-Path $env:NEXUS_FIXTURE_SCRATCH 'wmi-support'
        $null=[IO.Directory]::CreateDirectory($support)
        foreach($name in @('windows_hidden_fixture.ps1','windows_wmi_fixture.cs')) {
            $source=Join-Path $PSScriptRoot $name;$destination=Join-Path $support $name
            $bytes=[IO.File]::ReadAllBytes($source)
            if(Test-Path -LiteralPath $destination) {
                if((Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -cne (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash) {throw 'local WMI support changed within one frozen run'}
            } else {[IO.File]::WriteAllBytes($destination,$bytes)}
            Write-NexusFixtureArtifact $destination 'local-WMI-support-before-creation'
        }
        $command += ". '" + (Join-Path $support 'windows_hidden_fixture.ps1').Replace("'","''") + "'`n"
    }
    return $command
}

function Wait-NexusHiddenFixtureProcess($Record,[string]$Scratch,[int]$BudgetMs=60000) {
    $handle=$global:NexusFixtureOwnedHandles[[int]$Record.pid]
    $wait=[NexusFixtureNative]::WaitForSingleObject($handle,[uint32]$BudgetMs)
    if ($wait -eq 258) {
        throw "test observation budget exceeded for $($Record.phase)"
    }
    if($wait -ne 0) {throw "owned process wait failed for $($Record.phase): $wait"}
    [uint32]$code=0
    if(-not [NexusFixtureNative]::GetExitCodeProcess($handle,[ref]$code)) {throw "GetExitCodeProcess failed for owned pid $($Record.pid): $([Runtime.InteropServices.Marshal]::GetLastWin32Error())"}
    return @{ ExitCode=[long]$code; ExitCodeValidated=$true;
        Output=[IO.File]::ReadAllText((Join-Path $Scratch "$($Record.phase).stdout.log"));
        Error=[IO.File]::ReadAllText((Join-Path $Scratch "$($Record.phase).stderr.log")) }
}

function Resume-NexusFixtureSuspendedCim([int]$ProcessId,[string]$Scratch,[string]$Phase,[string]$CommandLine,[long]$NotBefore) {
    # WMI supplies only a PID. Before ANY execution, corroborate its unique
    # scratch command and birth via WMI and the opened OS handle. No requested
    # desktop is credited; the first wrapper must still prove actual placement.
    $handle=[NexusFixtureNative]::OpenProcess(0x101D79,$false,$ProcessId)
    if($handle -eq [IntPtr]::Zero) {throw 'cannot open own suspended WMI cmd'}
    $verified=$false
    try {
        $created=[NexusFixtureNative]::Created($handle)
        $image=[NexusFixtureNative]::Image($handle)
        $actual=Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId"
        Write-NexusFixtureRecord (Join-Path $Scratch 'cim-create-observations.jsonl') @{
            pid=$ProcessId;creation_filetime=$created;image=$image;not_before=$NotBefore;
            cim_command_line=$actual.CommandLine;expected_command_line=$CommandLine;
            cim_creation_filetime=$actual.CreationDate.ToUniversalTime().ToFileTimeUtc();
            cim_image=$actual.ExecutablePath;expected_image=$env:ComSpec;before_resume=$true}
        if($created -lt $NotBefore -or $actual.CommandLine -cne $CommandLine -or
           $actual.CreationDate.ToUniversalTime().ToFileTimeUtc() -ne ($created - ($created % 10)) -or
           $image -ine $env:ComSpec) {
            throw 'suspended WMI cmd birth/image/unique-command mismatch; not adopted or resumed'
        }
        $verified=$true
        $record=@{schema=1;lane_id=(Split-Path $Scratch -Leaf);phase=$Phase;pid=$ProcessId;
            parent_pid=$actual.ParentProcessId;spawn_owner_pid=$PID;creation_filetime=$created;
            executable=$image;base_executable=$null;port=0;before_resume=$true;
            spawn_kind='real-WMI-suspended-command-birth-image-verified';create_flags=0x08000004;
            command_line=$CommandLine;placement_status='not-yet-proved';job_name=(Get-NexusFixtureJobName $Scratch)}
        Write-NexusFixtureRecord (Join-Path $Scratch 'owned-processes.jsonl') $record
        [NexusFixtureNative]::AssignJob($handle,$record.job_name)
        $global:NexusFixtureOwnedHandles[$ProcessId]=$handle
        $placement=Open-NexusFixtureContainedDesktop $Scratch -Wmi
        $custody=Get-Content -LiteralPath (Join-Path $Scratch 'wmi-custody.json') -Raw|ConvertFrom-Json
        $record.authentication_id=[NexusFixtureWmiSupport.Owner]::ProcessAuthenticationId($handle)
        if($record.authentication_id -cne $custody.placement.authentication_id) {throw 'real WMI cmd token differs from unchanged test caller'}
        $threads=@([Diagnostics.Process]::GetProcessById($ProcessId).Threads)
        if($threads.Count -ne 1) {throw 'suspended WMI cmd lacks one unstarted primary thread'}
        $record.primary_tid=$threads[0].Id
        $record.actual_placement=[NexusFixtureNative]::CheckThreadDesktop($threads[0].Id,$placement.station_handle,$placement.record.desktop,$true)
        if($record.actual_placement.available) {throw 'initial handle candidate found an already connected USER thread; not relocating it'}
        $record.primary_thread_state=[string]$threads[0].ThreadState
        $record.primary_wait_reason=[string]$threads[0].WaitReason
        $record.primary_user_time_ticks=$threads[0].UserProcessorTime.Ticks
        if($record.primary_thread_state -cne 'Wait' -or $record.primary_wait_reason -cne 'Suspended' -or $record.primary_user_time_ticks -ne 0) {throw 'WMI cmd initial thread is not observed unexecuted and suspended'}
        Write-NexusFixtureRecord (Join-Path $Scratch 'wmi-initial-desktop-intent.jsonl') $record
        $record.initial_desktop=[NexusFixtureWmiSupport.InitialDesktop]::Install($handle,$threads[0].Id,$CommandLine,$placement.record.qualified,(Join-Path $Scratch 'wmi-initial-desktop-native.txt'))
        Write-NexusFixtureRecord (Join-Path $Scratch 'wmi-initial-desktop.jsonl') $record
        Write-NexusFixtureRecord (Join-Path $Scratch 'owned-processes.jsonl') $record
        $null=Write-NexusFixtureStationPrecheck $Scratch ($Phase+'-before-WMI-resume') $ProcessId $created $image -Wmi
        $status=[NexusFixtureNative]::NtResumeProcess($handle)
        if($status -ne 0) {throw "NtResumeProcess failed for own suspended WMI cmd: $status"}
        Write-NexusFixtureRecord (Join-Path $Scratch 'cim-resume.jsonl') $record
    } catch {
        $wait=[NexusFixtureNative]::WaitForSingleObject($handle,0)
        [uint32]$exitCode=0
        $exitKnown=($wait -eq 0 -and [NexusFixtureNative]::GetExitCodeProcess($handle,[ref]$exitCode))
        Write-NexusFixtureRecord (Join-Path $Scratch 'cim-initialization-failure.jsonl') @{
            pid=$ProcessId;creation_filetime=$created;image=$image;wait_result=$wait;
            actual_process_exit_known=$exitKnown;exit_code=$(if($exitKnown){$exitCode}else{$null});
            error=($_|Out-String);not_product_exit_proof=$true}
        if($verified) {
            $null=[NexusFixtureNative]::TerminateProcess($handle,1)
            $null=[NexusFixtureNative]::WaitForSingleObject($handle,10000)
        }
        throw
    } finally {
        if(-not $global:NexusFixtureOwnedHandles.ContainsKey($ProcessId)) {$null=[NexusFixtureNative]::CloseHandle($handle)}
    }
}

function Register-NexusFixtureCimProcess([int]$ProcessId,[string]$Scratch,[string]$Phase,[int]$ParentRecordBudgetMs=10000) {
    $handle=[NexusFixtureNative]::OpenProcess(0x101901,$false,$ProcessId)
    if ($handle -eq [IntPtr]::Zero) { throw 'cannot open own CIM process' }
    $verified=$false
    try {
        $created=[NexusFixtureNative]::Created($handle)
        $image=[NexusFixtureNative]::Image($handle)
        $watch=[Diagnostics.Stopwatch]::StartNew()
        # WMI returns a PID, not a process handle. Never adopt whichever process
        # happens to occupy it: the known wrapper's first-statement parent record
        # must agree with THIS handle before job assignment, a ledger or signal.
        while(-not $verified) {
            foreach($file in @(Get-ChildItem -LiteralPath (Join-Path $Scratch 'process-records') -Filter "$ProcessId-*.json" -File)) {
                try {
                    $parent=Get-Content -LiteralPath $file.FullName -Raw|ConvertFrom-Json
                    $verified=($parent.spawn_kind -eq 'CIM-hidden-cmd-recorded-by-first-wrapper-statement' -and
                        [int]$parent.pid -eq $ProcessId -and [long]$parent.creation_filetime -eq $created -and
                        [string]$parent.executable -ieq $image)
                    if($verified) {
                        $placement=Open-NexusFixtureContainedDesktop $Scratch -Wmi
                        $witnesses=Join-Path $Scratch 'placement-witnesses.jsonl'
                        $verified=$false
                        if(Test-Path -LiteralPath $witnesses) {
                            foreach($line in Get-Content -LiteralPath $witnesses) {
                                $w=$line|ConvertFrom-Json
                                if($w.parent_pid -eq $ProcessId -and $w.station -ceq $placement.record.station -and
                                   $w.desktop -ceq $placement.record.desktop -and -not ($w.uoi_flags -band 1) -and
                                   'desktop_object_witness' -in $w.PSObject.Properties.Name -and
                                   $w.desktop_object_witness.available -and $w.desktop_object_witness.same_owned_desktop_object) {$verified=$true;break}
                            }
                        }
                    }
                } catch { $verified=$false } # An atomic/short first write may still be completing.
                if($verified) {break}
            }
            if($verified) {break}
            if($watch.ElapsedMilliseconds -ge $ParentRecordBudgetMs) {throw 'CIM ownership not established by first wrapper statement; not adopted or signalled'}
            Microsoft.PowerShell.Utility\Start-Sleep -Milliseconds 20
        }
        $record=@{schema=1;lane_id=(Split-Path $Scratch -Leaf);phase=$Phase;pid=$ProcessId;
            parent_pid=(Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId").ParentProcessId;spawn_owner_pid=$PID;
            creation_filetime=$created;executable=$image;base_executable=$null;
            spawn_kind='CIM-hidden-startup-parent-record-verified';port=0;before_resume=$false}
        $initial=Get-Content -LiteralPath (Join-Path $Scratch 'cim-resume.jsonl')|ForEach-Object {$_|ConvertFrom-Json}|
            Where-Object {$_.pid -eq $ProcessId -and $_.creation_filetime -eq $created}|Select-Object -Last 1
        if(-not $initial) {throw 'original WMI cmd primary-thread custody record unavailable after first wrapper'}
        $record.primary_tid=$initial.primary_tid
        if([NexusFixtureNative]::WaitForSingleObject($handle,0) -eq 0) {
            [uint32]$cmdCode=0
            if(-not [NexusFixtureNative]::GetExitCodeProcess($handle,[ref]$cmdCode)) {throw 'completed WMI cmd exit code unavailable'}
            $record.cmd_process_exit_known=$true;$record.cmd_exit_code=$cmdCode
            $record.cmd_thread_placement=@{available=$false;reason='actual cmd already exited before optional USER sample';not_placement_evidence=$true}
            $record.cmd_threads=@()
        } else {
            $threads=@([Diagnostics.Process]::GetProcessById($ProcessId).Threads)
            $record.cmd_thread_placement=if($initial.primary_tid -in @($threads.Id)) {
                [NexusFixtureNative]::CheckThreadDesktop($initial.primary_tid,$placement.station_handle,$placement.record.desktop,$true)
            } else {@{available=$false;reason='recorded primary thread ended before optional USER sample';not_placement_evidence=$true}}
            $record.cmd_threads=@($threads|ForEach-Object {@{tid=$_.Id;placement=[NexusFixtureNative]::CheckThreadDesktop($_.Id,$placement.station_handle,$placement.record.desktop,$true)}})
        }
        Write-NexusFixtureRecord (Join-Path $Scratch 'cim-post-wrapper-placement.jsonl') $record
        Write-NexusFixtureRecord (Join-Path $Scratch 'owned-processes.jsonl') $record
        $job=Get-NexusFixtureJobName $Scratch
        [NexusFixtureNative]::AssignJob($handle,$job)
        $record.job_name=$job
        Write-NexusFixtureRecord (Join-Path $Scratch 'owned-processes.jsonl') $record
        if($global:NexusFixtureOwnedHandles.ContainsKey($ProcessId)) {$null=[NexusFixtureNative]::CloseHandle($global:NexusFixtureOwnedHandles[$ProcessId])}
        $global:NexusFixtureOwnedHandles[$ProcessId]=$handle
        return $record
    } catch {
        $wait=[NexusFixtureNative]::WaitForSingleObject($handle,0)
        [uint32]$exitCode=0
        $exitKnown=($wait -eq 0 -and [NexusFixtureNative]::GetExitCodeProcess($handle,[ref]$exitCode))
        Write-NexusFixtureRecord (Join-Path $Scratch 'cim-registration-failure.jsonl') @{
            pid=$ProcessId;creation_filetime=$created;image=$image;wait_result=$wait;
            actual_process_exit_known=$exitKnown;exit_code=$(if($exitKnown){$exitCode}else{$null});
            error=($_|Out-String);not_product_exit_proof=$true}
        if($verified) {
            $null=[NexusFixtureNative]::TerminateProcess($handle,1)
            $null=[NexusFixtureNative]::WaitForSingleObject($handle,10000)
        }
        $null=[NexusFixtureNative]::CloseHandle($handle)
        throw
    }
}

function Invoke-NexusFixtureCimCreate([string]$CommandLine,[string]$Phase,[string]$Python='',[string]$Base='',[string]$SourceRoot=$env:NEXUS_RESTART_SOURCE_ROOT,[switch]$Debug) {
    # The real documented WSL -> short CIM issuer is deliberately outside the
    # controller job, retaining the actual documented creator boundary. Debug
    # is a selected test-controller flag, never a product-child override.
    $requests=Join-Path $env:NEXUS_FIXTURE_SCRATCH 'cim-requests'
    $null=[IO.Directory]::CreateDirectory($requests)
    $request=Join-Path $requests ([Guid]::NewGuid().ToString('N')+'.json')
    [IO.File]::WriteAllText(($request+'.tmp'),(@{command_line=$CommandLine;phase=$Phase;python=$Python;base=$Base;source_root=$SourceRoot;debug=$Debug.IsPresent}|ConvertTo-Json))
    [IO.File]::Move(($request+'.tmp'),$request)
    $response=[IO.Path]::ChangeExtension($request,'.response')
    $budget=[Diagnostics.Stopwatch]::StartNew()
    while(-not (Test-Path -LiteralPath $response)) {
        if($budget.Elapsed.TotalSeconds -gt 30) {throw 'hidden CIM issuer observation budget exceeded'}
        Microsoft.PowerShell.Utility\Start-Sleep -Milliseconds 50
    }
    Get-Content -LiteralPath $response -Raw|ConvertFrom-Json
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
    # Preserve the actual generated bytes before execution, including on a
    # later contract failure/deletion. A pathname/hash alone is not that source.
    $bytes=[IO.File]::ReadAllBytes($Path)
    $hash=[Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes)).ToLowerInvariant()
    $directory=Join-Path $Scratch 'fixture-payloads'
    $null=[IO.Directory]::CreateDirectory($directory)
    $retained=Join-Path $directory ([Guid]::NewGuid().ToString('N')+'-'+[IO.Path]::GetFileName($Path))
    [IO.File]::WriteAllBytes($retained,$bytes)
    Write-NexusFixtureRecord (Join-Path $Scratch 'fixture-artifacts.jsonl') @{
        phase=$Phase;path=$Path;sha256=$hash;bytes=$bytes.Length;retained_path=$retained;retained_before_execution=$true }
}

function Get-NexusFixtureJobName([string]$Scratch) {
    $file=Join-Path $Scratch 'fixture-job.txt'
    if (-not (Test-Path -LiteralPath $file)) {
        $temporary=$file+'.'+[Guid]::NewGuid().ToString('N')
        [IO.File]::WriteAllText($temporary,('Local\nexus-fixture-'+[Guid]::NewGuid().ToString('N')))
        try {[IO.File]::Move($temporary,$file)} catch {Remove-Item -LiteralPath $temporary -ErrorAction SilentlyContinue}
    }
    return [IO.File]::ReadAllText($file)
}

function Open-NexusFixtureContainedDesktop([string]$Scratch,[switch]$Create,[switch]$Wmi) {
    if($Wmi -or $env:NEXUS_FIXTURE_CIM_CHAIN -eq '1') {
        if($Create) {throw 'WMI placement reuses the existing desktop custodian only'}
        return Open-NexusFixtureWmiDesktop $Scratch
    }
    # This is CNPKO6's admitted construction, not a new named station or an
    # engine/token/elevation probe. NULL opens the existing per-logon station;
    # only a fresh owned desktop and our own handles are created/closed.
    if($script:NexusFixturePlacement) {return $script:NexusFixturePlacement}
    $station=[NexusFixtureNative]::CreateWindowStation($null,0,0xF037F,[IntPtr]::Zero)
    if($station -eq [IntPtr]::Zero) {throw 'cannot open admitted per-logon station'}
    $desktop=[IntPtr]::Zero
    try {
        $stationName=[NexusFixtureNative]::ObjectName($station)
        $flags=[NexusFixtureNative]::StationFlags($station)
        if($flags -band 1) {throw 'admitted per-logon station is visible'}
        $file=Join-Path $Scratch 'contained-desktop.json'
        $self=[Diagnostics.Process]::GetCurrentProcess()
        $owner=@{pid=$PID;creation_filetime=$self.StartTime.ToUniversalTime().ToFileTimeUtc();image=$self.MainModule.FileName}
        if($Create) {
            if(Test-Path -LiteralPath $file) {throw 'fixture desktop already recorded; not replacing another owner'}
            $name='NexusU02-'+[Guid]::NewGuid().ToString('N')
            Write-NexusFixtureRecord (Join-Path $Scratch 'desktop-intent.jsonl') @{
                station=$stationName;uoi_flags=$flags;desktop=$name;before_creation=$true;owner=$owner;
                origin='CNPKO6 admitted existing per-logon station; fresh fixture desktop'}
        } else {
            $saved=Get-Content -LiteralPath $file -Raw|ConvertFrom-Json
            if($saved.station -cne $stationName) {throw 'fixture station identity changed'}
            $name=$saved.desktop
        }
        $original=[NexusFixtureNative]::GetProcessWindowStation()
        try {
            if(-not [NexusFixtureNative]::SetProcessWindowStation($station)) {throw 'cannot select station for own desktop handle'}
            $desktop=if($Create){[NexusFixtureNative]::CreateDesktopWithDacl($name,'D:(A;;GA;;;WD)(A;;GA;;;AC)')}else{[NexusFixtureNative]::OpenOwnedDesktop($name)}
        } finally {if(-not [NexusFixtureNative]::SetProcessWindowStation($original)){throw 'cannot restore creator window station'}}
        $record=@{station=$stationName;desktop=[NexusFixtureNative]::ObjectName($desktop);
            qualified=($stationName+'\'+$name);uoi_flags=[NexusFixtureNative]::StationFlags($station);owner=$owner}
        if($record.desktop -cne $name -or ($record.uoi_flags -band 1)) {throw 'owned desktop construction/flags mismatch'}
        if($Create) {[IO.File]::WriteAllText($file,($record|ConvertTo-Json -Depth 8))}
        $script:NexusFixturePlacement=@{station_handle=$station;desktop_handle=$desktop;record=$record}
        return $script:NexusFixturePlacement
    } catch {
        if($desktop -ne [IntPtr]::Zero) {$null=[NexusFixtureNative]::CloseDesktop($desktop)}
        $null=[NexusFixtureNative]::CloseWindowStation($station)
        throw
    }
}

function Open-NexusFixtureWmiCustody([string]$Scratch) {
    $file=Join-Path $Scratch 'wmi-custody.json'
    if(Test-Path -LiteralPath $file) {throw 'WMI custody already published; not replacing'}
    $owned=Open-NexusFixtureContainedDesktop $Scratch
    $self=[Diagnostics.Process]::GetCurrentProcess()
    $placement=@{station=$owned.record.station;desktop=$owned.record.desktop;qualified=$owned.record.qualified;
        uoi_flags=[NexusFixtureNative]::StationFlags($owned.station_handle);
        authentication_id=[NexusFixtureWmiSupport.Owner]::ProcessAuthenticationId($self.Handle);
        construction='initial-normalized-parameters-before-first-execution';actual_placement_proved=$false}
    $record=@{owner=@{pid=$PID;creation_filetime=$self.StartTime.ToUniversalTime().ToFileTimeUtc();image=$self.MainModule.FileName};placement=$placement}
    $temporary=$file+'.tmp';[IO.File]::WriteAllText($temporary,($record|ConvertTo-Json -Depth 8));[IO.File]::Move($temporary,$file)
    return $record
}

function Open-NexusFixtureWmiDesktop([string]$Scratch) {
    if(Get-Variable NexusFixtureWmiPlacement -Scope Script -ErrorAction SilentlyContinue) {return $script:NexusFixtureWmiPlacement}
    $saved=(Get-Content -LiteralPath (Join-Path $Scratch 'wmi-custody.json') -Raw|ConvertFrom-Json).placement
    $station=[NexusFixtureNative]::OpenWindowStation($saved.station,$false,0xF037F)
    if($station -eq [IntPtr]::Zero) {throw 'cannot open owned WMI containment station'}
    $desktop=[IntPtr]::Zero
    try {
        if([NexusFixtureNative]::ObjectName($station) -cne $saved.station -or ([NexusFixtureNative]::StationFlags($station) -band 1)) {throw 'actual WMI station identity/flags mismatch'}
        $previous=[NexusFixtureNative]::GetProcessWindowStation()
        try {
            if(-not [NexusFixtureNative]::SetProcessWindowStation($station)) {throw 'cannot select own WMI station'}
            $desktop=[NexusFixtureNative]::OpenOwnedDesktop($saved.desktop)
        } finally {if(-not [NexusFixtureNative]::SetProcessWindowStation($previous)){throw 'cannot restore own process station'}}
        if([NexusFixtureNative]::ObjectName($desktop) -cne $saved.desktop) {throw 'actual WMI desktop identity mismatch'}
        $script:NexusFixtureWmiPlacement=@{station_handle=$station;desktop_handle=$desktop;record=$saved}
        return $script:NexusFixtureWmiPlacement
    } catch {
        if($desktop -ne [IntPtr]::Zero){$null=[NexusFixtureNative]::CloseDesktop($desktop)}
        $null=[NexusFixtureNative]::CloseWindowStation($station);throw
    }
}

function Close-NexusFixtureContainedDesktop {
    if($script:NexusFixturePlacement) {
        # Close only the handles THIS process opened, never another desktop or
        # the shared station object. The custodian retains its own desktop
        # handle until every native tree has been cleaned and audited.
        $null=[NexusFixtureNative]::CloseDesktop($script:NexusFixturePlacement.desktop_handle)
        $null=[NexusFixtureNative]::CloseWindowStation($script:NexusFixturePlacement.station_handle)
        $script:NexusFixturePlacement=$null
    }
    if(Get-Variable NexusFixtureWmiPlacement -Scope Script -ErrorAction SilentlyContinue) {
        $null=[NexusFixtureNative]::CloseDesktop($script:NexusFixtureWmiPlacement.desktop_handle)
        $null=[NexusFixtureNative]::CloseWindowStation($script:NexusFixtureWmiPlacement.station_handle)
        Remove-Variable NexusFixtureWmiPlacement -Scope Script
    }
}

function Write-NexusFixtureStationPrecheck([string]$Scratch,[string]$Phase,[int]$ProcessId=0,[long]$Created=0,[string]$Image='',[switch]$BeforeCreation,[switch]$Wmi) {
    $placement=Open-NexusFixtureContainedDesktop $Scratch -Wmi:$Wmi
    $flags=[NexusFixtureNative]::StationFlags($placement.station_handle)
    $name=[NexusFixtureNative]::ObjectName($placement.station_handle)
    if(($flags -band 1) -or $name -cne $placement.record.station) {throw 'contained pre-resume station precheck failed'}
    $record=@{station=$name;uoi_flags=$flags;wsf_visible=($flags -band 1);desktop=$placement.record.qualified;
        station_origin=$(if($Wmi -or $env:NEXUS_FIXTURE_CIM_CHAIN -eq '1'){'initial-owned-desktop-descriptor experiment in existing per-logon station (U2UAS7)'}else{'per-logon-existing (CNPKO6)'});phase=$Phase;pid=$ProcessId;creation_filetime=$Created;image=$Image;
        before_resume=(-not $BeforeCreation);before_creation=[bool]$BeforeCreation}
    Write-NexusFixtureRecord (Join-Path $Scratch 'station-prechecks.jsonl') $record
    return $record
}

function Write-NexusFixtureCurrentPlacement([string]$Scratch) {
    $station=[NexusFixtureNative]::GetProcessWindowStation()
    $desktop=[NexusFixtureNative]::GetThreadDesktop([NexusFixtureNative]::GetCurrentThreadId())
    $self=[Diagnostics.Process]::GetCurrentProcess()
    $record=@{pid=$PID;parent_pid=(Get-CimInstance Win32_Process -Filter "ProcessId=$PID").ParentProcessId;
        creation_filetime=$self.StartTime.ToUniversalTime().ToFileTimeUtc();image=$self.MainModule.FileName;
        phase=$env:NEXUS_FIXTURE_PHASE;station=[NexusFixtureNative]::ObjectName($station);
        desktop=[NexusFixtureNative]::ObjectName($desktop);uoi_flags=[NexusFixtureNative]::StationFlags($station)}
    Write-NexusFixtureRecord (Join-Path $Scratch 'placement-witnesses.jsonl') $record
    # The short file/piped bootstrap initializes the existing rig. Actual
    # controllers/children must demonstrate the owned station, never WinSta0.
    if($env:NEXUS_FIXTURE_PHASE -notmatch '(?:bootstrap|issuer)$') {
        $expected=if($env:NEXUS_FIXTURE_CIM_CHAIN -eq '1') {(Get-Content -LiteralPath (Join-Path $Scratch 'wmi-custody.json') -Raw|ConvertFrom-Json).placement}
            else {Get-Content -LiteralPath (Join-Path $Scratch 'contained-desktop.json') -Raw|ConvertFrom-Json}
        if($record.station -cne $expected.station -or $record.desktop -cne $expected.desktop -or ($record.uoi_flags -band 1)) {
            throw 'actual fixture controller station/desktop placement mismatch'
        }
        if($env:NEXUS_FIXTURE_CIM_CHAIN -eq '1') {
            $placement=Open-NexusFixtureContainedDesktop $Scratch -Wmi
            $record.desktop_object_witness=[NexusFixtureNative]::CheckThreadDesktop([NexusFixtureNative]::GetCurrentThreadId(),$placement.station_handle,$placement.record.desktop)
            Write-NexusFixtureRecord (Join-Path $Scratch 'placement-witnesses.jsonl') $record
        }
    }
}

function Get-NexusFixtureJobRecords([string]$Scratch) {
    $file=Join-Path $Scratch 'fixture-job.txt'
    if (-not (Test-Path -LiteralPath $file)) {return}
    $job=[IO.File]::ReadAllText($file)
    foreach($processId in [NexusFixtureNative]::JobMembers($job)) {
        $h=[NexusFixtureNative]::OpenProcess(0x101001,$false,$processId)
        if($h -eq [IntPtr]::Zero) {
            if($processId -in [NexusFixtureNative]::JobMembers($job)) {throw "cannot inspect owned job member $processId"}
            continue
        }
        try {
            # Membership is checked on THIS handle, not a possibly reused PID.
            if(-not [NexusFixtureNative]::InJob($h,$job)) {continue}
            if([NexusFixtureNative]::WaitForSingleObject($h,0) -eq 0) {continue}
            $record=@{schema=1;lane_id=(Split-Path $Scratch -Leaf);phase='kernel-job-owned-descendant';
                pid=$processId;parent_pid=(Get-CimInstance Win32_Process -Filter "ProcessId=$processId").ParentProcessId;
                creation_filetime=[NexusFixtureNative]::Created($h);executable=[NexusFixtureNative]::Image($h);
                base_executable=$null;job_name=$job;port=0;spawn_kind='verified-kernel-job-member'}
            Write-NexusFixtureRecord (Join-Path $Scratch 'owned-processes.jsonl') $record
            $record
        } catch {
            if([NexusFixtureNative]::WaitForSingleObject($h,0) -ne 0) {throw}
        } finally {$null=[NexusFixtureNative]::CloseHandle($h)}
    }
}

function Start-NexusHiddenFixtureProcess {
    param([string]$Executable, [string[]]$Arguments, [string]$WorkingDirectory,
        [string]$Scratch, [string]$Phase, [int]$Port=0, [string]$Desktop=$null, [switch]$ConsoleOutput, [switch]$Debug)
    $placement=Open-NexusFixtureContainedDesktop $Scratch
    if($Desktop -and $Desktop -cne $placement.record.qualified) {throw 'fixture child requested a desktop outside its owned containment'}
    $Desktop=$placement.record.qualified
    # -I ignores PYTHONDONTWRITEBYTECODE. Enforce read-only borrowed runtime
    # code with the command-line flag before Python can process any .pth file.
    if([IO.Path]::GetFileName($Executable) -match '^python(?:w)?\.exe$' -and '-B' -notin $Arguments) {
        $Arguments=@('-B')+$Arguments
    }
    $line = ((@($Executable) + $Arguments | ForEach-Object { ConvertTo-NexusFixtureArgument $_ }) -join ' ')
    $ledger = Join-Path $Scratch 'owned-processes.jsonl'
    $previousPhase=$env:NEXUS_FIXTURE_PHASE
    $previousJob=$env:NEXUS_FIXTURE_JOB_NAME
    $job=Get-NexusFixtureJobName $Scratch
    try {
        $env:NEXUS_FIXTURE_PHASE=$Phase
        $env:NEXUS_FIXTURE_JOB_NAME=$job
        $native = [NexusFixtureNative]::Start($Executable,$line,$WorkingDirectory,
            (Join-Path $Scratch "$Phase.stdout.log"),(Join-Path $Scratch "$Phase.stderr.log"),$Desktop,$job,[bool]$ConsoleOutput,$Debug.IsPresent)
    } finally { $env:NEXUS_FIXTURE_PHASE=$previousPhase; $env:NEXUS_FIXTURE_JOB_NAME=$previousJob }
    try {
        $record = [ordered]@{ schema=1; lane_id=(Split-Path $Scratch -Leaf); phase=$Phase;
            pid=$native.pid; parent_pid=$PID; creation_filetime=[NexusFixtureNative]::Created($native.process);
            executable=[NexusFixtureNative]::Image($native.process); base_executable=$null;
            source_root=$env:NEXUS_RESTART_SOURCE_ROOT; port=$Port; spawn_kind='CreateProcessW-suspended-hidden-console';
            job_name=$job;
            startup_show_window=0; startup_flags=$(if($ConsoleOutput){1}else{257});
            stdout_policy=$(if($ConsoleOutput){'private-console'}else{'file'}); desktop=$Desktop; before_resume=$true }
        Write-NexusFixtureRecord $ledger $record
        $global:NexusFixtureOwnedHandles[$native.pid] = $native.process
        $record.station_precheck=Write-NexusFixtureStationPrecheck $Scratch $Phase $native.pid $record.creation_filetime $record.executable
        Write-NexusFixtureRecord $ledger $record
        if($Debug) {
            $global:NexusFixtureOwnedThreads[$native.pid]=$native.thread
            $record.debug_process=$true
            $record.original_thread_retained=$true
        } elseif ([NexusFixtureNative]::ResumeThread($native.thread) -eq [uint32]::MaxValue) { throw 'ResumeThread failed' }
        return [pscustomobject]$record
    } catch {
        # Only the still-suspended exact process handle we just created.
        $null = [NexusFixtureNative]::TerminateProcess($native.process,1)
        if($Debug) {$null = [NexusFixtureNative]::CloseHandle($native.thread);$global:NexusFixtureOwnedThreads.Remove($native.pid)}
        throw
    } finally { if(-not $Debug) {$null = [NexusFixtureNative]::CloseHandle($native.thread)} }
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
    $wait=[NexusFixtureNative]::WaitForSingleObject($handle,[uint32]($BudgetSeconds*1000))
    if ($wait -eq 258) {
        throw "native fixture observation budget exceeded in $Phase"
    }
    if($wait -ne 0) {throw "owned fixture Python wait failed: $wait"}
    [uint32]$code = 0
    if(-not [NexusFixtureNative]::GetExitCodeProcess($handle,[ref]$code)) {throw 'GetExitCodeProcess failed for owned fixture Python'}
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

function Get-NexusFixtureRecordedProcesses([string]$Scratch, [switch]$WithoutJob) {
    $ledger = Join-Path $Scratch 'owned-processes.jsonl'
    $rows = @()
    if (Test-Path -LiteralPath $ledger) { $rows = @(Get-Content -LiteralPath $ledger | ForEach-Object { $_ | ConvertFrom-Json }) }
    $records = Join-Path $Scratch 'process-records'
    if (Test-Path -LiteralPath $records) {
        $rows += @(Get-ChildItem -LiteralPath $records -Filter '*.json' -File |
            ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json })
    }
    # The kernel membership closes the create-before-ledger and venv-child
    # windows, including descendants born while an observer is failing. This
    # job has NO limits and is NEVER terminated as a group: each discovered
    # member is recorded and individually validated before any signal.
    $jobFile=Join-Path $Scratch 'fixture-job.txt'
    $job=$null
    if(-not $WithoutJob -and (Test-Path -LiteralPath $jobFile)) {
        $job=[IO.File]::ReadAllText($jobFile)
        # A missing name is NOT evidence of process exit. The custodian holds
        # the original job until this sweep and its final audit have finished.
        if(-not [NexusFixtureNative]::JobExists($job)) {throw 'fixture custody lost: original job cannot be opened'}
        $null=[NexusFixtureNative]::HoldJob($job)
        $rows += @(Get-NexusFixtureJobRecords $Scratch)
    }
    $rows|Group-Object -Property pid,creation_filetime|ForEach-Object {$_.Group[0]}
}

function Complete-NexusFixtureOwnedProcesses([string]$Scratch, [int[]]$Exclude=@()) {
    $rows=@(Get-NexusFixtureRecordedProcesses $Scratch)
    $Exclude += @($rows|Where-Object {$_.phase -eq 'custody-bootstrap'}|ForEach-Object {[int]$_.pid})
    $failures=[Collections.Generic.List[string]]::new()
    $requestDrain = {
        param($ownedRows)
        $control=Join-Path $Scratch 'control.json'
        if (Test-Path -LiteralPath $control) {
            [IO.File]::WriteAllText((Join-Path $Scratch 'release-job'),'release')
            try {
                $url=(Get-Content -LiteralPath $control -Raw|ConvertFrom-Json).url
                $headers=@{Authorization='Bearer d2-native-fixture-bearer'}
                $current=Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers -TimeoutSec 2
                $record=$ownedRows|Where-Object {$_.pid -eq $current.pid}|Select-Object -First 1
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
            } catch {} # Failed observer cleanup, never a product exit policy.
        }
    }
    & $requestDrain $rows
    $stoppedCreator=$false
    foreach($record in @($rows|Where-Object {$_.phase -in @('controller','launch-bootstrap') -and [int]$_.pid -notin $Exclude})) {
        $h=Open-NexusFixtureOwnedHandle $record
        if($h -eq [IntPtr]::Zero) {continue}
        try {
            if(Test-Path -LiteralPath (Join-Path $Scratch 'exit-code.txt')) { $null=[NexusFixtureNative]::WaitForSingleObject($h,5000) }
            if([NexusFixtureNative]::WaitForSingleObject($h,0) -eq 258) {
                $null=[NexusFixtureNative]::TerminateProcess($h,1)
                $null=[NexusFixtureNative]::WaitForSingleObject($h,10000)
                $failures.Add("forced cleanup controller $($record.pid)")
                $stoppedCreator=$true
            }
        } finally {$null=[NexusFixtureNative]::CloseHandle($h)}
    }
    # Only after the orchestration owner has stopped can its successor set be
    # treated as closed. Drain any successor it created during the first wait.
    $rows += @(Get-NexusFixtureJobRecords $Scratch)
    $rows += @(Get-NexusFixtureRecordedProcesses $Scratch)
    if($stoppedCreator) { & $requestDrain $rows }
    $visible = @([NexusFixtureNative]::VisibleWindows([int[]]@($rows.pid)))
    $placements=@(Open-NexusFixtureContainedDesktop $Scratch)
    if((Test-Path -LiteralPath (Join-Path $Scratch 'wmi-custody.json')) -and $env:NEXUS_FIXTURE_CIM_CHAIN -ne '1') {$placements+=Open-NexusFixtureContainedDesktop $Scratch -Wmi}
    foreach($placement in $placements) {
    $windowSample=[NexusFixtureNative]::AllDesktopWindows($placement.desktop_handle,$placement.station_handle)
    Write-NexusFixtureRecord (Join-Path $Scratch 'contained-window-inventory.jsonl') @{
        observed_utc=[DateTimeOffset]::UtcNow.ToString('o');desktop=$placement.record.qualified;
        windows=$windowSample.windows;includes_invisible=$true;sensitivity=$windowSample;
        sentinel_disposition='private invisible fixture sensitivity window; included then destroyed by its own thread';
        ownership_classification='fixture/product disposition required by focused lane'}
    }
    Write-NexusFixtureRecord (Join-Path $Scratch 'window-witnesses.jsonl') @{
        observed_utc=[DateTimeOffset]::UtcNow.ToString('o'); owned_pids=@($rows.pid); visible_owned_pids=$visible }
    $cleanupBudget=[Diagnostics.Stopwatch]::StartNew()
    $auditRows=@($rows)
    do {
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
    $rows=@(Get-NexusFixtureJobRecords $Scratch|Where-Object {[int]$_.pid -notin $Exclude})
    $auditRows += @($rows)
    if($rows.Count -and $cleanupBudget.Elapsed.TotalSeconds -gt 60) {
        $failures.Add('owned job members remain beyond test cleanup observation budget'); break
    }
    } while($rows.Count)
    $remaining=@(Get-NexusFixtureJobRecords $Scratch|Where-Object {[int]$_.pid -notin $Exclude})
    # A second exact-identity audit also covers record-first CIM processes that
    # are outside our native job/parent tree. No membership shortcut here.
    $audit=@()
    $auditRows += @(Get-NexusFixtureRecordedProcesses $Scratch)
    foreach($record in @($auditRows|Sort-Object -Property pid,creation_filetime -Unique)) {
        if([int]$record.pid -in $Exclude) {continue}
        $state=''
        $h=Open-NexusFixtureOwnedHandle $record ([ref]$state)
        if($h -ne [IntPtr]::Zero) {$null=[NexusFixtureNative]::CloseHandle($h);$failures.Add("audit matched-live pid $($record.pid)")}
        if($state -like 'unverified-*') {$failures.Add("audit pid $($record.pid): $state")}
        $audit += @{pid=$record.pid;creation_filetime=$record.creation_filetime;outcome=$state}
    }
    Write-NexusFixtureRecord (Join-Path $Scratch 'owned-identity-audit.jsonl') @{observer_pid=$PID;records=$audit;remaining_job_pids=@($remaining|ForEach-Object {$_.pid})}
    Write-NexusFixtureRecord (Join-Path $Scratch 'cleanup-summary.jsonl') @{
        observer_pid=$PID;remaining_owned_pids=@($remaining|ForEach-Object {$_.pid});forced_or_unverified=@($failures.ToArray())}
    if($remaining.Count) {$failures.Add('owned descendants remain')}
    foreach ($handle in @($global:NexusFixtureOwnedHandles.Values)) { $null = [NexusFixtureNative]::CloseHandle($handle) }
    $global:NexusFixtureOwnedHandles.Clear()
    if ($visible.Count) { throw "owned visible Windows window detected: $visible" }
    if ($failures.Count) { throw ($failures -join '; ') }
}

function Test-NexusFixtureFinalAudit([string]$Scratch) {
    # After custody is released, never recreate/reopen a vanished job as an
    # exit witness. Inspect every persisted creation/image identity directly,
    # including the custodian and all earlier cleanup/bootstrap processes.
    $failures=@()
    $audit=@()
    foreach($record in @(Get-NexusFixtureRecordedProcesses $Scratch -WithoutJob)) {
        if([int]$record.pid -eq $PID) {continue}
        $state=''
        $h=Open-NexusFixtureOwnedHandle $record ([ref]$state)
        if($h -ne [IntPtr]::Zero) {$null=[NexusFixtureNative]::CloseHandle($h)}
        $audit += @{pid=$record.pid;creation_filetime=$record.creation_filetime;outcome=$state}
        if($state -eq 'matched-live' -or $state -like 'unverified-*') {$failures += "$($record.pid): $state"}
    }
    Write-NexusFixtureRecord (Join-Path $Scratch 'final-owned-identity-audit.jsonl') @{
        observer_pid=$PID;records=$audit;matched_live_or_unverified=$failures;read_only=$true}
    if($failures.Count) {throw "final owned-identity audit: $($failures -join '; ')"}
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
    Write-NexusFixtureCurrentPlacement $env:NEXUS_FIXTURE_SCRATCH
}
