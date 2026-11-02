# Shared implementation for the Windows deployment commands. Importing this module
# performs no installation, selection, config write, or daemon operation.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-NexusDeploymentRoot([string]$DeploymentRoot) {
    if (-not $DeploymentRoot) { $DeploymentRoot = $env:WORKFLOWY_NEXUS_DEPLOYMENT_ROOT }
    if (-not $DeploymentRoot) { $DeploymentRoot = Join-Path $env:LOCALAPPDATA 'workflowy-nexus' }
    return [IO.Path]::GetFullPath($DeploymentRoot)
}

function Get-NexusProperty($Object, [string]$Name, $Default = $null) {
    if ($null -ne $Object -and $Object.PSObject.Properties.Name -contains $Name) {
        return $Object.$Name
    }
    return $Default
}

function Read-NexusJson([string]$Path) {
    return Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
}

function Write-NexusTextAtomically([string]$Path, [string]$Text) {
    $temporary = "$Path.$([Guid]::NewGuid().ToString('N')).tmp"
    try {
        [IO.File]::WriteAllText($temporary, $Text, [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temporary, $Path, [NullString]::Value) }
        else { [IO.File]::Move($temporary, $Path) }
    } finally {
        if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
    }
}

function Protect-NexusSource([string]$Text) {
    return $Text -replace '(?<=://)[^/@\s]+@', '***@'
}

function Set-NexusProcessEnvironment([string]$Name, $Value) {
    # PowerShell otherwise binds $null to an empty string; newer runtimes keep
    # that as a present-but-empty variable rather than restoring absence.
    if ($null -eq $Value) { [Environment]::SetEnvironmentVariable($Name, [NullString]::Value, 'Process') }
    else { [Environment]::SetEnvironmentVariable($Name, [string]$Value, 'Process') }
}

function Invoke-NexusTool([string]$Executable, [string[]]$Arguments) {
    # Keep stderr OUT of machine-readable stdout (uv freeze reports its Python
    # selection on stderr). Read both concurrently so installers cannot block on
    # a full pipe. This helper is never used to launch the long-lived daemon.
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $Executable
    $info.UseShellExecute = $false
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($argument in $Arguments) { $info.ArgumentList.Add($argument) }
    $process = [Diagnostics.Process]::new()
    $process.StartInfo = $info
    try {
        $null = $process.Start()
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $process.WaitForExit()
        $text = Protect-NexusSource $stdout.GetAwaiter().GetResult().TrimEnd()
        $diagnostic = Protect-NexusSource $stderr.GetAwaiter().GetResult().TrimEnd()
        if ($process.ExitCode -ne 0) {
            throw "$([IO.Path]::GetFileName($Executable)) exited $($process.ExitCode): $diagnostic`n$text"
        }
        if ($diagnostic) { Write-Host $diagnostic }
        return $text
    } finally { $process.Dispose() }
}

function Get-NexusDesktopEntry([string]$DesktopConfigPath) {
    if (-not $DesktopConfigPath) { $DesktopConfigPath = Join-Path $env:APPDATA 'Claude\claude_desktop_config.json' }
    if (-not (Test-Path -LiteralPath $DesktopConfigPath)) { return $null }
    $servers = Get-NexusProperty (Read-NexusJson $DesktopConfigPath) 'mcpServers'
    return Get-NexusProperty $servers 'workflowy'
}

function Get-NexusLaunchSettings([string]$ApiKey, [string]$NexusConfig, [string]$DesktopConfigPath) {
    # Same API-key/config precedence as the original start script. Source is NOT
    # a launch setting: only the selected record chooses executable code.
    $desktop = $null
    try { $desktop = Get-NexusDesktopEntry $DesktopConfigPath }
    catch { Write-Host "Could not read Desktop settings ($($_.Exception.Message)); continuing without them." }
    $desktopEnv = Get-NexusProperty $desktop 'env'
    if (-not $ApiKey) { $ApiKey = $env:WORKFLOWY_API_KEY }
    if (-not $ApiKey) { $ApiKey = Get-NexusProperty $desktopEnv 'WORKFLOWY_API_KEY' }
    if (-not $NexusConfig) { $NexusConfig = $env:WORKFLOWY_NEXUS_CONFIG }
    if (-not $NexusConfig) { $NexusConfig = Get-NexusProperty $desktopEnv 'WORKFLOWY_NEXUS_CONFIG' }
    if (-not $ApiKey) {
        throw 'No Workflowy API key: pass -ApiKey, set WORKFLOWY_API_KEY, or keep it in the Desktop workflowy entry.'
    }
    return @{ WORKFLOWY_API_KEY = $ApiKey; WORKFLOWY_NEXUS_CONFIG = $NexusConfig }
}

