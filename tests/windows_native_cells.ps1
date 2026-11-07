<# Native deterministic qualification; called only through the hidden owner. #>
param([string]$SourceRoot,[string]$NativePython,[string]$Scratch,[string]$GitDir)
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
. (Join-Path $SourceRoot 'tests\windows_hidden_fixture.ps1')
$exitCode=1
try {
    foreach($entry in @(Get-ChildItem Env:WORKFLOWY_*)) { Remove-Item -LiteralPath "Env:$($entry.Name)" }
    foreach($name in @('LOCALAPPDATA','APPDATA','USERPROFILE','HOME','XDG_STATE_HOME','XDG_CONFIG_HOME','XDG_DATA_HOME')) {
        [Environment]::SetEnvironmentVariable($name,(Join-Path $Scratch $name),'Process')
    }
    $env:NEXUS_FIXTURE_SCRATCH=$Scratch
    $env:NEXUS_RESTART_SOURCE_ROOT=$SourceRoot
    $runtime=(Join-Path $SourceRoot 'tests\windows_fixture_runtime.py') | ConvertTo-Json -Compress
    $register="import runpy; runpy.run_path($runtime)['install'](); "
    $probe=Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I','-c',
        ($register+'import json,sys; print(json.dumps({"prefix":sys.prefix,"base":sys._base_executable,"version":sys.version}))')) `
        -Scratch $Scratch -Phase 'dependency-probe'
    $dependencies=$probe|ConvertFrom-Json
    $venv=Join-Path $Scratch 'venv'
    $venvJson=$venv|ConvertTo-Json -Compress
    $null=Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I','-c',
        ($register+"import venv; venv.create($venvJson,with_pip=False)")) -Scratch $Scratch -Phase 'create-venv'
    # Own source wins over BOTH borrowed dependency sites and their editable .pth.
    $sourceJson=(Join-Path $SourceRoot 'src')|ConvertTo-Json -Compress
    $testsJson=(Join-Path $SourceRoot 'tests')|ConvertTo-Json -Compress
    $dependencyJson=(Join-Path $dependencies.prefix 'Lib\site-packages')|ConvertTo-Json -Compress
    $devJson='E:\__daniel347x\__Dan_Root\__repos\workflowy-nexus-mcp-tools\.venv\Lib\site-packages'|ConvertTo-Json -Compress
    [IO.File]::WriteAllText((Join-Path $venv 'Lib\site-packages\00-nexus-fixture.pth'),
        "import sys; sys.dont_write_bytecode=True; sys.path[:0]=[$sourceJson,$testsJson]; import windows_fixture_runtime; windows_fixture_runtime.install()`nimport site; site.addsitedir($dependencyJson); site.addsitedir($devJson)`n")
    $python=Join-Path $venv 'Scripts\python.exe'
    $inventory=Invoke-NexusHiddenFixturePython -Executable $python -Arguments @('-I','-c',
        'import json,sys,workflowy_mcp,importlib.metadata; print(json.dumps({"version":sys.version,"executable":sys.executable,"base_executable":sys._base_executable,"module":workflowy_mcp.__file__,"versions":{p:importlib.metadata.version(p) for p in ("pytest","uvicorn","fastmcp","mcp")}}))') `
        -Scratch $Scratch -Phase 'inventory'
    [IO.File]::WriteAllText((Join-Path $Scratch 'inventory.json'),$inventory)
    $env:GIT_DIR=$GitDir
    $env:GIT_WORK_TREE=$SourceRoot
    $env:NEXUS_FIXTURE_PHASE='native-pytest'
    $null=Invoke-NexusHiddenFixturePython -Executable $python -Arguments @('-I',(Join-Path $SourceRoot 'scripts\run_tests.py'),
        '--no-via-wsl','--files','tests/test_windows_connection_lost.py','tests/test_windows_accept.py') `
        -Scratch $Scratch -Phase 'native-runner' -BudgetSeconds 180
    Copy-Item -LiteralPath (Join-Path $SourceRoot 'tests\.last_run.json') -Destination (Join-Path $Scratch 'runner-receipt.json')
    Copy-Item -LiteralPath (Join-Path $SourceRoot 'tests\.last_run.log') -Destination (Join-Path $Scratch 'runner-output.log')
    $exitCode=0
} catch { Write-Output $_; Write-Output $_.ScriptStackTrace }
finally {
    if (Test-Path -LiteralPath (Join-Path $SourceRoot 'tests\.last_run.json')) {
        Copy-Item -LiteralPath (Join-Path $SourceRoot 'tests\.last_run.json') -Destination (Join-Path $Scratch 'runner-receipt.json') -Force
        Copy-Item -LiteralPath (Join-Path $SourceRoot 'tests\.last_run.log') -Destination (Join-Path $Scratch 'runner-output.log') -Force
    }
    try { Complete-NexusFixtureOwnedProcesses -Scratch $Scratch -Exclude @($PID) }
    catch { Write-Output $_; $exitCode=1 }
    [IO.File]::WriteAllText((Join-Path $Scratch 'exit-code.txt'),[string]$exitCode)
}
exit $exitCode
