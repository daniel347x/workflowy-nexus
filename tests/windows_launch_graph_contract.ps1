<# TEST ONLY. Reuses the existing isolated deployment, station and custody.
   Product Start/shim and their child flags/argv/handles are never substituted. #>
function Invoke-NexusGraphCallerRequest {
    $request=Join-Path $Scratch 'graph-caller-request.json'
    $created=Join-Path $Scratch 'graph-caller-created.json'
    if((Test-Path -LiteralPath $request) -and -not (Test-Path -LiteralPath $created)) {
        $r=Get-Content -LiteralPath $request -Raw|ConvertFrom-Json
        $source=[NexusFixtureNative]::OpenProcess(0x1040,$false,[int]$r.owner.pid)
        Assert ($source -ne [IntPtr]::Zero) 'cannot open exact fixture handle owner'
        try {
            Assert ([NexusFixtureNative]::Created($source) -eq [long]$r.owner.creation_filetime) 'fixture owner birth changed'
            Assert ([NexusFixtureNative]::Image($source) -ieq $r.owner.executable) 'fixture owner image changed'
            $placement=Open-NexusFixtureContainedDesktop $Scratch
            [long[]]$copied=@()
            $native=[NexusGraphCaller]::Create($source,[long[]]$r.handles,[string]$r.app,[string]$r.command,
                [string]$r.environment,[string]$r.cwd,$placement.record.qualified,[ref]$copied)
            $script:NexusGraphCallerPending=$native
            $global:NexusFixtureOwnedHandles[[int]$native.pid]=$native.process
            [long]$birth=0;[long]$exited=0;[long]$kernel=0;[long]$user=0
            Assert ([NexusFixtureNative]::GetProcessTimes($native.process,[ref]$birth,[ref]$exited,[ref]$kernel,[ref]$user)) 'caller times unavailable'
            Assert ($user -eq 0) 'fixture caller executed before custody'
            $record=@{pid=$native.pid;creation_filetime=$birth;executable=[NexusFixtureNative]::Image($native.process);
                parent_pid=$PID;phase='graph-caller';before_resume=$true;primary_thread_id=$native.tid;
                user_cpu_100ns=$user;source_root=$SourceRoot;job_name=$env:NEXUS_FIXTURE_JOB_NAME;
                inherited_handles=$copied;spawn_kind='test-only packaged caller from existing PowerShell controller'}
            Write-NexusFixtureRecord (Join-Path $Scratch 'owned-processes.jsonl') $record
            [IO.File]::WriteAllText(($created+'.tmp'),($record|ConvertTo-Json -Depth 10))
            [IO.File]::Move(($created+'.tmp'),$created)
        } finally {$null=[NexusFixtureNative]::CloseHandle($source)}
    }
    if((Get-Variable NexusGraphCallerPending -Scope Script -ErrorAction SilentlyContinue) -and
        (Test-Path -LiteralPath (Join-Path $Scratch 'graph-caller-resume'))) {
        $n=$script:NexusGraphCallerPending
        $null=Write-NexusFixtureStationPrecheck $Scratch 'graph-caller' $n.pid ([NexusFixtureNative]::Created($n.process)) ([NexusFixtureNative]::Image($n.process))
        Assert ([NexusFixtureNative]::ResumeThread($n.thread) -ne [uint32]::MaxValue) 'fixture caller resume failed'
        $null=[NexusFixtureNative]::CloseHandle($n.thread)
        Remove-Variable NexusGraphCallerPending -Scope Script
    }
}