function Get-NexusSelectedDeployment([string]$DeploymentRoot) {
    $root = Get-NexusDeploymentRoot $DeploymentRoot
    $path = Join-Path $root 'selected.json'
    if (-not (Test-Path -LiteralPath $path)) {
        throw "No selected NEXUS deployment at $path. Run Update-WorkflowyNexus.ps1 -Revision main (or a full commit SHA) once."
    }
    return Read-NexusJson $path
}

function Get-NexusGitSource([string]$Source, [string]$DesktopConfigPath) {
    if (-not $Source) { $Source = $env:WORKFLOWY_NEXUS_SOURCE }
    if (-not $Source) {
        $desktop = Get-NexusDesktopEntry $DesktopConfigPath
        $Source = Get-NexusProperty (Get-NexusProperty $desktop 'env') 'WORKFLOWY_NEXUS_SOURCE'
        if (-not $Source) {
            $arguments = @(Get-NexusProperty $desktop 'args' @())
            $index = [array]::IndexOf($arguments, '--from')
            if ($index -ge 0 -and $index + 1 -lt $arguments.Count) { $Source = $arguments[$index + 1] }
        }
    }
    if (-not $Source) { $Source = 'git+https://github.com/daniel347x/workflowy-nexus.git' }
    # The revision argument, not a stale @branch in an old host entry, decides.
    return ($Source -replace '^git\+', '' -replace '(\.git)@[^/#]+$', '$1')
}

function Resolve-NexusRevision([string]$Source, [string]$Revision) {
    if ($Revision -match '^[0-9a-fA-F]{40}$') { return $Revision.ToLowerInvariant() }
    if ($Revision -ne 'main') { throw 'Specify -Revision main or a full 40-hex commit SHA.' }
    # Exactly one remote main query. All subsequent install steps use this SHA.
    $remote = Invoke-NexusTool 'git' @('ls-remote', '--exit-code', $Source, 'refs/heads/main')
    if ($remote -notmatch '(?m)^([0-9a-f]{40})\s+refs/heads/main\s*$') {
        throw 'git ls-remote did not return one full main SHA.'
    }
    return $Matches[1]
}

function Get-NexusShimArguments($Entry) {
    $command = [string](Get-NexusProperty $Entry 'command' '')
    $arguments = @(Get-NexusProperty $Entry 'args' @())
    if (-not $command) { return $null }
    if ((Get-NexusProperty $Entry 'type' '') -in @('http', 'sse', 'remote')) { return $null }
    if ([IO.Path]::GetFileNameWithoutExtension($command) -in @('wsl', 'bash', 'sh')) { return $null }
    if ((Get-NexusProperty (Get-NexusProperty $Entry 'env') 'WORKFLOWY_MCP_TRANSPORT' '') -in @('http', 'stdio', 'streamable-http', 'streamable_http')) { return $null }
    for ($i = 0; $i -lt $arguments.Count; $i++) {
        if ($arguments[$i] -eq '--transport' -and $i + 1 -lt $arguments.Count -and $arguments[$i + 1] -ne 'shim') { return $null }
        if ($arguments[$i] -match '^--transport=(?!shim$)') { return $null }
    }
    $leaf = [IO.Path]::GetFileNameWithoutExtension($command)
    if ($leaf -in @('workflowy-mcp', 'workflowy-mcp-shim')) { return ,$arguments }
    for ($i = 0; $i -lt $arguments.Count; $i++) {
        if ($arguments[$i] -in @('workflowy-mcp', 'workflowy-mcp-shim') -or
            ($i -gt 0 -and $arguments[$i - 1] -eq '-m' -and $arguments[$i] -eq 'workflowy_mcp')) {
            if ($i + 1 -lt $arguments.Count) { return ,@($arguments[($i + 1)..($arguments.Count - 1)]) }
            return ,@()
        }
    }
    return $null
}

