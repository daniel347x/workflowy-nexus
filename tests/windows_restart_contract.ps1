. (Join-Path $PSScriptRoot 'windows_contract_setup.ps1')
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\scripts\Restart-WorkflowyNexusDaemon.ps1')

$base = $env:NEXUS_RESTART_TEST_SCRATCH
if (-not $base) { $base = [IO.Path]::GetTempPath() }
$scratch = Join-Path $base ('nexus-restart-contract-' + [Guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Force -Path $scratch
$savedEnv = @{}
foreach ($key in @('WORKFLOWY_MCP_HTTP_PORT', 'WORKFLOWY_MCP_HTTP_DIAL_HOST', 'WORKFLOWY_MCP_HTTP_PATH',
        'WORKFLOWY_BROKER_TOKEN', 'WORKFLOWY_BROKER_TOKEN_FILE', 'LOCALAPPDATA', 'XDG_CONFIG_HOME',
        'APPDATA', 'USERPROFILE', 'WORKFLOWY_NEXUS_DEPLOYMENT_ROOT', 'WORKFLOWY_API_KEY', 'WORKFLOWY_NEXUS_CONFIG',
        'TEMP', 'TMP')) {
    $savedEnv[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
    [Environment]::SetEnvironmentVariable($key, $null, 'Process')
}
$env:LOCALAPPDATA = $scratch
$env:APPDATA = $scratch
$env:USERPROFILE = $scratch
$env:TEMP = $scratch
$env:TMP = $scratch
$env:WORKFLOWY_MCP_HTTP_DIAL_HOST = '127.0.0.1'
$env:WORKFLOWY_MCP_HTTP_PATH = '/mcp'
$env:WORKFLOWY_MCP_HTTP_PORT = '18797'

function Assert($Condition, [string]$Message) { if (-not $Condition) { throw $Message } }

function Assert-Throws {
    param([scriptblock]$Action, [string]$Pattern, [string]$Label)
    $failed = $false
    $message = ''
    try { & $Action } catch { $failed = $true; $message = $_.Exception.Message }
    if (-not $failed) { throw "$label did not fail" }
    if ($message -notmatch $Pattern) { throw "$label produced an unexpected message: $message" }
}

function Get-FreePort {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $port = ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port
    $listener.Stop()
    return $port
}

# ---------------------------------------------------------------------------
# The real HTTP layer: status/body parsing, bearer and POST body on the wire.
# ---------------------------------------------------------------------------
function Invoke-TestHttpServer {
    param([string]$StatusLine, [string]$Body, [string]$RequestFile)
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $port = ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port
    $job = Start-ThreadJob -ArgumentList $listener, $StatusLine, $Body, $RequestFile -ScriptBlock {
        param($listener, $statusLine, $body, $requestFile)
        try {
            $client = $listener.AcceptTcpClient()
            try {
                $stream = $client.GetStream()
                $stream.ReadTimeout = 5000
                $bytes = [System.Collections.Generic.List[byte]]::new()
                $contentLength = 0
                $headerEnd = -1
                while ($true) {
                    $chunk = New-Object byte[] 4096
                    $read = $stream.Read($chunk, 0, $chunk.Length)
                    if ($read -le 0) { break }
                    for ($i = 0; $i -lt $read; $i++) { $bytes.Add($chunk[$i]) }
                    $text = [Text.Encoding]::UTF8.GetString($bytes.ToArray())
                    if ($headerEnd -lt 0) {
                        $index = $text.IndexOf("`r`n`r`n")
                        if ($index -ge 0) {
                            $headerEnd = $index + 4
                            if ($text -match '(?im)^Content-Length:\s*(\d+)') { $contentLength = [int]$Matches[1] }
                        }
                    }
                    if ($headerEnd -ge 0 -and $bytes.Count -ge $headerEnd + $contentLength) { break }
                }
                [IO.File]::WriteAllText($requestFile, [Text.Encoding]::UTF8.GetString($bytes.ToArray()))
                $payload = [Text.Encoding]::UTF8.GetBytes($body)
                $head = "HTTP/1.1 $statusLine`r`nContent-Type: application/json`r`nContent-Length: $($payload.Length)`r`nConnection: close`r`n`r`n"
                $headerBytes = [Text.Encoding]::ASCII.GetBytes($head)
                $stream.Write($headerBytes, 0, $headerBytes.Length)
                $stream.Write($payload, 0, $payload.Length)
                $stream.Flush()
            } finally { $client.Close() }
        } finally { $listener.Stop() }
    }
    return @{ Port = $port; Job = $job; Listener = $listener }
}

function Wait-TestServer($Server) {
    $null = Wait-Job -Job $Server.Job -Timeout 15
    $null = Receive-Job -Job $Server.Job
    Remove-Job -Job $Server.Job -Force -ErrorAction SilentlyContinue
}

try {
    # --- endpoint environment (defaults and overrides; no network) -----------
    $endpoint = Get-NexusRestartEndpoint
    $env:WORKFLOWY_MCP_HTTP_PORT = $null
    $env:WORKFLOWY_MCP_HTTP_DIAL_HOST = $null
    $env:WORKFLOWY_MCP_HTTP_PATH = $null
    $endpoint = Get-NexusRestartEndpoint
    Assert ($endpoint.DrainUrl -eq 'http://127.0.0.1:8766/mcp/_nexus/drain') "default drain URL wrong: $($endpoint.DrainUrl)"
    $env:WORKFLOWY_MCP_HTTP_PORT = '19001'
    $env:WORKFLOWY_MCP_HTTP_DIAL_HOST = 'localhost'
    $env:WORKFLOWY_MCP_HTTP_PATH = 'custom/'
    $endpoint = Get-NexusRestartEndpoint
    Assert ($endpoint.DrainUrl -eq 'http://localhost:19001/custom/_nexus/drain') "override drain URL wrong: $($endpoint.DrainUrl)"
    $env:WORKFLOWY_MCP_HTTP_DIAL_HOST = '::1'
    $endpoint = Get-NexusRestartEndpoint
    Assert ($endpoint.DrainUrl -eq 'http://[::1]:19001/custom/_nexus/drain') "IPv6 drain URL wrong: $($endpoint.DrainUrl)"
    $env:WORKFLOWY_MCP_HTTP_PORT = '18797'
    $env:WORKFLOWY_MCP_HTTP_DIAL_HOST = '127.0.0.1'
    $env:WORKFLOWY_MCP_HTTP_PATH = '/mcp'

    # --- bearer resolution: env, explicit file, per-user default, never create
    $env:WORKFLOWY_BROKER_TOKEN = ' env-token '
    Assert ((Get-NexusBrokerToken) -eq 'env-token') 'environment bearer not trimmed/used'
    $env:WORKFLOWY_BROKER_TOKEN = $null
    $defaultToken = Get-NexusBrokerTokenPath
    Assert ($defaultToken -eq (Join-Path $scratch 'workflowy-mcp\broker_token')) "default token path wrong: $defaultToken"
    $null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent $defaultToken)
    [IO.File]::WriteAllText($defaultToken, "file-token`n")
    Assert ((Get-NexusBrokerToken) -eq 'file-token') 'token file not read'
    $explicit = Join-Path $scratch 'explicit-token'
    [IO.File]::WriteAllText($explicit, 'explicit-token')
    $env:WORKFLOWY_BROKER_TOKEN_FILE = $explicit
    Assert ((Get-NexusBrokerToken) -eq 'explicit-token') 'explicit token file not preferred'
    $env:WORKFLOWY_BROKER_TOKEN_FILE = $null
    Remove-Item -LiteralPath $defaultToken -Force
    Assert ($null -eq (Get-NexusBrokerToken)) 'absent bearer did not resolve to null'
    Assert (-not (Test-Path -LiteralPath $defaultToken)) 'a missing token file was created'
    $env:WORKFLOWY_BROKER_TOKEN = 'test-token'

    # --- real HTTP client: 200/409/401 bodies and POST wire content ----------
    $requestFile = Join-Path $scratch 'request-200.txt'
    $server = Invoke-TestHttpServer -StatusLine '200 OK' -RequestFile $requestFile `
        -Body '{"status":"not_required","phase":"running","instance_id":"i-1","pid":123,"daemon":{"commit":"abc"}}'
    $result = Invoke-NexusControlRequest -Method GET -Url "http://127.0.0.1:$($server.Port)/x" -Token 'test-token' -TimeoutSec 5
    Assert ($result.StatusCode -eq 200 -and $null -eq $result.Error) "200 not returned: $($result.Error)"
    Assert ($result.Body.instance_id -eq 'i-1' -and $result.Body.pid -eq 123) '200 body not parsed'
    Wait-TestServer $server
    $request = [IO.File]::ReadAllText($requestFile)
    Assert ($request -match '(?im)^Authorization:\s*Bearer test-token') 'bearer header not sent'
    Assert ($request -match '(?im)^GET\s') 'GET method not sent'

    $requestFile = Join-Path $scratch 'request-post.txt'
    $server = Invoke-TestHttpServer -StatusLine '202 Accepted' -RequestFile $requestFile `
        -Body '{"status":"restarting","phase":"draining","instance_id":"i-1","pid":123,"accepted":true}'
    $postBody = [ordered]@{ protocol = 1; expected_instance_id = 'i-1'; drain_timeout_s = 120 }
    $result = Invoke-NexusControlRequest -Method POST -Url "http://127.0.0.1:$($server.Port)/x" -Token 'test-token' -Body $postBody -TimeoutSec 5
    Assert ($result.StatusCode -eq 202 -and $result.Body.accepted -eq $true) '202 body not parsed'
    Wait-TestServer $server
    $request = [IO.File]::ReadAllText($requestFile)
    Assert ($request -match '(?im)^POST\s') 'POST method not sent'
    Assert ($request -match '(?im)^Content-Type:\s*application/json') 'POST content type wrong'
    Assert ($request -match '\{"protocol":1,"expected_instance_id":"i-1","drain_timeout_s":120\}') "POST body wrong: $request"

    $requestFile = Join-Path $scratch 'request-409.txt'
    $server = Invoke-TestHttpServer -StatusLine '409 Conflict' -RequestFile $requestFile `
        -Body '{"status":"daemon_changed","daemon":{"instance_id":"other","pid":999}}'
    $result = Invoke-NexusControlRequest -Method GET -Url "http://127.0.0.1:$($server.Port)/x" -Token 'test-token' -TimeoutSec 5
    Assert ($result.StatusCode -eq 409 -and $result.Body.status -eq 'daemon_changed') '409 body not parsed'
    Wait-TestServer $server

    $requestFile = Join-Path $scratch 'request-401.txt'
    $server = Invoke-TestHttpServer -StatusLine '401 Unauthorized' -RequestFile $requestFile -Body '{"status":"unauthorized"}'
    $result = Invoke-NexusControlRequest -Method GET -Url "http://127.0.0.1:$($server.Port)/x" -Token $null -TimeoutSec 5
    Assert ($result.StatusCode -eq 401) '401 not returned'
    Wait-TestServer $server

    $darkPort = Get-FreePort
    $result = Invoke-NexusControlRequest -Method GET -Url "http://127.0.0.1:$darkPort/x" -Token 'test-token' -TimeoutSec 2
    Assert ($null -ne $result.Error -and $null -eq $result.StatusCode) 'closed port was not a connection error'

    # --- P1 read entry point is the commit authority -------------------------
    $deploymentRoot = Join-Path $scratch 'real-deployment'
    $null = New-Item -ItemType Directory -Force -Path $deploymentRoot
    $realCommit = 'e7615123aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    $record = [ordered]@{
        schema_version = 1; commit = $realCommit
        environment_path = (Join-Path $deploymentRoot "deploy\$realCommit\venv")
        interpreter = (Join-Path $deploymentRoot "deploy\$realCommit\venv\Scripts\python.exe")
        shim_executable = (Join-Path $deploymentRoot "deploy\$realCommit\venv\Scripts\workflowy-mcp-shim.exe")
        python_runtime_path = (Join-Path $deploymentRoot "deploy\$realCommit\python")
        python_version = '3.13.7'
        requirements_lock = (Join-Path $deploymentRoot "deploy\$realCommit\requirements.lock")
        requirements_sha256 = 'frozen'
    }
    [IO.File]::WriteAllText((Join-Path $deploymentRoot 'selected.json'), (($record | ConvertTo-Json -Depth 10) + "`n"))
    Assert ((Get-NexusSelectedCommit -DeploymentRoot $deploymentRoot) -eq $realCommit) 'selected commit not read through P1'
    Assert-Throws { Get-NexusSelectedCommit -DeploymentRoot (Join-Path $scratch 'no-selection') 2>$null } 'exited 1' 'missing selection'

    # --- real Git object disambiguation (offline, local scratch repository) --
    $git = Get-Command git -ErrorAction SilentlyContinue
    Assert ($null -ne $git) 'git is required for the revision-resolution contract'
    $resolveRepo = Join-Path $scratch 'resolve-repo'
    $null = New-Item -ItemType Directory -Force -Path $resolveRepo
    $null = & git -C $resolveRepo init -q 2>&1
    $null = & git -C $resolveRepo config user.email 'restart-contract@example.invalid' 2>&1
    $null = & git -C $resolveRepo config user.name 'Restart Contract' 2>&1
    $null = & git -C $resolveRepo commit -q --allow-empty -m 'base' 2>&1
    $null = & git -C $resolveRepo branch -M main 2>&1
    $baseFull = (& git -C $resolveRepo rev-parse HEAD).Trim()
    Assert ((Resolve-NexusRestartCommit -Revision $baseFull -Source 'https://example.invalid/repo.git') -eq $baseFull) 'a full SHA resolution touched the network'
    Assert ((Resolve-NexusRestartCommit -Revision 'main' -Source $resolveRepo) -eq $baseFull) 'main was not resolved through the local source'
    Assert ((Resolve-NexusRestartCommit -Revision $baseFull.Substring(0, 8) -Source $resolveRepo) -eq $baseFull) 'a unique short hash was not resolved to its full SHA'
    Assert ((Resolve-NexusRestartCommit -Revision $baseFull.Substring(0, 1).ToUpperInvariant() -Source $resolveRepo) -eq $baseFull) 'a unique shorter prefix was given an unnecessary minimum or case restriction'
    Assert-Throws { Resolve-NexusRestartCommit -Revision 'deadbeefdead' -Source $resolveRepo } 'No commit matches' 'unknown short hash'
    # A four-hex prefix collision is certain enough within the cap; the test
    # proves Git's object database (not installed candidates) names the
    # ambiguity.
    $prefixes = @{}
    $ambiguousPrefix = $null
    $ambiguousPair = $null
    for ($i = 0; $i -lt 1500; $i++) {
        $null = & git -C $resolveRepo commit -q --allow-empty -m "probe-$i" 2>&1
        $probeSha = (& git -C $resolveRepo rev-parse HEAD).Trim()
        $probePrefix = $probeSha.Substring(0, 4)
        if ($prefixes.ContainsKey($probePrefix)) {
            $ambiguousPrefix = $probePrefix
            $ambiguousPair = @($prefixes[$probePrefix], $probeSha)
            break
        }
        $prefixes[$probePrefix] = $probeSha
    }
    Assert ($null -ne $ambiguousPrefix) 'could not build an ambiguous commit prefix'
    $ambiguousMessage = ''
    try { $null = Resolve-NexusRestartCommit -Revision $ambiguousPrefix -Source $resolveRepo }
    catch { $ambiguousMessage = $_.Exception.Message }
    Assert ($ambiguousMessage -match 'ambiguous') "an ambiguous prefix was not refused: $ambiguousMessage"
    Assert ($ambiguousMessage -match [regex]::Escape($ambiguousPair[0]) -and
        $ambiguousMessage -match [regex]::Escape($ambiguousPair[1])) 'the ambiguous candidates were not both named'

    # --- real offline reselection of an installed deployment -----------------
    $selectionRoot = Join-Path $scratch 'selection-root'
    $selectionCommit = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    $selectionDir = Join-Path $selectionRoot "deploy\$selectionCommit"
    $null = New-Item -ItemType Directory -Force -Path $selectionDir
    $selectionRecord = [ordered]@{
        schema_version = 1; commit = $selectionCommit
        environment_path = (Join-Path $selectionDir 'venv'); interpreter = (Join-Path $selectionDir 'venv\python.exe')
        shim_target = (Join-Path $selectionDir 'shim.exe'); source = 'test'; installed_at = '2026-01-01T00:00:00Z'
    }
    Set-Content -LiteralPath (Join-Path $selectionDir 'deployment.json') -Value (($selectionRecord | ConvertTo-Json -Depth 10) + "`n")
    Select-NexusRestartVersion -Commit $selectionCommit -DeploymentRoot $selectionRoot -DesktopConfigPath (Join-Path $scratch 'no-desktop.json')
    $written = [IO.File]::ReadAllText((Join-Path $selectionRoot 'selected.json')) | ConvertFrom-Json
    Assert ($written.commit -eq $selectionCommit) 'offline reselection wrote a different commit'
    Assert-Throws {
        Select-NexusRestartVersion -Commit 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' -DeploymentRoot $selectionRoot `
            -DesktopConfigPath (Join-Path $scratch 'no-desktop.json')
    } 'no installed deployment' 'missing installed commit'

    # -----------------------------------------------------------------------
    # Orchestration: scripted control responses, one mocked process handle,
    # mocked P1 start/read steps. The real script logic is exercised.
    # -----------------------------------------------------------------------
    $script:httpCalls = [System.Collections.Generic.List[object]]::new()
    $script:httpResponses = [System.Collections.Generic.Queue[object]]::new()
    $script:startCalls = [System.Collections.Generic.List[object]]::new()
    $script:updateCalls = [System.Collections.Generic.List[object]]::new()
    $script:resolveCalls = [System.Collections.Generic.List[object]]::new()
    $script:selectCalls = [System.Collections.Generic.List[object]]::new()
    $script:startExit = 0
    $script:updateExit = 0
    $script:resolveCommit = $null
    $script:resolveError = $null
    $script:selectionReadError = $null
    $script:selectionError = $null
    $script:updateSelectedCommit = $null
    $script:startSelectedCommit = $null
    $script:selectedCommit = 'e7615123aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    $script:process = $null
    $script:waitCalls = 0
    $script:exitAfterWaitCalls = 1
    $script:events = [System.Collections.Generic.List[string]]::new()

    function Invoke-NexusControlRequest {
        param([string]$Method, [string]$Url, [string]$Token, $Body, [int]$TimeoutSec)
        $script:httpCalls.Add([pscustomobject]@{ Method = $Method; Url = $Url; Token = $Token; Body = $Body; TimeoutSec = $TimeoutSec })
        $script:events.Add("http:$Method")
        if ($script:httpResponses.Count -eq 0) { throw "test has no scripted response for $Method $Url" }
        return $script:httpResponses.Dequeue()
    }
    function Invoke-NexusStartStep {
        param([string]$DeploymentRoot, [string]$ApiKey, [string]$NexusConfig, [string]$DesktopConfigPath)
        $script:startCalls.Add([pscustomobject]@{
                DeploymentRoot = $DeploymentRoot; ApiKey = $ApiKey
                NexusConfig = $NexusConfig; DesktopConfigPath = $DesktopConfigPath })
        $script:events.Add('start')
        if ($script:startSelectedCommit) { $script:selectedCommit = $script:startSelectedCommit }
        return $script:startExit
    }
    function Resolve-NexusRestartCommit {
        param([string]$Revision, [string]$DesktopConfigPath, [string]$Source)
        $script:resolveCalls.Add([pscustomobject]@{
                Revision = $Revision; DesktopConfigPath = $DesktopConfigPath; Source = $Source })
        $script:events.Add('resolve')
        if ($script:resolveError) { throw $script:resolveError }
        if ($Revision -match '^[0-9a-fA-F]{40}$') { return $Revision.ToLowerInvariant() }
        if ($script:resolveCommit) { return $script:resolveCommit }
        return $script:selectedCommit
    }
    function Select-NexusRestartVersion {
        param([string]$Commit, [string]$DeploymentRoot, [string]$DesktopConfigPath)
        $script:selectCalls.Add([pscustomobject]@{
                Commit = $Commit; DeploymentRoot = $DeploymentRoot; DesktopConfigPath = $DesktopConfigPath })
        $script:events.Add('select')
        if ($script:selectionError) { throw $script:selectionError }
        $script:selectedCommit = $Commit
    }
    function Invoke-NexusUpdateStep {
        param([string]$Revision, [string]$DeploymentRoot, [string]$DesktopConfigPath)
        $script:updateCalls.Add([pscustomobject]@{
                Revision = $Revision; DeploymentRoot = $DeploymentRoot
                DesktopConfigPath = $DesktopConfigPath })
        $script:events.Add('update')
        # P1 selects the commit it installed; default and pinned forms then read
        # it back and freeze it before the drain.
        $script:selectedCommit = if ($script:updateSelectedCommit) { $script:updateSelectedCommit } else { $Revision }
        return $script:updateExit
    }
    function Get-NexusSelectedCommit {
        param([string]$DeploymentRoot)
        $script:events.Add('selected')
        if ($script:selectionReadError) { throw $script:selectionReadError }
        return $script:selectedCommit
    }
    function Get-Process {
        param([int]$Id)
        $script:events.Add('handle')
        if ($script:processError) {
            Write-Error -Message $script:processError -ErrorId 'AccessDenied,Microsoft.PowerShell.Commands.GetProcessCommand' -ErrorAction Stop
        }
        if ($null -eq $script:process) {
            Write-Error -Message "Cannot find a process with the process identifier $Id." -ErrorId 'NoProcessFoundForGivenId,Microsoft.PowerShell.Commands.GetProcessCommand' -ErrorAction Stop
        }
        return $script:process
    }
    function Start-Sleep { param([int]$Milliseconds) }

    function Add-HttpResponse($StatusCode, $Body) {
        $script:httpResponses.Enqueue([pscustomobject]@{ StatusCode = $StatusCode; Body = $Body; Error = $null })
    }
    function Add-HttpFailure([string]$Message) {
        $script:httpResponses.Enqueue([pscustomobject]@{ StatusCode = $null; Body = $null; Error = $Message })
    }
    function New-Snapshot {
        param([string]$Instance, $DaemonPid, [string]$Phase = 'running', [string]$Status = 'not_required', [string]$Commit = 'old-commit')
        return [pscustomobject]@{
            status = $Status; phase = $Phase; instance_id = $Instance; pid = $DaemonPid
            active_work = 0; active_background = 0; retry_after = 30
            daemon = [pscustomobject]@{ commit = $Commit; package_version = '1.0.0' }
        }
    }
    function New-TestProcess {
        param([int]$Id = 4242, [int]$ExitAfter = 1)
        $script:waitCalls = 0
        $script:exitAfterWaitCalls = $ExitAfter
        $process = [pscustomobject]@{ Id = $Id }
        $process | Add-Member ScriptProperty Handle { $script:events.Add('handle-open'); return 7 }
        # The unbounded OS wait: WaitForExitAsync (no cancellation) returns a
        # task the progress loop slices; the no-argument WaitForExit is the
        # final blocking wait. Both are recorded so a regression to a
        # WaitForExit(1000)-only loop fails the contract.
        $process | Add-Member ScriptMethod WaitForExitAsync {
            $script:events.Add('wait-async')
            $task = [pscustomobject]@{}
            $task | Add-Member ScriptMethod Wait {
                param([int]$Milliseconds)
                $script:waitCalls += 1
                return ($script:waitCalls -ge $script:exitAfterWaitCalls)
            }
            return $task
        }
        $process | Add-Member ScriptMethod WaitForExit {
            param([int]$Milliseconds)
            if ($Milliseconds -gt 0) {
                $script:events.Add('wait-timeout')
                $script:waitCalls += 1
                return ($script:waitCalls -ge $script:exitAfterWaitCalls)
            }
            $script:events.Add('wait-final')
            return
        }
        return $process
    }
    function Reset-Scenario {
        $script:httpCalls.Clear()
        $script:httpResponses.Clear()
        $script:startCalls.Clear()
        $script:updateCalls.Clear()
        $script:resolveCalls.Clear()
        $script:selectCalls.Clear()
        $script:events.Clear()
        $script:startExit = 0
        $script:updateExit = 0
        $script:resolveCommit = $null
        $script:resolveError = $null
        $script:selectionReadError = $null
        $script:selectionError = $null
        $script:updateSelectedCommit = $null
        $script:startSelectedCommit = $null
        $script:process = $null
        $script:processError = $null
        $script:waitCalls = 0
        $script:exitAfterWaitCalls = 1
        $script:selectedCommit = 'e7615123aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        $env:WORKFLOWY_BROKER_TOKEN = 'test-token'
    }

    # 1. No daemon answering: go straight to start; a successor at the selected
    #    commit under a new instance is success.
    Reset-Scenario
    Add-HttpFailure 'No connection could be made because the target machine actively refused it.'
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-1' -DaemonPid 777 -Commit $script:selectedCommit)
    Invoke-NexusRestart
    Assert ($script:startCalls.Count -eq 1) 'no-daemon path did not start exactly once'
    Assert ($script:httpCalls.Count -eq 2) "no-daemon path made $($script:httpCalls.Count) control calls"
    Assert ($script:httpCalls[0].Method -eq 'GET' -and $script:httpCalls[1].Method -eq 'GET') 'no-daemon path sent a POST'
    Assert ([string]::IsNullOrEmpty($script:startCalls[0].DeploymentRoot)) 'start arguments not passed through'

    # 2. Full drain: OS handle before POST, drain_timeout_s carried, progress
    #    GET while waiting, start only after exit, new instance verified.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Commit 'old-commit')
    $script:process = New-TestProcess -Id 4242 -ExitAfter 2
    Add-HttpResponse 202 ([pscustomobject]@{
            status = 'restarting'; phase = 'draining'; restart_id = 'R1'; instance_id = 'old-1'; pid = 4242
            accepted = $true; retry_after = 30; daemon = [pscustomobject]@{ commit = 'old-commit' } })
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Phase 'draining' -Status 'restarting')
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-2' -DaemonPid 888 -Commit $script:selectedCommit)
    $progress = & { Invoke-NexusRestart -DrainTimeoutSeconds 120 } 6>&1
    Assert ($script:startCalls.Count -eq 1) 'drain path did not start'
    Assert ($script:httpCalls.Count -eq 4) "drain path made $($script:httpCalls.Count) control calls"
    Assert ($script:httpCalls[1].Method -eq 'POST') 'drain path did not POST'
    Assert ($script:httpCalls[1].Body['protocol'] -eq 1) 'POST protocol not 1'
    Assert ($script:httpCalls[1].Body['expected_instance_id'] -eq 'old-1') 'POST expected_instance_id wrong'
    Assert ($script:httpCalls[1].Body['drain_timeout_s'] -eq 120) 'POST drain_timeout_s not carried'
    Assert ($script:httpCalls[1].Url -eq 'http://127.0.0.1:18797/mcp/_nexus/drain') 'POST URL wrong'
    $handleIndex = $script:events.IndexOf('handle-open')
    $postIndex = $script:events.IndexOf('http:POST')
    Assert ($handleIndex -ge 0 -and $postIndex -gt $handleIndex) 'OS handle was not opened before the POST'
    $startIndex = $script:events.IndexOf('start')
    Assert ($startIndex -gt $script:events.IndexOf('http:POST')) 'start ran before the drain request'
    Assert ($startIndex -gt $script:events.IndexOf('wait-async')) 'start ran before the OS wait'
    $text = ($progress | ForEach-Object { [string]$_ }) -join "`n"
    Assert ($text -match 'drain: phase=draining') "no drain progress printed: $text"
    Assert ($text -match 'Drain accepted \(restart_id=R1\)') 'accepted drain not printed'
    Assert ($script:events -contains 'wait-async') 'the OS handle was not waited on through the unbounded async wait'
    Assert ($script:events -contains 'wait-final') 'the no-argument WaitForExit was not called'

    # 2b. A selected daemon that does not serve the drain route is reported
    #     before anything is drained or started.
    Reset-Scenario
    Add-HttpResponse 404 ([pscustomobject]@{ status = 'not_found' })
    Assert-Throws { Invoke-NexusRestart } 'answered HTTP 404' 'drain route missing'
    Assert ($script:httpCalls.Count -eq 1 -and $script:startCalls.Count -eq 0) 'missing drain route proceeded'

    # 2c. A deliberate rollback successor can predate /drain. The old process
    # still drains/exits normally; verify the successor on its read-only N06
    # snapshot, never by accepting a port or sending a legacy restart POST.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-p4' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-p4'; accepted = $true })
    Add-HttpResponse 404 ([pscustomobject]@{ status = 'not_found' })
    Add-HttpResponse 200 (New-Snapshot -Instance 'legacy-successor' -DaemonPid $null -Commit $script:selectedCommit)
    Invoke-NexusRestart
    Assert ($script:httpCalls.Count -eq 4 -and $script:httpCalls[3].Url -eq 'http://127.0.0.1:18797/mcp/_nexus/restart') 'legacy successor snapshot was not read'
    Assert ($script:httpCalls[3].Method -eq 'GET') 'legacy verification dispatched a restart'
    Assert ($script:startCalls.Count -eq 1 -and $script:events.IndexOf('start') -gt $script:events.IndexOf('wait-final')) 'rollback bypassed process exit'

    Reset-Scenario
    Add-HttpFailure 'old process already gone'
    Add-HttpResponse 404 ([pscustomobject]@{ status = 'not_found' })
    Add-HttpResponse 200 (New-Snapshot -Instance 'wrong-legacy' -DaemonPid $null -Commit 'wrong-target')
    Assert-Throws { Invoke-NexusRestart } 'not the target commit' 'legacy successor wrong commit'

    # 2d. TCP can answer while the completed-drain refresh is still starting.
    # Wait for running instead of sending a drain N06 cannot yet accept.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'starting-old' -DaemonPid 4242 -Phase 'starting')
    Add-HttpResponse 200 (New-Snapshot -Instance 'starting-old' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'starting-old'; accepted = $true })
    Add-HttpResponse 200 (New-Snapshot -Instance 'ready-successor' -DaemonPid 888 -Commit $script:selectedCommit)
    Invoke-NexusRestart
    Assert ($script:httpCalls[0].Method -eq 'GET' -and $script:httpCalls[1].Method -eq 'GET' -and $script:httpCalls[2].Method -eq 'POST') 'drain was requested before startup completed'

    # 3. The attempt bound ends the attempt: report the phase/identity, never
    #    start, never retry.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 999999
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true; restart_id = 'R2' })
    $ended = New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Phase 'running' -Status 'restart_failed'
    $ended | Add-Member -Force NoteProperty error ([pscustomobject]@{
            reason = 'drain_timeout'; message = 'Automatic daemon restart could not drain within 3600 seconds.' })
    Add-HttpResponse 200 $ended
    Assert-Throws { Invoke-NexusRestart } 'drain attempt ended.*phase=running.*drain_timeout.*Automatic daemon restart' 'bound failure'
    Assert ($script:startCalls.Count -eq 0) 'bound failure started a daemon'
    Assert ($script:events.IndexOf('start') -lt 0) 'bound failure reached the start step'

    # 4. Expected-instance mismatch (409 daemon_changed): report the observed
    #    identity and never drain/start a different instance.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242
    Add-HttpResponse 409 ([pscustomobject]@{
            status = 'daemon_changed'
            daemon = [pscustomobject]@{ instance_id = 'changed-1'; pid = 888; phase = 'running'; commit = 'other-commit' } })
    Assert-Throws { Invoke-NexusRestart } 'daemon_changed.*changed-1' 'daemon_changed'
    Assert ($script:httpCalls[1].Body['expected_instance_id'] -eq 'old-1') 'mismatch POST did not carry the observed instance'
    Assert ($script:startCalls.Count -eq 0) 'daemon_changed started a daemon'

    # 4b. A 202 naming a different instance does not prove the handle's identity.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'other-1'; accepted = $true })
    Assert-Throws { Invoke-NexusRestart } 'accepted by instance other-1' '202 instance mismatch'
    Assert ($script:startCalls.Count -eq 0) '202 mismatch started a daemon'

    # 4c. A 202 that does not name the observed instance proves nothing: the
    #     handle's identity is unproven, so no successor is started.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; accepted = $true })
    Assert-Throws { Invoke-NexusRestart } '202 carries no instance_id' '202 missing instance'
    Assert ($script:startCalls.Count -eq 0) '202 without an instance started a daemon'

    # 4d. A handle that cannot be opened aborts before the POST.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242
    $script:processError = 'Access is denied.'
    Assert-Throws { Invoke-NexusRestart } 'Could not find or open an OS handle' 'handle open failure'
    Assert ($script:events.IndexOf('http:POST') -lt 0) 'handle failure still POSTed'
    Assert ($script:startCalls.Count -eq 0) 'handle failure started a daemon'

    # 5. A snapshot without pid can never prove process identity: no POST, no
    #    start.
    Reset-Scenario
    Add-HttpResponse 200 ([pscustomobject]@{
            status = 'not_required'; phase = 'running'; instance_id = 'old-1'
            daemon = [pscustomobject]@{ commit = 'old-commit' } })
    Assert-Throws { Invoke-NexusRestart } 'no instance_id/pid' 'missing pid'
    Assert ($script:httpCalls.Count -eq 1 -and $script:startCalls.Count -eq 0) 'missing pid proceeded'

    # 6. Start failure after a real drain: named, exit path not continued.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true })
    $script:startExit = 1
    Assert-Throws { Invoke-NexusRestart } 'Start-WorkflowyNexusDaemon.ps1 exited 1 after process 4242 exited' 'start failure'
    Assert ($script:startCalls.Count -eq 1) 'start failure did not call start exactly once'

    # 7. Dark port with a live old process: exactly one start attempt; its
    #    writer guard is the only thing that may refuse, and nothing is killed
    #    or retried here.
    Reset-Scenario
    Add-HttpFailure 'No connection could be made because the target machine actively refused it.'
    $script:startExit = 1
    Assert-Throws { Invoke-NexusRestart } 'Start-WorkflowyNexusDaemon.ps1 exited 1 with no old daemon running' 'dark port'
    Assert ($script:startCalls.Count -eq 1) 'dark port started more than one writer'
    Assert ($script:httpCalls.Count -eq 1) 'dark port retried the control route'
    Assert ($script:events.IndexOf('http:POST') -lt 0) 'dark port sent a drain POST'
    Assert ($script:events.IndexOf('handle-open') -lt 0) 'dark port opened a process handle'

    # 8. A shim-started successor on another commit is reported, not accepted.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $false })
    Add-HttpResponse 200 (New-Snapshot -Instance 'shim-new' -DaemonPid 999 -Commit 'feedfacebbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb')
    Assert-Throws { Invoke-NexusRestart } 'phase=running with commit=feedface.*not the target commit' 'wrong successor commit'
    Assert ($script:startCalls.Count -eq 1) 'wrong-commit successor did not use P1 start once'

    # 9. Running under the drained instance is not a successor: fail even at the
    #    selected commit.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true })
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Commit $script:selectedCommit)
    Assert-Throws { Invoke-NexusRestart } 'drained instance old-1' 'same instance'

    # 9b. A running answer without any instance_id cannot be a verified new
    #     successor, even when its commit matches the frozen selection.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true })
    Add-HttpResponse 200 (New-Snapshot -Instance '' -DaemonPid 888 -Commit $script:selectedCommit)
    Assert-Throws { Invoke-NexusRestart } 'without an instance_id' 'running without instance'
    Assert ($script:startCalls.Count -eq 1) 'drain path did not start exactly once'

    # 9c. The no-daemon path verifies the same identity: an answer without an
    #     instance_id is not a successor, even with the selected commit.
    Reset-Scenario
    Add-HttpFailure 'connection refused'
    Add-HttpResponse 200 (New-Snapshot -Instance '' -DaemonPid 888 -Commit $script:selectedCommit)
    Assert-Throws { Invoke-NexusRestart } 'without an instance_id' 'no-listener start without instance'
    Assert ($script:startCalls.Count -eq 1) 'no-listener missing-instance path did not start'

    # 10. Process already gone before the POST: no drain POST, P1 leaves an
    #     already-answering listener alone, and the commit/instance are verified.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = $null
    Add-HttpResponse 200 (New-Snapshot -Instance 'preexisting-new' -DaemonPid 555 -Commit $script:selectedCommit)
    Invoke-NexusRestart
    Assert ($script:events.IndexOf('http:POST') -lt 0) 'gone process still sent a drain POST'
    Assert ($script:startCalls.Count -eq 1) 'gone process did not call start'
    Assert ($script:httpCalls.Count -eq 2) 'gone process made unexpected control calls'

    # 11. Joining a drain already in progress (accepted false) still waits on the
    #     handle and verifies the successor.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Phase 'draining' -Status 'restarting')
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $false; restart_id = 'R3' })
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-3' -DaemonPid 666 -Commit $script:selectedCommit)
    Invoke-NexusRestart
    Assert ($script:startCalls.Count -eq 1) 'joined drain did not start the successor'
    Assert (-not $script:httpCalls[1].Body.Contains('drain_timeout_s')) 'an unrequested drain_timeout_s was sent'

    # 12. A drain POST whose connection fails starts nothing.
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242
    Add-HttpFailure 'The connection was reset by the peer.'
    Assert-Throws { Invoke-NexusRestart } 'drain request .* failed.*Nothing was started' 'POST transport failure'
    Assert ($script:startCalls.Count -eq 0) 'failed drain POST started a daemon'

    # 13. No bearer token while a daemon answers its 401: named, nothing drained
    #     or started.
    Reset-Scenario
    $env:WORKFLOWY_BROKER_TOKEN = $null
    Add-HttpResponse 401 ([pscustomobject]@{ status = 'unauthorized'; success = $false })
    Assert-Throws { Invoke-NexusRestart } 'HTTP 401.*No bearer token' 'missing bearer'
    Assert ([string]::IsNullOrEmpty($script:httpCalls[0].Token)) 'missing bearer was invented'
    Assert ($script:startCalls.Count -eq 0) 'missing bearer started a daemon'

    # 14. A non-200 successor answer is a named failure, not a silent loop.
    Reset-Scenario
    Add-HttpFailure 'connection refused'
    Add-HttpResponse 404 ([pscustomobject]@{ status = 'not_found' })
    Add-HttpResponse 404 ([pscustomobject]@{ status = 'not_found' })
    Assert-Throws { Invoke-NexusRestart } 'answered HTTP 404' 'successor 404 on both control routes'
    Reset-Scenario

    # -----------------------------------------------------------------------
    # Three forms: (a) newest main by default, (b) -Revision pinned/rollback,
    # (c) -SameVersion no-network warm restart. Each resolves ONCE, freezes the
    # target before any drain, and verifies that exact commit under a new
    # instance.
    # -----------------------------------------------------------------------

    # F1. Default form: main is resolved once, the resolved full SHA (not
    #     'main') is installed/selected while the daemon serves, and the
    #     from/to pair is printed before the drain.
    Reset-Scenario
    $defaultTarget = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    $script:resolveCommit = $defaultTarget
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Commit 'old-commit')
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true; restart_id = 'R4' })
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-4' -DaemonPid 888 -Commit $defaultTarget)
    $progress = & { Invoke-NexusRestart } 6>&1
    Assert ($script:resolveCalls.Count -eq 1) 'the default form did not resolve main exactly once'
    Assert ($script:resolveCalls[0].Revision -eq 'main') "the default form resolved $($script:resolveCalls[0].Revision), not main"
    Assert ($script:updateCalls.Count -eq 1) 'the default form did not install/select exactly once'
    Assert ($script:updateCalls[0].Revision -eq $defaultTarget) "the resolved SHA was not forwarded to P1: $($script:updateCalls[0].Revision)"
    Assert ($script:events[0] -eq 'resolve') 'resolution did not run first'
    $resolveIndex = $script:events.IndexOf('resolve')
    $updateIndex = $script:events.IndexOf('update')
    $selectedIndex = $script:events.IndexOf('selected')
    $firstHttp = $script:events.IndexOf('http:GET')
    $postIndex = $script:events.IndexOf('http:POST')
    Assert ($resolveIndex -lt $updateIndex -and $updateIndex -lt $selectedIndex -and $selectedIndex -lt $firstHttp) 'install/select did not finish before the drain'
    $text = ($progress | ForEach-Object { [string]$_ }) -join "`n"
    Assert ($text -match "Restart: from-commit=old-commit to-commit=$defaultTarget") "from/to commits not printed: $text"
    Assert ($script:startCalls.Count -eq 1) 'the default form did not start'

    # F2. A default-form resolution failure (GitHub unreachable) names
    #     -SameVersion and restarts nothing.
    Reset-Scenario
    $script:resolveError = 'git exited 128: fatal: unable to access https://github.com/: Could not resolve host: github.com'
    Assert-Throws { Invoke-NexusRestart } '-SameVersion.*Nothing was restarted' 'default network resolution failure'
    Assert ($script:updateCalls.Count -eq 0 -and $script:httpCalls.Count -eq 0 -and $script:startCalls.Count -eq 0) 'a failed default resolution proceeded'

    # F3. A default-form update failure names -SameVersion, drains nothing and
    #     starts nothing (the scripted drain/successor would be used if a
    #     regression continued).
    Reset-Scenario
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    $script:updateExit = 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true })
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-x' -DaemonPid 888 -Commit $script:selectedCommit)
    Assert-Throws { Invoke-NexusRestart } 'Update-WorkflowyNexus.ps1 exited 1.*nothing was drained or restarted.*SameVersion' 'default update failure'
    Assert ($script:updateCalls.Count -eq 1) 'an update failure did not call the update once'
    Assert ($script:httpCalls.Count -eq 0) 'an update failure touched the control route'
    Assert ($script:startCalls.Count -eq 0) 'an update failure started a daemon'

    # F4. The update must have selected exactly the resolved target; a moved
    #     selection fails before the drain.
    Reset-Scenario
    $frozenTarget = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    $script:resolveCommit = $frozenTarget
    $script:updateSelectedCommit = 'cccccccccccccccccccccccccccccccccccccccc'
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242
    Assert-Throws { Invoke-NexusRestart } 'selected cccccccc.*not the resolved target aaaaaaaa' 'update selected another commit'
    Assert ($script:httpCalls.Count -eq 0 -and $script:startCalls.Count -eq 0) 'a mismatched update selection proceeded'

    # F5. -Revision with a full SHA: exact input, no rewriting.
    Reset-Scenario
    $fullSha = '0123456789abcdef0123456789abcdef01234567'
    Add-HttpFailure 'connection refused'
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-5' -DaemonPid 777 -Commit $fullSha)
    Invoke-NexusRestart -Revision $fullSha -DeploymentRoot 'C:\selected-root' -DesktopConfigPath 'C:\desktop.json'
    Assert ($script:resolveCalls[0].Revision -eq $fullSha) 'a full SHA was not passed to resolution as given'
    Assert ($script:updateCalls[0].Revision -eq $fullSha) 'a full SHA was not installed/selected exactly'
    Assert ($script:updateCalls[0].DeploymentRoot -eq 'C:\selected-root') 'the deployment root did not reach the update'
    Assert ($script:updateCalls[0].DesktopConfigPath -eq 'C:\desktop.json') 'the desktop config did not reach the update'
    Assert ($script:startCalls[0].DeploymentRoot -eq 'C:\selected-root') 'the deployment root did not reach the start'

    # F6. -Revision with a short hash: resolved once to the full SHA, which is
    #     then installed/selected and verified.
    Reset-Scenario
    $shortSha = '1a2b3c4'
    $shortFull = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
    $script:resolveCommit = $shortFull
    Add-HttpFailure 'connection refused'
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-6' -DaemonPid 777 -Commit $shortFull)
    Invoke-NexusRestart -Revision $shortSha
    Assert ($script:resolveCalls[0].Revision -eq $shortSha) 'the short hash was not the resolution input'
    Assert ($script:updateCalls[0].Revision -eq $shortFull) 'the resolved full SHA was not installed/selected'
    Assert ($script:startCalls.Count -eq 1) 'the short-hash form did not start'

    # F7. Ambiguous and unknown short hashes fail before update, drain or start.
    Reset-Scenario
    $script:resolveError = "Commit prefix 'abc1234' is ambiguous in https://example/repo.git: it matches 2 commits:`n  1111111111111111111111111111111111111111 one`n  2222222222222222222222222222222222222222 two`nNothing was restarted."
    Assert-Throws { Invoke-NexusRestart -Revision 'abc1234' } 'ambiguous.*matches 2 commits' 'ambiguous revision'
    Assert ($script:updateCalls.Count -eq 0 -and $script:httpCalls.Count -eq 0 -and $script:startCalls.Count -eq 0) 'an ambiguous revision proceeded'
    Reset-Scenario
    $script:resolveError = "No commit matches 'deadbeef' in https://example/repo.git."
    Assert-Throws { Invoke-NexusRestart -Revision 'deadbeef' } 'No commit matches.*Nothing was restarted' 'unknown revision'
    Assert ($script:updateCalls.Count -eq 0 -and $script:httpCalls.Count -eq 0 -and $script:startCalls.Count -eq 0) 'an unknown revision proceeded'

    # F8. -SameVersion: no resolution, no update, no network. The running
    #     commit is re-selected when a later update-only moved the selection.
    Reset-Scenario
    $runningCommit = 'dddddddddddddddddddddddddddddddddddddddd'
    $script:selectedCommit = 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Commit $runningCommit)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true })
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-7' -DaemonPid 888 -Commit $runningCommit)
    $progress = & { Invoke-NexusRestart -SameVersion } 6>&1
    Assert ($script:resolveCalls.Count -eq 0 -and $script:updateCalls.Count -eq 0) '-SameVersion reached resolution or update'
    Assert ($script:selectCalls.Count -eq 1) '-SameVersion did not reselect the moved selection exactly once'
    Assert ($script:selectCalls[0].Commit -eq $runningCommit) '-SameVersion reselected a different commit'
    $text = ($progress | ForEach-Object { [string]$_ }) -join "`n"
    Assert ($text -match "Restart: from-commit=$runningCommit to-commit=$runningCommit") "-SameVersion from/to wrong: $text"
    Assert ($script:startCalls.Count -eq 1) '-SameVersion did not start'

    # F9. -SameVersion with the selection already on the running commit does
    #     not touch selection, install or network.
    Reset-Scenario
    $script:selectedCommit = $runningCommit
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Commit $runningCommit)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true })
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-8' -DaemonPid 888 -Commit $runningCommit)
    Invoke-NexusRestart -SameVersion
    Assert ($script:selectCalls.Count -eq 0) '-SameVersion reselected an unchanged selection'
    Assert ($script:resolveCalls.Count -eq 0 -and $script:updateCalls.Count -eq 0) '-SameVersion reached resolution or update'

    # F10. -SameVersion with no daemon uses the selected version and still
    #      never resolves, installs or reaches the network.
    Reset-Scenario
    $selectedOnly = 'ffffffffffffffffffffffffffffffffffffffff'
    $script:selectedCommit = $selectedOnly
    Add-HttpFailure 'connection refused'
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-9' -DaemonPid 777 -Commit $selectedOnly)
    $progress = & { Invoke-NexusRestart -SameVersion } 6>&1
    Assert ($script:resolveCalls.Count -eq 0 -and $script:updateCalls.Count -eq 0 -and $script:selectCalls.Count -eq 0) '-SameVersion no-daemon path touched selection/update'
    Assert ($script:startCalls.Count -eq 1) '-SameVersion no-daemon path did not start'
    $text = ($progress | ForEach-Object { [string]$_ }) -join "`n"
    Assert ($text -match "Restart: from-commit=<none> to-commit=$selectedOnly") "-SameVersion no-daemon from/to wrong: $text"

    # F11. -SameVersion works while every resolution attempt would fail
    #      (GitHub unreachable).
    Reset-Scenario
    $script:resolveError = 'github unreachable'
    $script:selectedCommit = $runningCommit
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Commit $runningCommit)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true })
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-10' -DaemonPid 888 -Commit $runningCommit)
    Invoke-NexusRestart -SameVersion
    Assert ($script:resolveCalls.Count -eq 0) '-SameVersion attempted a network resolution'

    # F12. -Revision and -SameVersion together is an error before anything runs.
    Reset-Scenario
    Assert-Throws { Invoke-NexusRestart -Revision 'abc1234' -SameVersion } 'either -Revision or -SameVersion' 'both flags'
    Assert ($script:resolveCalls.Count -eq 0 -and $script:updateCalls.Count -eq 0 -and $script:httpCalls.Count -eq 0 -and $script:startCalls.Count -eq 0) 'both flags proceeded'

    # F13. The target commit is frozen before the drain: a selection that
    #      moves after the start cannot be accepted as the successor.
    Reset-Scenario
    $frozen = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    $script:resolveCommit = $frozen
    $script:startSelectedCommit = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true })
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-11' -DaemonPid 888 -Commit 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb')
    Assert-Throws { Invoke-NexusRestart } 'not the target commit aaaaaaaa' 'selection moved after the start'
    Assert ($script:startCalls.Count -eq 1) 'the moved-selection test did not start'

    # F14. -SameVersion reselects when the selection record is unreadable.
    Reset-Scenario
    $script:selectedCommit = $runningCommit
    $script:selectionReadError = 'No selected NEXUS deployment at C:\scratch\selected.json.'
    Add-HttpResponse 200 (New-Snapshot -Instance 'old-1' -DaemonPid 4242 -Commit $runningCommit)
    $script:process = New-TestProcess -Id 4242 -ExitAfter 1
    Add-HttpResponse 202 ([pscustomobject]@{ status = 'restarting'; phase = 'draining'; instance_id = 'old-1'; accepted = $true })
    Add-HttpResponse 200 (New-Snapshot -Instance 'successor-12' -DaemonPid 888 -Commit $runningCommit)
    Invoke-NexusRestart -SameVersion
    Assert ($script:selectCalls.Count -eq 1) '-SameVersion did not reselect when the selection was unreadable'
    Assert ($script:selectCalls[0].Commit -eq $runningCommit) '-SameVersion reselected a different commit after an unreadable selection'

    # -----------------------------------------------------------------------
    # End-to-end child invocations of the real command (no live daemon, no
    # live config): a fake daemon answers on a scratch port only.
    # -----------------------------------------------------------------------
    function Invoke-ChildRestart {
        param([string[]]$Arguments, [int]$TimeoutMs = 60000)
        $copy = Join-Path $scratch 'child-real-scripts'
        $null = New-Item -ItemType Directory -Force -Path $copy
        foreach ($name in @('WorkflowyNexusDeployment.psm1','Restart-WorkflowyNexusDaemon.ps1',
                'Start-WorkflowyNexusDaemon.ps1','Get-WorkflowyNexusDeployment.ps1','Read-WorkflowyNexusFirewall.ps1')) {
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot "..\scripts\$name") -Destination $copy -Force
            Write-NexusFixtureArtifact (Join-Path $copy $name) 'restart-child-source'
        }
        # Keep the real reader and real orchestration; only the scratch reader
        # receives a first-statement ownership witness (after its param block).
        $reader = Join-Path $copy 'Read-WorkflowyNexusFirewall.ps1'
        $text = [IO.File]::ReadAllText($reader)
        $text = $text.Replace('Set-StrictMode -Version Latest',
            ((Get-NexusFixtureRegistrationCommand 'restart-firewall-reader') + 'Set-StrictMode -Version Latest'))
        [IO.File]::WriteAllText($reader,$text)
        Write-NexusFixtureArtifact $reader 'restart-reader-instrumented'
        $wrapper = Join-Path $scratch 'child-owned.ps1'
        $registration = Get-NexusFixtureRegistrationCommand 'restart-command-child'
        [IO.File]::WriteAllText($wrapper,($registration + " & '" + (Join-Path $copy 'Restart-WorkflowyNexusDaemon.ps1').Replace("'","''") + "' @args; exit `$LASTEXITCODE"))
        Write-NexusFixtureArtifact $wrapper 'restart-child-wrapper'
        $phase = 'restart-child-' + [Guid]::NewGuid().ToString('N')
        $child = Start-NexusHiddenFixtureProcess -Executable (Join-Path $PSHOME 'pwsh.exe') `
            -Arguments (@('-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',$wrapper) + $Arguments) `
            -WorkingDirectory $scratch -Scratch $env:NEXUS_FIXTURE_SCRATCH -Phase $phase
        return Wait-NexusHiddenFixtureProcess $child $env:NEXUS_FIXTURE_SCRATCH $TimeoutMs
    }

    function Start-FakeDaemon {
        # Answers the TCP readiness probe and two GETs: the pre-restart instance
        # first, then the successor. Never any other host.
        param([int]$Port, [string]$Commit)
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
        $listener.Start()
        $job = Start-ThreadJob -ArgumentList $listener, $Commit -ScriptBlock {
            param($listener, $commit)
            $served = 0
            while ($true) {
                try { $client = $listener.AcceptTcpClient() } catch { break }
                try {
                    $stream = $client.GetStream()
                    $stream.ReadTimeout = 3000
                    $buffer = New-Object byte[] 16384
                    $read = 0
                    try { $read = $stream.Read($buffer, 0, $buffer.Length) } catch { $read = 0 }
                    if ($read -gt 0) {
                        $served += 1
                        $instance = if ($served -eq 1) { 'fake-old' } else { 'fake-successor' }
                        $body = "{`"status`":`"not_required`",`"phase`":`"running`",`"instance_id`":`"$instance`"," +
                            "`"pid`":2147483000,`"daemon`":{`"commit`":`"$commit`",`"package_version`":`"1.0.0`"}}"
                        $payload = [Text.Encoding]::UTF8.GetBytes($body)
                        $head = "HTTP/1.1 200 OK`r`nContent-Type: application/json`r`nContent-Length: $($payload.Length)`r`nConnection: close`r`n`r`n"
                        $headerBytes = [Text.Encoding]::ASCII.GetBytes($head)
                        $stream.Write($headerBytes, 0, $headerBytes.Length)
                        $stream.Write($payload, 0, $payload.Length)
                        $stream.Flush()
                    }
                } catch { } finally { $client.Close() }
            }
        }
        return @{ Listener = $listener; Job = $job; Port = $Port }
    }

    function Stop-FakeDaemon($Fake) {
        $Fake.Listener.Stop()
        Start-Sleep -Milliseconds 100
        Remove-Job -Job $Fake.Job -Force -ErrorAction SilentlyContinue
    }

    function Use-ChildPort([int]$Port) {
        $env:WORKFLOWY_MCP_HTTP_PORT = [string]$Port
        $env:WORKFLOWY_MCP_HTTP_DIAL_HOST = '127.0.0.1'
        $env:WORKFLOWY_MCP_HTTP_PATH = '/mcp'
        $env:WORKFLOWY_BROKER_TOKEN = 'test-token'
    }

    # 15. Real command, real P1 start, real P1 read: no daemon at first, a fake
    #     successor answers; P1 leaves it alone and the commit/instance match.
    $port = Get-FreePort
    Use-ChildPort $port
    $fake = Start-FakeDaemon -Port $port -Commit $realCommit
    $childDeployment = Join-Path $scratch 'child-deployment'
    $null = New-Item -ItemType Directory -Force -Path $childDeployment
    [IO.File]::WriteAllText((Join-Path $childDeployment 'selected.json'), (($record | ConvertTo-Json -Depth 10) + "`n"))
    Assert (-not (Test-Path -LiteralPath $record.interpreter)) 'contract fixture unexpectedly contains a real daemon interpreter'
    $child = Invoke-ChildRestart -Arguments @('-SameVersion', '-DeploymentRoot', $childDeployment, '-ApiKey', 'fake-key')
    Stop-FakeDaemon $fake
    $childText = $child.Output + "`n" + $child.Error
    Assert ($child.ExitCode -eq 0) "real restart exited $($child.ExitCode): $childText"
    Assert ($childText -match "NEXUS is running: commit=$realCommit instance=fake-successor") "real restart did not verify the successor: $childText"
    Assert ($childText -match 'A listener already answers') 'P1 start did not leave an answering listener alone'

    # 16. Real command with no daemon and no selected deployment: P1's start
    #     error is named and the command exits 1 without starting anything.
    $port = Get-FreePort
    Use-ChildPort $port
    $child = Invoke-ChildRestart -Arguments @('-SameVersion', '-DeploymentRoot', (Join-Path $scratch 'no-deployment'), '-ApiKey', 'fake-key')
    Assert ($child.ExitCode -eq 1) "start failure exited $($child.ExitCode): $($child.Output) $($child.Error)"
    $childText = $child.Output + "`n" + $child.Error
    Assert ($childText -match 'No selected NEXUS deployment') "start failure not named: $childText"
    $probe = [System.Net.Sockets.TcpClient]::new()
    try {
        $probe.Connect('127.0.0.1', $port)
        throw 'a daemon started on the child-restart failure path'
    } catch [System.Net.Sockets.SocketException] {
    } finally { $probe.Dispose() }

    Write-Output 'restart contract: PASS'
    $contractExit=0
} finally {
    foreach ($key in $savedEnv.Keys) { [Environment]::SetEnvironmentVariable($key, $savedEnv[$key], 'Process') }
    Remove-Item -LiteralPath $scratch -Recurse -Force -ErrorAction SilentlyContinue
    try { Complete-NexusFixtureOwnedProcesses -Scratch $ownerScratch -Exclude @($PID) }
    catch { Write-Output $_; $contractExit=1 }
    [IO.File]::WriteAllText((Join-Path $ownerScratch 'exit-code.txt'),[string]$contractExit)
}
