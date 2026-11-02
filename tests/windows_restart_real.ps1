<# Native, credential-free daemon proof for the documented detached WSL form.
   Only dependency packages are borrowed read-only. Every runtime, installation,
   config, process and listener belongs to this isolated test directory. #>
param([string]$SourceRoot, [string]$NativePython, [string]$Scratch)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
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
function Assert($condition, [string]$message) { if (-not $condition) { throw $message } }
function Free-Port {
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $port = $listener.LocalEndpoint.Port
    $listener.Stop()
    Assert ($port -notin @(8765,8766)) 'test selected a production port'
    return $port
}
function Await-File([string]$path) {
    $guard = [Diagnostics.Stopwatch]::StartNew()
    while (-not (Test-Path -LiteralPath $path)) {
        Assert ($guard.Elapsed.TotalSeconds -lt 30) "fixture file never arrived: $path"
        Start-Sleep -Milliseconds 50
    }
}
try {
    Assert (Test-Path -LiteralPath $NativePython) 'isolated experiment needs a native Windows dependency interpreter'
    foreach ($entry in @(Get-ChildItem Env:WORKFLOWY_*)) { Remove-Item -LiteralPath "Env:$($entry.Name)" }
    foreach ($name in @('LOCALAPPDATA','APPDATA','USERPROFILE','HOME','XDG_STATE_HOME','XDG_CONFIG_HOME')) {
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
    $env:WORKFLOWY_MCP_HTTP_HOST = '127.0.0.1'
    $env:WORKFLOWY_MCP_HTTP_DIAL_HOST = '127.0.0.1'
    $env:WORKFLOWY_MCP_HTTP_PORT = [string](Free-Port)
    $env:WORKFLOWY_MCP_HTTP_PATH = '/mcp'
    $env:WORKFLOWY_MCP_HTTP_STATELESS = '0'
    $env:WORKFLOWY_BROKER_PORT = [string](Free-Port)
    $env:WORKFLOWY_FILE_LOGGING = '0'
    $env:WORKFLOWY_NEXUS_CONFIG = Join-Path $Scratch 'fixture-config.json'
    [IO.File]::WriteAllText($env:WORKFLOWY_NEXUS_CONFIG, '{"schemaVersion":1}')
    $env:D2_NATIVE_LANE = $Scratch
    $dependencies = (& $NativePython -I -c 'import sys; print(sys.prefix)').Trim()
    Assert ($LASTEXITCODE -eq 0) 'native dependency path probe failed'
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
        & $NativePython -I -m venv --without-pip $venv
        Assert ($LASTEXITCODE -eq 0) 'private fixture venv creation failed'
        $dependencySite = (Join-Path $dependencies 'Lib\site-packages') | ConvertTo-Json -Compress
        # pywin32's own .pth must run as well; a raw sys.path entry misses its
        # DLL/import setup. Disable bytecode writes before borrowing packages.
        [IO.File]::WriteAllText((Join-Path $venv 'Lib\site-packages\d2-fixture.pth'),
            "$overlay`nimport sys; sys.dont_write_bytecode=True; import site; site.addsitedir($dependencySite)`n")
        $bootstrap = @'
import asyncio, json, os, sys
from pathlib import Path
if '--transport' in sys.argv and 'http' in sys.argv:
    from workflowy_mcp import server
    lane = Path(os.environ['D2_NATIVE_LANE'])
    with (lane / 'daemon-pids.jsonl').open('a') as stream:
        import psutil
        stream.write(json.dumps({'pid': os.getpid(), 'executable': sys.executable,
                                'base_executable': sys._base_executable,
                                'created_at': psutil.Process().create_time()}) + '\n')
    async def idle_broker():
        await asyncio.Event().wait()
    server.connect_to_broker = idle_broker
    async def export_fixture(self, **kwargs):
        # No real upstream API or credentials. The coalesced startup path still
        # runs and gates admission; cache publication has a separate real test.
        await asyncio.sleep(0.05)
        return {'success': True}
    server.WorkFlowyClient.refresh_nodes_export_cache = export_fixture
    @server.mcp.tool(name='d2_native_job')
    async def fixture_job() -> dict:
        ctl = server.daemon_lifecycle.active_lifecycle()
        async def body():
            (lane / 'job-started').write_text('started')
            while not (lane / 'release-job').exists():
                await asyncio.sleep(0.02)
            (lane / 'job-completed').write_text('completed')
        task = ctl.spawn_admitted_child('D2-native-long-job', body())
        ctl.track_background_task(task, 'D2-native-long-job')
        return {'job_id': 'D2-native-fixture-job'}
'@
        [IO.File]::WriteAllText((Join-Path $overlay 'sitecustomize.py'), $bootstrap)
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
    $versions = (& $records['a'].interpreter -I -c 'import importlib.metadata,json; print(json.dumps({p:importlib.metadata.version(p) for p in ("fastmcp","mcp","uvicorn","sse-starlette")}))') | ConvertFrom-Json
    Assert ($LASTEXITCODE -eq 0) 'native framework inventory failed'
    $starter = Start-Process -FilePath $records['a'].interpreter -ArgumentList @('-I','-m','workflowy_mcp','--transport','http') `
        -WorkingDirectory $Scratch -WindowStyle Hidden -RedirectStandardOutput (Join-Path $Scratch 'old.stdout.log') `
        -RedirectStandardError (Join-Path $Scratch 'old.stderr.log') -PassThru
    $url = "http://127.0.0.1:$($env:WORKFLOWY_MCP_HTTP_PORT)/mcp"
    $headers = @{ Authorization = 'Bearer d2-native-fixture-bearer' }
    $guard = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try { $before = Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers; break } catch { }
        Assert ($guard.Elapsed.TotalSeconds -lt 30) 'old fixture daemon failed to listen'
        if ($starter.HasExited -and $starter.ExitCode -ne 0) { throw "old starter exited $($starter.ExitCode)" }
        Start-Sleep -Milliseconds 100
    }
    Assert ($before.phase -eq 'running' -and $before.daemon.commit -eq ('a'*40)) 'wrong fixture old identity'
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
    $messages = & { & $restart -SameVersion -DeploymentRoot $deploymentRoot -ApiKey 'd2-native-fixture-never-connect' } 6>&1
    $restartExit = $LASTEXITCODE
    $messages | ForEach-Object { Write-Output ([string]$_) }
    Assert ($restartExit -eq 0) "restart command exited $restartExit"
    Assert $oldProcess.HasExited 'success claimed while old daemon is still alive'
    Assert (Test-Path -LiteralPath (Join-Path $Scratch 'job-completed')) 'accepted whole job did not finish'
    $same = Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers
    Assert ($same.phase -eq 'running' -and $same.daemon.commit -eq ('a'*40) -and $same.instance_id -ne $before.instance_id) 'SameVersion did not restart the actual running commit'
    $sameProcess = Get-Process -Id $same.pid
    $null = $sameProcess.Handle
    $messages = & { & $restart -Revision ('b'*40) -DeploymentRoot $deploymentRoot -ApiKey 'd2-native-fixture-never-connect' } 6>&1
    $revisionExit = $LASTEXITCODE
    $messages | ForEach-Object { Write-Output ([string]$_) }
    Assert ($revisionExit -eq 0 -and $sameProcess.HasExited) 'explicit revision did not replace the old process'
    $after = Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers
    $successorProcess = Get-Process -Id $after.pid
    $null = $successorProcess.Handle
    Assert ($after.phase -eq 'running' -and $after.daemon.commit -eq ('b'*40)) 'guaranteed update did not serve the selected commit'
    Assert ($after.instance_id -ne $before.instance_id) 'the answering instance is not new'
    [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'), (@{ old=$before; same_version=$same; successor=$after; restart_exit=$restartExit; revision_exit=$revisionExit; old_exited=$oldProcess.HasExited; same_version_exited=$sameProcess.HasExited; framework_versions=$versions } | ConvertTo-Json -Depth 20))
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
            $owned = Get-Process -Id $current.pid
            $null = $owned.Handle
            $null = Invoke-RestMethod -Method Post -Uri "$url/_nexus/drain" -Headers $headers -ContentType 'application/json' `
                -Body (@{protocol=1;expected_instance_id=$current.instance_id} | ConvertTo-Json)
            if (-not $owned.WaitForExit(15000)) { Stop-Process -Id $owned.Id -Force }
        }
    } catch { }
    if ($idle) { $idle.Dispose() }
    if ($http) { $http.Dispose() }
    foreach ($process in @($oldProcess,$sameProcess,$successorProcess)) {
        if ($null -ne $process) {
            try { if (-not $process.HasExited) { Stop-Process -Id $process.Id -Force } } catch { }
            $process.Dispose()
        }
    }
    if (Test-Path -LiteralPath (Join-Path $Scratch 'daemon-pids.jsonl')) {
        foreach ($line in Get-Content -LiteralPath (Join-Path $Scratch 'daemon-pids.jsonl')) {
            $ownedRecord = $line | ConvertFrom-Json
            try {
                $owned = Get-Process -Id $ownedRecord.pid -ErrorAction Stop
                $created = ([DateTimeOffset]$owned.StartTime.ToUniversalTime()).ToUnixTimeMilliseconds() / 1000.0
                if ($owned.Path -in @($ownedRecord.executable,$ownedRecord.base_executable) -and [Math]::Abs($created-$ownedRecord.created_at) -lt 1) {
                    Stop-Process -Id $owned.Id -Force
                }
            } catch { }
        }
    }
    [IO.File]::WriteAllText((Join-Path $Scratch 'exit-code.txt'), [string]$exitCode)
}
exit $exitCode