function Get-NexusShimConfigPaths([string]$DesktopConfigPath, [string[]]$ShimConfigPath) {
    if (-not $DesktopConfigPath) { $DesktopConfigPath = Join-Path $env:APPDATA 'Claude\claude_desktop_config.json' }
    $config = Get-NexusProperty (Get-NexusProperty (Get-NexusDesktopEntry $DesktopConfigPath) 'env') 'WORKFLOWY_NEXUS_CONFIG'
    $connectorCache = $null
    if ($config) {
        $parent = Split-Path -Parent $config
        if ($parent) { $connectorCache = Join-Path $parent 'mcp_servers_cache.json' }
    }
    # Explicit paths add to discovery; they do not accidentally omit Desktop.
    return @($DesktopConfigPath; (Join-Path $env:USERPROFILE '.claude.json');
        (Join-Path $env:USERPROFILE '.mcp.json'); $connectorCache; $ShimConfigPath) |
        Where-Object { $_ } | Select-Object -Unique
}

function Get-NexusShimConfigPlans($Deployment, [string[]]$Paths) {
    foreach ($path in $Paths) {
        if (-not (Test-Path -LiteralPath $path)) { continue }
        $original = [IO.File]::ReadAllText($path)
        $document = $original | ConvertFrom-Json
        $containers = @($document)
        $projects = Get-NexusProperty $document 'projects'
        if ($projects) { $containers += @($projects.PSObject.Properties | ForEach-Object { $_.Value }) }
        $changed = @()
        foreach ($container in $containers) {
            foreach ($key in @('mcpServers', 'servers')) {
                $servers = Get-NexusProperty $container $key
                if (-not $servers) { continue }
                foreach ($property in $servers.PSObject.Properties) {
                    $entry = $property.Value
                    $tail = Get-NexusShimArguments $entry
                    if ($null -eq $tail) { continue }
                    $oldArgs = @(Get-NexusProperty $entry 'args' @())
                    $index = [array]::IndexOf($oldArgs, '--from')
                    if ($index -ge 0 -and $index + 1 -lt $oldArgs.Count) {
                        # Keep private-source credentials where they already lived,
                        # so later explicit updates still work after removing uvx.
                        if (-not (Get-NexusProperty $entry 'env')) {
                            $entry | Add-Member -Force NoteProperty env ([pscustomobject]@{})
                        }
                        $entry.env | Add-Member -Force NoteProperty WORKFLOWY_NEXUS_SOURCE $oldArgs[$index + 1]
                    }
                    $entry | Add-Member -Force NoteProperty command $Deployment.shim_executable
                    $entry | Add-Member -Force NoteProperty args @($tail)
                    $changed += $property.Name
                }
            }
        }
        if ($changed.Count) {
            [pscustomobject]@{ path = [IO.Path]::GetFullPath($path); original = $original;
                text = ($document | ConvertTo-Json -Depth 100) + "`n"; entries = $changed }
        }
    }
}

function Select-NexusDeployment($Deployment, [string]$DeploymentRoot, [string[]]$ConfigPaths) {
    $root = Get-NexusDeploymentRoot $DeploymentRoot
    # Read/plan all sources before writing any. On an ordinary write failure,
    # restore changed configs; selection is published last, atomically.
    $plans = @(Get-NexusShimConfigPlans $Deployment $ConfigPaths)
    $written = @()
    try {
        foreach ($plan in $plans) {
            Write-NexusTextAtomically $plan.path $plan.text
            $written += $plan
        }
        $Deployment | Add-Member -Force NoteProperty selected_at ([DateTime]::UtcNow.ToString('o'))
        Write-NexusTextAtomically (Join-Path $root 'selected.json') (($Deployment | ConvertTo-Json -Depth 20) + "`n")
    } catch {
        $failure = $_
        foreach ($plan in $written) { Write-NexusTextAtomically $plan.path $plan.original }
        throw $failure
    }
    foreach ($plan in $plans) { Write-Host "Aligned shim source: $($plan.path) [$($plan.entries -join ', ')]" }
    return $Deployment
}

function Read-NexusPythonRuntime([string]$Directory) {
    $recordPath = Join-Path $Directory 'runtime.json'
    if (-not (Test-Path -LiteralPath $recordPath)) {
        throw "Python runtime at $Directory has no completed runtime.json; it was not changed."
    }
    $record = Read-NexusJson $recordPath
    return [pscustomobject]@{
        path = $Directory; interpreter = (Join-Path $Directory $record.interpreter_relative_path)
        version = $record.version; python_version = $record.python_version
    }
}

