param([string]$SourceRoot,[string]$NativePython,[string]$Scratch,[switch]$ConsoleOutput)
$ErrorActionPreference='Stop'
$env:NEXUS_FIXTURE_SCRATCH=$Scratch
$env:NEXUS_RESTART_SOURCE_ROOT=$SourceRoot
$env:PYTHONDONTWRITEBYTECODE='1'
$env:WORKFLOWY_LOG_DIR=Join-Path $Scratch 'canonical'
$env:WORKFLOWY_FILE_LOGGING='0'
. (Join-Path $SourceRoot 'tests/windows_hidden_fixture.ps1')
$code=1
$desktop=[IntPtr]::Zero
try {
    $runtime=(Join-Path $SourceRoot 'tests/windows_fixture_runtime.py')|ConvertTo-Json -Compress
    $source=(Join-Path $SourceRoot 'src')|ConvertTo-Json -Compress
    $child=@"
import runpy
n=runpy.run_path($runtime)
n['install']()
import sys,os,json,threading,ctypes,msvcrt,warnings,logging,hashlib
from ctypes import wintypes as w
from pathlib import Path
sys.path.insert(0,$source)
from workflowy_mcp import daemon_output as output
initial_streams={name:type(getattr(getattr(sys,name),'buffer',None).raw).__name__ for name in ('stdout','stderr')}
block_namespace={'blocked':threading.Event()}
exec('def block(self,channel,data): blocked.wait()',block_namespace)
output._ConsoleMirror._native_write=block_namespace['block']
owner=output.install_daemon_output()
assert output.install_daemon_output() is owner
print('native-python-out')
print('native-python-err',file=sys.stderr)
sys.__stdout__.buffer.write(b'native-dunder-out\n')
sys.__stderr__.write('native-dunder-err\n')
os.write(1,b'native-fd-out\n')
os.write(2,b'native-fd-err\n')
sys.stderr.write('native-unicode-雪\n')
os.write(1,b'NATIVE_BINARY:\xff\x00\xfe\n')
k=ctypes.WinDLL('kernel32',use_last_error=True)
k.GetStdHandle.argtypes=[w.DWORD];k.GetStdHandle.restype=w.HANDLE
k.GetFileType.argtypes=[w.HANDLE];k.GetFileType.restype=w.DWORD
k.WriteFile.argtypes=[w.HANDLE,ctypes.c_void_p,w.DWORD,ctypes.POINTER(w.DWORD),ctypes.c_void_p]
for channel,tag in ((1,b'native-slot-out\n'),(2,b'native-slot-err\n')):
    size=w.DWORD()
    assert k.WriteFile(k.GetStdHandle((-10-channel)&0xffffffff),tag,len(tag),ctypes.byref(size),None)
    assert size.value==len(tag)
before={str(channel):{'slot':k.GetStdHandle((-10-channel)&0xffffffff),'crt':msvcrt.get_osfhandle(channel),'type':k.GetFileType(k.GetStdHandle((-10-channel)&0xffffffff))} for channel in (1,2)}
logging.basicConfig(stream=sys.stderr,level=logging.INFO)
logging.error('native-stdlib-record')
tag='native-warning-record'
warnings.warn(tag)
owner.drain()
assert not owner.capture_errors,owner.capture_errors
owner.finalize()
after={str(channel):{'slot':k.GetStdHandle((-10-channel)&0xffffffff),'crt':msvcrt.get_osfhandle(channel),'type':k.GetFileType(k.GetStdHandle((-10-channel)&0xffffffff))} for channel in (1,2)}
Path(os.environ['NEXUS_FIXTURE_SCRATCH'],'owner-state.json').write_text(json.dumps({'pid':os.getpid(),'python':sys.version,'base_executable':sys._base_executable,'dont_write_bytecode':sys.dont_write_bytecode,'module':output.__file__,'module_sha256':hashlib.sha256(Path(output.__file__).read_bytes()).hexdigest(),'production_entrypoint':False,'initial_streams':initial_streams,'before':before,'after':after,'capture_errors':owner.capture_errors,'worker_stderr_routed':all(getattr(t,'_stderr',None) is owner.stderr_stream for t in [owner.file_thread,owner._mirror.thread]+[r.thread for r in owner.readers]),'mirror_alive':owner._mirror.thread.is_alive(),'file_finalized':owner._finalized,'path':str(owner.path)}))
class Late:
    def __del__(self,write=os.write,stream=sys.stderr,marker=os.open(Path(os.environ['NEXUS_FIXTURE_SCRATCH'],'late-entered'),os.O_CREAT|os.O_WRONLY|os.O_BINARY,0o600)):
        write(marker,b'entered\n')
        stream.write('native-late-python\n')
        write(2,b'native-late-row\n'*10000)
late=Late()
"@
    $path=Join-Path $Scratch 'owner-child.py'
    [IO.File]::WriteAllText($path,$child)
    Write-NexusFixtureArtifact $path 'owner-child-source'
    if($ConsoleOutput) {
        $name='nexus-owner-console-'+[Guid]::NewGuid().ToString('N')
        $desktop=[NexusFixtureNative]::CreateDesktop($name,[IntPtr]::Zero,[IntPtr]::Zero,0,0x10000000,[IntPtr]::Zero)
        if($desktop -eq [IntPtr]::Zero){throw 'private desktop unavailable'}
        $record=Start-NexusHiddenFixtureProcess -Executable $NativePython -Arguments @('-I',$path) `
            -WorkingDirectory $Scratch -Scratch $Scratch -Phase 'owner-child' -Desktop ('winsta0\'+$name) -ConsoleOutput
        $wait=Wait-NexusHiddenFixtureProcess $record $Scratch 60000
        if($wait.ExitCode -ne 0){throw "console owner child failed: $($wait.ExitCode)"}
    } else {
        $null=Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I',$path) -Scratch $Scratch -Phase 'owner-child'
    }
    $code=0
} catch {[IO.File]::WriteAllText((Join-Path $Scratch 'failure.txt'),[string]$_)}
finally {
    try {Complete-NexusFixtureOwnedProcesses -Scratch $Scratch -Exclude @($PID)}
    catch {$code=1;[IO.File]::WriteAllText((Join-Path $Scratch 'cleanup-failure.txt'),[string]$_)}
    if($desktop -ne [IntPtr]::Zero){$null=[NexusFixtureNative]::CloseDesktop($desktop)}
    [IO.File]::WriteAllText((Join-Path $Scratch 'exit-code.txt'),[string]$code)
}
exit $code
