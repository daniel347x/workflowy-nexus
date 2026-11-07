. (Join-Path $PSScriptRoot 'windows_contract_setup.ps1')
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$module = Import-Module (Join-Path $PSScriptRoot '..\scripts\WorkflowyNexusDeployment.psm1') -Force -PassThru
$base = $env:NEXUS_DEPLOYMENT_TEST_SCRATCH
if (-not $base) { $base = [IO.Path]::GetTempPath() }
$scratch = Join-Path $base ('nexus-deployment-contract-' + [Guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Force -Path $scratch
$savedEnv = @{}
foreach ($key in @('USERPROFILE', 'APPDATA', 'WORKFLOWY_NEXUS_SOURCE', 'WORKFLOWY_API_KEY', 'WORKFLOWY_NEXUS_CONFIG', 'WORKFLOWY_MCP_HTTP_PORT', 'WORKFLOWY_MCP_HTTP_DIAL_HOST')) {
    $savedEnv[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
    [Environment]::SetEnvironmentVariable($key, $null, 'Process')
}
$env:USERPROFILE = $scratch
$env:APPDATA = $scratch

function Assert($Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
try {
    $registration = Get-NexusFixtureRegistrationCommand 'deployment-stdio-probe'
    & $module {
        param($scratch,$registration)
        function Assert($Condition, [string]$Message) { if (-not $Condition) { throw $Message } }
        $script:firewallReads = 0
        function Read-NexusFirewallEvidence { $script:firewallReads++; return [pscustomobject]@{ state = 'allowed' } }
        $sha = 'e7615123aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        $root = Join-Path $scratch 'deployment root'
        $directory = Join-Path $root "deploy\$sha"
        $null = New-Item -ItemType Directory -Force -Path $directory
        $manifest = [pscustomobject]@{
            schema_version = 1; commit = $sha; environment_path = (Join-Path $directory 'venv')
            interpreter = (Join-Path $directory 'venv\Scripts\python.exe')
            shim_executable = (Join-Path $directory 'venv\Scripts\workflowy-mcp-shim.exe')
            python_version = '3.13.7'; python_runtime_path = (Join-Path $root 'python\3.13.7')
            requirements_lock = (Join-Path $directory 'requirements.lock'); requirements_sha256 = 'frozen'
        }
        Write-NexusTextAtomically (Join-Path $directory 'deployment.json') ($manifest | ConvertTo-Json)
        $desktop = Join-Path $scratch 'desktop.json'
        $claude = Join-Path $scratch '.claude.json'
        $other = Join-Path $scratch 'other.json'
        $cache = Join-Path $scratch 'mcp_servers_cache.json'
        Write-NexusTextAtomically $desktop @'
{"unrelated":42,"mcpServers":{"workflowy":{"command":"uvx","args":["--quiet","--from","git+https://secret@example.test/nexus.git","workflowy-mcp"],"env":{"WORKFLOWY_API_KEY":"fake-only","WORKFLOWY_NEXUS_CONFIG":"config-path","EXTRA":"keep"}},"other":{"command":"uvx","args":["other-mcp"]}}}
'@
        Write-NexusTextAtomically $claude @'
{"mcpServers":{"workflowy":{"command":"uvx.exe","args":["--from","git+https://example.test/nexus.git","workflowy-mcp"]},"remote":{"type":"http","url":"http://127.0.0.1:8766/mcp"}},"projects":{"C:/repo":{"mcpServers":{"local":{"command":"python.exe","args":["-m","workflowy_mcp","--transport","shim"]},"wsl":{"command":"wsl.exe","args":["workflowy-mcp"]},"full":{"command":"workflowy-mcp.exe","args":["--transport","http"]}}}}}
'@
        Write-NexusTextAtomically $other '{"servers":{"nexus":{"command":"workflowy-mcp-shim.exe","args":[]}}}'
        Write-NexusTextAtomically $cache '{"mcpServers":{"workflowy":{"command":"uvx","args":["--from","git+https://example.test/nexus.git","workflowy-mcp-shim"],"env":{"KEEP":"yes"}}}}'
        $desktopDoc = Read-NexusJson $desktop
        $desktopDoc.mcpServers.workflowy.env.WORKFLOWY_NEXUS_CONFIG = Join-Path $scratch 'workflowy_nexus.config.local.json'
        Write-NexusTextAtomically $desktop ($desktopDoc | ConvertTo-Json -Depth 20)
        $initialOther = [IO.File]::ReadAllText($other)

        $toolOutput = Invoke-NexusTool (Join-Path $PSHOME 'pwsh.exe') @('-NoProfile', '-NonInteractive', '-Command', ($registration + "[Console]::Out.Write('machine-readable'); [Console]::Error.Write('diagnostic-only')"))
        Assert ($toolOutput -eq 'machine-readable') 'native stderr contaminated machine-readable output'

        # Existing full-SHA selection is offline and must never invoke a tool.
        function Invoke-NexusTool { throw 'Offline reselection unexpectedly invoked an external tool' }
        $selected = Install-NexusDeployment -DeploymentRoot $root -Revision $sha -DesktopConfigPath $desktop -ShimConfigPath $other
        Assert ($selected.commit -eq $sha) 'wrong selected SHA'
        $record = Get-NexusSelectedDeployment $root
        Assert ($record.interpreter -eq $manifest.interpreter) 'interpreter not script-readable'
        Assert ($record.requirements_sha256 -eq 'frozen') 'freeze changed on selection'
        $d = Read-NexusJson $desktop
        Assert ($d.mcpServers.workflowy.command -eq $manifest.shim_executable) 'Desktop not aligned'
        Assert ($d.mcpServers.workflowy.args.Count -eq 0) 'uv args retained'
        Assert ($d.mcpServers.workflowy.env.EXTRA -eq 'keep') 'env lost'
        Assert ($d.mcpServers.workflowy.env.WORKFLOWY_NEXUS_SOURCE -eq 'git+https://secret@example.test/nexus.git') 'private source lost'
        Assert ($d.unrelated -eq 42 -and $d.mcpServers.other.args[0] -eq 'other-mcp') 'unrelated config altered'
        $c = Read-NexusJson $claude
        Assert ($c.mcpServers.workflowy.command -eq $manifest.shim_executable) 'Claude root not aligned'
        Assert ($c.projects.'C:/repo'.mcpServers.local.command -eq $manifest.shim_executable) 'Claude project not aligned'
        Assert ($c.projects.'C:/repo'.mcpServers.wsl.command -eq 'wsl.exe') 'WSL launch rewritten'
        Assert ($c.projects.'C:/repo'.mcpServers.full.command -eq 'workflowy-mcp.exe') 'full daemon rewritten'
        Assert ($c.mcpServers.remote.type -eq 'http') 'HTTP config rewritten'
        Assert ((Read-NexusJson $other).servers.nexus.command -eq $manifest.shim_executable) 'additional host not aligned'
        Assert ((Read-NexusJson $cache).mcpServers.workflowy.command -eq $manifest.shim_executable) 'connector boot cache not aligned'
        Assert ((Get-NexusGitSource '' $desktop) -eq 'https://secret@example.test/nexus.git') 'future update source unavailable'
        $settings = Get-NexusLaunchSettings '' '' $desktop
        Assert ($settings.WORKFLOWY_API_KEY -eq 'fake-only' -and $settings.WORKFLOWY_NEXUS_CONFIG -eq (Join-Path $scratch 'workflowy_nexus.config.local.json')) 'Desktop settings fallback lost'
        $env:WORKFLOWY_API_KEY = 'environment-key'
        $env:WORKFLOWY_NEXUS_CONFIG = 'environment-config'
        Assert ((Get-NexusLaunchSettings '' '' $desktop).WORKFLOWY_API_KEY -eq 'environment-key') 'env precedence lost'
        Assert ((Get-NexusLaunchSettings 'parameter-key' 'parameter-config' $desktop).WORKFLOWY_NEXUS_CONFIG -eq 'parameter-config') 'parameter precedence lost'
        Assert ((Protect-NexusSource 'git+https://secret@example.test/nexus.git') -notmatch 'secret') 'credential redaction failed'

        # All config files must parse before any changes are made.
        $before = [IO.File]::ReadAllText($desktop)
        $beforeSelection = [IO.File]::ReadAllText((Join-Path $root 'selected.json'))
        Write-NexusTextAtomically $other '{broken'
        $failed = $false
        try { $null = Install-NexusDeployment -DeploymentRoot $root -Revision $sha -DesktopConfigPath $desktop -ShimConfigPath $other }
        catch { $failed = $true }
        Assert $failed 'bad config not reported'
        Assert ([IO.File]::ReadAllText($desktop) -eq $before) 'config partially changed before parse failure'
        Assert ([IO.File]::ReadAllText((Join-Path $root 'selected.json')) -eq $beforeSelection) 'selection changed on config failure'
        $settings = Get-NexusLaunchSettings 'parameter-key' 'parameter-config' $other
        Assert ($settings.WORKFLOWY_API_KEY -eq 'parameter-key') 'optional unreadable Desktop became a launch refusal'
        Write-NexusTextAtomically $other $initialOther

        # main is queried exactly once and installation sees only its full SHA.
        $script:queries = 0
        function Invoke-NexusTool($Executable, $Arguments) {
            Assert ($Executable -eq 'git') 'unexpected install during cached-main test'
            Assert ($Arguments[-1] -eq 'refs/heads/main') 'main not queried explicitly'
            $script:queries++
            return "${sha}`trefs/heads/main"
        }
        $null = Install-NexusDeployment -DeploymentRoot $root -Revision main -Source 'git+https://example.test/nexus.git' -DesktopConfigPath $desktop
        Assert ($script:queries -eq 1) 'main resolved more than once'

        # Each commit owns its venv/packages but shares an immutable base image.
        # A new runtime is complete before its stable path can become visible.
        $sha2 = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
        $script:installCalls = [Collections.Generic.List[string]]::new()
        $script:pythonInstalls = 0
        $script:failPythonInstall = $false
        $script:failPackageInstall = $false
        $oldCache = $env:UV_CACHE_DIR
        function Invoke-NexusTool($Executable, $Arguments) {
            $joined = $Arguments -join ' '
            $script:installCalls.Add($joined)
            Assert ($env:UV_CACHE_DIR -eq (Join-Path $root 'install-cache')) 'installer used ordinary uv cache'
            if ($joined -match 'python install') {
                $script:pythonInstalls++
                $script:installVersion = $Arguments[-1]
                Assert ($env:UV_PYTHON_INSTALL_DIR -like (Join-Path $root 'python\.install-*')) 'Python not staged outside commit directories'
                Assert (-not (Test-Path (Join-Path $root "python\$script:installVersion"))) 'stable path exposed before installation'
                $script:stagedHome = Join-Path $env:UV_PYTHON_INSTALL_DIR "cpython-$script:installVersion"
                $null = New-Item -ItemType Directory -Force -Path $script:stagedHome
                Write-NexusTextAtomically (Join-Path $script:stagedHome 'python.exe') "fake Python $script:installVersion"
                $null = New-Item -ItemType Junction -Path (Join-Path $env:UV_PYTHON_INSTALL_DIR 'cpython-version-alias') -Target $script:stagedHome
                if ($script:failPythonInstall) { throw 'interrupted Python download/install' }
            }
            if ($joined -match 'python find') { return Join-Path $script:stagedHome 'python.exe' }
            if ($joined -match 'venv --no-project') {
                $index = [array]::IndexOf($Arguments, '--python')
                $script:base = Split-Path -Parent $Arguments[$index + 1]
                Assert (Test-Path (Join-Path $script:base 'runtime.json')) 'venv saw an unpublished runtime'
            }
            if ($joined -match 'pip freeze') { return "fastmcp==4.1.5`nworkflowy-nexus-mcp-tools @ git+https://***@example.test/nexus.git@$script:installedCommit" }
            if ($joined -match 'pip install') {
                Assert ($joined -match '--link-mode copy --compile-bytecode git\+https://example.test/nexus.git@([a-f0-9]{40})$') 'install was not pinned/copied'
                $script:installedCommit = $Matches[1]
                if ($script:failPackageInstall) { throw 'requires Python >=9.9' }
            }
            if ($Arguments[0] -eq '-I' -and $Arguments[1] -eq '-B') {
                return (@{ version = $script:installVersion; python_version = $script:installVersion
                    home = $script:stagedHome; executable = (Join-Path $script:stagedHome 'python.exe') } | ConvertTo-Json)
            }
            if ($Arguments[0] -eq '-I' -and $Arguments[1] -eq '-c') {
                return (@{ commit = $script:installedCommit; python_version = (Split-Path -Leaf $script:base); base_prefix = $script:base } | ConvertTo-Json)
            }
            if ($joined -eq '--version') { return 'uv test-version' }
            return ''
        }
        $new = Install-NexusDeployment -DeploymentRoot $root -Revision $sha2 -Source 'https://example.test/nexus.git' -DesktopConfigPath $desktop
        Assert ($new.commit -eq $sha2) 'new environment not selected'
        $freeze = [IO.File]::ReadAllText($new.requirements_lock)
        Assert ($freeze -match 'fastmcp==4.1.5' -and $freeze -notmatch '\*\*\*|Using Python') 'invalid freeze export'
        Assert ($env:UV_CACHE_DIR -eq $oldCache) 'installer environment not restored'
        Assert ($new.python_runtime_path -eq (Join-Path $root 'python\3.13.7')) 'runtime remained commit-local'
        Assert ($script:pythonInstalls -eq 1) 'private runtime install missing'
        $runtimeRecord = [IO.File]::ReadAllText((Join-Path $new.python_runtime_path 'runtime.json'))
        $image = Join-Path $new.python_runtime_path 'python.exe'
        $imageStamp = [IO.File]::GetLastWriteTimeUtc($image)
        $heldImage = [IO.File]::Open($image, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
        try {
            $next = Install-NexusDeployment -DeploymentRoot $root -Revision ('c' * 40) -Source 'https://example.test/nexus.git' -DesktopConfigPath $desktop
        } finally { $heldImage.Dispose() }
        Assert ($next.python_runtime_path -eq $new.python_runtime_path) 'two commits did not share the base'
        Assert ($next.environment_path -ne $new.environment_path) 'commits shared a venv'
        Assert ($script:pythonInstalls -eq 1) 'update reinstalled Python'
        Assert ([IO.File]::ReadAllText((Join-Path $new.python_runtime_path 'runtime.json')) -eq $runtimeRecord -and [IO.File]::GetLastWriteTimeUtc($image) -eq $imageStamp) 'published runtime was touched'

        $changedPython = Install-NexusDeployment -DeploymentRoot $root -Revision ('d' * 40) -PythonVersion '3.13.8' -Source 'https://example.test/nexus.git' -DesktopConfigPath $desktop
        Assert ($changedPython.python_runtime_path -eq (Join-Path $root 'python\3.13.8')) 'explicit Python choice ignored'
        $keptPython = Install-NexusDeployment -DeploymentRoot $root -Revision ('e' * 40) -Source 'https://example.test/nexus.git' -DesktopConfigPath $desktop
        Assert ($keptPython.python_runtime_path -eq $changedPython.python_runtime_path -and $script:pythonInstalls -eq 2) 'later update floated/reverted the Python version'
        $script:failPackageInstall = $true
        $failed = $false
        try { $null = Install-NexusDeployment -DeploymentRoot $root -Revision ('f' * 40) -Source 'https://example.test/nexus.git' -DesktopConfigPath $desktop }
        catch { $failed = $_.Exception.Message -match 'pinned Python 3.13.8.*explicit -PythonVersion.*requires Python' }
        $script:failPackageInstall = $false
        Assert ($failed -and $script:pythonInstalls -eq 2) 'incompatible commit silently changed Python or gave an unclear error'

        # A failed first install and a leftover interrupted stage cannot become
        # a trusted stable runtime. Retry publishes a complete new directory.
        $savedInstallerCache = $env:UV_CACHE_DIR
        Set-NexusProcessEnvironment 'UV_CACHE_DIR' (Join-Path $root 'install-cache')
        try {
            $script:failPythonInstall = $true
            $failed = $false
            try { $null = Get-NexusPythonRuntime $root '3.13.9' 'uv' } catch { $failed = $true }
            Assert ($failed -and -not (Test-Path (Join-Path $root 'python\3.13.9'))) 'failed install exposed a partial stable runtime'
            $script:failPythonInstall = $false
            $null = New-Item -ItemType Directory -Force -Path (Join-Path $root 'python\.install-interrupted')
            $retry = Get-NexusPythonRuntime $root '3.13.9' 'uv'
            Assert ((Test-Path (Join-Path $retry.path 'runtime.json')) -and (Test-Path $retry.interpreter)) 'retry trusted incomplete staging data'
        } finally { Set-NexusProcessEnvironment 'UV_CACHE_DIR' $savedInstallerCache }
        function Invoke-NexusTool { throw 'Rollback unexpectedly invoked git/uv' }
        $null = Install-NexusDeployment -DeploymentRoot $root -Revision $sha -DesktopConfigPath $desktop
        function Invoke-NexusTool { throw 'Start unexpectedly invoked git/uv' }

        # The in-process binding compiles lazily, once, and exposes the written
        # descriptor contract; no native process is created here.
        Initialize-NexusNativeLaunch
        Assert ([WorkflowyNexus.Native.NexusNativeLauncher] -ne $null) 'native launch binding did not compile'
        $descriptorProperties = [WorkflowyNexus.Native.NexusNativeDaemon].GetProperties().Name
        foreach ($name in @('Id', 'HasExited', 'ExitCode', 'LogPath', 'LoggingError')) {
            Assert ($descriptorProperties -contains $name) "descriptor missing $name"
        }
        foreach ($name in @('Refresh', 'Dispose')) {
            Assert ([WorkflowyNexus.Native.NexusNativeDaemon].GetMethod($name) -ne $null) "descriptor missing $name()"
        }

        # Native plan: base image, venv logical argv, child cwd and log authority.
        $planDeployment = Get-NexusSelectedDeployment $root
        $savedLogDir = $env:WORKFLOWY_LOG_DIR
        try {
            $env:WORKFLOWY_LOG_DIR = 'leg8-logs'
            $plan = Get-NexusNativeLaunchPlan $planDeployment
            Assert ($plan.application_path -eq [IO.Path]::GetFullPath((Join-Path $root 'python\3.13.7\python.exe'))) 'native launch did not use the base runtime'
            Assert (($plan.arguments -join ' ') -eq "$($manifest.interpreter) -I -m workflowy_mcp --transport http") 'native argv is not the venv entry with the existing flags'
            Assert ($plan.arguments[0] -eq $planDeployment.interpreter) 'argv[0] is not the venv interpreter'
            Assert ($plan.working_directory -eq $planDeployment.environment_path) 'native cwd is not the selected environment'
            Assert ($plan.log_directory -eq [IO.Path]::GetFullPath((Join-Path $planDeployment.environment_path 'leg8-logs'))) 'relative WORKFLOWY_LOG_DIR was not resolved against the child cwd'
            [Environment]::SetEnvironmentVariable('WORKFLOWY_LOG_DIR', $null, 'Process')
            $defaultPlan = Get-NexusNativeLaunchPlan $planDeployment
            Assert ($defaultPlan.log_directory.EndsWith('workflowy-mcp\logs')) 'default log directory is not the broker_protocol default'
        } finally {
            [Environment]::SetEnvironmentVariable('WORKFLOWY_LOG_DIR', $savedLogDir, 'Process')
        }

        # Start calls the selected interpreter directly and never uses source.
        Assert ($script:firewallReads -eq 0) 'install/get/offline reselection read firewall rules'
        $script:probes = 0
        $script:spawned = 0
        $script:disposed = 0
        function Test-NexusListener { $script:probes++; return ($script:probes -ge 3) }
        function Start-Sleep {}
        function Start-Process { throw 'Start must use the in-process native binding' }
        function Start-NexusNativeDaemon([object]$Deployment) {
            $plan = Get-NexusNativeLaunchPlan $Deployment
            Assert ($Deployment.interpreter -eq $manifest.interpreter) 'not the selected interpreter'
            Assert ($plan.application_path -eq [IO.Path]::GetFullPath((Join-Path $root 'python\3.13.7\python.exe'))) 'not the base runtime interpreter'
            Assert (($plan.arguments -join ' ') -eq "$($manifest.interpreter) -I -m workflowy_mcp --transport http") 'wrong daemon argv'
            Assert ($plan.working_directory -eq $manifest.environment_path) 'wrong working directory'
            Assert ($env:WORKFLOWY_API_KEY -eq 'parameter-key') 'child settings missing'
            Assert ([Environment]::GetEnvironmentVariable('__PYVENV_LAUNCHER__', 'Process') -eq $null) 'launcher marker leaked into the controller'
            $script:spawned++
            $child = [pscustomobject]@{
                HasExited = $false; ExitCode = 0; Id = 123
                LogPath = (Join-Path $scratch 'workflowy-mcp-server-123.log'); LoggingError = $null
            }
            $child | Add-Member ScriptMethod Refresh { }
            $child | Add-Member ScriptMethod Dispose { $script:disposed++ }
            return $child
        }
        $null = Start-NexusSelectedDeployment -DeploymentRoot $root -ApiKey 'parameter-key' -DesktopConfigPath $desktop
        Assert ($script:spawned -eq 1) 'start did not spawn exactly once'
        Assert ($script:disposed -eq 1) 'native descriptor was not disposed after readiness'
        Assert ($env:WORKFLOWY_API_KEY -eq 'environment-key') 'caller environment not restored'
        $null = Start-NexusSelectedDeployment -DeploymentRoot $root -ApiKey 'parameter-key' -DesktopConfigPath $desktop -DryRun
        Assert ($script:spawned -eq 1) 'dry run spawned'
        $null = Start-NexusSelectedDeployment -DeploymentRoot $root -ApiKey 'parameter-key' -DesktopConfigPath $desktop
        Assert ($script:spawned -eq 1) 'existing listener replaced'

        function Test-NexusListener { return $false }
        function Start-NexusNativeDaemon {
            $child = [pscustomobject]@{
                HasExited = $true; ExitCode = 75; Id = 123
                LogPath = (Join-Path $scratch 'failed.log'); LoggingError = $null
            }
            $child | Add-Member ScriptMethod Refresh { }
            $child | Add-Member ScriptMethod Dispose { }
            return $child
        }
        $failed = $false
        try { $null = Start-NexusSelectedDeployment -DeploymentRoot $root -ApiKey 'parameter-key' -DesktopConfigPath $desktop }
        catch { $failed = $_.Exception.Message -match 'exited 75 before listening' }
        Assert $failed 'child startup failure not reported clearly'
        $failed = $false
        try { $null = Resolve-NexusRevision 'source' 'shortsha' } catch { $failed = $true }
        Assert $failed 'ambiguous short SHA accepted'
    } $scratch $registration
    Write-Output 'deployment contract: PASS'
    $contractExit=0
} finally {
    foreach ($key in $savedEnv.Keys) { [Environment]::SetEnvironmentVariable($key, $savedEnv[$key], 'Process') }
    Remove-Item -LiteralPath $scratch -Recurse -Force
    try { Complete-NexusFixtureOwnedProcesses -Scratch $ownerScratch -Exclude @($PID) }
    catch { Write-Output $_; $contractExit=1 }
    [IO.File]::WriteAllText((Join-Path $ownerScratch 'exit-code.txt'),[string]$contractExit)
}