function Get-NexusPythonRuntime([string]$DeploymentRoot, [string]$Version, [string]$UvPath) {
    $store = Join-Path $DeploymentRoot 'python'
    $directory = Join-Path $store $Version
    # A published runtime is immutable, including while its image is running.
    # In particular do not ask uv to install/find/upgrade an existing version.
    if (Test-Path -LiteralPath $directory) { return Read-NexusPythonRuntime $directory }
    $staging = Join-Path $store ('.install-' + [Guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Force -Path $staging
    $previous = [Environment]::GetEnvironmentVariable('UV_PYTHON_INSTALL_DIR', 'Process')
    try {
        Set-NexusProcessEnvironment 'UV_PYTHON_INSTALL_DIR' $staging
        $null = Invoke-NexusTool $UvPath @('--no-config', 'python', 'install', '--no-bin', '--no-registry', '--compile-bytecode', '--install-dir', $staging, $Version)
        $python = (Invoke-NexusTool $UvPath @('--no-config', 'python', 'find', '--managed-python', '--no-python-downloads', $Version)).Trim()
        $probe = @'
import json, os, sys
print(json.dumps({"version": ".".join(map(str, sys.version_info[:3])), "python_version": sys.version, "home": os.path.realpath(sys.base_prefix), "executable": os.path.realpath(sys.executable)}))
'@
        $identity = (Invoke-NexusTool $python @('-I', '-B', '-c', $probe)) | ConvertFrom-Json
        $directory = Join-Path $store $identity.version
        if (-not (Test-Path -LiteralPath $directory)) {
            $record = [pscustomobject]@{
                schema_version = 1; version = $identity.version; python_version = $identity.python_version
                interpreter_relative_path = [IO.Path]::GetRelativePath($identity.home, $identity.executable)
            }
            Write-NexusTextAtomically (Join-Path $identity.home 'runtime.json') (($record | ConvertTo-Json) + "`n")
            # Move only the physical, relocatable Python installation, not uv's
            # version aliases/junctions whose targets name the staging directory.
            # The completion record lands in the SAME atomic directory rename.
            try { [IO.Directory]::Move($identity.home, $directory) }
            catch { if (-not (Test-Path -LiteralPath $directory)) { throw } }
        }
        return Read-NexusPythonRuntime $directory
    } finally {
        Set-NexusProcessEnvironment 'UV_PYTHON_INSTALL_DIR' $previous
        if (Test-Path -LiteralPath $staging) {
            # uv leaves version aliases behind. Remove reparse points LINK-ONLY,
            # even when their old staging target has moved and is now dangling.
            foreach ($item in Get-ChildItem -LiteralPath $staging -Force) {
                if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                    Remove-Item -LiteralPath $item.FullName -Force
                } else { Remove-Item -LiteralPath $item.FullName -Recurse -Force }
            }
            Remove-Item -LiteralPath $staging -Force
        }
    }
}

function Install-NexusDeployment([string]$DeploymentRoot, [string]$Revision, [string]$Source,
    [string]$PythonVersion, [string]$UvPath = 'uv',
    [string]$DesktopConfigPath, [string[]]$ShimConfigPath) {
    $root = Get-NexusDeploymentRoot $DeploymentRoot
    # Full-SHA rollback/reselection needs neither git, uv, nor network.
    if ($Revision -notmatch '^[0-9a-fA-F]{40}$' -and $Revision -ne 'main') {
        throw 'Specify -Revision main or a full 40-hex commit SHA.'
    }
    $gitSource = $null
    if ($Revision -eq 'main') {
        $gitSource = Get-NexusGitSource $Source $DesktopConfigPath
        $commit = Resolve-NexusRevision $gitSource $Revision
    } else { $commit = $Revision.ToLowerInvariant() }
    $directory = Join-Path $root "deploy\$commit"
    $manifestPath = Join-Path $directory 'deployment.json'
    if (Test-Path -LiteralPath $manifestPath) {
        $deployment = Read-NexusJson $manifestPath
    } else {
        if (-not $gitSource) { $gitSource = Get-NexusGitSource $Source $DesktopConfigPath }
        $null = New-Item -ItemType Directory -Force -Path $directory
        if (-not $PythonVersion) {
            $selection = Join-Path $root 'selected.json'
            if (Test-Path -LiteralPath $selection) {
                $selectedVersion = Get-NexusProperty (Read-NexusJson $selection) 'python_version' ''
                if ($selectedVersion -match '^(\d+\.\d+\.\d+)') { $PythonVersion = $Matches[1] }
            }
            if (-not $PythonVersion) { $PythonVersion = '3.13.7' }
        }
        $environment = Join-Path $directory 'venv'
        $interpreter = Join-Path $environment 'Scripts\python.exe'
        $saved = @{}
        $overrides = @{
            UV_CACHE_DIR = (Join-Path $root 'install-cache'); UV_TOOL_DIR = (Join-Path $root 'install-tools')
            UV_TOOL_BIN_DIR = (Join-Path $root 'install-bin'); UV_PYTHON_INSTALL_DIR = (Join-Path $root 'python')
            UV_PYTHON_BIN_DIR = (Join-Path $root 'install-bin'); UV_LINK_MODE = 'copy'
            TEMP = (Join-Path $root 'install-tmp'); TMP = (Join-Path $root 'install-tmp')
        }
        foreach ($name in $overrides.Keys) {
            $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            Set-NexusProcessEnvironment $name $overrides[$name]
        }
        try {
            $null = New-Item -ItemType Directory -Force -Path $overrides.TEMP
            Write-Host "Installing NEXUS $commit into $directory"
            # One owned base image per fixed Python version, shared by commits:
            # future updates keep the executable path and its existing Allow.
            $runtime = Get-NexusPythonRuntime $root $PythonVersion $UvPath
            $python = $runtime.interpreter
            $null = Invoke-NexusTool $UvPath @('--no-config', 'venv', '--no-project', '--allow-existing', '--python', $python, '--no-python-downloads', $environment)
            try {
                $null = Invoke-NexusTool $UvPath @('--no-config', 'pip', 'install', '--python', $interpreter, '--link-mode', 'copy', '--compile-bytecode', "git+$gitSource@$commit")
            } catch {
                throw "Could not install NEXUS $commit using pinned Python $($runtime.version). Python was not changed automatically; a different version requires an explicit -PythonVersion. $($_.Exception.Message)"
            }
            # Export the ENTIRE installed set, including transitives. This is an
            # installation receipt, never re-resolved on start or reselection.
            $freeze = Invoke-NexusTool $UvPath @('--no-config', 'pip', 'freeze', '--python', $interpreter)
            $freeze = $freeze -replace '(?<=://)[^/@\s]+@', ''
            $lock = Join-Path $directory 'requirements.lock'
            Write-NexusTextAtomically $lock ($freeze + "`n")
            $null = Invoke-NexusTool $interpreter @('-I', '-m', 'workflowy_mcp', '--help')
            $probe = @'
import json, sys
import fastmcp, httpx, uvicorn, tree_sitter, tree_sitter_language_pack
from workflowy_mcp.daemon_identity import installed_identity
print(json.dumps({"commit": installed_identity().commit, "python_version": sys.version, "base_prefix": sys.base_prefix}))
'@
            $identity = (Invoke-NexusTool $interpreter @('-I', '-c', $probe)) | ConvertFrom-Json
            if ($identity.commit -ne $commit) { throw "Installed identity $($identity.commit) differs from chosen $commit." }
            $deployment = [pscustomobject][ordered]@{
                schema_version = 1; commit = $commit; environment_path = $environment
                interpreter = $interpreter; shim_executable = (Join-Path $environment 'Scripts\workflowy-mcp-shim.exe')
                python_runtime_path = $identity.base_prefix; python_version = $identity.python_version
                requirements_lock = $lock; requirements_sha256 = (Get-FileHash -LiteralPath $lock -Algorithm SHA256).Hash.ToLowerInvariant()
                source = (Protect-NexusSource $gitSource); installed_at = [DateTime]::UtcNow.ToString('o')
                uv_version = (Invoke-NexusTool $UvPath @('--version')).Trim()
            }
            Write-NexusTextAtomically $manifestPath (($deployment | ConvertTo-Json -Depth 20) + "`n")
        } finally {
            foreach ($name in $saved.Keys) { Set-NexusProcessEnvironment $name $saved[$name] }
        }
    }
    $paths = @(Get-NexusShimConfigPaths $DesktopConfigPath $ShimConfigPath)
    return Select-NexusDeployment $deployment $root $paths
}

function Test-NexusListener([string]$DialHost, [int]$Port) {
    $client = [Net.Sockets.TcpClient]::new()
    try { $client.Connect($DialHost, $Port); return $true }
    catch [Net.Sockets.SocketException] { return $false }
    finally { $client.Dispose() }
}

function Read-NexusFirewallEvidence([int]$Port) {
    # Isolate potentially slow CIM/NetSecurity reads. Eight seconds bounds only
    # this optional observation, never daemon startup/work or its result.
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = Join-Path $PSHOME 'pwsh.exe'
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($argument in @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File',
            (Join-Path $PSScriptRoot 'Read-WorkflowyNexusFirewall.ps1'), '-Port', [string]$Port)) {
        $info.ArgumentList.Add($argument)
    }
    $reader = [Diagnostics.Process]::new()
    $reader.StartInfo = $info
    try {
        $null = $reader.Start()
        $stdout = $reader.StandardOutput.ReadToEndAsync()
        $stderr = $reader.StandardError.ReadToEndAsync()
        if (-not $reader.WaitForExit(8000)) {
            # Only the exact owned read-only child, never the daemon or broker.
            try { $reader.Kill() } catch { }
            return [pscustomobject]@{ state = 'unknown' }
        }
        if ($reader.ExitCode -ne 0) { return [pscustomobject]@{ state = 'unknown' } }
        return ($stdout.GetAwaiter().GetResult() | ConvertFrom-Json)
    } catch { return [pscustomobject]@{ state = 'unknown' } }
    finally { $reader.Dispose() }
}

