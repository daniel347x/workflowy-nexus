<# TEST ONLY. Reuses the existing isolated deployment, station and custody.
   Product Start/shim and their child flags/argv/handles are never substituted. #>
function Invoke-NexusLaunchGraphCases($Python,$Venv,$Overlay,$DeploymentRoot,$GraphCase) {
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-guard'),'no contention in the new graph cells')
    $env:D2_GRAPH_CASE=$GraphCase
    $env:D2_GRAPH_VENV=$Venv
    $env:D2_GRAPH_DEPLOYMENTS=$DeploymentRoot
    $env:D2_GRAPH_PWSH=Join-Path $PSHOME 'pwsh.exe'
    if($GraphCase -eq 'hold-start') {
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
