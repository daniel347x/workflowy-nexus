<# TEST ONLY. Separate private source overlays, unchanged native shim and owner.
   No live installation, source identity patch or replacement-policy copy. #>
function Invoke-NexusLaunchReplacement($Python,$Venv,$Overlay,$DeploymentRoot,$DependencySite) {
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-guard'),'replacement has no competing fixture guard')
    $oldCommit='dc376c49881361947e68b7e95adf79413e5472ef'
    $oldTime=1793991475
    Assert ($sourcePin.commit -ne $oldCommit -and $sourcePin.commit_time -gt $oldTime) 'replacement needs a newer committed test tree'
    $oldOverlay=Join-Path $Scratch 'old-source'
    Copy-Item -Recurse -LiteralPath $Overlay -Destination $oldOverlay
    [IO.File]::WriteAllText((Join-Path $oldOverlay 'workflowy_mcp\_build_identity.py'),
        "SOURCE_IDENTITY_SCHEMA=1`nSOURCE_COMMIT='$oldCommit'`nSOURCE_COMMIT_TIME=$oldTime`nSOURCE_IDENTITY_KIND='git'`n")
    # Old product source is baseline-equal; only its explicit fixture stamp and
    # new observation helpers differ. Both are source overlays, not wheel installs.
    $oldVenv=Join-Path $DeploymentRoot 'old-venv'
    $oldVenvJson=$oldVenv|ConvertTo-Json -Compress
    $null=Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I','-c',
        ($register+"import venv; venv.create($oldVenvJson,with_pip=False)")) -Scratch $Scratch -Phase 'create-old-venv'
    foreach($pair in @(@($Venv,$Overlay),@($oldVenv,$oldOverlay))) {
        $path=Join-Path $pair[0] 'Lib\site-packages\00-d2-exit.pth'
        $quoted=$pair[1]|ConvertTo-Json -Compress
        [IO.File]::WriteAllText($path,"import sys; sys.dont_write_bytecode=True; sys.path.insert(0,$quoted); import windows_fixture_runtime; windows_fixture_runtime.install(); import windows_launch_exit_fixture; windows_launch_exit_fixture.install(); import windows_launch_replacement_fixture; windows_launch_replacement_fixture.install()`nimport site; site.addsitedir($DependencySite)`n")
        Write-NexusFixtureArtifact $path 'replacement-bootstrap-before-execution'
    }
    foreach($artifact in Get-ChildItem -LiteralPath $oldOverlay -Recurse -File) {
        Write-NexusFixtureArtifact $artifact.FullName 'replacement-old-source-before-execution'
    }
    $oldPython=Join-Path $oldVenv 'Scripts\python.exe'
    $oldRecord=@{};foreach($key in $record.Keys){$oldRecord[$key]=$record[$key]}
    $oldRecord.commit=$oldCommit;$oldRecord.environment_path=$oldVenv
    $oldRecord.interpreter=$oldPython;$oldRecord.shim_executable=$oldPython
    $selection=Join-Path $DeploymentRoot 'selected.json'
    [IO.File]::WriteAllText($selection,($oldRecord|ConvertTo-Json))
    Write-NexusFixtureArtifact $selection 'replacement-stale-selection-before-execution'
    $env:D2_REPLACEMENT_OLD_PYTHON=$oldPython
    $env:D2_REPLACEMENT_SELECTION=$selection
    [IO.File]::WriteAllText((Join-Path $Scratch 'replacement-inputs.json'),(@{
        old_commit=$oldCommit;old_commit_time=$oldTime;new_commit=$sourcePin.commit;new_commit_time=$sourcePin.commit_time;
        old_venv=$oldVenv;new_venv=$Venv;old_overlay=$oldOverlay;new_overlay=$Overlay;
        identity_kind='private-source-overlay-not-installed-revision';selection_deliberately_old=$true}|ConvertTo-Json))
    $driver=Start-NexusHiddenFixtureProcess -Executable $Python -Arguments @('-I','-c',
        'from windows_launch_replacement_fixture import driver; driver()') -WorkingDirectory $Venv -Scratch $Scratch -Phase 'replacement-driver'
    $handle=$global:NexusFixtureOwnedHandles[[int]$driver.pid]
    $timer=[Diagnostics.Stopwatch]::StartNew()
    while([NexusFixtureNative]::WaitForSingleObject($handle,0) -eq 258) {
        Update-ExitTargets
        Assert ($timer.Elapsed.TotalSeconds -lt 300) 'replacement fixture observation budget exceeded'
        Start-Sleep -Milliseconds 25
    }
    Assert ((Read-ExitCode $handle) -eq 0) 'replacement driver failed; retain traceback and native records'
    Assert ($targets.Count -ge 2) 'replacement did not retain both actual interpreters'
    foreach($target in $targets) {
        $target.exit_code=Read-ExitCode $target.handle
        Assert ($target.exit_code -in @(0,75)) 'replacement target has unexpected actual exit'
        $log=Join-Path (Join-Path $Scratch 'logs') "workflowy-mcp-server-$($target.pid).log"
        $temporary=$log+'.release-check'
        [IO.File]::Move($log,$temporary);[IO.File]::Move($temporary,$log)
        $target.post_exit_file_released=$true
        Copy-Item -LiteralPath $log -Destination (Join-Path $Scratch "canonical-$($target.pid).bin")
    }
    $placement=Open-NexusFixtureContainedDesktop $Scratch
    $rows=@($targets|ForEach-Object {$copy=@{};foreach($key in $_.Keys){if($key -ne 'handle'){$copy[$key]=$_[$key]}};$copy})
    [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'),(@{
        schema=1;mode='replacement';targets=$rows;identity_kind='private-source-overlay-not-installed-revision';
        windows=[NexusFixtureNative]::AllDesktopWindows($placement.desktop_handle,$placement.station_handle);
        includes_invisible_windows=$true;product_launch_unchanged=$true}|ConvertTo-Json -Depth 20))
}
