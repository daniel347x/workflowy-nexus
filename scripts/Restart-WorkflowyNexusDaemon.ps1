<#
.SYNOPSIS
  Drain the running NEXUS daemon, wait for its process to exit, start the
  target installation, and verify the successor. Three forms: newest main
  (default), a pinned commit (-Revision), or the running version (-SameVersion).
.DESCRIPTION
  Operator restart for the planned-drain contract. It never kills the daemon:
  the daemon finishes the work it accepted and exits by itself. Every form
  prints the from-commit and to-commit before it drains.

  (a) No flags: resolve main once, install/select it through P1's
      Update-WorkflowyNexus.ps1 while the daemon still answers, then restart.
      A failed update exits non-zero having drained and restarted nothing; when
      the network is the problem the message names -SameVersion.
  (b) -Revision <commit>: the same for that commit. A short hash or the full
      40-hex is resolved once to the full SHA; ambiguous or unknown input exits
      non-zero naming the candidates, nothing restarted. This is the rollback
      form; an already-installed commit is reselected without reinstalling.
  (c) -SameVersion: no install, no network. Restart onto the commit the
      running daemon reports, re-selecting it through P1 when a later
      update-only moved the selection. With no daemon answering, the selected
      version. Works with GitHub unreachable.

  Then, for every form:
  1. Read the bearer (WORKFLOWY_BROKER_TOKEN, else WORKFLOWY_BROKER_TOKEN_FILE
     or %LOCALAPPDATA%\workflowy-mcp\broker_token; never created) and the URL
     (WORKFLOWY_MCP_HTTP_PORT / WORKFLOWY_MCP_HTTP_DIAL_HOST /
     WORKFLOWY_MCP_HTTP_PATH; defaults 127.0.0.1:8766 and /mcp).
  2. GET <mcp-path>/_nexus/drain for the daemon instance and pid.
  3. Open an OS handle on that pid BEFORE the POST. The 202 from that instance
     then proves the handle names it: Windows cannot reuse the pid while the
     handle is open.
  4. POST <mcp-path>/_nexus/drain with expected_instance_id and, when given,
     drain_timeout_s. The 202 must name the observed instance.
  5. Wait on that OS handle with no deadline (WaitForExitAsync without
     cancellation, then the no-argument WaitForExit), printing progress from
     GET while the listener answers. An attempt that ends at its bound is
     reported; nothing is retried or cut here.
  6. Once the process has exited, run Start-WorkflowyNexusDaemon.ps1 (the
     selected installation; no Git, no uv).
  7. GET until a daemon answers phase "running". Exit 0 only when the old
     process exited and the answering daemon's commit equals the frozen target
     commit, under a nonempty new instance id; otherwise exit 1 naming the
     phase and identity.

  No kill, PID file, work timeout, confirmation, additional refusal, broker
  restart or host restart. No daemon answering at (2) goes straight to (6);
  the start entry point's writer guard reports a live holder.
.PARAMETER Revision
  A commit to install/select before the drain: a short hash or the full 40-hex
  SHA, resolved once to the full SHA. Ambiguous
  or unknown input exits non-zero naming the candidates. 'main' is the same as
  the default form. Cannot be combined with -SameVersion.
.PARAMETER SameVersion
  Warm-restart onto the commit the running daemon reports, with no install and
  no network; with no daemon answering, the selected version. Cannot be
  combined with -Revision.
.PARAMETER DrainTimeoutSeconds
  Optional drain timeout sent as drain_timeout_s. The daemon lengthens only;
  the value never cuts accepted work.
.PARAMETER DeploymentRoot
  Passed through to the update, selection, start and read scripts. Default:
  WORKFLOWY_NEXUS_DEPLOYMENT_ROOT or %LOCALAPPDATA%\workflowy-nexus.
.PARAMETER ApiKey
  Passed through to the start script (precedence: parameter, environment,
  Desktop workflowy env block).
.PARAMETER NexusConfig
  Passed through to the start script (same precedence).
.PARAMETER DesktopConfigPath
  Passed through to the update, selection and start scripts.
.EXAMPLE
  & .\scripts\Restart-WorkflowyNexusDaemon.ps1
.EXAMPLE
  & .\scripts\Restart-WorkflowyNexusDaemon.ps1 -Revision 1a2b3c4
.EXAMPLE
  & .\scripts\Restart-WorkflowyNexusDaemon.ps1 -Revision 0123456789abcdef0123456789abcdef01234567
.EXAMPLE
  & .\scripts\Restart-WorkflowyNexusDaemon.ps1 -SameVersion
.EXAMPLE
  & .\scripts\Restart-WorkflowyNexusDaemon.ps1 -DrainTimeoutSeconds 7200
