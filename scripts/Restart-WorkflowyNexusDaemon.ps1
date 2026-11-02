<#
.SYNOPSIS
  Drain the running NEXUS daemon, wait for its process to exit, start the
  selected installation, and verify the successor.
.DESCRIPTION
  Operator restart for the planned-drain contract. It never kills the daemon:
  the daemon finishes the work it accepted and exits by itself.

  1. Read the bearer (WORKFLOWY_BROKER_TOKEN, else WORKFLOWY_BROKER_TOKEN_FILE
     or %LOCALAPPDATA%\workflowy-mcp\broker_token; never created) and the URL
     (WORKFLOWY_MCP_HTTP_PORT / WORKFLOWY_MCP_HTTP_DIAL_HOST /
     WORKFLOWY_MCP_HTTP_PATH; defaults 127.0.0.1:8766 and /mcp).
  2. GET <mcp-path>/_nexus/drain for the daemon instance and pid.
  3. Open an OS handle on that pid BEFORE the POST. The 202 from that instance
     then proves the handle names it: Windows cannot reuse the pid while the
     handle is open.
  4. POST <mcp-path>/_nexus/drain with expected_instance_id and, when given,
     drain_timeout_s.
  5. Wait on the handle with no deadline, printing progress from GET while the
     listener answers. An attempt that ends at its bound is reported; nothing
     is retried or cut here.
  6. Once the process has exited, run Start-WorkflowyNexusDaemon.ps1 (the
     selected installation; no Git, no uv).
  7. GET until a daemon answers phase "running". Exit 0 only when the old
     process exited and the answering daemon's commit is the selected commit,
     under a new instance id; otherwise exit 1 naming the phase and identity.

  No kill, PID file, work timeout, confirmation, additional refusal, broker
  restart or host restart. No daemon answering at (2) goes straight to (6);
  the start entry point's writer guard reports a live holder.
.PARAMETER DrainTimeoutSeconds
  Optional drain timeout sent as drain_timeout_s. The daemon lengthens only;
  the value never cuts accepted work.
.PARAMETER DeploymentRoot
  Passed through to the selected-deployment start/read scripts. Default:
  WORKFLOWY_NEXUS_DEPLOYMENT_ROOT or %LOCALAPPDATA%\workflowy-nexus.
.PARAMETER ApiKey
  Passed through to the start script (precedence: parameter, environment,
  Desktop workflowy env block).
.PARAMETER NexusConfig
  Passed through to the start script (same precedence).
.PARAMETER DesktopConfigPath
  Passed through to the start script.
.EXAMPLE
  & .\scripts\Restart-WorkflowyNexusDaemon.ps1
.EXAMPLE
  & .\scripts\Restart-WorkflowyNexusDaemon.ps1 -DrainTimeoutSeconds 7200
