<# TEST ONLY: retain and replay an accepting console on a never-switched desktop.
   Dot-sourced by the existing native restart controller, not a second restarter. #>
Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
public static class NexusOutputConsole {
    [StructLayout(LayoutKind.Sequential)] public struct Coord { public short x,y; public Coord(short a,short b){x=a;y=b;} }
    [StructLayout(LayoutKind.Sequential)] public struct Rect { public short left,top,right,bottom; }
    [StructLayout(LayoutKind.Sequential)] public struct Screen { public Coord size,cursor;public short attributes;public Rect window;public Coord maximum; }
    [DllImport("kernel32.dll")] public static extern bool FreeConsole();
    [DllImport("kernel32.dll",SetLastError=true)] public static extern bool AttachConsole(uint pid);
    [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)] public static extern IntPtr CreateFile(string name,uint access,uint share,IntPtr sa,uint disposition,uint flags,IntPtr template);
    [DllImport("kernel32.dll",SetLastError=true)] public static extern bool GetConsoleScreenBufferInfo(IntPtr h,out Screen s);
    [DllImport("kernel32.dll",SetLastError=true)] public static extern bool SetConsoleScreenBufferSize(IntPtr h,Coord size);
    [DllImport("kernel32.dll",SetLastError=true)] public static extern bool GetConsoleMode(IntPtr h,out uint mode);
    [DllImport("kernel32.dll",SetLastError=true)] public static extern bool SetConsoleMode(IntPtr h,uint mode);
    [DllImport("kernel32.dll",SetLastError=true)] public static extern IntPtr CreateConsoleScreenBuffer(uint access,uint share,IntPtr sa,uint flags,IntPtr data);
    [DllImport("kernel32.dll",EntryPoint="ReadConsoleOutputCharacterW",SetLastError=true)] static extern bool Read(IntPtr h,IntPtr text,uint length,Coord origin,out uint read);
    [DllImport("kernel32.dll",EntryPoint="WriteConsoleW",SetLastError=true)] static extern bool Write(IntPtr h,IntPtr text,uint length,out uint written,IntPtr reserved);
    public static Screen Info(IntPtr h) {Screen s;if(!GetConsoleScreenBufferInfo(h,out s))throw new Win32Exception(Marshal.GetLastWin32Error());return s;}
    public static string Counted(IntPtr h) {
        Screen s=Info(h);int count=s.size.x*s.size.y;uint read;IntPtr buffer=Marshal.AllocHGlobal(count*2);
        try {if(!Read(h,buffer,(uint)count,new Coord(),out read)||read!=count)throw new Win32Exception(Marshal.GetLastWin32Error());return Marshal.PtrToStringUni(buffer,(int)read);}
        finally {Marshal.FreeHGlobal(buffer);}
    }
    public static void Replay(IntPtr h,byte[] bytes) {
        if(bytes.Length%2!=0)throw new Exception("partial UTF16 unit in trace");
        IntPtr buffer=Marshal.AllocHGlobal(bytes.Length);
        try {Marshal.Copy(bytes,0,buffer,bytes.Length);uint n;if(!Write(h,buffer,(uint)(bytes.Length/2),out n,IntPtr.Zero)||n!=bytes.Length/2)throw new Win32Exception(Marshal.GetLastWin32Error());}
        finally {Marshal.FreeHGlobal(buffer);}
    }
}
'@

function Wait-NexusOutputFile([string]$Path) {
    $watch=[Diagnostics.Stopwatch]::StartNew()
    while(-not(Test-Path -LiteralPath $Path)) {
        if($watch.Elapsed.TotalSeconds -gt 60){throw "output observer budget: $Path"}
        Start-Sleep -Milliseconds 20
    }
}