#>
[CmdletBinding()]
param(
    [string]$Revision,
    [switch]$SameVersion,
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
    # A failed attempt nests reason/message under error.
    $errorEntry = $Snapshot.PSObject.Properties['error']
    if ($null -ne $errorEntry -and $null -ne $errorEntry.Value) {
        $nested = $errorEntry.Value.PSObject.Properties[$Name]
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
    # No deadline: the OS handle is waited on until the process exits. The
    # unbounded WaitForExitAsync (no cancellation) lets the loop print progress
    # from GET while the listener still answers; the no-argument WaitForExit()
    # after it is the literal OS wait. A same-instance snapshot back in phase
    # running means the attempt ended (e.g. its drain bound) without an exit,
    # and this command reports that instead of retrying.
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
    $waitTask = $Process.WaitForExitAsync()
    while (-not $waitTask.Wait(1000)) {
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
    # The no-argument OS wait: unbounded and complete, after the async wait
    # that let the progress loop run.
    $Process.WaitForExit()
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

function Invoke-NexusUpdateStep {
    # P1's update/select entry point, in-process while the old daemon serves.
    # P1 resolves main once and writes the selection this command freezes.
    param([string]$Revision, [string]$DeploymentRoot, [string]$DesktopConfigPath)
    $arguments = @{ Revision = $Revision }
    if ($DeploymentRoot) { $arguments.DeploymentRoot = $DeploymentRoot }
    if ($DesktopConfigPath) { $arguments.DesktopConfigPath = $DesktopConfigPath }
    $update = Join-Path $script:NexusRestartSourceRoot 'Update-WorkflowyNexus.ps1'
    & $update @arguments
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

function Get-NexusDeploymentModule {
    # P1's module is the authority for source/revision resolution and for
    # selecting an installed deployment. Loading it here consumes its private
    # functions without duplicating their rules.
    $path = Join-Path $script:NexusRestartSourceRoot 'WorkflowyNexusDeployment.psm1'
    Import-Module $path -Force
    return Get-Module WorkflowyNexusDeployment
}

function Resolve-NexusRestartCommit {
    # Resolve ONE revision to its full SHA. main uses P1's single ls-remote
    # query; a full SHA is already exact; a short hash is disambiguated against
    # the configured source's real object database (a scratch blobless clone),
    # never against installed deployments alone.
    param(
        [string]$Revision,
        [string]$DesktopConfigPath,
        [string]$Source
    )
    $module = Get-NexusDeploymentModule
    $gitSource = & $module { param($Source, $DesktopConfigPath) Get-NexusGitSource $Source $DesktopConfigPath } $Source $DesktopConfigPath
    $displaySource = & $module { param($Source) Protect-NexusSource $Source } $gitSource
    if ($Revision -match '^[0-9a-fA-F]{40}$') { return $Revision.ToLowerInvariant() }
    # Run git from a neutral directory: the source argument decides the
    # repository, never the directory this command happens to be started from.
    $toolRoot = [IO.Path]::GetTempPath()
    if ($Revision -eq 'main') {
        # Invoke-NexusTool spawns git without a WorkingDirectory, so set the
        # process directory itself; PowerShell's location alone would not move
        # the child process.
        $priorDirectory = [Environment]::CurrentDirectory
        try {
            [Environment]::CurrentDirectory = $toolRoot
            return (& $module { param($GitSource) Resolve-NexusRevision $GitSource 'main' } $gitSource)
        } finally {
            [Environment]::CurrentDirectory = $priorDirectory
        }
    }
    if ($Revision -notmatch '^[0-9a-fA-F]{1,39}$') {
        throw "Not a commit hash: '$Revision'. Pass a hex commit prefix, the full 40-hex SHA, or 'main'."
    }
    $prefix = $Revision.ToLowerInvariant()
    $scratch = Join-Path $toolRoot ('nexus-resolve-' + [Guid]::NewGuid().ToString('N'))
    try {
        $null = & $module { param($GitSource, $Destination, $ToolRoot)
            Invoke-NexusTool 'git' @('-C', $ToolRoot, 'clone', '--filter=blob:none', '--no-checkout', '--quiet', $GitSource, $Destination)
        } $gitSource $scratch $toolRoot
        $objectText = & $module { param($Destination, $Prefix)
            # Git's --disambiguate has a four-character syntax floor. A shorter
            # supplied prefix still gets a real commit-inventory decision, not
            # a new user-facing minimum imposed by the restart command.
            if ($Prefix.Length -lt 4) { Invoke-NexusTool 'git' @('-C', $Destination, 'rev-list', '--all') }
            else { Invoke-NexusTool 'git' @('-C', $Destination, 'rev-parse', "--disambiguate=$Prefix") }
        } $scratch $prefix
        $candidates = [System.Collections.Generic.List[string]]::new()
        foreach ($line in @($objectText -split "`n")) {
            $objectId = $line.Trim()
            if (-not $objectId -or -not $objectId.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) { continue }
            $kind = & $module { param($Destination, $ObjectId)
                (Invoke-NexusTool 'git' @('-C', $Destination, 'cat-file', '-t', $ObjectId)).Trim()
            } $scratch $objectId
            if ($kind -eq 'commit' -and -not $candidates.Contains($objectId)) { $candidates.Add($objectId) }
        }
        if ($candidates.Count -eq 1) { return $candidates[0] }
        if ($candidates.Count -eq 0) {
            throw "No commit matches '$Revision' in $displaySource. Candidates: none. Nothing was restarted."
        }
        $lines = foreach ($candidate in $candidates) {
            $subject = & $module { param($Destination, $ObjectId)
                (Invoke-NexusTool 'git' @('-C', $Destination, 'log', '-1', '--format=%s', $ObjectId)).Trim()
            } $scratch $candidate
            "  $candidate $subject"
        }
        throw ("Commit prefix '$Revision' is ambiguous in ${displaySource}: it matches $($candidates.Count) commits:`n" +
            ($lines -join "`n") + "`nNothing was restarted.")
    } finally {
        Remove-Item -LiteralPath $scratch -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Select-NexusRestartVersion {
    # P1 selection only: re-point selected.json and align shim entries at an
    # already-installed commit. Never installs and never touches the network.
    param([string]$Commit, [string]$DeploymentRoot, [string]$DesktopConfigPath)
    $module = Get-NexusDeploymentModule
    $root = & $module { param($DeploymentRoot) Get-NexusDeploymentRoot $DeploymentRoot } $DeploymentRoot
    $manifest = Join-Path (Join-Path $root 'deploy') (Join-Path $Commit 'deployment.json')
    if (-not (Test-Path -LiteralPath $manifest)) {
        throw ("The running daemon reports commit $Commit, but no installed deployment exists at $manifest. " +
            '-SameVersion never installs or reaches the network, so nothing was drained or restarted.')
    }
    $deployment = & $module { param($Path) Read-NexusJson $Path } $manifest
    $configPaths = & $module { param($DesktopConfigPath) @(Get-NexusShimConfigPaths $DesktopConfigPath) } $DesktopConfigPath
    $null = & $module { param($Deployment, $Root, $Paths) Select-NexusDeployment $Deployment $Root $Paths } $deployment $root $configPaths
}

function Invoke-NexusRestart {
    param(
        [string]$Revision,
        [switch]$SameVersion,
        [int]$DrainTimeoutSeconds = 0,
        [string]$DeploymentRoot,
        [string]$ApiKey,
        [string]$NexusConfig,
        [string]$DesktopConfigPath
    )
    $revisionGiven = $PSBoundParameters.ContainsKey('Revision')
    if ($revisionGiven -and $SameVersion) {
        throw 'Use either -Revision or -SameVersion, not both. Nothing was restarted.'
    }
    $targetCommit = $null

    # Install/select first, while the old daemon still serves. -SameVersion is
    # the no-network path and never reaches this block.
    if (-not $SameVersion) {
        $wanted = if ($revisionGiven) { $Revision } else { 'main' }
        $networkHint = if ($wanted -eq 'main') {
            ' If GitHub is unreachable, run again with -SameVersion to restart the installed daemon without updating.'
        } else { '' }
        try {
            $targetCommit = Resolve-NexusRestartCommit -Revision $wanted -DesktopConfigPath $DesktopConfigPath
        } catch {
            throw ("Could not resolve update target '$wanted': $($_.Exception.Message)$networkHint Nothing was restarted.")
        }
        Write-Host "Update target commit=$targetCommit (resolved once from '$wanted')."
        $updateExit = Invoke-NexusUpdateStep -Revision $targetCommit -DeploymentRoot $DeploymentRoot -DesktopConfigPath $DesktopConfigPath
        if ($updateExit -ne 0) {
            throw ("Update-WorkflowyNexus.ps1 exited $updateExit for commit $targetCommit; " +
                "nothing was drained or restarted.$networkHint")
        }
        $selected = Get-NexusSelectedCommit -DeploymentRoot $DeploymentRoot
        if ([string]$selected -ne [string]$targetCommit) {
            throw ("Update-WorkflowyNexus.ps1 selected $selected, not the resolved target $targetCommit; " +
                'nothing was drained or restarted.')
        }
        Write-Host "Update selected commit $targetCommit; it is frozen for the successor check."
    }

    $endpoint = Get-NexusRestartEndpoint
    $token = Get-NexusBrokerToken
    $hadDaemon = $false
    $instanceId = $null
    $oldPid = $null
    $fromCommit = '<none>'

    # (1)-(2): the bearer and URL above; observe the instance to drain.
    $snapshot = Invoke-NexusControlRequest -Method GET -Url $endpoint.DrainUrl -Token $token -TimeoutSec 60
    while ($snapshot.StatusCode -eq 200 -and $null -ne $snapshot.Body -and
            (Get-NexusSnapshotValue $snapshot.Body 'phase') -eq 'starting') {
        # The successor's admitted startup refresh can outlast TCP readiness.
        # N06 accepts a drain from running, not starting; observe that existing
        # obligation before opening the handle and making the admission cut.
        Write-Host 'Waiting for the daemon startup refresh before requesting its planned drain.'
        Start-Sleep -Milliseconds 1000
        $next = Invoke-NexusControlRequest -Method GET -Url $endpoint.DrainUrl -Token $token -TimeoutSec 60
        $snapshot = $next
    }
    if ($snapshot.Error) {
        if (-not $targetCommit) { $targetCommit = Get-NexusSelectedCommit -DeploymentRoot $DeploymentRoot }
        Write-Host "Restart: from-commit=$fromCommit to-commit=$targetCommit."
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
        $runningCommit = [string](Get-NexusSnapshotValue $snapshot.Body 'commit')
        if (-not $instanceId -or -not $oldPid) {
            throw ("The daemon snapshot at $($endpoint.DrainUrl) carries no instance_id/pid " +
                "(instance=$instanceId pid=$oldPid phase=$phase commit=$runningCommit); no process identity to wait for.")
        }
        $hadDaemon = $true
        if ($runningCommit) { $fromCommit = $runningCommit }
        if ($SameVersion) {
            if (-not $runningCommit) {
                throw ("The daemon carries no commit; -SameVersion has no running version to reselect. " +
                    'Nothing was drained or restarted.')
            }
            $targetCommit = $runningCommit
        }
        Write-Host "Restart: from-commit=$fromCommit to-commit=$targetCommit."

        if ($SameVersion) {
            $needsSelection = $true
            try {
                $needsSelection = ([string](Get-NexusSelectedCommit -DeploymentRoot $DeploymentRoot) -ne [string]$targetCommit)
            } catch {
                $needsSelection = $true
            }
            if ($needsSelection) {
                Write-Host "Reselecting $targetCommit (no install, no network)."
                Select-NexusRestartVersion -Commit $targetCommit -DeploymentRoot $DeploymentRoot -DesktopConfigPath $DesktopConfigPath
            }
        }

        # (3): the handle is opened before the POST, from the daemon's own pid.
        $process = Open-NexusProcessHandle -ProcessId ([int]$oldPid)
        if ($null -eq $process) {
            Write-Host "Daemon process $oldPid already exited before the drain request; starting the target deployment."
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
            if ([string]::IsNullOrEmpty([string]$acceptedInstance)) {
                throw ("The drain 202 carries no instance_id, so it does not prove instance $instanceId " +
                    "(pid=$oldPid) accepted it. No successor was started.")
            }
            if ([string]$acceptedInstance -ne [string]$instanceId) {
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

    # (7): a daemon answers phase running; verify the frozen target commit and
    # a nonempty new instance. Nothing else counts as success.
    $noted = @{}
    while ($true) {
        $answer = Invoke-NexusControlRequest -Method GET -Url $endpoint.DrainUrl -Token $token -TimeoutSec 5
        if ($answer.StatusCode -eq 404) {
            # A deliberate rollback may start an N06/pre-P2 installation. Its
            # existing read-only restart snapshot still proves commit/instance;
            # never POST that legacy route or weaken the old-process OS wait.
            $legacyUrl = $endpoint.DrainUrl -replace '/_nexus/drain$', '/_nexus/restart'
            $answer = Invoke-NexusControlRequest -Method GET -Url $legacyUrl -Token $token -TimeoutSec 5
        }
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
            if ([string]::IsNullOrEmpty([string]$answerInstance)) {
                throw ("A daemon answers phase=running without an instance_id (pid=$answerPid commit=$commit); " +
                    "its identity cannot be verified as the new successor.")
            }
            if ($hadDaemon -and [string]$answerInstance -eq [string]$instanceId) {
                throw ("A daemon answers phase=running under the drained instance $instanceId (pid=$answerPid commit=$commit); " +
                    "process $oldPid exited but no successor took over.")
            }
            if ([string]$commit -ne [string]$targetCommit) {
                throw ("A daemon answers phase=running with commit=$commit (instance=$answerInstance pid=$answerPid), " +
                    "which is not the target commit $targetCommit.")
            }
            Write-Host "NEXUS is running: commit=$targetCommit instance=$answerInstance pid=$answerPid."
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