function Write-NexusWslAccessNotice([int]$Port) {
    try {
        $evidence = Read-NexusFirewallEvidence $Port
        if ($evidence.state -in @('allowed', 'loopback')) { return }
        $line = if ($evidence.state -eq 'blocked') {
            "NEXUS: Windows Firewall may be blocking WSL agents; on the Windows desktop, click Allow on Python's network prompt."
        } else {
            "NEXUS: WSL access is unknown (no standing Allow or firewall evidence unavailable); check the Windows desktop for Python's network prompt and click Allow."
        }
    } catch {
        $line = "NEXUS: WSL access is unknown (firewall evidence unavailable); check the Windows desktop for Python's network prompt and click Allow."
    }
    # Host output reaches the existing detached stdout log; success-pipeline
    # output would be swallowed by the start entry point's $null assignment.
    Write-Host $line
}

function Start-NexusSelectedDeployment([string]$DeploymentRoot, [string]$ApiKey,
    [string]$NexusConfig, [string]$DesktopConfigPath, [switch]$DryRun) {
    $deployment = Get-NexusSelectedDeployment $DeploymentRoot
    $settings = Get-NexusLaunchSettings $ApiKey $NexusConfig $DesktopConfigPath
    $port = 8766
    if ($env:WORKFLOWY_MCP_HTTP_PORT) { $port = [int]$env:WORKFLOWY_MCP_HTTP_PORT }
    $dialHost = $env:WORKFLOWY_MCP_HTTP_DIAL_HOST
    if (-not $dialHost) { $dialHost = '127.0.0.1' }
    Write-Host "Selected NEXUS: $($deployment.commit)"
    Write-Host "Interpreter: $($deployment.interpreter)"
    if ($DryRun) { Write-Host '(dry run: nothing started)'; return $deployment }
    if (Test-NexusListener $dialHost $port) {
        Write-Host "A listener already answers on ${dialHost}:$port. Nothing started; no version change requested."
        Write-NexusWslAccessNotice $port
        return $deployment
    }
    $saved = @{}
    try {
        foreach ($name in $settings.Keys) {
            $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            Set-NexusProcessEnvironment $name $settings[$name]
        }
        # New console, never inherited/piped stdout from a WSL caller. -I also
        # keeps PYTHONPATH, user site and the caller's cwd out of this deployment.
        $child = Start-Process -FilePath $deployment.interpreter -ArgumentList @('-I', '-m', 'workflowy_mcp', '--transport', 'http') -WorkingDirectory $deployment.environment_path -PassThru
    } finally {
        foreach ($name in $saved.Keys) { Set-NexusProcessEnvironment $name $saved[$name] }
    }
    # No new launch deadline or drain policy. A failed child is a clear error;
    # accepted startup work may take as long as it needs.
    while (-not (Test-NexusListener $dialHost $port)) {
        $child.Refresh()
        if ($child.HasExited) { throw "NEXUS $($deployment.commit) exited $($child.ExitCode) before listening on ${dialHost}:$port." }
        Start-Sleep -Milliseconds 250
    }
    Write-Host "NEXUS listener ready on ${dialHost}:$port (started pid $($child.Id))."
    Write-NexusWslAccessNotice $port
    return $deployment
}

Export-ModuleMember -Function Get-NexusSelectedDeployment, Install-NexusDeployment, Start-NexusSelectedDeployment