function Start-NexusOutputObservation([string]$Scratch) {
    $files=Join-Path $Scratch 'output-bootstrap-*.ready'
    $watch=[Diagnostics.Stopwatch]::StartNew()
    while(-not(Get-ChildItem $files -ErrorAction SilentlyContinue)) {
        if($watch.Elapsed.TotalSeconds -gt 60){throw 'output bootstrap never arrived'}
        Start-Sleep -Milliseconds 20
    }
    $file=Get-ChildItem $files|Select-Object -First 1
    $processId=[int]($file.BaseName -replace 'output-bootstrap-','')
    $owned=Get-ChildItem (Join-Path $Scratch 'process-records') -Filter "$processId-*.json"|ForEach-Object {Get-Content $_.FullName -Raw|ConvertFrom-Json}|Select-Object -First 1
    if(-not $owned -or $owned.console_visible){throw 'output interpreter ownership/hidden witness missing'}
    $null=[NexusOutputConsole]::FreeConsole()
    if(-not [NexusOutputConsole]::AttachConsole([uint32]$processId)){throw 'cannot retain own private console'}
    $console=[NexusOutputConsole]::CreateFile('CONOUT$',[uint32]3221225472,3,[IntPtr]::Zero,3,0,[IntPtr]::Zero)
    if($console -eq [IntPtr]::Zero -or $console -eq [IntPtr](-1)){throw 'private console handle unavailable'}
    $screen=[NexusOutputConsole]::Info($console)
    if(-not [NexusOutputConsole]::SetConsoleScreenBufferSize($console,[NexusOutputConsole+Coord]::new(120,9001))){throw 'retained screen size failed'}
    [uint32]$mode=0
    if(-not [NexusOutputConsole]::GetConsoleMode($console,[ref]$mode)){throw 'private output mode unavailable'}
    [IO.File]::WriteAllText((Join-Path $Scratch "console-bootstrap-$processId.txt"),[NexusOutputConsole]::Counted($console))
    [IO.File]::WriteAllText((Join-Path $Scratch "output-observer-$processId.ready"),'retained before dependency imports')
    Wait-NexusOutputFile (Join-Path $Scratch "output-pre-capture-$processId.ready")
    $before=[NexusOutputConsole]::Counted($console)
    [IO.File]::WriteAllText((Join-Path $Scratch "console-pre-capture-$processId.txt"),$before)
    [IO.File]::WriteAllText((Join-Path $Scratch "output-capture-$processId.go"),'pre-capture separately sampled')
    return @{handle=$console;pid=$processId;mode=$mode;retained_from_bootstrap=$true;owned=$owned;pre_capture_nonblank=$before.Trim().Length}
}

function Complete-NexusOutputObservation($Observation,[string]$Scratch) {
    $console=$Observation.handle
    $actual=[NexusOutputConsole]::Counted($console)
    $screen=[NexusOutputConsole]::Info($console)
    [IO.File]::WriteAllText((Join-Path $Scratch "console-after-$($Observation.pid).txt"),$actual)
    $replay=[NexusOutputConsole]::CreateConsoleScreenBuffer([uint32]3221225472,3,[IntPtr]::Zero,1,[IntPtr]::Zero)
    if($replay -eq [IntPtr](-1)){throw 'private replay buffer unavailable'}
    $accepted=0;$calls=0
    try {
        if(-not [NexusOutputConsole]::SetConsoleScreenBufferSize($replay,$screen.size)){throw 'replay geometry failed'}
        if(-not [NexusOutputConsole]::SetConsoleMode($replay,$Observation.mode)){throw 'replay mode failed'}
        foreach($line in Get-Content (Join-Path $Scratch "mirror-$($Observation.pid).jsonl")) {
            $row=$line|ConvertFrom-Json
            if($row.thread -ne 'nexus-output-mirror'){throw 'instrumented non-mirror write'}
            if(-not $row.success){continue}
            if($row.function -ne 'WriteConsoleW'){throw 'unexpected non-console mirror API in console cell'}
            $bytes=[Convert]::FromHexString($row.accepted_hex)
            if($bytes.Length -ne 2*$row.written){throw 'accepted mirror count mismatch'}
            [NexusOutputConsole]::Replay($replay,$bytes)
            $accepted += $row.written;$calls++
        }
        $expected=[NexusOutputConsole]::Counted($replay)
        $replayInfo=[NexusOutputConsole]::Info($replay)
        [IO.File]::WriteAllText((Join-Path $Scratch "console-replay-$($Observation.pid).txt"),$expected)
        $equal=($actual -ceq $expected -and $screen.cursor.x -eq $replayInfo.cursor.x -and $screen.cursor.y -eq $replayInfo.cursor.y)
        $result=@{schema=1;pid=$Observation.pid;kind='production-http-accepting-retained-console';attributed=$equal;
            pre_capture_nonblank=$Observation.pre_capture_nonblank;accepted_utf16_units=$accepted;mirror_calls=$calls;
            width=$screen.size.x;height=$screen.size.y;counted_characters=$actual.Length;cursor_x=$screen.cursor.x;cursor_y=$screen.cursor.y;
            replay_cursor_x=$replayInfo.cursor.x;replay_cursor_y=$replayInfo.cursor.y;no_scrollback_overflow=($screen.cursor.y -lt $screen.size.y-1);
            retained_from_bootstrap_through_interpreter_and_launcher_exit=$true;desktop_never_switched=$true;visible=$Observation.owned.console_visible}
        [IO.File]::WriteAllText((Join-Path $Scratch 'output-oracle.json'),($result|ConvertTo-Json -Depth 10))
        if(-not $equal){throw 'STOP_REQUIRED: production console content not attributable to actual mirror writes'}
        if($Observation.pre_capture_nonblank){throw 'STOP_REQUIRED: pre-capture console output in normal HTTP startup'}
        if(-not $result.no_scrollback_overflow -or $accepted -le 0){throw 'STOP_REQUIRED: accepting console attribution window unproven'}
    } finally {$null=[NexusFixtureNative]::CloseHandle($replay)}
}