#>
[CmdletBinding()]
param(
    [int]$DrainTimeoutSeconds = 0,
    [string]$DeploymentRoot,
    [string]$ApiKey,
    [string]$NexusConfig,
    [string]$DesktopConfigPath
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$script:NexusRestartSourceRoot = $PSScriptRoot

function Get-NexusRestartEndpoint {
    # Same port/dial-host environment as Start-WorkflowyNexusDaemon.ps1; the
    # path is the daemon's HTTP path (WORKFLOWY_MCP_HTTP_PATH, default /mcp).
    $port = 8766
    if ($env:WORKFLOWY_MCP_HTTP_PORT) {
        try { $port = [int]$env:WORKFLOWY_MCP_HTTP_PORT }
        catch { throw "WORKFLOWY_MCP_HTTP_PORT is not a port number: $($env:WORKFLOWY_MCP_HTTP_PORT)" }
    }
    $dialHost = $env:WORKFLOWY_MCP_HTTP_DIAL_HOST
    if (-not $dialHost) { $dialHost = '127.0.0.1' }
    $urlHost = $dialHost
    if ($dialHost -match ':' -and $dialHost -notmatch '^\[.*\]$') { $urlHost = "[$dialHost]" }
    $path = $env:WORKFLOWY_MCP_HTTP_PATH
    if (-not $path) { $path = '/mcp' }
    $path = $path.Trim()
    if (-not $path.StartsWith('/')) { $path = '/' + $path }
    $path = $path.TrimEnd('/')
    return [pscustomobject]@{
        DialHost = $dialHost
        Port = $port
        Path = $path
        DrainUrl = "http://${urlHost}:${port}${path}/_nexus/drain"
    }
}

function Get-NexusBrokerTokenPath {
    # Mirrors broker_protocol.token_file_path(): the same per-user default the
    # broker writes, without ever creating it.
    if ($env:WORKFLOWY_BROKER_TOKEN_FILE) { return $env:WORKFLOWY_BROKER_TOKEN_FILE }
    $base = $env:LOCALAPPDATA
    if (-not $base) { $base = $env:XDG_CONFIG_HOME }
    if (-not $base) { $base = Join-Path $HOME '.config' }
    return (Join-Path $base 'workflowy-mcp\broker_token')
}

function Get-NexusBrokerToken {
    # Read-only resolution: env, explicit token file, per-user default file.
    if ($env:WORKFLOWY_BROKER_TOKEN -and $env:WORKFLOWY_BROKER_TOKEN.Trim()) {
        return $env:WORKFLOWY_BROKER_TOKEN.Trim()
    }
    $path = Get-NexusBrokerTokenPath
    if (Test-Path -LiteralPath $path) {
        $token = [IO.File]::ReadAllText($path).Trim()
        if ($token) { return $token }
    }
    return $null
}

function Get-NexusSnapshotValue {
    # Control snapshots name instance_id/pid/phase at the top; identity fields
    # (commit, package_version) live in the nested daemon block. Read either.
    param($Snapshot, [string]$Name)
    if ($null -eq $Snapshot) { return $null }
    $value = $Snapshot.PSObject.Properties[$Name]
    if ($null -ne $value -and $null -ne $value.Value) { return $value.Value }
    $daemon = $Snapshot.PSObject.Properties['daemon']
    if ($null -ne $daemon -and $null -ne $daemon.Value) {
        $nested = $daemon.Value.PSObject.Properties[$Name]
        if ($null -ne $nested) { return $nested.Value }
    }
    return $null
}

function Invoke-NexusControlRequest {
    # One control request. A non-2xx answer is a result, not an exception, so
    # the caller can name a 401/409 and the daemon's own snapshot body.
    param(
        [string]$Method,
        [string]$Url,
        [string]$Token,
        $Body,
        [int]$TimeoutSec
    )
    $headers = @{}
    if ($Token) { $headers['Authorization'] = "Bearer $Token" }
    $arguments = @{
        Method = $Method
        Uri = $Url
        Headers = $headers
        TimeoutSec = $TimeoutSec
        SkipHttpErrorCheck = $true
    }
    if ($null -ne $Body) {
        $arguments.ContentType = 'application/json'
        $arguments.Body = ($Body | ConvertTo-Json -Compress -Depth 10)
    }
    try {
        $response = Invoke-WebRequest @arguments
    } catch {
        return [pscustomobject]@{ StatusCode = $null; Body = $null; Error = $_.Exception.Message }
    }
    $parsed = $null
    if ($response.Content) {
        try { $parsed = $response.Content | ConvertFrom-Json } catch { $parsed = $null }
    }
    return [pscustomobject]@{ StatusCode = [int]$response.StatusCode; Body = $parsed; Error = $null }
}

function Open-NexusProcessHandle {
    # The OS handle is the identity proof: PID reuse is impossible while it is
    # open. Returns $null only when the process is already gone; any other
    # failure to open the handle aborts before the drain request.
    param([int]$ProcessId)
    $process = $null
    try { $process = Get-Process -Id $ProcessId }
    catch {
        if ($_.FullyQualifiedErrorId -like 'NoProcessFoundForGivenId*') { return $null }
        throw "Could not find or open an OS handle on daemon pid $ProcessId ($($_.Exception.Message)); no drain request was sent."
    }
    if ($null -eq $process) { return $null }
    try { $null = $process.Handle }
    catch { throw "Could not open an OS handle on daemon pid $ProcessId ($($_.Exception.Message)); no drain request was sent." }
    return $process
}

function Wait-NexusDaemonExit {
    # No deadline: the handle is waited on until the process exits. Progress
    # comes from GET while the listener still answers; a same-instance snapshot
    # back in phase running means the attempt ended (e.g. its drain bound)
    # without an exit, and this command reports that instead of retrying.
    param(
        [object]$Process,
        [string]$DrainUrl,
        [string]$Token,
        [string]$InstanceId,
        [int]$ProgressEverySeconds = 5
    )
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $lastPrint = -100
    $lastPhase = $null
    $silent = $false
    while (-not $Process.WaitForExit(1000)) {
        $snapshot = Invoke-NexusControlRequest -Method GET -Url $DrainUrl -Token $Token -TimeoutSec 5
        if ($snapshot.Error) {
            if (-not $silent) {
                Write-Host "drain: the listener no longer answers; waiting for process $($Process.Id) to exit."
                $silent = $true
            }
            continue
        }
        if ($snapshot.StatusCode -ne 200 -or $null -eq $snapshot.Body) {
            if (-not $silent) {
                Write-Host "drain: the control route answered HTTP $($snapshot.StatusCode); waiting for process $($Process.Id) to exit."
                $silent = $true
            }
            continue
        }
        $silent = $false
        $phase = Get-NexusSnapshotValue $snapshot.Body 'phase'
        $status = Get-NexusSnapshotValue $snapshot.Body 'status'
        $instance = Get-NexusSnapshotValue $snapshot.Body 'instance_id'
        if ($instance -eq $InstanceId -and ($phase -eq 'running' -or $status -eq 'restart_failed')) {
            $reason = Get-NexusSnapshotValue $snapshot.Body 'reason'
            $message = Get-NexusSnapshotValue $snapshot.Body 'message'
            $commit = Get-NexusSnapshotValue $snapshot.Body 'commit'
            throw ("The drain attempt ended without the process exiting: phase=$phase status=$status reason=$reason " +
                "instance=$instance pid=$($Process.Id) commit=$commit. $message")
        }
        $elapsed = $clock.Elapsed.TotalSeconds
        if ($phase -ne $lastPhase -or ($elapsed - $lastPrint) -ge $ProgressEverySeconds) {
            Write-Host ("drain: phase={0} active_work={1} active_background={2} retry_after={3} elapsed={4:N0}s" -f `
                $phase, (Get-NexusSnapshotValue $snapshot.Body 'active_work'),
                (Get-NexusSnapshotValue $snapshot.Body 'active_background'),
                (Get-NexusSnapshotValue $snapshot.Body 'retry_after'), $elapsed)
            $lastPhase = $phase
            $lastPrint = $elapsed
        }
    }
    Write-Host "drain: process $($Process.Id) exited after $([Math]::Round($clock.Elapsed.TotalSeconds))s."
}

function Invoke-NexusStartStep {
    # P1's start entry point, in-process so its exit code and output stay ours.
    param([string]$DeploymentRoot, [string]$ApiKey, [string]$NexusConfig, [string]$DesktopConfigPath)
    $arguments = @{}
    if ($DeploymentRoot) { $arguments.DeploymentRoot = $DeploymentRoot }
    if ($ApiKey) { $arguments.ApiKey = $ApiKey }
    if ($NexusConfig) { $arguments.NexusConfig = $NexusConfig }
    if ($DesktopConfigPath) { $arguments.DesktopConfigPath = $DesktopConfigPath }
    $start = Join-Path $script:NexusRestartSourceRoot 'Start-WorkflowyNexusDaemon.ps1'
    & $start @arguments
    return $LASTEXITCODE
}

function Get-NexusSelectedCommit {
    # P1's read entry point is the authority, exactly as the contract names it.
    param([string]$DeploymentRoot)
    $arguments = @{ AsJson = $true }
    if ($DeploymentRoot) { $arguments.DeploymentRoot = $DeploymentRoot }
    $get = Join-Path $script:NexusRestartSourceRoot 'Get-WorkflowyNexusDeployment.ps1'
    $json = & $get @arguments
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        throw "Get-WorkflowyNexusDeployment.ps1 exited $exitCode; the selected deployment is unreadable, so no daemon identity can be verified."
    }
    $record = ($json -join "`n") | ConvertFrom-Json
    $commit = Get-NexusSnapshotValue $record 'commit'
    if (-not $commit) { throw 'The selected deployment record carries no commit.' }
    return [string]$commit
}

function Invoke-NexusRestart {
    param(
        [int]$DrainTimeoutSeconds = 0,
        [string]$DeploymentRoot,
        [string]$ApiKey,
        [string]$NexusConfig,
        [string]$DesktopConfigPath
    )
    $endpoint = Get-NexusRestartEndpoint
    $token = Get-NexusBrokerToken
    $hadDaemon = $false
    $instanceId = $null
    $oldPid = $null

    # (1)-(2): the bearer and URL above; one GET names the instance to drain.
    $snapshot = Invoke-NexusControlRequest -Method GET -Url $endpoint.DrainUrl -Token $token -TimeoutSec 5
    if ($snapshot.Error) {
        Write-Host "No daemon answers at $($endpoint.DrainUrl); starting the selected deployment (the start guard reports a live writer)."
    } else {
        if ($snapshot.StatusCode -eq 401 -or $snapshot.StatusCode -eq 403) {
            throw ("The daemon at $($endpoint.DrainUrl) refused the control request (HTTP $($snapshot.StatusCode)). " +
                "No bearer token was found in WORKFLOWY_BROKER_TOKEN or $(Get-NexusBrokerTokenPath); nothing was drained or started.")
        }
        if ($snapshot.StatusCode -ne 200 -or $null -eq $snapshot.Body) {
            throw ("The daemon at $($endpoint.DrainUrl) answered HTTP $($snapshot.StatusCode) without a usable drain snapshot; " +
                "nothing was drained or started. Update to a selected installation that serves the drain route.")
        }
        $instanceId = Get-NexusSnapshotValue $snapshot.Body 'instance_id'
        $oldPid = Get-NexusSnapshotValue $snapshot.Body 'pid'
        $phase = Get-NexusSnapshotValue $snapshot.Body 'phase'
        $commit = Get-NexusSnapshotValue $snapshot.Body 'commit'
        if (-not $instanceId -or -not $oldPid) {
            throw ("The daemon snapshot at $($endpoint.DrainUrl) carries no instance_id/pid " +
                "(instance=$instanceId pid=$oldPid phase=$phase commit=$commit); no process identity to wait for.")
        }
        $hadDaemon = $true
        Write-Host "Daemon: instance=$instanceId pid=$oldPid phase=$phase commit=$commit."

        # (3): the handle is opened before the POST, from the daemon's own pid.
        $process = Open-NexusProcessHandle -ProcessId ([int]$oldPid)
        if ($null -eq $process) {
            Write-Host "Daemon process $oldPid already exited before the drain request; starting the selected deployment."
        } else {
            # (4): 202 from this instance proves the handle names it.
            $body = [ordered]@{ protocol = 1; expected_instance_id = $instanceId }
            if ($DrainTimeoutSeconds -gt 0) { $body['drain_timeout_s'] = $DrainTimeoutSeconds }
            $post = Invoke-NexusControlRequest -Method POST -Url $endpoint.DrainUrl -Token $token -Body $body -TimeoutSec 30
            if ($post.Error) {
                throw "The drain request to $($endpoint.DrainUrl) failed: $($post.Error). Nothing was started."
            }
            if ($post.StatusCode -eq 409) {
                $observedInstance = Get-NexusSnapshotValue $post.Body 'instance_id'
                $observedPid = Get-NexusSnapshotValue $post.Body 'pid'
                $observedPhase = Get-NexusSnapshotValue $post.Body 'phase'
                $observedCommit = Get-NexusSnapshotValue $post.Body 'commit'
                throw ("daemon_changed: the daemon answering at $($endpoint.DrainUrl) is no longer instance $instanceId " +
                    "(observed instance=$observedInstance pid=$observedPid phase=$observedPhase commit=$observedCommit). " +
                    "Re-observe and retry; nothing was drained or started.")
            }
            if ($post.StatusCode -ne 202) {
                $postStatus = Get-NexusSnapshotValue $post.Body 'status'
                $postReason = Get-NexusSnapshotValue $post.Body 'reason'
                throw ("The drain request was answered HTTP $($post.StatusCode) status=$postStatus reason=$postReason " +
                    "(instance=$instanceId pid=$oldPid); nothing was drained or started.")
            }
            $acceptedInstance = Get-NexusSnapshotValue $post.Body 'instance_id'
            if ($acceptedInstance -and $acceptedInstance -ne $instanceId) {
                throw ("daemon_changed: the drain was accepted by instance $acceptedInstance, not the observed instance " +
                    "$instanceId (pid=$oldPid); nothing was drained or started.")
            }
            $accepted = Get-NexusSnapshotValue $post.Body 'accepted'
            $restartId = Get-NexusSnapshotValue $post.Body 'restart_id'
            if ($accepted -eq $false) {
                Write-Host "Joined the drain already in progress (restart_id=$restartId); waiting for pid $oldPid to exit."
            } else {
                Write-Host "Drain accepted (restart_id=$restartId); waiting for pid $oldPid to exit."
            }
            # (5): no deadline on the OS handle; the attempt bound is observed
            # through GET and reported, never turned into a kill or a retry.
            Wait-NexusDaemonExit -Process $process -DrainUrl $endpoint.DrainUrl -Token $token -InstanceId $instanceId
        }
    }

    # (6): start only after the old process exited (or no daemon answered).
    $startExit = Invoke-NexusStartStep -DeploymentRoot $DeploymentRoot -ApiKey $ApiKey -NexusConfig $NexusConfig -DesktopConfigPath $DesktopConfigPath
    if ($startExit -ne 0) {
        $when = if ($oldPid) { "after process $oldPid exited" } else { "with no old daemon running" }
        throw "Start-WorkflowyNexusDaemon.ps1 exited $startExit $when; no daemon was started."
    }
    $selectedCommit = Get-NexusSelectedCommit -DeploymentRoot $DeploymentRoot

    # (7): a daemon answers phase running; verify the selected commit and a new
    # instance. Nothing else counts as success.
    $noted = @{}
    while ($true) {
        $answer = Invoke-NexusControlRequest -Method GET -Url $endpoint.DrainUrl -Token $token -TimeoutSec 5
        if ($answer.Error) {
            Start-Sleep -Milliseconds 1000
            continue
        }
        if ($answer.StatusCode -eq 401 -or $answer.StatusCode -eq 403) {
            throw ("The daemon answering at $($endpoint.DrainUrl) refused the control request (HTTP $($answer.StatusCode)); " +
                "the restart was started but its identity cannot be verified.")
        }
        if ($answer.StatusCode -ne 200 -or $null -eq $answer.Body) {
            $observedPhase = Get-NexusSnapshotValue $answer.Body 'phase'
            $observedInstance = Get-NexusSnapshotValue $answer.Body 'instance_id'
            throw ("The daemon answering at $($endpoint.DrainUrl) answered HTTP $($answer.StatusCode) without a usable snapshot " +
                "(phase=$observedPhase instance=$observedInstance); its identity cannot be verified.")
        }
        $phase = Get-NexusSnapshotValue $answer.Body 'phase'
        $answerInstance = Get-NexusSnapshotValue $answer.Body 'instance_id'
        if ($phase -eq 'running') {
            $commit = Get-NexusSnapshotValue $answer.Body 'commit'
            $answerPid = Get-NexusSnapshotValue $answer.Body 'pid'
            if ($hadDaemon -and $answerInstance -eq $instanceId) {
                throw ("A daemon answers phase=running under the drained instance $instanceId (pid=$answerPid commit=$commit); " +
                    "process $oldPid exited but no successor took over.")
            }
            if ([string]$commit -ne $selectedCommit) {
                throw ("A daemon answers phase=running with commit=$commit (instance=$answerInstance pid=$answerPid), " +
                    "which is not the selected commit $selectedCommit.")
            }
            Write-Host "NEXUS is running: commit=$selectedCommit instance=$answerInstance pid=$answerPid."
            return
        }
        if (-not $noted.ContainsKey([string]$phase)) {
            Write-Host "Waiting for the successor to reach running (phase=$phase instance=$answerInstance pid=$(Get-NexusSnapshotValue $answer.Body 'pid'))."
            $noted[[string]$phase] = $true
        }
        Start-Sleep -Milliseconds 1000
    }
}

# Dot-sourcing loads the functions for the contract harness; running the file
# executes the operator command and maps its result to the documented codes.
if ($MyInvocation.InvocationName -ne '.') {
    try {
        Invoke-NexusRestart @PSBoundParameters
        exit 0
    } catch {
        Write-Host "Restart failed: $($_.Exception.Message)"
        exit 1
    }
}
