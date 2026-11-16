<# TEST ONLY. Actual Start/shim exit handles with a live unrelated descendant.
   All helpers inherit the shared unlimited custody job/non-visible station.
   No real-WMI construction or product launch behavior changes in this cell. #>
param([string]$SourceRoot,[string]$NativePython,[string]$Scratch,[ValidateSet('start','shim','stdio','early','file','fault','graph','replacement','gui')][string]$Mode,
    [string]$EarlyCases='help,arguments,daemon-import,server-import',
    [string]$FileCases='normal,collision,rename-handle,locked-collision,lifetime,open',
    [ValidateSet('hold-start','hold-shim','plants','crt','dll','diagnostics','error-hooks','asgi-errors','session-edges','asyncio-errors','credentials','native-writers')][string]$GraphCase='hold-start')
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
. (Join-Path $SourceRoot 'tests\windows_hidden_fixture.ps1')
$exitCode=1
$targets=[Collections.Generic.List[object]]::new()
$held=$null
$holder=$null
$caller=$null
function Assert($condition,[string]$message) {if(-not $condition){throw $message}}
function Await-ExitFile([string]$Path) {
    $timer=[Diagnostics.Stopwatch]::StartNew()
    while(-not (Test-Path -LiteralPath $Path)) {
        Assert ($timer.Elapsed.TotalSeconds -lt 120) "fixture file not observed: $Path"
        Start-Sleep -Milliseconds 50
    }
}
function Read-ExitCode($Handle) {
    Assert ([NexusFixtureNative]::WaitForSingleObject($Handle,0) -eq 0) 'actual process handle has not exited'
    [uint32]$code=0
    Assert ([NexusFixtureNative]::GetExitCodeProcess($Handle,[ref]$code)) 'actual handle exit code unavailable'
    return $code
}
function Update-ExitTargets {
    foreach($file in Get-ChildItem -LiteralPath $Scratch -Filter 'target-*.ready.json' -File) {
        $early=Get-Content -LiteralPath $file.FullName -Raw|ConvertFrom-Json
        if(@($targets|Where-Object {$_.pid -eq $early.pid}).Count){continue}
        $record=Get-ChildItem -LiteralPath (Join-Path $Scratch 'process-records') -Filter "$($early.pid)-*.json" -File|
            ForEach-Object {Get-Content -LiteralPath $_.FullName -Raw|ConvertFrom-Json}|Select-Object -First 1
        Assert ($null -ne $record) 'actual target lacks first ownership record'
        $handle=Open-NexusFixtureOwnedHandle $record
        Assert ($handle -ne [IntPtr]::Zero) 'cannot retain the exact actual target handle before imports'
        Assert ($record.executable -ieq $allowedBase) 'target is not the allowed real interpreter'
        Assert ($early.console_oracles.no_console -and -not $early.server_imported -and -not $early.output_imported) 'earliest target console/import facts fail'
        Assert (($record.uoi_flags -band 1) -eq 0) 'actual target station is visible'
        $row=@{pid=[int]$early.pid;handle=$handle;creation_filetime=$record.creation_filetime;image=$record.executable;
            actual_handle_observation=$true;exit_code=$null;post_exit_file_released=$false}
        if($Mode -eq 'early'){$row.early_case=$early.early_case}
        $targets.Add($row)
        Write-NexusFixtureRecord (Join-Path $Scratch 'target-custody.jsonl') @{
            pid=$row.pid;creation_filetime=$row.creation_filetime;image=$row.image;before_server_import=$true;
            handle_retained=$true;checkpoint_sha256=(Get-FileHash $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()}
        if($Mode -ne 'graph') {
            [IO.File]::WriteAllText((Join-Path $Scratch "target-$($row.pid).go"),'actual handle retained before server imports')
        }
    }
}
try {
    $allowedBase='C:\Users\danie\AppData\Local\workflowy-nexus\python\3.13.7\python.exe'
    $env:PYTHONDONTWRITEBYTECODE='1'
    $env:NEXUS_FIXTURE_SCRATCH=$Scratch
    $env:NEXUS_RESTART_SOURCE_ROOT=$SourceRoot
    foreach($entry in @(Get-ChildItem Env:WORKFLOWY_*)){Remove-Item -LiteralPath "Env:$($entry.Name)"}
    foreach($name in @('LOCALAPPDATA','APPDATA','USERPROFILE','HOME','XDG_CONFIG_HOME','XDG_STATE_HOME','XDG_DATA_HOME','XDG_CACHE_HOME')) {
        [Environment]::SetEnvironmentVariable($name,(Join-Path $Scratch $name),'Process')
    }
    $env:TEMP=Join-Path $Scratch 'temp';$env:TMP=$env:TEMP
    $null=New-Item -ItemType Directory -Force -Path $env:TEMP
    $env:WORKFLOWY_MCP_TEST_RUNTIME_DIR=Join-Path $Scratch 'runtime'
    $env:WORKFLOWY_LOG_DIR=Join-Path $Scratch 'logs'
    $env:CARTOGRAPHER_JOBS_DIR=Join-Path $Scratch 'jobs'
    $env:WORKFLOWY_API_KEY='d2-exit-fixture-never-connect'
    $env:WORKFLOWY_API_URL='https://127.0.0.1:9/api/v1'
    $env:WORKFLOWY_BROKER_TOKEN='d2-native-fixture-bearer'
    $env:WORKFLOWY_BROKER_TOKEN_FILE=Join-Path $Scratch 'unused-token'
    $env:WORKFLOWY_MCP_HTTP_HOST='127.0.0.1'
    $env:WORKFLOWY_MCP_HTTP_DIAL_HOST='127.0.0.1'
    $env:WORKFLOWY_FILE_LOGGING='1'
    $env:HTTP_PROXY='http://127.0.0.1:9';$env:HTTPS_PROXY=$env:HTTP_PROXY;$env:NO_PROXY='127.0.0.1,localhost'
    foreach($variable in @('WORKFLOWY_MCP_HTTP_PORT','WORKFLOWY_BROKER_PORT')) {
        $listener=[Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,0);$listener.Start()
        $port=$listener.LocalEndpoint.Port;$listener.Stop()
        Assert ($port -notin @(8765,8766)) 'fixture selected a production port'
        [Environment]::SetEnvironmentVariable($variable,[string]$port,'Process')
    }
    $env:WORKFLOWY_NEXUS_CONFIG=Join-Path $Scratch 'fixture-config.json'
    [IO.File]::WriteAllText($env:WORKFLOWY_NEXUS_CONFIG,'{"schemaVersion":1}')
    $runtime=(Join-Path $SourceRoot 'tests\windows_fixture_runtime.py')|ConvertTo-Json -Compress
    $register="import runpy; runpy.run_path($runtime)['install'](); "
    $identity=(Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I','-c',
        ($register+'import sys,json; print(json.dumps({"prefix":sys.prefix,"base_prefix":sys.base_prefix,"base_executable":sys._base_executable,"python":sys.version}))')) `
        -Scratch $Scratch -Phase 'dependency-probe')|ConvertFrom-Json
    Assert ($identity.base_executable -ieq $allowedBase) 'borrowed dependencies use an unallowed base'
    $deploymentRoot=Join-Path $Scratch 'deployments';$venv=Join-Path $deploymentRoot 'venv';$overlay=Join-Path $Scratch 'source'
    $null=New-Item -ItemType Directory -Force -Path $overlay
    Copy-Item -Recurse -LiteralPath (Join-Path $SourceRoot 'src\workflowy_mcp') -Destination $overlay
    foreach($module in Get-ChildItem -LiteralPath $SourceRoot -Filter '*.py' -File){Copy-Item -LiteralPath $module.FullName -Destination $overlay}
    # This is a pinned source-overlay installation, not an installed revision.
    # Do not borrow the dependency deployment's direct_url identity by accident.
    $sourcePin=Get-Content -LiteralPath (Join-Path $Scratch 'source-manifest.json') -Raw|ConvertFrom-Json
    [IO.File]::WriteAllText((Join-Path $overlay 'workflowy_mcp\_build_identity.py'),
        "SOURCE_IDENTITY_SCHEMA=1`nSOURCE_COMMIT='$($sourcePin.commit)'`nSOURCE_COMMIT_TIME=$($sourcePin.commit_time)`nSOURCE_IDENTITY_KIND='git'`n")
    $dist=Join-Path $overlay 'workflowy_nexus_mcp_tools-1.0.1.dist-info'
    $null=New-Item -ItemType Directory -Force -Path $dist
    [IO.File]::WriteAllText((Join-Path $dist 'METADATA'),"Metadata-Version: 2.1`nName: workflowy-nexus-mcp-tools`nVersion: 1.0.1`n")
    [IO.File]::WriteAllText((Join-Path $dist 'direct_url.json'),'{}')
    foreach($support in @('windows_fixture_runtime.py','windows_fixture_hooks.py','windows_wsl_instrumentation.py','windows_fixture_cache.py','windows_output_qualification.py','windows_launch_exit_fixture.py','windows_launch_file_fixture.py','windows_launch_graph_fixture.py','windows_launch_replacement_fixture.py','windows_launch_gui_fixture.py','windows_native_finalizer.py','windows_diagnostic_qualification.py')) {
        Copy-Item -LiteralPath (Join-Path $SourceRoot "tests\$support") -Destination $overlay
    }
    $venvJson=$venv|ConvertTo-Json -Compress
    $null=Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I','-c',($register+"import venv; venv.create($venvJson,with_pip=False)")) -Scratch $Scratch -Phase 'create-venv'
    $overlayJson=$overlay|ConvertTo-Json -Compress;$dependencySite=(Join-Path $identity.prefix 'Lib\site-packages')|ConvertTo-Json -Compress
    $pth=Join-Path $venv 'Lib\site-packages\00-d2-exit.pth'
    [IO.File]::WriteAllText($pth,"import sys; sys.dont_write_bytecode=True; sys.path.insert(0,$overlayJson); import windows_fixture_runtime; windows_fixture_runtime.install(); import windows_launch_exit_fixture; windows_launch_exit_fixture.install()`nimport site; site.addsitedir($dependencySite)`n")
    Write-NexusFixtureArtifact $pth 'exit-private-bootstrap-before-execution'
    foreach($artifact in Get-ChildItem -LiteralPath $overlay -Recurse -File){Write-NexusFixtureArtifact $artifact.FullName 'exit-source-before-execution'}
    $python=Join-Path $venv 'Scripts\python.exe'
    $record=@{schema_version=1;commit=$sourcePin.commit;environment_path=$venv;interpreter=$python;shim_executable=$python;
        python_runtime_path=$identity.base_prefix;python_version=$identity.python;requirements_lock='fixture';requirements_sha256=('0'*64)}
    [IO.File]::WriteAllText((Join-Path $deploymentRoot 'selected.json'),($record|ConvertTo-Json))
    $env:D2_EXIT_CASE_ROOT=$Scratch;$env:D2_EXIT_MODE=$Mode
    if($Mode -eq 'gui') {
        $helper=Join-Path $SourceRoot 'tests\windows_launch_gui_contract.ps1'
        Write-NexusFixtureArtifact $helper 'GUI-controller-before-execution'
        . $helper
        Invoke-NexusRequestedGui $python $venv
        $exitCode=0
        return
    }
    if($Mode -eq 'replacement') {
        $helper=Join-Path $SourceRoot 'tests\windows_launch_replacement_contract.ps1'
        Write-NexusFixtureArtifact $helper 'replacement-controller-before-execution'
        . $helper
        Invoke-NexusLaunchReplacement $python $venv $overlay $deploymentRoot $dependencySite
        $exitCode=0
        return
    }
    if($Mode -eq 'graph') {
        $helper=Join-Path $SourceRoot 'tests\windows_launch_graph_contract.ps1'
        Write-NexusFixtureArtifact $helper 'graph-controller-before-execution'
        . $helper
        Invoke-NexusLaunchGraphCases $python $venv $overlay $deploymentRoot $GraphCase
        $exitCode=0
        return
    }
    if($Mode -in @('file','fault')) {
        $helper=Join-Path $SourceRoot 'tests\windows_launch_file_contract.ps1'
        Write-NexusFixtureArtifact $helper 'file-controller-before-execution'
        . $helper
        $module=Import-Module (Join-Path $SourceRoot 'scripts\WorkflowyNexusDeployment.psm1') -Force -PassThru
        if($Mode -eq 'file'){Invoke-NexusLaunchFileCases $module $python $allowedBase $Scratch ($FileCases.Split(','))}
        else {Invoke-NexusOutputFaultCases $module $python $allowedBase $Scratch}
        $exitCode=0
        return
    }
    if($Mode -eq 'early'){$env:D2_EXIT_SELECTION=$EarlyCases}
    if($Mode -notin @('stdio','early')) {
        $holder=Start-NexusHiddenFixtureProcess -Executable $python -Arguments @('-I','-c','from windows_launch_exit_fixture import guard_holder; guard_holder()') -WorkingDirectory $venv -Scratch $Scratch -Phase 'guard-holder'
        Await-ExitFile (Join-Path $Scratch 'guard-ready.json')
    } else {[IO.File]::WriteAllText((Join-Path $Scratch 'release-guard'),'full stdio has no competing guard holder')}
    if($Mode -eq 'start') {
        $wrapper=Join-Path $Scratch 'actual-start.ps1'
        # Registration deliberately clears inherited WORKFLOWY settings. Restore
        # only this controller's already-isolated values before the public call.
        $privateEnvironment=@{}
        foreach($entry in Get-ChildItem Env:WORKFLOWY_*) {$privateEnvironment[$entry.Name]=$entry.Value}
        $encoded=($privateEnvironment|ConvertTo-Json -Compress).Replace("'","''")
        [IO.File]::WriteAllText((Join-Path $Scratch 'start-expected-environment.json'),($privateEnvironment|ConvertTo-Json))
        $readback=(Join-Path $Scratch 'start-invocation-environment.json').Replace("'","''")
        $body=(Get-NexusFixtureRegistrationCommand 'start-caller' -ConsoleWitness)+@"
`$values='$encoded'|ConvertFrom-Json -AsHashtable
foreach(`$name in `$values.Keys){[Environment]::SetEnvironmentVariable(`$name,[string]`$values[`$name],'Process')}
`$observed=@{}
foreach(`$name in `$values.Keys){`$observed[`$name]=[Environment]::GetEnvironmentVariable(`$name,'Process')}
[IO.File]::WriteAllText('$readback',(`$observed|ConvertTo-Json))
if([int]`$env:WORKFLOWY_MCP_HTTP_PORT -in @(0,8765,8766)){throw 'private fixture endpoint was not restored before public Start'}
& '$((Join-Path $SourceRoot 'scripts\Start-WorkflowyNexusDaemon.ps1').Replace("'","''"))' -DeploymentRoot '$($deploymentRoot.Replace("'","''"))' -ApiKey 'd2-exit-fixture-never-connect'
exit `$LASTEXITCODE
"@
        [IO.File]::WriteAllText($wrapper,$body);Write-NexusFixtureArtifact $wrapper 'actual-Start-wrapper-before-execution'
        $caller=Start-NexusHiddenFixtureProcess -Executable (Join-Path $PSHOME 'pwsh.exe') -Arguments @('-NoProfile','-NonInteractive','-File',$wrapper) -WorkingDirectory $venv -Scratch $Scratch -Phase 'start-caller'
    } elseif($Mode -eq 'shim') {
        $caller=Start-NexusHiddenFixtureProcess -Executable $python -Arguments @('-I','-c','from windows_launch_exit_fixture import shim_driver; shim_driver()') -WorkingDirectory $venv -Scratch $Scratch -Phase 'shim-driver'
    } elseif($Mode -eq 'stdio') {
        $caller=Start-NexusHiddenFixtureProcess -Executable $python -Arguments @('-I','-c',"from windows_launch_exit_fixture import shim_driver; shim_driver('stdio')") -WorkingDirectory $venv -Scratch $Scratch -Phase 'stdio-driver'
    } else {
        $caller=Start-NexusHiddenFixtureProcess -Executable $python -Arguments @('-I','-c','from windows_launch_exit_fixture import early_driver; early_driver()') -WorkingDirectory $venv -Scratch $Scratch -Phase 'early-driver'
    }
    $callerHandle=$global:NexusFixtureOwnedHandles[[int]$caller.pid]
    $holderHandle=if($holder){$global:NexusFixtureOwnedHandles[[int]$holder.pid]}else{[IntPtr]::Zero}
    $timer=[Diagnostics.Stopwatch]::StartNew();$firstChecked=$false
    while($true) {
        Update-ExitTargets
        if($Mode -notin @('stdio','early') -and $targets.Count -gt 0 -and -not $firstChecked -and [NexusFixtureNative]::WaitForSingleObject($targets[0].handle,0) -eq 0) {
            $first=$targets[0];$first.exit_code=Read-ExitCode $first.handle
            Assert ($first.exit_code -eq 75) 'real guard-busy target did not exit 75'
            $heldFile=Get-ChildItem -LiteralPath $Scratch -Filter 'held-*.json' -File|Select-Object -First 1
            $heldInfo=Get-Content -LiteralPath $heldFile.FullName -Raw|ConvertFrom-Json
            $heldRecord=Get-ChildItem -LiteralPath (Join-Path $Scratch 'process-records') -Filter "$($heldInfo.pid)-*.json" -File|
                ForEach-Object {Get-Content -LiteralPath $_.FullName -Raw|ConvertFrom-Json}|Select-Object -First 1
            $held=Open-NexusFixtureOwnedHandle $heldRecord
            Assert ($held -ne [IntPtr]::Zero) 'unrelated descendant already exited before actual target exit'
            $first.held_descendant_alive_at_exit=([NexusFixtureNative]::WaitForSingleObject($held,0) -eq 258)
            $first.guard_holder_alive_at_exit=([NexusFixtureNative]::WaitForSingleObject($holderHandle,0) -eq 258)
            Write-NexusFixtureRecord (Join-Path $Scratch 'busy-exit-witness.jsonl') @{
                target_pid=$first.pid;target_birth=$first.creation_filetime;target_image=$first.image;exit_code=$first.exit_code;
                held_pid=$heldRecord.pid;held_birth=$heldRecord.creation_filetime;held_image=$heldRecord.executable;
                held_alive=$first.held_descendant_alive_at_exit;guard_holder_alive=$first.guard_holder_alive_at_exit;actual_handle=$true}
            $firstChecked=$true
            if($Mode -eq 'shim') {[IO.File]::WriteAllText((Join-Path $Scratch 'release-guard'),'real busy exit observed; permit ordinary shim retry')}
        }
        if([NexusFixtureNative]::WaitForSingleObject($callerHandle,0) -eq 0){break}
        Assert ($timer.Elapsed.TotalSeconds -lt 150) 'actual caller exceeded fixture observation budget'
        Start-Sleep -Milliseconds 50
    }
    # A fast public Start can finish between loop turns. Retain its already-open
    # target handle and perform the same observation before releasing anything.
    if($Mode -notin @('stdio','early') -and -not $firstChecked) {throw 'caller completed before the actual busy-exit/held-descendant witness'}
    $callerCode=Read-ExitCode $callerHandle
    [IO.File]::WriteAllText((Join-Path $Scratch 'caller-exit.json'),(@{
        pid=$caller.pid;creation_filetime=$caller.creation_filetime;image=$caller.executable;
        exit_code=$callerCode;actual_handle_observation=$true}|ConvertTo-Json))
    Assert ($callerCode -eq $(if($Mode -eq 'start'){1}else{0})) 'unexpected actual caller exit'
    $shimObserved=$false
    if($Mode -eq 'shim') {
        Assert ($targets.Count -eq 2) 'shim did not make exactly one observed busy retry'
        $polls=@(Get-ChildItem -LiteralPath $Scratch -Filter 'shim-poll-*.json' -File|ForEach-Object {Get-Content $_.FullName -Raw|ConvertFrom-Json})
        $shimObserved=@($polls|Where-Object {$_.target_pid -eq $targets[0].pid -and $_.code -eq 75 -and $_.original_poll_called}).Count -gt 0
        Assert $shimObserved 'actual shim never observed its own interpreter exit 75'
        $url="http://127.0.0.1:$($env:WORKFLOWY_MCP_HTTP_PORT)/mcp";$headers=@{Authorization='Bearer d2-native-fixture-bearer'}
        $snapshot=Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers
        Assert ($snapshot.pid -eq $targets[1].pid) 'shim protocol attached to a different process'
        Write-NexusFixtureDaemonIdentity $Scratch $snapshot
        [IO.File]::WriteAllText((Join-Path $Scratch 'control.json'),(@{url=$url}|ConvertTo-Json))
        $null=Invoke-RestMethod -Method Post -Uri "$url/_nexus/drain" -Headers $headers -ContentType 'application/json' -Body (@{protocol=1;expected_instance_id=$snapshot.instance_id}|ConvertTo-Json)
        Assert ([NexusFixtureNative]::WaitForSingleObject($targets[1].handle,30000) -eq 0) 'successful shim target did not exit naturally after ordinary drain'
        $targets[1].exit_code=Read-ExitCode $targets[1].handle
        Assert ($targets[1].exit_code -eq 0) 'successful shim target exit was not 0'
    } elseif($Mode -eq 'stdio') {
        Assert ($targets.Count -eq 1) 'full stdio did not retain exactly one actual interpreter'
        $targets[0].exit_code=Read-ExitCode $targets[0].handle
        Assert ($targets[0].exit_code -eq 0) 'full stdio did not exit naturally on protocol EOF'
    } elseif($Mode -eq 'early') {
        Assert ($targets.Count -eq $EarlyCases.Split(',').Count) 'selected entry-exit table is incomplete'
        foreach($target in $targets){$target.exit_code=Read-ExitCode $target.handle}
    }
    foreach($target in $targets) {
        if($Mode -eq 'stdio'){continue}
        $log=Join-Path (Join-Path $Scratch 'logs') "workflowy-mcp-server-$($target.pid).log"
        $temporary=$log+'.release-check'
        [IO.File]::Move($log,$temporary);[IO.File]::Move($temporary,$log)
        $target.post_exit_file_released=$true
        Copy-Item -LiteralPath $log -Destination (Join-Path $Scratch "canonical-$($target.pid).bin")
    }
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-guard'),'ordinary fixture holder exit')
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-held'),'actual exit and protocol observations complete')
    if($Mode -notin @('stdio','early')) {
        Assert ([NexusFixtureNative]::WaitForSingleObject($held,10000) -eq 0) 'held descendant failed ordinary release'
        Assert ([NexusFixtureNative]::WaitForSingleObject($holderHandle,10000) -eq 0) 'guard holder failed ordinary release'
    }
    $placement=Open-NexusFixtureContainedDesktop $Scratch
    $windows=[NexusFixtureNative]::AllDesktopWindows($placement.desktop_handle,$placement.station_handle)
    $rows=@($targets|ForEach-Object { $copy=@{};foreach($key in $_.Keys){if($key -ne 'handle'){$copy[$key]=$_[$key]}};$copy })
    [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'),(@{
        schema=1;mode=$Mode;identity_kind='private-source-overlay-not-installed-revision';targets=$rows;
        caller_pid=$caller.pid;caller_exit_code=$callerCode;shim_observed_75=$shimObserved;
        held_exit_code=$(if($Mode -notin @('stdio','early')){Read-ExitCode $held}else{$null});guard_holder_exit_code=$(if($Mode -notin @('stdio','early')){Read-ExitCode $holderHandle}else{$null});
        dependency_identity=$identity;windows=$windows;includes_invisible_windows=$true;
        product_launch_unchanged=$true;protected_source_unchanged=$true}|ConvertTo-Json -Depth 20))
    $exitCode=0
} catch {Write-Output ($_|Out-String);Write-Output $_.ScriptStackTrace}
finally {
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-guard'),'fixture finally release')
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-held'),'fixture finally release')
    foreach($target in $targets){$null=[NexusFixtureNative]::CloseHandle($target.handle)}
    if($held -and $held -ne [IntPtr]::Zero){$null=[NexusFixtureNative]::CloseHandle($held)}
    try {Complete-NexusFixtureOwnedProcesses -Scratch $Scratch -Exclude @($PID)} catch {Write-Output $_;$exitCode=1}
    [IO.File]::WriteAllText((Join-Path $Scratch 'exit-code.txt'),[string]$exitCode)
}
exit $exitCode
