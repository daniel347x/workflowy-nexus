param([string]$SourceRoot,[string]$NativePython,[string]$Scratch)
$ErrorActionPreference='Stop'
$env:NEXUS_FIXTURE_SCRATCH=$Scratch
$env:NEXUS_RESTART_SOURCE_ROOT=$SourceRoot
$env:PYTHONDONTWRITEBYTECODE='1'
. (Join-Path $SourceRoot 'tests/windows_hidden_fixture.ps1')
$code=1
try {
    $path=(Join-Path $SourceRoot 'tests/windows_fixture_runtime.py')|ConvertTo-Json -Compress
    $script="import runpy; n=runpy.run_path($path); n['install'](); print(n['native_output_inventory']('smoke'))"
    $null=Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I','-c',$script) -Scratch $Scratch -Phase 'inventory-smoke'
    $code=0
} catch {[IO.File]::WriteAllText((Join-Path $Scratch 'failure.txt'),[string]$_)}
finally {
    try {Complete-NexusFixtureOwnedProcesses -Scratch $Scratch -Exclude @($PID)}
    catch {$code=1;[IO.File]::WriteAllText((Join-Path $Scratch 'cleanup-failure.txt'),[string]$_)}
    [IO.File]::WriteAllText((Join-Path $Scratch 'exit-code.txt'),[string]$code)
}
exit $code