function Invoke-NexusLaunchGraphCases($Python,$Venv,$Overlay,$DeploymentRoot,$GraphCase) {
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-guard'),'no contention in the new graph cells')
    $env:D2_GRAPH_CASE=$GraphCase
    $env:D2_GRAPH_VENV=$Venv
    $env:D2_GRAPH_DEPLOYMENTS=$DeploymentRoot
    $env:D2_GRAPH_PWSH=Join-Path $PSHOME 'pwsh.exe'
    if($GraphCase -eq 'dll') {
        # The existing Linux compiler constructs only a private test DLL. Pin
        # its actual bytes before the contained interpreter can load it.
        $binary=Join-Path (Split-Path $Scratch -Parent) ((Split-Path $Scratch -Leaf)+'-build\NativeFinalizer.dll')
        Copy-Item -LiteralPath $binary -Destination (Join-Path $Scratch 'NativeFinalizer.dll')
        Write-NexusFixtureArtifact (Join-Path $Scratch 'NativeFinalizer.dll') 'native-DLL-before-execution'
        $probe=[Runtime.InteropServices.NativeLibrary]::Load((Join-Path $Scratch 'NativeFinalizer.dll'))
        try {
            $configure=[Runtime.InteropServices.NativeLibrary]::GetExport($probe,'Configure')
            $execute=[Runtime.InteropServices.NativeLibrary]::GetExport($probe,'Execute')
            Assert ($configure -ne [IntPtr]::Zero -and $execute -ne [IntPtr]::Zero) 'private DLL native exports unavailable'
            [IO.File]::WriteAllText((Join-Path $Scratch 'dll-native-construction.json'),(@{
                controller_pid=$PID;module_handle=$probe.ToInt64();configure=$configure.ToInt64();execute=$execute.ToInt64();
                file_sha256=(Get-FileHash (Join-Path $Scratch 'NativeFinalizer.dll') -Algorithm SHA256).Hash.ToLowerInvariant();
                scope='Actual loader and export lookup on contained controller; unconfigured DLL has no output or detach witness'}|ConvertTo-Json))
        } finally {[Runtime.InteropServices.NativeLibrary]::Free($probe)}
    }
    if($GraphCase -eq 'native-writers') {
        # Build the private static-CRT/C++ DLL and private static-CRT extension
        # with the machine's existing MSVC 2019 BuildTools. The compiler writes
        # only this scratch; the record-first starter contains every child.
        $srcDir=Join-Path $Scratch 'native-writers-src'
        $buildDir=Join-Path $Scratch 'native-writers-build'
        $null=New-Item -ItemType Directory -Force -Path $srcDir,$buildDir
        $null=Invoke-NexusHiddenFixturePython -Executable $Python -Arguments @('-I','-c',
            'from windows_launch_graph_fixture import write_native_writer_sources; write_native_writer_sources()') -WorkingDirectory $Venv -Scratch $Scratch -Phase 'native-writers-src'
        Write-NexusFixtureArtifact (Join-Path $srcDir 'NativeWriters.cpp') 'native-writers-source-before-compilation'
        Write-NexusFixtureArtifact (Join-Path $srcDir 'NativeExtension.c') 'native-writers-source-before-compilation'
        $vcvars='C:\Program Files (x86)\Microsoft Visual Studio\2019\BuildTools\VC\Auxiliary\Build\vcvars64.bat'
        Assert (Test-Path -LiteralPath $vcvars) 'existing MSVC BuildTools vcvars64.bat unavailable'
        $pyRoot=Split-Path $allowedBase -Parent
        $cl=Get-Item 'C:\Program Files (x86)\Microsoft Visual Studio\2019\BuildTools\VC\Tools\MSVC\*\bin\Hostx64\x64\cl.exe' |
            Sort-Object {[version]$_.Directory.Parent.Parent.Parent.Name} -Descending | Select-Object -First 1
        $link=Join-Path $cl.Directory.FullName 'link.exe'
        $buildScript=Join-Path $buildDir 'build-native-writers.cmd'
        $buildLines=@(
            '@echo off',
            ('call "{0}" >NUL 2>&1' -f $vcvars),
            'if errorlevel 1 exit /b 1',
            ('cl /nologo /MT /EHsc /c /Fo:"{0}\NativeWriters.obj" "{1}\NativeWriters.cpp"' -f $buildDir,$srcDir),
            'if errorlevel 1 exit /b 1',
            ('link /nologo /DLL /OUT:"{0}\NativeWriters.dll" "{0}\NativeWriters.obj"' -f $buildDir),
            'if errorlevel 1 exit /b 1',
            ('cl /nologo /MT /c /I"{2}\include" /Fo:"{0}\u02_native_ext.obj" "{1}\NativeExtension.c"' -f $buildDir,$srcDir,$pyRoot),
            'if errorlevel 1 exit /b 1',
            ('link /nologo /DLL /OUT:"{0}\u02_native_ext.pyd" "{0}\u02_native_ext.obj" /LIBPATH:"{1}\libs" python313.lib' -f $buildDir,$pyRoot),
            'if errorlevel 1 exit /b 1')
        [IO.File]::WriteAllLines($buildScript,$buildLines)
        $buildRecord=Start-NexusHiddenFixtureProcess -Executable $env:ComSpec -Arguments @('/d','/c',$buildScript) `
            -WorkingDirectory $buildDir -Scratch $Scratch -Phase 'native-writers-build'
        $buildResult=Wait-NexusHiddenFixtureProcess $buildRecord $Scratch 120000
        $buildOutput=@($buildResult.Output,$buildResult.Error)
        [IO.File]::WriteAllText((Join-Path $Scratch 'native-writers-build.log'),((@($buildLines)|Out-String)+($buildOutput|Out-String)))
        Assert ($buildResult.ExitCode -eq 0) 'MSVC native-writers build failed'
        $artifacts=@{}
        foreach($name in @('NativeWriters.dll','u02_native_ext.pyd')) {
            $path=Join-Path $buildDir $name
            Assert (Test-Path -LiteralPath $path) "built $name missing"
            $loaded=Join-Path $Scratch $name
            Copy-Item -LiteralPath $path -Destination $loaded
            $artifacts[$name]=@{path=$path;sha256=(Get-FileHash $path -Algorithm SHA256).Hash.ToLowerInvariant();
                bytes=(Get-Item -LiteralPath $path).Length}
            Write-NexusFixtureArtifact $loaded "native-writers-binary-before-execution"
        }
        [IO.File]::WriteAllText((Join-Path $Scratch 'native-writers-build.json'),(@{
            schema=1;controller_pid=$PID;vcvars=$vcvars;vcvars_sha256=(Get-FileHash $vcvars -Algorithm SHA256).Hash.ToLowerInvariant();
            cl_path=$cl.FullName;cl_sha256=(Get-FileHash $cl.FullName -Algorithm SHA256).Hash.ToLowerInvariant();
            link_path=$link;link_sha256=(Get-FileHash $link -Algorithm SHA256).Hash.ToLowerInvariant();
            python_include=(Join-Path $pyRoot 'include');python_libs=(Join-Path $pyRoot 'libs');
            python313_lib_sha256=(Get-FileHash (Join-Path $pyRoot 'libs\python313.lib') -Algorithm SHA256).Hash.ToLowerInvariant();
            source_hashes=@{ 'NativeWriters.cpp'=(Get-FileHash (Join-Path $srcDir 'NativeWriters.cpp') -Algorithm SHA256).Hash.ToLowerInvariant();
                'NativeExtension.c'=(Get-FileHash (Join-Path $srcDir 'NativeExtension.c') -Algorithm SHA256).Hash.ToLowerInvariant()};
            artifacts=$artifacts;static_crt='/MT; no CRT DLL import expected'}|ConvertTo-Json -Depth 8))
    }
    if($GraphCase -eq 'hold-start') {
        $nativeSource=Join-Path $SourceRoot 'tests\windows_launch_graph_caller.cs'
        Write-NexusFixtureArtifact $nativeSource 'graph-caller-CSharp-before-compilation'
        Add-Type -Path $nativeSource
        $private=@{}
        foreach($entry in Get-ChildItem Env:WORKFLOWY_*){$private[$entry.Name]=$entry.Value}
        $encoded=($private|ConvertTo-Json -Compress).Replace("'","''")
        $wrapper=Join-Path $Scratch 'graph-public-start.ps1'
        $body=(Get-NexusFixtureRegistrationCommand 'graph-public-start' -ConsoleWitness)+@"
`$values='$encoded'|ConvertFrom-Json -AsHashtable
foreach(`$name in `$values.Keys){[Environment]::SetEnvironmentVariable(`$name,[string]`$values[`$name],'Process')}
if([int]`$env:WORKFLOWY_MCP_HTTP_PORT -in @(0,8765,8766)){throw 'private endpoint missing'}
& '$((Join-Path $SourceRoot 'scripts\Start-WorkflowyNexusDaemon.ps1').Replace("'","''"))' -DeploymentRoot '$($DeploymentRoot.Replace("'","''"))' -ApiKey 'd2-exit-fixture-never-connect'
exit `$LASTEXITCODE
"@
        [IO.File]::WriteAllText($wrapper,$body)
        Write-NexusFixtureArtifact $wrapper 'graph-public-Start-before-execution'
    }
    $pth=Join-Path $Venv 'Lib\site-packages\00-d2-exit.pth'
    # The ordinary early target/late observations remain. This adds only a
    # deferred test tool after normal server import, never early server work.
    [IO.File]::AppendAllText($pth,"import windows_launch_graph_fixture; windows_launch_graph_fixture.install()`n")
    Write-NexusFixtureArtifact $pth 'graph-bootstrap-before-execution'
    $driver=Start-NexusHiddenFixtureProcess -Executable $Python -Arguments @('-I','-c',
        'from windows_launch_graph_fixture import driver; driver()') -WorkingDirectory $Venv -Scratch $Scratch -Phase 'graph-driver'
    $handle=$global:NexusFixtureOwnedHandles[[int]$driver.pid]
    $timer=[Diagnostics.Stopwatch]::StartNew()
    while([NexusFixtureNative]::WaitForSingleObject($handle,0) -eq 258) {
        if($GraphCase -eq 'hold-start'){Invoke-NexusGraphCallerRequest}
        Update-ExitTargets
        foreach($target in $targets) {
            if(Test-Path -LiteralPath (Join-Path $Scratch "target-$($target.pid).inspected")) {
                [IO.File]::WriteAllText((Join-Path $Scratch "target-$($target.pid).go"),'exact handle and earliest object inspection retained')
            }
        }
        Assert ($timer.Elapsed.TotalSeconds -lt 240) 'graph fixture observation budget exceeded'
        Start-Sleep -Milliseconds 25
    }
    Assert ((Read-ExitCode $handle) -eq 0) 'graph driver failed; retain its traceback and native evidence'
    foreach($target in $targets) {
        $target.exit_code=Read-ExitCode $target.handle
        [long]$birth=0;[long]$exited=0;[long]$kernel=0;[long]$user=0
        Assert ([NexusFixtureNative]::GetProcessTimes($target.handle,[ref]$birth,[ref]$exited,[ref]$kernel,[ref]$user)) 'actual target exit time unavailable'
        $target.exit_filetime=$exited
        Assert ($target.exit_code -eq 0) 'graph target did not exit naturally'
        $log=Join-Path (Join-Path $Scratch 'logs') "workflowy-mcp-server-$($target.pid).log"
        $temporary=$log+'.release-check'
        [IO.File]::Move($log,$temporary);[IO.File]::Move($temporary,$log)
        $target.post_exit_file_released=$true
        Copy-Item -LiteralPath $log -Destination (Join-Path $Scratch "canonical-$($target.pid).bin")
    }
    $placement=Open-NexusFixtureContainedDesktop $Scratch
    $rows=@($targets|ForEach-Object {$copy=@{};foreach($key in $_.Keys){if($key -ne 'handle'){$copy[$key]=$_[$key]}};$copy})
    [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'),(@{
        schema=1;mode='graph';graph_case=$GraphCase;targets=$rows;
        identity_kind='private-source-overlay-not-installed-revision';
        windows=[NexusFixtureNative]::AllDesktopWindows($placement.desktop_handle,$placement.station_handle);
        includes_invisible_windows=$true;product_launch_unchanged=$true}|ConvertTo-Json -Depth 20))
}
