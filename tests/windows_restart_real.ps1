<# Native, credential-free daemon proof for the documented detached WSL form.
   Only dependency packages are borrowed read-only. Every runtime, installation,
   config, process and listener belongs to this isolated test directory. #>
param([string]$SourceRoot, [string]$NativePython, [string]$Scratch,
    [string]$WslAddress, [string]$CacheSnapshot, [switch]$OutputCensus, [switch]$OutputQualification,
    [switch]$ProductionLaunch, [switch]$SemanticQualification, [switch]$WholeWorkQualification,
    [switch]$DiagnosticQualification, [switch]$ObserverQualification, [switch]$SemanticJobQualification,
    [string]$InstalledWheel, [string]$InstalledCommit, [switch]$InstallOnly,
    [string]$InstalledPriorWheel, [string]$InstalledPriorCommit, [string]$StartupQualification,
    [switch]$BrokerQualification, [switch]$OfflineInstaller, [switch]$IdleStreamsQualification)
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
$ProductionLaunch=$ProductionLaunch -or $OutputQualification
$actualLaunches=[Collections.Generic.List[object]]::new()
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
    if($ProductionLaunch) {
        $placement=Open-NexusFixtureContainedDesktop $Scratch
        $sample=[NexusFixtureNative]::AllDesktopWindows($placement.desktop_handle,$placement.station_handle)
        Write-NexusFixtureRecord (Join-Path $Scratch 'product-window-checkpoints.jsonl') @{
            phase=$Name;windows=$sample.windows;includes_invisible=$true;sensitivity=$sample;
            job_members=@(Get-NexusFixtureJobRecords $Scratch);desktop=$placement.record.qualified}
    }
}
function Invoke-FixtureProductionCimRestart {
    # The real documented cmd -> pwsh -> Restart -> Start binding, not U01's
    # scoped starter seam. Only wrapper isolation/identity is test-specific.
    $wrapper=Join-Path $Scratch 'production-cim-restart.ps1'
    $environment=@{}
    foreach($entry in Get-ChildItem Env:) {
        if($entry.Name -like 'WORKFLOWY_*' -or $entry.Name -like 'D2_*' -or
            $entry.Name -in @('NEXUS_FIXTURE_JOB_NAME','NEXUS_RESTART_SOURCE_ROOT','PYTHONDONTWRITEBYTECODE')) {
            $environment[$entry.Name]=$entry.Value
        }
    }
    $encoded=($environment|ConvertTo-Json -Compress).Replace("'","''")
    $registration=Get-NexusFixtureRegistrationCommand 'cim-product-restart' -RecordParent -ConsoleWitness
    $restartText=(Join-Path $SourceRoot 'scripts\Restart-WorkflowyNexusDaemon.ps1').Replace("'","''")
    $rootText=$deploymentRoot.Replace("'","''")
    $statusText=(Join-Path $Scratch 'production-cim-exit-code.txt').Replace("'","''")
    $body=$registration+@"
`$values='$encoded'|ConvertFrom-Json -AsHashtable
foreach(`$name in `$values.Keys){[Environment]::SetEnvironmentVariable(`$name,[string]`$values[`$name],'Process')}
`$env:NEXUS_FIXTURE_PHASE='same-version'
`$code=1
try { & '$restartText' -SameVersion -DeploymentRoot '$rootText' -ApiKey 'd2-native-fixture-never-connect'; `$code=`$LASTEXITCODE }
catch { Write-Output (`$_|Out-String) }
finally { [IO.File]::WriteAllText('$statusText',[string]`$code) }
exit `$code
"@
    [IO.File]::WriteAllText($wrapper,$body)
    Write-NexusFixtureArtifact $wrapper 'actual-CIM-restart-wrapper-before-execution'
    $stdin=Join-Path $Scratch 'production-cim.stdin.txt'
    [IO.File]::WriteAllText($stdin,'')
    $line='{0}{1}{0} /d /s /c {0}{0}{2}{0} -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {0}{3}{0} >{0}{4}{0} 2>{0}{5}{0} <{0}{6}{0}{0}' -f [char]34,$env:ComSpec,(Join-Path $PSHOME 'pwsh.exe'),$wrapper,(Join-Path $Scratch 'production-cim.stdout.log'),(Join-Path $Scratch 'production-cim.stderr.log'),$stdin
    $created=Invoke-NexusFixtureCimCreate $line 'production-cim-restart'
    Assert ($created.ReturnValue -eq 0) 'real CIM provider failed to create the product restart wrapper'
    Await-File (Join-Path $Scratch 'production-cim-exit-code.txt') 600
    Assert ([IO.File]::ReadAllText((Join-Path $Scratch 'production-cim-exit-code.txt')).Trim() -eq '0') 'actual CIM Restart failed; retained controller logs explain it'
    Write-FixtureState 'production-cim-result.json' @{method='real Win32_Process.Create';created=$created;actual_production_start=$true;substituted_start_step=$false}
}
try {
    Assert (Test-Path -LiteralPath $NativePython) 'isolated experiment needs a native Windows dependency interpreter'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    if($OutputCensus){$env:D2_OUTPUT_CENSUS='1'}else{$env:D2_OUTPUT_CENSUS=$null}
    $env:D2_OUTPUT_QUALIFICATION=if($OutputQualification){'1'}else{$null}
    $env:D2_SEMANTIC_QUALIFICATION=if($SemanticQualification){'1'}else{$null}
    $env:D2_DIAGNOSTIC_QUALIFICATION=if($DiagnosticQualification){'1'}else{$null}
    $env:D2_OBSERVER_QUALIFICATION=if($ObserverQualification){'1'}else{$null}
    $env:D2_WHOLE_WORK_QUALIFICATION=if($WholeWorkQualification){'1'}else{$null}
    $env:D2_SEMANTIC_JOB_QUALIFICATION=if($SemanticJobQualification){'1'}else{$null}
    $env:D2_STARTUP_QUALIFICATION=$StartupQualification
    $env:D2_BROKER_QUALIFICATION=if($BrokerQualification){'1'}else{$null}
    $env:D2_IDLE_STREAMS_QUALIFICATION=if($IdleStreamsQualification){'1'}else{$null}
    $env:D2_OFFLINE_INSTALLER=if($OfflineInstaller){'1'}else{$null}
    if($OutputQualification){
        Write-FixtureState 'output-qualification.json' @{mode='no-host-direct-file';production_entrypoint=$true;production_launch=$true}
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
    if($BrokerQualification) {
        $env:WORKFLOWY_BROKER_HOST='0.0.0.0'
        $env:WORKFLOWY_BROKER_DIAL_HOST='127.0.0.1'
        Write-FixtureState 'broker-control.json' @{url="ws://${WslAddress}:$($env:WORKFLOWY_BROKER_PORT)";private=$true}
    }
    $env:WORKFLOWY_FILE_LOGGING = if($ProductionLaunch){'1'}else{'0'}
    $env:WORKFLOWY_NEXUS_CONFIG = Join-Path $Scratch 'fixture-config.json'
    [IO.File]::WriteAllText($env:WORKFLOWY_NEXUS_CONFIG, '{"schemaVersion":1}')
    if($StartupQualification) {
        # Same runtime before and after removing the jobs-only override in the
        # selected daemon. Both real configured and fallback roots stay private.
        $env:WORKFLOWY_MCP_TEST_RUNTIME_DIR=Join-Path $env:LOCALAPPDATA 'workflowy-mcp'
        $gcConfig=@{schemaVersion=1;paths=@{
            cartographerJobsDir=(Join-Path $Scratch 'gc-configured\jobs');
            cartographerFileRefreshDir=(Join-Path $Scratch 'gc-configured\refresh')};
            retention=@{cartoJobMaxAgeSeconds=3600}}
        [IO.File]::WriteAllText($env:WORKFLOWY_NEXUS_CONFIG,($gcConfig|ConvertTo-Json -Depth 5))
    }
    $env:D2_NATIVE_LANE = $Scratch
    $env:D2_NATIVE_WSL = if($WslAddress) {'1'} else {$null}
    $env:D2_NATIVE_SNAPSHOT = $CacheSnapshot
    $env:NEXUS_FIXTURE_SCRATCH = $Scratch
    $env:NEXUS_RESTART_SOURCE_ROOT = $SourceRoot
    $runtime = (Join-Path $SourceRoot 'tests\windows_fixture_runtime.py') | ConvertTo-Json -Compress
    $register = "import runpy; runpy.run_path($runtime)['install'](); "
    $deploymentRoot = Join-Path $Scratch 'deployments'
    $records = @{}
    $expectedOldCommit='a'*40
    $expectedSuccessorCommit='b'*40
    $identityKind='synthetic-a-b-source-overlay'
    if($InstalledWheel) {
        . (Join-Path $SourceRoot 'tests\windows_installed_qualification.ps1')
        if($InstalledPriorWheel){
            $prior=Install-NexusFixtureCandidate -SourceRoot $SourceRoot -Scratch $Scratch -Wheel $InstalledPriorWheel -Commit $InstalledPriorCommit -EvidenceLabel 'prior'
        }
        $deployment=Install-NexusFixtureCandidate -SourceRoot $SourceRoot -Scratch $Scratch -Wheel $InstalledWheel -Commit $InstalledCommit
        $records['a']=$deployment;$records['b']=$deployment
        $expectedOldCommit=$InstalledCommit;$expectedSuccessorCommit=$InstalledCommit
        $identityKind='genuine-private-wheel-install-same-candidate'
        if($InstalledPriorWheel){
            Assert ($InstalledPriorCommit -cne $InstalledCommit) 'two-release input must contain two genuine different commits'
            $records['a']=$prior;$expectedOldCommit=$InstalledPriorCommit
            $identityKind='genuine-private-two-release-install'
        }
        if($InstallOnly) {
            [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'),(@{identity_kind=$identityKind;deployment=$deployment;started_daemon=$false}|ConvertTo-Json -Depth 8))
            $exitCode=0
            return
        }
    } else {
    $dependencyIdentity = (Invoke-NexusHiddenFixturePython -Executable $NativePython -Arguments @('-I','-c',
        ($register + 'import sys,json; print(json.dumps({"prefix":sys.prefix,"base_prefix":sys.base_prefix,"base_executable":sys._base_executable,"python":sys.version}))')) -Scratch $Scratch -Phase 'dependency-probe') | ConvertFrom-Json
    $dependencies = $dependencyIdentity.prefix
    Assert ($dependencyIdentity.base_executable -ieq 'C:\Users\danie\AppData\Local\workflowy-nexus\python\3.13.7\python.exe') 'fixture dependency interpreter does not use the allowed base image'
    Write-FixtureState 'dependency-identity.json' $dependencyIdentity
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
        foreach ($support in @('windows_fixture_runtime.py','windows_fixture_hooks.py','windows_wsl_instrumentation.py','windows_fixture_cache.py','windows_output_qualification.py','windows_semantic_qualification.py','windows_idle_streams.py')) {
            Copy-Item -LiteralPath (Join-Path $SourceRoot "tests\$support") -Destination $overlay
        }
        $overlayJson = $overlay | ConvertTo-Json -Compress
        [IO.File]::WriteAllText((Join-Path $venv 'Lib\site-packages\00-d2-fixture.pth'),
            "import sys; sys.dont_write_bytecode=True; sys.path.insert(0,$overlayJson); import windows_fixture_runtime; windows_fixture_runtime.install()`nimport site; site.addsitedir($dependencySite)`n")
        Write-NexusFixtureArtifact (Join-Path $venv 'Lib\site-packages\00-d2-fixture.pth') "bootstrap-$letter"
        foreach ($artifact in @('windows_fixture_runtime.py','windows_fixture_hooks.py','windows_wsl_instrumentation.py','windows_fixture_cache.py','windows_output_qualification.py','windows_semantic_qualification.py','workflowy_mcp\_build_identity.py')) {
            Write-NexusFixtureArtifact (Join-Path $overlay $artifact) "overlay-$letter"
        }
        # The runner tree cannot by itself pin a generated native overlay.
        # Retain every actual source/dist byte before that overlay executes.
        foreach($artifact in Get-ChildItem -LiteralPath $overlay -Recurse -File) {
            Write-NexusFixtureArtifact $artifact.FullName "complete-overlay-$letter-before-execution"
        }
        $python = Join-Path $venv 'Scripts\python.exe'
        $lock = Join-Path $install 'requirements.lock'
        [IO.File]::WriteAllText($lock, 'fixture dependencies borrowed read-only')
        $record = [ordered]@{ schema_version=1; commit=$commit; environment_path=$venv; interpreter=$python;
            shim_executable=$python; python_runtime_path=$dependencyIdentity.base_prefix; python_version=$dependencyIdentity.python;
            requirements_lock=$lock; requirements_sha256=(Get-FileHash $lock -Algorithm SHA256).Hash.ToLowerInvariant() }
        [IO.File]::WriteAllText((Join-Path $install 'deployment.json'), ($record | ConvertTo-Json))
        $records[$letter] = $record
    }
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
        if($SemanticQualification){Write-NexusFixtureArtifact (Join-Path $Scratch 'semantic-input.py') 'semantic-parser-input-before-execution'}
        if($WholeWorkQualification){Write-NexusFixtureArtifact (Join-Path $Scratch 'whole-source.py') 'whole-Cartographer-input-before-execution'}
    }
    $oldStarted=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0
    Write-FixtureState 'cold-launch-start.json' @{qpc=[Diagnostics.Stopwatch]::GetTimestamp();frequency=[Diagnostics.Stopwatch]::Frequency;wall=$oldStarted;includes_binding_compile_file_pid_resume=$ProductionLaunch}
    $script:fixtureLaunchers = [Collections.Generic.List[object]]::new()
    if($ProductionLaunch) {
        [IO.File]::WriteAllText((Join-Path $deploymentRoot 'selected.json'),($records['a']|ConvertTo-Json))
        $env:NEXUS_FIXTURE_PHASE='old'
        & (Join-Path $SourceRoot 'scripts\Start-WorkflowyNexusDaemon.ps1') -DeploymentRoot $deploymentRoot -ApiKey 'd2-native-fixture-never-connect'
        Assert ($LASTEXITCODE -eq 0) 'actual production cold Start failed'
        # Make the selection differ again for the real SameVersion reselection.
        [IO.File]::WriteAllText((Join-Path $deploymentRoot 'selected.json'),($records['b']|ConvertTo-Json))
    } else {
        $starter = Start-NexusHiddenFixtureProcess -Executable $records['a'].interpreter -Arguments @('-I','-m','workflowy_mcp','--transport','http') `
            -WorkingDirectory $records['a'].environment_path -Scratch $Scratch -Phase 'old' -Port ([int]$env:WORKFLOWY_MCP_HTTP_PORT)
        $script:fixtureLaunchers.Add($starter)
    }
    $url = "http://127.0.0.1:$($env:WORKFLOWY_MCP_HTTP_PORT)/mcp"
    [IO.File]::WriteAllText((Join-Path $Scratch 'control.json'),(@{url=$url}|ConvertTo-Json))
    $headers = @{ Authorization = 'Bearer d2-native-fixture-bearer' }
    $guard = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try { $before = Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers; break } catch { }
        $startupBudget=if($CacheSnapshot){180}else{30}
        Assert ($guard.Elapsed.TotalSeconds -lt $startupBudget) 'old fixture daemon failed to listen'
        if(-not $ProductionLaunch) {Assert ([NexusFixtureNative]::WaitForSingleObject($global:NexusFixtureOwnedHandles[[int]$starter.pid],0) -eq 258) 'old starter exited before listening'}
        Start-Sleep -Milliseconds 100
    }
    Assert ($before.phase -eq 'running' -and $before.daemon.commit -eq $expectedOldCommit) 'wrong fixture old identity'
    Write-NexusFixtureDaemonIdentity $Scratch $before
    if($WslAddress) {
        Write-FixtureState 'wsl-old.json' @{url="http://${WslAddress}:$($env:WORKFLOWY_MCP_HTTP_PORT)/mcp";identity=$before;started=$oldStarted;ready_observed=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0}
    }
    $oldProcess = Get-Process -Id $before.pid
    $null = $oldProcess.Handle
    if($IdleStreamsQualification) {
        # Independent OS-handle observer: writes before successor startup, on
        # Windows QPC, without changing the product's unbounded process wait.
        Add-Type -TypeDefinition @'
using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading.Tasks;
public static class NexusIdleExitObserver {
    [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);
    [DllImport("kernel32.dll")] static extern bool GetExitCodeProcess(IntPtr handle, out uint code);
    public static Task Observe(IntPtr handle, int pid, string output) {
        return Task.Run(() => {
            // Test observer only: publish independent handle liveness so a
            // negative arm proves the old process is still alive at its target.
            uint wait;
            while ((wait = WaitForSingleObject(handle, 100)) == 258) {
                long sampleQpc = Stopwatch.GetTimestamp();
                string state = string.Format(CultureInfo.InvariantCulture,
                    "{{\"pid\":{0},\"qpc\":{1},\"frequency\":{2},\"exited\":false,\"wait_result\":258,\"process_handle_observation\":true}}",
                    pid, sampleQpc, Stopwatch.Frequency);
                // Unique immutable samples avoid replacing a file while the
                // WSL observer has its Windows handle open for reading.
                string sample = output + ".state-" + sampleQpc + ".json";
                File.WriteAllText(sample + ".tmp", state);
                File.Move(sample + ".tmp", sample);
            }
            long qpc = Stopwatch.GetTimestamp();
            uint code;
            if (wait != 0 || !GetExitCodeProcess(handle, out code)) throw new Exception("Owned process exit observation failed");
            string value = string.Format(CultureInfo.InvariantCulture,
                "{{\"pid\":{0},\"qpc\":{1},\"frequency\":{2},\"exit_code\":{3},\"process_handle_observation\":true}}",
                pid, qpc, Stopwatch.Frequency, code);
            File.WriteAllText(output + ".tmp", value);
            File.Move(output + ".tmp", output);
        });
    }
}
'@
        $idleExitObserver=[NexusIdleExitObserver]::Observe($oldProcess.Handle,$before.pid,(Join-Path $Scratch 'idle-old-exit.json'))
    }
    $actualLaunches.Add(@{pid=$before.pid;phase='old';creation_filetime=$oldProcess.StartTime.ToUniversalTime().ToFileTimeUtc();image=$oldProcess.MainModule.FileName;actual_production_start=[bool]$ProductionLaunch})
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
    if(-not $ProductionLaunch) {function Invoke-NexusStartStep {
        param([string]$DeploymentRoot,[string]$ApiKey,[string]$NexusConfig,[string]$DesktopConfigPath)
        $previous = $script:fixtureLaunchers[$script:fixtureLaunchers.Count-1]
        Assert ([NexusFixtureNative]::WaitForSingleObject($global:NexusFixtureOwnedHandles[[int]$previous.pid],5000) -eq 0) 'old venv launcher did not exit after its interpreter'
        $deployment = Get-NexusSelectedDeployment $DeploymentRoot
        $phase = if ($script:fixtureLaunchers.Count -eq 1) { 'same-version' } else { 'successor' }
        $child = Start-NexusHiddenFixtureProcess -Executable $deployment.interpreter -Arguments @('-I','-m','workflowy_mcp','--transport','http') `
            -WorkingDirectory $deployment.environment_path -Scratch $Scratch -Phase $phase -Port ([int]$env:WORKFLOWY_MCP_HTTP_PORT)
        $script:fixtureLaunchers.Add($child)
        return 0
    }}
    if($WslAddress) {
        Await-File (Join-Path $Scratch 'wsl-start-restart') 300
        Write-FixtureState 'wsl-restart-started.json' @{time=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0}
    }
    if($InstalledPriorWheel){
        $pair=@{selected_before_same=(Get-Content -LiteralPath (Join-Path $deploymentRoot 'selected.json') -Raw|ConvertFrom-Json).commit;
            install_tools_before=(Get-FileHash (Join-Path $Scratch 'install-tool-results.jsonl') -Algorithm SHA256).Hash}
    }
    if($ProductionLaunch) {Invoke-FixtureProductionCimRestart}
    else {Invoke-NexusRestart -SameVersion -DeploymentRoot $deploymentRoot -ApiKey 'd2-native-fixture-never-connect'}
    if($IdleStreamsQualification) {$idleExitObserver.GetAwaiter().GetResult()}
    $restartExit = 0
    Assert ($restartExit -eq 0) "restart command exited $restartExit"
    Assert $oldProcess.HasExited 'success claimed while old daemon is still alive'
    Assert (Test-Path -LiteralPath (Join-Path $Scratch 'job-completed')) 'accepted whole job did not finish'
    Assert ([IO.File]::GetLastWriteTimeUtc((Join-Path $Scratch 'job-completed')) -le $oldProcess.ExitTime.ToUniversalTime()) 'accepted job finished after interpreter exit'
    $same = Invoke-RestMethod -Uri "$url/_nexus/drain" -Headers $headers
    Assert ($same.phase -eq 'running' -and $same.daemon.commit -eq $expectedOldCommit -and $same.instance_id -ne $before.instance_id) 'SameVersion did not restart the actual running commit'
    Write-NexusFixtureDaemonIdentity $Scratch $same
    if($InstalledPriorWheel){
        $pair.selected_after_same=(Get-Content -LiteralPath (Join-Path $deploymentRoot 'selected.json') -Raw|ConvertFrom-Json).commit
        $pair.install_tools_after_same=(Get-FileHash (Join-Path $Scratch 'install-tool-results.jsonl') -Algorithm SHA256).Hash
        Assert ($pair.selected_before_same -ceq $InstalledCommit -and $pair.selected_after_same -ceq $InstalledPriorCommit) 'SameVersion did not reselect the answering installed release'
        Assert ($pair.install_tools_before -ceq $pair.install_tools_after_same) 'SameVersion unexpectedly ran an installation tool'
    }
    if($WslAddress) {
        Write-FixtureState 'wsl-same.json' @{identity=$same;ready_observed=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0}
        Await-File (Join-Path $Scratch 'wsl-same-checked') 60
    }
    $sameProcess = Get-Process -Id $same.pid
    $null = $sameProcess.Handle
    $actualLaunches.Add(@{pid=$same.pid;phase='same-version';creation_filetime=$sameProcess.StartTime.ToUniversalTime().ToFileTimeUtc();image=$sameProcess.MainModule.FileName;actual_production_start=[bool]$ProductionLaunch})
    $env:NEXUS_FIXTURE_PHASE='successor'
    Invoke-NexusRestart -Revision $expectedSuccessorCommit -DeploymentRoot $deploymentRoot -ApiKey 'd2-native-fixture-never-connect'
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
    $actualLaunches.Add(@{pid=$after.pid;phase='successor';creation_filetime=$successorProcess.StartTime.ToUniversalTime().ToFileTimeUtc();image=$successorProcess.MainModule.FileName;actual_production_start=[bool]$ProductionLaunch})
    Assert ($after.phase -eq 'running' -and $after.daemon.commit -eq $expectedSuccessorCommit) 'guaranteed update did not serve the selected commit'
    Assert ($after.instance_id -ne $before.instance_id) 'the answering instance is not new'
    if($InstalledPriorWheel){
        $pair.selected_after_revision=(Get-Content -LiteralPath (Join-Path $deploymentRoot 'selected.json') -Raw|ConvertFrom-Json).commit
        $pair.install_tools_after_revision=(Get-FileHash (Join-Path $Scratch 'install-tool-results.jsonl') -Algorithm SHA256).Hash
        Assert ($pair.install_tools_before -ceq $pair.install_tools_after_revision) 'installed explicit revision unexpectedly ran an installation tool'
        Write-FixtureState 'installed-release-pair.json' $pair
    }
    [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'), (@{ schema=2; lane='native-restart'; identity_kind=$identityKind; distinct_release_upgrade=([bool]$InstalledWheel -and [bool]$InstalledPriorWheel); old=$before; same_version=$same; successor=$after; restart_exit=$restartExit; revision_exit=$revisionExit; old_exited=$oldProcess.HasExited; old_exit_code=$oldProcess.ExitCode; same_version_exited=$sameProcess.HasExited; same_version_exit_code=$sameProcess.ExitCode; framework_versions=$versions; launchers=@($script:fixtureLaunchers); old_launchers_exited=$true; accepted_work_completed=$true;production_launch=[bool]$ProductionLaunch;substituted_start_step=(-not $ProductionLaunch);actual_interpreters=@($actualLaunches) } | ConvertTo-Json -Depth 20))
    Write-Output 'native detached restart: PASS'
    $exitCode = 0
} catch {
    Write-Output "native detached restart: FAIL: $($_.Exception.Message)"
    Write-Output $_.ScriptStackTrace
} finally {
    [IO.File]::WriteAllText((Join-Path $Scratch 'release-job'), 'release')
    if($ObserverQualification){
        [IO.File]::WriteAllText((Join-Path $Scratch 'observer-release-original'),'ordinary failed-test cleanup release')
        [IO.File]::WriteAllText((Join-Path $Scratch 'observer-release-jobs'),'ordinary failed-test cleanup release; not semantic-job success')
    }
    if($SemanticQualification){[IO.File]::WriteAllText((Join-Path $Scratch 'semantic-release-finalizer'),'ordinary failed-test cleanup release')}
    if($WholeWorkQualification){foreach($release in @('body','persistence','refresh')){[IO.File]::WriteAllText((Join-Path $Scratch "whole-release-$release"),'ordinary failed-test cleanup release')}}
    if($SemanticJobQualification){foreach($case in @('lost','adopt','failed')){foreach($release in @('body','persistence')){[IO.File]::WriteAllText((Join-Path $Scratch "whole-release-$release-$case"),'ordinary failed-test cleanup release')}}}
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
    if($BrokerQualification) {
        # The real broker's fixture-scoped wait returns normally. No signal or
        # product stop API is introduced; failed cleanup remains a test failure.
        $brokerWaits=@()
        foreach($ready in Get-ChildItem -LiteralPath $Scratch -Filter 'broker-ready-*.json' -File) {
            $state=Get-Content -LiteralPath $ready.FullName -Raw|ConvertFrom-Json
            $owned=Open-NexusFixtureOwnedHandle $state.early
            if($owned -ne [IntPtr]::Zero){$brokerWaits+=@{handle=$owned;state=$state}}
        }
        [IO.File]::WriteAllText((Join-Path $Scratch 'broker-stop-all'),'ordinary fixture wait completion')
        foreach($item in $brokerWaits) {
            try {
                $exited=[NexusFixtureNative]::WaitForSingleObject($item.handle,15000) -eq 0
                [uint32]$code=0
                if($exited){$null=[NexusFixtureNative]::GetExitCodeProcess($item.handle,[ref]$code)}
                Write-NexusFixtureRecord (Join-Path $Scratch 'broker-native-exits.jsonl') @{
                    pid=$item.state.pid;creation_filetime=$item.state.early.creation_filetime;
                    image=$item.state.early.executable;exited=$exited;exit_code=$(if($exited){$code}else{$null});
                    kind=$item.state.kind;process_handle_observation=$true;ordinary_fixture_stop=$true}
                if(-not $exited -or $code -ne 0){$exitCode=1}
            } finally {$null=[NexusFixtureNative]::CloseHandle($item.handle)}
        }
    }
    if ($idle) { $idle.Dispose() }
    if ($http) { $http.Dispose() }
    foreach ($process in @($oldProcess,$sameProcess,$successorProcess)) {
        if ($null -ne $process) {
            $process.Refresh()
            $released=$null;$releaseError=$null
            if($ProductionLaunch -and $process.HasExited) {
                # A reversible same-object rename exercises DELETE sharing
                # after natural exit without deleting the diagnostic evidence.
                $log=Join-Path (Join-Path $Scratch 'logs') "workflowy-mcp-server-$($process.Id).log"
                $temporary=$log+'.fixture-release-'+[Guid]::NewGuid().ToString('N')
                try {
                    $beforeHash=(Get-FileHash -LiteralPath $log -Algorithm SHA256).Hash
                    [IO.File]::Move($log,$temporary)
                    [IO.File]::Move($temporary,$log)
                    $released=((Get-FileHash -LiteralPath $log -Algorithm SHA256).Hash -ceq $beforeHash)
                } catch {$released=$false;$releaseError=($_|Out-String);$exitCode=1}
            }
            $identity=@($actualLaunches|Where-Object {$_.pid -eq $process.Id})|Select-Object -First 1
            Write-NexusFixtureRecord (Join-Path $Scratch 'actual-interpreter-exits.jsonl') @{
                pid=$process.Id;exited=$process.HasExited;exit_code=$(if($process.HasExited){$process.ExitCode}else{$null});
                creation_filetime=$(if($identity){$identity.creation_filetime}else{$null});image=$(if($identity){$identity.image}else{$null});
                exit_filetime=$(if($process.HasExited){$process.ExitTime.ToUniversalTime().ToFileTimeUtc()}else{$null});
                post_exit_delete_sharing_released=$released;release_error=$releaseError;
                process_handle_observation=$true;observed_before_forced_fixture_cleanup=$true}
            $process.Dispose()
        }
    }
    try { Complete-NexusFixtureOwnedProcesses -Scratch $Scratch -Exclude @($PID) }
    catch { Write-Output $_; $exitCode=1 }
    [IO.File]::WriteAllText((Join-Path $Scratch 'exit-code.txt'), [string]$exitCode)
}
exit $exitCode
