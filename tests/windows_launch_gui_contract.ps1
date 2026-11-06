<# TEST ONLY. The existing Windows compiler creates one private GUI-subsystem stub.
   The actual WindSurf action and handler remain byte-unchanged. #>
function Invoke-NexusRequestedGui($Python,$Venv) {
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-guard'),'GUI fixture has no guard contention')
    $compiler=Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    Assert (Test-Path -LiteralPath $compiler) 'existing Windows C# compiler unavailable; do not install one'
    $source=Join-Path $SourceRoot 'tests\windows_requested_gui_stub.cs'
    $stub=Join-Path $Scratch 'PrivateRequestedGui.exe'
    Write-NexusFixtureArtifact $compiler 'GUI-compiler-before-execution'
    Write-NexusFixtureArtifact $source 'GUI-stub-source-before-compilation'
    $compiled=Start-NexusHiddenFixtureProcess -Executable $compiler -Arguments @('/nologo','/target:winexe','/platform:x64',
        '/r:System.Windows.Forms.dll','/r:System.Drawing.dll','/r:System.Web.Extensions.dll',"/out:$stub",$source) `
        -WorkingDirectory $Scratch -Scratch $Scratch -Phase 'GUI-compile'
    $compiledHandle=$global:NexusFixtureOwnedHandles[[int]$compiled.pid]
    Assert ([NexusFixtureNative]::WaitForSingleObject($compiledHandle,30000) -eq 0) 'GUI compiler did not finish'
    Assert ((Read-ExitCode $compiledHandle) -eq 0) 'GUI compiler failed; retain diagnostic output'
    Write-NexusFixtureArtifact $stub 'GUI-stub-image-before-execution'
    $env:D2_GUI_EXE=$stub
    [IO.File]::WriteAllText($env:WORKFLOWY_NEXUS_CONFIG,(@{schemaVersion=1;paths=@{windsurfExeCandidates=@($stub)}}|ConvertTo-Json -Depth 4))
    Write-NexusFixtureArtifact $env:WORKFLOWY_NEXUS_CONFIG 'GUI-private-config-before-execution'
    [IO.File]::WriteAllText((Join-Path $Scratch 'requested-target.md'),"# Private requested target`n")
    $pth=Join-Path $Venv 'Lib\site-packages\00-d2-exit.pth'
    [IO.File]::AppendAllText($pth,"import windows_launch_gui_fixture; windows_launch_gui_fixture.install()`n")
    Write-NexusFixtureArtifact $pth 'GUI-bootstrap-before-execution'
    $driver=Start-NexusHiddenFixtureProcess -Executable $Python -Arguments @('-I','-c',
        'from windows_launch_gui_fixture import driver; driver()') -WorkingDirectory $Venv -Scratch $Scratch -Phase 'GUI-driver'
    $handle=$global:NexusFixtureOwnedHandles[[int]$driver.pid]
    $timer=[Diagnostics.Stopwatch]::StartNew()
    while([NexusFixtureNative]::WaitForSingleObject($handle,0) -eq 258) {
        Update-ExitTargets
        if((Test-Path -LiteralPath (Join-Path $Scratch 'gui-sample-request')) -and
            -not (Test-Path -LiteralPath (Join-Path $Scratch 'gui-windows-sample.json'))) {
            $placement=Open-NexusFixtureContainedDesktop $Scratch
            $sample=[NexusFixtureNative]::AllDesktopWindows($placement.desktop_handle,$placement.station_handle)
            [IO.File]::WriteAllText((Join-Path $Scratch 'gui-windows-sample.json'),($sample|ConvertTo-Json -Depth 10))
        }
        Assert ($timer.Elapsed.TotalSeconds -lt 180) 'GUI fixture observation budget exceeded'
        Start-Sleep -Milliseconds 25
    }
    Assert ((Read-ExitCode $handle) -eq 0) 'GUI driver failed; retain native evidence'
    Assert ($targets.Count -eq 1) 'GUI fixture did not retain one actual daemon'
    $target=$targets[0];$target.exit_code=Read-ExitCode $target.handle
    Assert ($target.exit_code -eq 0) 'GUI target failed natural exit'
    $log=Join-Path (Join-Path $Scratch 'logs') "workflowy-mcp-server-$($target.pid).log"
    $temporary=$log+'.release-check';[IO.File]::Move($log,$temporary);[IO.File]::Move($temporary,$log)
    $target.post_exit_file_released=$true
    Copy-Item -LiteralPath $log -Destination (Join-Path $Scratch "canonical-$($target.pid).bin")
    $copy=@{};foreach($key in $target.Keys){if($key -ne 'handle'){$copy[$key]=$target[$key]}}
    [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'),(@{schema=1;mode='gui';targets=@($copy);
        identity_kind='private-source-overlay-not-installed-revision';product_owner_unchanged=$true;
        requested_window_exception='A1 requested GUI only; no incidental console'}|ConvertTo-Json -Depth 10))
}
