<# Native, credential-free daemon proof for the documented detached WSL form.
   Only dependency packages are borrowed read-only. Every runtime, installation,
   config, process and listener belongs to this isolated test directory. #>
param([string]$SourceRoot, [string]$NativePython, [string]$Scratch,
    [string]$WslAddress, [string]$CacheSnapshot, [switch]$OutputCensus, [switch]$OutputQualification)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $SourceRoot 'tests\windows_hidden_fixture.ps1')
$null = New-Item -ItemType Directory -Force -Path $Scratch
[IO.File]::WriteAllText((Join-Path $Scratch 'controller-pid.txt'), [string]$PID)
$exitCode = 1
$oldProcess = $null
$successorProcess = $null
$sameProcess = $null
$http = $null
$idle = $null
$url = $null
$headers = @{}
$starter = $null
$outputObservation=$null
$outputDesktop=[IntPtr]::Zero
function Assert($condition, [string]$message) { if (-not $condition) { throw $message } }
function Free-Port {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $port = $listener.LocalEndpoint.Port
    $listener.Stop()
    Assert ($port -notin @(8765,8766)) 'test selected a production port'
    return $port
}
function Await-File([string]$path, [int]$BudgetSeconds=30) {
    $guard = [Diagnostics.Stopwatch]::StartNew()
    while (-not (Test-Path -LiteralPath $path)) {
        Assert ($guard.Elapsed.TotalSeconds -lt $BudgetSeconds) "fixture file never arrived: $path"
        Start-Sleep -Milliseconds 50
    }
}
function Write-FixtureState([string]$Name,$Value) {
    $path=Join-Path $Scratch $Name
    [IO.File]::WriteAllText(($path+'.tmp'),($Value|ConvertTo-Json -Depth 20))
    [IO.File]::Move(($path+'.tmp'),$path,$true)
}
try {
    Assert (Test-Path -LiteralPath $NativePython) 'isolated experiment needs a native Windows dependency interpreter'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    if($OutputCensus){$env:D2_OUTPUT_CENSUS='1'}else{$env:D2_OUTPUT_CENSUS=$null}
    $env:D2_OUTPUT_QUALIFICATION=if($OutputQualification){'1'}else{$null}
    if($OutputQualification){
        . (Join-Path $SourceRoot 'tests/windows_output_console_fixture.ps1')
        Write-FixtureState 'output-qualification.json' @{mode='accepting-retaining';production_entrypoint=$true}
    }
    foreach ($entry in @(Get-ChildItem Env:WORKFLOWY_*)) { Remove-Item -LiteralPath "Env:$($entry.Name)" }
    foreach ($name in @('LOCALAPPDATA','APPDATA','USERPROFILE','HOME','XDG_STATE_HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','XDG_CACHE_HOME')) {
        [Environment]::SetEnvironmentVariable($name, (Join-Path $Scratch $name), 'Process')
    }
    $env:TEMP = Join-Path $Scratch 'temp'
    $env:TMP = $env:TEMP
    $null = New-Item -ItemType Directory -Force -Path $env:TEMP
    $env:WORKFLOWY_MCP_TEST_RUNTIME_DIR = Join-Path $Scratch 'runtime'
    $env:WORKFLOWY_LOG_DIR = Join-Path $Scratch 'logs'
    $env:WORKFLOWY_API_KEY = 'd2-native-fixture-never-connect'
    $env:WORKFLOWY_API_URL = 'https://127.0.0.1:9/api/v1'
    $env:WORKFLOWY_NEXUS_SOURCE = 'https://127.0.0.1:9/never-reached.git'
    $env:HTTP_PROXY = 'http://127.0.0.1:9'
    $env:HTTPS_PROXY = 'http://127.0.0.1:9'
    $env:NO_PROXY = '127.0.0.1,localhost'
    $env:WORKFLOWY_BROKER_TOKEN = 'd2-native-fixture-bearer'
    $env:WORKFLOWY_BROKER_TOKEN_FILE = Join-Path $Scratch 'unused-broker-token'
    $env:WORKFLOWY_MCP_HTTP_HOST = if($WslAddress) {'0.0.0.0'} else {'127.0.0.1'}
    $env:WORKFLOWY_MCP_HTTP_DIAL_HOST = '127.0.0.1'
    $env:WORKFLOWY_MCP_HTTP_PORT = [string](Free-Port)
    $env:WORKFLOWY_MCP_HTTP_PATH = '/mcp'
    $env:WORKFLOWY_MCP_HTTP_STATELESS = '0'
    $env:WORKFLOWY_BROKER_PORT = [string](Free-Port)
    $env:WORKFLOWY_FILE_LOGGING = '0'
    $env:WORKFLOWY_NEXUS_CONFIG = Join-Path $Scratch 'fixture-config.json'
    [IO.File]::WriteAllText($env:WORKFLOWY_NEXUS_CONFIG, '{"schemaVersion":1}')
    $env:D2_NATIVE_LANE = $Scratch
    $env:D2_NATIVE_WSL = if($WslAddress) {'1'} else {$null}
    $env:D2_NATIVE_SNAPSHOT = $CacheSnapshot
    $env:NEXUS_FIXTURE_SCRATCH = $Scratch
    $env:NEXUS_RESTART_SOURCE_ROOT = $SourceRoot
    $runtime = (Join-Path $SourceRoot 'tests\windows_fixture_runtime.py') | ConvertTo-Json -Compress
    $register = "import runpy; runpy.run_path($runtime)['install'](); "
    $dependencies = (Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I','-c',
        ($register + 'import sys; print(sys.prefix)')) -Scratch $Scratch -Phase 'dependency-probe').Trim()
    $deploymentRoot = Join-Path $Scratch 'deployments'
    $records = @{}
    foreach ($letter in @('a','b')) {
        $commit = $letter * 40
        $install = Join-Path $deploymentRoot "deploy\$commit"
        $venv = Join-Path $install 'venv'
        $overlay = Join-Path $install 'fixture-source'
        $null = New-Item -ItemType Directory -Force -Path $overlay
        Copy-Item -Recurse -LiteralPath (Join-Path $SourceRoot 'src\workflowy_mcp') -Destination $overlay
        foreach ($module in Get-ChildItem -LiteralPath $SourceRoot -Filter '*.py' -File) { Copy-Item -LiteralPath $module.FullName -Destination $overlay }
        [IO.File]::WriteAllText((Join-Path $overlay 'workflowy_mcp\_build_identity.py'),
            "SOURCE_IDENTITY_SCHEMA=1`nSOURCE_COMMIT='$commit'`nSOURCE_COMMIT_TIME=20`nSOURCE_IDENTITY_KIND='git'`n")
        $dist = Join-Path $overlay 'workflowy_nexus_mcp_tools-1.0.1.dist-info'
        $null = New-Item -ItemType Directory -Force -Path $dist
        [IO.File]::WriteAllText((Join-Path $dist 'METADATA'), "Metadata-Version: 2.1`nName: workflowy-nexus-mcp-tools`nVersion: 1.0.1`n")
        [IO.File]::WriteAllText((Join-Path $dist 'direct_url.json'), '{}')
        $venvJson = $venv | ConvertTo-Json -Compress
        $null = Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I','-c',
            ($register + "import venv; venv.create($venvJson,with_pip=False)")) -Scratch $Scratch -Phase "create-venv-$letter"
        $dependencySite = (Join-Path $dependencies 'Lib\site-packages') | ConvertTo-Json -Compress
        # pywin32's own .pth must run as well; a raw sys.path entry misses its
        # DLL/import setup. Disable bytecode writes before borrowing packages.
        foreach ($support in @('windows_fixture_runtime.py','windows_fixture_hooks.py','windows_wsl_instrumentation.py','windows_fixture_cache.py','windows_output_qualification.py')) {
            Copy-Item -LiteralPath (Join-Path $SourceRoot "tests\$support") -Destination $overlay
        }
        $overlayJson = $overlay | ConvertTo-Json -Compress
        [IO.File]::WriteAllText((Join-Path $venv 'Lib\site-packages\00-d2-fixture.pth'),
            "import sys; sys.dont_write_bytecode=True; sys.path.insert(0,$overlayJson); import windows_fixture_runtime; windows_fixture_runtime.install()`nimport site; site.addsitedir($dependencySite)`n")
        Write-NexusFixtureArtifact (Join-Path $venv 'Lib\site-packages\00-d2-fixture.pth') "bootstrap-$letter"
        foreach ($artifact in @('windows_fixture_runtime.py','windows_fixture_hooks.py','windows_wsl_instrumentation.py','windows_fixture_cache.py','windows_output_qualification.py','workflowy_mcp\_build_identity.py')) {
            Write-NexusFixtureArtifact (Join-Path $overlay $artifact) "overlay-$letter"
        }
        $python = Join-Path $venv 'Scripts\python.exe'
        $lock = Join-Path $install 'requirements.lock'
        [IO.File]::WriteAllText($lock, 'fixture dependencies borrowed read-only')
        $record = [ordered]@{ schema_version=1; commit=$commit; environment_path=$venv; interpreter=$python;
            shim_executable=$python; python_runtime_path=$dependencies; python_version='fixture';
            requirements_lock=$lock; requirements_sha256=(Get-FileHash $lock -Algorithm SHA256).Hash.ToLowerInvariant() }
        [IO.File]::WriteAllText((Join-Path $install 'deployment.json'), ($record | ConvertTo-Json))
        $records[$letter] = $record
    }
    # An update-only selection can differ from the actual running installation.
    # SameVersion must put A back without installing or contacting a source.
    [IO.File]::WriteAllText((Join-Path $deploymentRoot 'selected.json'), ($records['b'] | ConvertTo-Json))
    $versions = (Invoke-NexusHiddenFixturePython -Executable $records['a'].interpreter -Arguments @('-I','-c',
        'import importlib.metadata,json,sys,workflowy_mcp; print(json.dumps({"frameworks":{p:importlib.metadata.version(p) for p in ("fastmcp","mcp","uvicorn","sse-starlette")},"python":sys.version,"base_executable":sys._base_executable,"module":workflowy_mcp.__file__}))') `
        -Scratch $Scratch -Phase 'framework-inventory') | ConvertFrom-Json
    if($WslAddress) {
        $allowedBase='C:\Users\danie\AppData\Local\workflowy-nexus\python\3.13.7\python.exe'
        Assert ($versions.base_executable -ieq $allowedBase) 'STOP_REQUIRED: fixture base is not the already-allowed image'
        # Real rule reader and real firewall state, with a synthetic pre-bind
        # descriptor for this verified base. No listener or rule is changed.
        $preflight=& {
            param($base,$port,$reader)
            $global:D2FirewallBase=$base
            function Get-NetTCPConnection { [pscustomobject]@{LocalAddress='0.0.0.0';OwningProcess=123} }
            function Get-CimInstance { [pscustomobject]@{ExecutablePath=$global:D2FirewallBase} }
            & $reader -Port $port
        } $allowedBase ([int]$env:WORKFLOWY_MCP_HTTP_PORT) (Join-Path $SourceRoot 'scripts\Read-WorkflowyNexusFirewall.ps1')
        $firewall=$preflight|ConvertFrom-Json
        [IO.File]::WriteAllText((Join-Path $Scratch 'firewall-preflight.json'),(@{base_executable=$allowedBase;evidence=$firewall;synthetic_pre_bind_descriptor=$true;read_only=$true}|ConvertTo-Json -Depth 10))
        Assert ($firewall.state -eq 'allowed') 'STOP_REQUIRED: no verified existing inbound Allow; never bind or edit rules'
    }
    if($CacheSnapshot) {
        $snapshotJson=$CacheSnapshot|ConvertTo-Json -Compress
        $prepared=Invoke-NexusHiddenFixturePython -Executable $records['a'].interpreter -Arguments @('-I','-c',
            "import json,windows_fixture_cache; print(json.dumps(windows_fixture_cache.prepare($snapshotJson)))") -Scratch $Scratch -Phase 'cache-prepare'
        [IO.File]::WriteAllText((Join-Path $Scratch 'cache-preparation.json'),$prepared)
    }
    $oldStarted=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0
    $script:fixtureLaunchers = [Collections.Generic.List[object]]::new()
    $outputArguments=@{}
    if($OutputQualification){
        $desktopName='nexus-http-output-'+[Guid]::NewGuid().ToString('N')
        $outputDesktop=[NexusFixtureNative]::CreateDesktop($desktopName,[IntPtr]::Zero,[IntPtr]::Zero,0,0x10000000,[IntPtr]::Zero)
        Assert ($outputDesktop -ne [IntPtr]::Zero) 'private output desktop unavailable'
        $outputArguments=@{Desktop=('winsta0\'+$desktopName);ConsoleOutput=$true}
    }
    $starter = Start-NexusHiddenFixtureProcess -Executable $records['a'].interpreter -Arguments @('-I','-m','workflowy_mcp','--transport','http') `
        -WorkingDirectory $records['a'].environment_path -Scratch $Scratch -Phase 'old' -Port ([int]$env:WORKFLOWY_MCP_HTTP_PORT) @outputArguments
    if($OutputQualification){$outputObservation=Start-NexusOutputObservation $Scratch}
    $script:fixtureLaunchers.Add($starter)
    $url = "http://127.0.0.1:$($env:WORKFLOWY_MCP_HTTP_PORT)/mcp"
    [IO.File]::WriteAllText((Join-Path $Scratch 'control.json'),(@{url=$url}|ConvertTo-Json))
    $headers = @{ Authorization = 'Bearer d2-native-fixture-bearer' }
    $guard = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try { $before = Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers; break } catch { }
        $startupBudget=if($CacheSnapshot){180}else{30}
        Assert ($guard.Elapsed.TotalSeconds -lt $startupBudget) 'old fixture daemon failed to listen'
        Assert ([NexusFixtureNative]::WaitForSingleObject($global:NexusFixtureOwnedHandles[[int]$starter.pid],0) -eq 258) 'old starter exited before listening'
        Start-Sleep -Milliseconds 100
    }
    Assert ($before.phase -eq 'running' -and $before.daemon.commit -eq ('a'*40)) 'wrong fixture old identity'
    Write-NexusFixtureDaemonIdentity $Scratch $before
    if($WslAddress) {
        Write-FixtureState 'wsl-old.json' @{url="http://${WslAddress}:$($env:WORKFLOWY_MCP_HTTP_PORT)/mcp";identity=$before;started=$oldStarted;ready_observed=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0}
    }
    $oldProcess = Get-Process -Id $before.pid
    $null = $oldProcess.Handle
    $http = [Net.Http.HttpClient]::new()
    $http.DefaultRequestHeaders.Add('Authorization', 'Bearer d2-native-fixture-bearer')
    $http.DefaultRequestHeaders.Add('Accept', 'application/json, text/event-stream')
    $init = [Net.Http.StringContent]::new('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"D2-native","version":"1"}}}', [Text.Encoding]::UTF8, 'application/json')
    $response = $http.PostAsync($url, $init).GetAwaiter().GetResult()
    Assert $response.IsSuccessStatusCode 'fixture initialize failed'
    $http.DefaultRequestHeaders.Add('Mcp-Session-Id', ($response.Headers.GetValues('Mcp-Session-Id') | Select-Object -First 1))
    $initialized = [Net.Http.StringContent]::new('{"jsonrpc":"2.0","method":"notifications/initialized"}', [Text.Encoding]::UTF8, 'application/json')
    $null = $http.PostAsync($url, $initialized).GetAwaiter().GetResult()
    $job = [Net.Http.StringContent]::new('{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"d2_native_job","arguments":{}}}', [Text.Encoding]::UTF8, 'application/json')
    $jobResponse = $http.PostAsync($url, $job).GetAwaiter().GetResult()
    Assert $jobResponse.IsSuccessStatusCode 'fixture async launch failed'
    Await-File (Join-Path $Scratch 'job-started')
    $idle = $http.GetAsync($url, [Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
    Assert $idle.IsSuccessStatusCode 'idle GET/SSE failed'

    # The documented wrapper body: one operator command, output redirected by
    # the short WSL launcher, then a status file. No daemon output reaches WSL.
    $restart = Join-Path $SourceRoot 'scripts\Restart-WorkflowyNexusDaemon.ps1'
    $fixtureDeploymentRoot = $deploymentRoot
    . $restart
    $deploymentRoot = $fixtureDeploymentRoot
    function Invoke-NexusStartStep {
        param([string]$DeploymentRoot,[string]$ApiKey,[string]$NexusConfig,[string]$DesktopConfigPath)
        $previous = $script:fixtureLaunchers[$script:fixtureLaunchers.Count-1]
        Assert ([NexusFixtureNative]::WaitForSingleObject($global:NexusFixtureOwnedHandles[[int]$previous.pid],5000) -eq 0) 'old venv launcher did not exit after its interpreter'
        $deployment = Get-NexusSelectedDeployment $DeploymentRoot
        # Only the old process is this accepting-console oracle. Successors
        # retain the existing file-handle lane, with independent identity reads.
        $env:D2_OUTPUT_QUALIFICATION=$null
        $phase = if ($script:fixtureLaunchers.Count -eq 1) { 'same-version' } else { 'successor' }
        $child = Start-NexusHiddenFixtureProcess -Executable $deployment.interpreter -Arguments @('-I','-m','workflowy_mcp','--transport','http') `
            -WorkingDirectory $deployment.environment_path -Scratch $Scratch -Phase $phase -Port ([int]$env:WORKFLOWY_MCP_HTTP_PORT)
        $script:fixtureLaunchers.Add($child)
        return 0
    }
    if($WslAddress) {
        Await-File (Join-Path $Scratch 'wsl-start-restart') 300
        Write-FixtureState 'wsl-restart-started.json' @{time=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0}
    }
    Invoke-NexusRestart -SameVersion -DeploymentRoot $deploymentRoot -ApiKey 'd2-native-fixture-never-connect'
    $restartExit = 0
    Assert ($restartExit -eq 0) "restart command exited $restartExit"
    Assert $oldProcess.HasExited 'success claimed while old daemon is still alive'
    if($outputObservation){Complete-NexusOutputObservation $outputObservation $Scratch}
    Assert (Test-Path -LiteralPath (Join-Path $Scratch 'job-completed')) 'accepted whole job did not finish'
    Assert ([IO.File]::GetLastWriteTimeUtc((Join-Path $Scratch 'job-completed')) -le $oldProcess.ExitTime.ToUniversalTime()) 'accepted job finished after interpreter exit'
    $same = Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers
    Assert ($same.phase -eq 'running' -and $same.daemon.commit -eq ('a'*40) -and $same.instance_id -ne $before.instance_id) 'SameVersion did not restart the actual running commit'
    Write-NexusFixtureDaemonIdentity $Scratch $same
    if($WslAddress) {
        Write-FixtureState 'wsl-same.json' @{identity=$same;ready_observed=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0}
        Await-File (Join-Path $Scratch 'wsl-same-checked') 60
    }
    $sameProcess = Get-Process -Id $same.pid
    $null = $sameProcess.Handle
    Invoke-NexusRestart -Revision ('b'*40) -DeploymentRoot $deploymentRoot -ApiKey 'd2-native-fixture-never-connect'
    $revisionExit = 0
    Assert ($revisionExit -eq 0 -and $sameProcess.HasExited) 'explicit revision did not replace the old process'
    $after = Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers
    Write-NexusFixtureDaemonIdentity $Scratch $after
    if($WslAddress) {
        Write-FixtureState 'wsl-successor.json' @{identity=$after;ready_observed=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0}
        Await-File (Join-Path $Scratch 'wsl-complete') 60
    }
    $successorProcess = Get-Process -Id $after.pid
    $null = $successorProcess.Handle
    Assert ($after.phase -eq 'running' -and $after.daemon.commit -eq ('b'*40)) 'guaranteed update did not serve the selected commit'
    Assert ($after.instance_id -ne $before.instance_id) 'the answering instance is not new'
    [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'), (@{ schema=1; lane='native-restart'; identity_kind='synthetic-a-b-source-overlay'; old=$before; same_version=$same; successor=$after; restart_exit=$restartExit; revision_exit=$revisionExit; old_exited=$oldProcess.HasExited; same_version_exited=$sameProcess.HasExited; framework_versions=$versions; launchers=@($script:fixtureLaunchers); old_launchers_exited=$true; accepted_work_completed=$true } | ConvertTo-Json -Depth 20))
    Write-Output 'native detached restart: PASS'
    $exitCode = 0
} catch {
    Write-Output "native detached restart: FAIL: $($_.Exception.Message)"
    Write-Output $_.ScriptStackTrace
} finally {
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-job'), 'release')
    # Fixture cleanup only. Ask the exact observed daemon to drain, then wait
    # on its OS handle. On a test fault, stop only our observed/owned PIDs.
    try {
        if ($url) {
            $current = Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers
            $record = Get-ChildItem -LiteralPath (Join-Path $Scratch 'process-records') -Filter '*.json' -File |
                ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json } |
                Where-Object { $_.pid -eq $current.pid } | Select-Object -First 1
            if ($record) {
                $handle = Open-NexusFixtureOwnedHandle $record
                if ($handle -ne [IntPtr]::Zero) {
                    try {
                        $null = Invoke-RestMethod -Method Post -Uri "$url/_nexus/drain" -Headers $headers -ContentType 'application/json' `
                            -Body (@{protocol=1;expected_instance_id=$current.instance_id} | ConvertTo-Json) -TimeoutSec 3
                        $null = [NexusFixtureNative]::WaitForSingleObject($handle,15000)
                    } finally { $null = [NexusFixtureNative]::CloseHandle($handle) }
                }
            }
        }
    } catch { }
    if ($idle) { $idle.Dispose() }
    if ($http) { $http.Dispose() }
    if($outputObservation){$null=[NexusFixtureNative]::CloseHandle($outputObservation.handle);$null=[NexusOutputConsole]::FreeConsole()}
    if($outputDesktop -ne [IntPtr]::Zero){$null=[NexusFixtureNative]::CloseDesktop($outputDesktop)}
    foreach ($process in @($oldProcess,$sameProcess,$successorProcess)) {
        if ($null -ne $process) {
            $process.Dispose()
        }
    }
    try { Complete-NexusFixtureOwnedProcesses -Scratch $Scratch -Exclude @($PID) }
    catch { Write-Output $_; $exitCode=1 }
    [IO.File]::WriteAllText((Join-Path $Scratch 'exit-code.txt'), [string]$exitCode)
}
exit $exitCode
