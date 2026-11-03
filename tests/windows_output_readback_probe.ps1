param([string]$SourceRoot,[string]$NativePython,[string]$Scratch)
$ErrorActionPreference='Stop'
$env:NEXUS_FIXTURE_SCRATCH=$Scratch
$env:NEXUS_RESTART_SOURCE_ROOT=$SourceRoot
$env:PYTHONDONTWRITEBYTECODE='1'
. (Join-Path $SourceRoot 'tests/windows_hidden_fixture.ps1')
Add-Type -TypeDefinition @'
using System;
using System.Text;
using System.Runtime.InteropServices;
using System.ComponentModel;
public static class NexusOutputReadback {
    [StructLayout(LayoutKind.Sequential)] public struct Coord {public short x,y;}
    [StructLayout(LayoutKind.Sequential)] public struct Rect {public short left,top,right,bottom;}
    [StructLayout(LayoutKind.Sequential)] public struct Screen {public Coord size,cursor;public short attributes;public Rect window;public Coord maximum;}
    [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)] public static extern IntPtr CreateDesktop(string name,IntPtr device,IntPtr mode,uint flags,uint access,IntPtr security);
    [DllImport("user32.dll")] public static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("kernel32.dll",SetLastError=true)] public static extern bool FreeConsole();
    [DllImport("kernel32.dll",SetLastError=true)] public static extern bool AttachConsole(uint pid);
    [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)] public static extern IntPtr CreateFile(string name,uint access,uint share,IntPtr security,uint disposition,uint flags,IntPtr template);
    [DllImport("kernel32.dll",SetLastError=true)] public static extern bool GetConsoleScreenBufferInfo(IntPtr h,out Screen screen);
    [DllImport("kernel32.dll",EntryPoint="ReadConsoleOutputCharacterW",SetLastError=true)]
    public static extern bool ReadCounted(IntPtr h,IntPtr buffer,uint length,Coord origin,out uint read);
    [DllImport("kernel32.dll",EntryPoint="ReadConsoleOutputCharacterW",CharSet=CharSet.Unicode,SetLastError=true)]
    public static extern bool ReadLegacy(IntPtr h,StringBuilder buffer,uint length,Coord origin,out uint read);
    public static Screen Info(IntPtr h) {Screen s;if(!GetConsoleScreenBufferInfo(h,out s))throw new Win32Exception(Marshal.GetLastWin32Error());return s;}
    public static string Counted(IntPtr h) {
        Screen s=Info(h);int count=s.size.x*s.size.y;uint read;
        IntPtr buffer=Marshal.AllocHGlobal(checked(count*2));
        try {
            if(!ReadCounted(h,buffer,(uint)count,new Coord(),out read))throw new Win32Exception(Marshal.GetLastWin32Error());
            if(read!=count)throw new Exception("incomplete native console read");
            // The API does NOT append NUL. StringBuilder's null-terminated
            // marshaller must not choose this length; use the native count.
            return Marshal.PtrToStringUni(buffer,checked((int)read));
        } finally {Marshal.FreeHGlobal(buffer);}
    }
    public static int LegacyLength(IntPtr h) {
        Screen s=Info(h);int count=s.size.x*s.size.y;uint read;
        StringBuilder buffer=new StringBuilder(count);
        if(!ReadLegacy(h,buffer,(uint)count,new Coord(),out read))throw new Win32Exception(Marshal.GetLastWin32Error());
        if(read!=count)throw new Exception("incomplete legacy read");return buffer.Length;
    }
    public static string Canary(IntPtr h) {
        IntPtr buffer=Marshal.AllocHGlobal(14);uint read;
        try {
            for(int i=0;i<7;i++)Marshal.WriteInt16(buffer,i*2,(short)0);
            Marshal.WriteInt16(buffer,8,(short)'X');Marshal.WriteInt16(buffer,10,(short)'Y');
            if(!ReadCounted(h,buffer,4,new Coord(),out read))throw new Win32Exception(Marshal.GetLastWin32Error());
            if(read!=4)throw new Exception("incomplete canary read");
            return Marshal.PtrToStringUni(buffer,6);
        } finally {Marshal.FreeHGlobal(buffer);}
    }
}
'@
$code=1;$desktop=[IntPtr]::Zero;$console=[IntPtr]::Zero
try {
    $runtime=(Join-Path $SourceRoot 'tests/windows_fixture_runtime.py')|ConvertTo-Json -Compress
    $child=@"
import runpy
n=runpy.run_path($runtime)
n['install']()
import os,time,_io
from pathlib import Path
p=Path(os.environ['NEXUS_FIXTURE_SCRATCH'])
(p/'readback-child-ready').write_text('ready')
deadline=time.monotonic()+30
while not (p/'readback-observer-ready').exists():
    if time.monotonic()>deadline: raise RuntimeError('private observer absent')
    time.sleep(.02)
s=_io._WindowsConsoleIO('CONOUT'+'$','w')
assert s.write(b'READBACK_SENTINEL\n')==len(b'READBACK_SENTINEL\n')
"@
    $name='nexus-output-readback-'+[Guid]::NewGuid().ToString('N')
    $desktop=[NexusOutputReadback]::CreateDesktop($name,[IntPtr]::Zero,[IntPtr]::Zero,0,0x10000000,[IntPtr]::Zero)
    if($desktop -eq [IntPtr]::Zero){throw 'private desktop unavailable'}
    $record=Start-NexusHiddenFixtureProcess -Executable $NativePython -Arguments @('-I','-c',$child) `
        -WorkingDirectory $Scratch -Scratch $Scratch -Phase 'readback-child' -Desktop ('winsta0\'+$name)
    $watch=[Diagnostics.Stopwatch]::StartNew()
    while(-not (Test-Path (Join-Path $Scratch 'readback-child-ready'))) {
        if($watch.Elapsed.TotalSeconds -gt 30){throw 'readback child startup observation exceeded'}
        Start-Sleep -Milliseconds 20
    }
    $interpreter=Get-ChildItem (Join-Path $Scratch 'process-records') -Filter '*.json'|
        ForEach-Object {Get-Content $_.FullName -Raw|ConvertFrom-Json}|
        Where-Object {$_.phase -eq 'readback-child' -and $_.spawn_kind -eq 'venv-interpreter-before-heavy-imports'}|Select-Object -Last 1
    if(-not $interpreter){throw 'private interpreter ownership missing'}
    $null=[NexusOutputReadback]::FreeConsole()
    if(-not [NexusOutputReadback]::AttachConsole([uint32]$interpreter.pid)){throw 'cannot retain own private console'}
    $console=[NexusOutputReadback]::CreateFile('CONOUT$',[uint32]3221225472,3,[IntPtr]::Zero,3,0,[IntPtr]::Zero)
    if($console -eq [IntPtr]::Zero -or $console -eq [IntPtr](-1)){throw 'private readback handle unavailable'}
    $before=[NexusOutputReadback]::Counted($console)
    if($before.Trim().Length){throw 'private console received unexpected early output'}
    $hwnd=[NexusFixtureNative]::GetConsoleWindow()
    $visible=($hwnd -ne [IntPtr]::Zero -and [NexusFixtureNative]::IsWindowVisible($hwnd))
    if($visible){throw 'private console visible'}
    [IO.File]::WriteAllText((Join-Path $Scratch 'readback-observer-ready'),'go')
    $wait=Wait-NexusHiddenFixtureProcess $record $Scratch 30000
    if($wait.ExitCode -ne 0){throw "readback child failed: $($wait.Error)"}
    $legacy=[NexusOutputReadback]::LegacyLength($console)
    $after=[NexusOutputReadback]::Counted($console)
    $canary=[NexusOutputReadback]::Canary($console)
    $screen=[NexusOutputReadback]::Info($console)
    [IO.File]::WriteAllText((Join-Path $Scratch 'console-before.txt'),$before)
    [IO.File]::WriteAllText((Join-Path $Scratch 'console-after.txt'),$after)
    [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'),(@{schema=1;kind='counted-console-readback-prototype-not-L5';
        width=$screen.size.x;height=$screen.size.y;cursor_y=$screen.cursor.y;native_requested_cells=([int]$screen.size.x*[int]$screen.size.y);
        counted_characters=$after.Length;legacy_stringbuilder_characters=$legacy;canary=$canary;visible=$visible;desktop_never_switched=$true;
        retained_before_first_byte_through_child_launcher_exit=$true;exit_code=$wait.ExitCode;interpreter=$interpreter}|ConvertTo-Json -Depth 10))
    $code=0
} catch {[IO.File]::WriteAllText((Join-Path $Scratch 'failure.txt'),[string]$_)}
finally {
    if($console -ne [IntPtr]::Zero -and $console -ne [IntPtr](-1)){$null=[NexusFixtureNative]::CloseHandle($console)}
    $null=[NexusOutputReadback]::FreeConsole()
    if($desktop -ne [IntPtr]::Zero){$null=[NexusOutputReadback]::CloseDesktop($desktop)}
    try {Complete-NexusFixtureOwnedProcesses -Scratch $Scratch -Exclude @($PID)}
    catch {$code=1;[IO.File]::WriteAllText((Join-Path $Scratch 'cleanup-failure.txt'),[string]$_)}
    [IO.File]::WriteAllText((Join-Path $Scratch 'exit-code.txt'),[string]$code)
}
exit $code
