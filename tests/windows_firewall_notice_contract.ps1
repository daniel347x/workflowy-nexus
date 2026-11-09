. (Join-Path $PSScriptRoot 'windows_contract_setup.ps1')
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$base = $env:NEXUS_DEPLOYMENT_TEST_SCRATCH
if (-not $base) { $base = [IO.Path]::GetTempPath() }
$scratch = Join-Path $base ('nexus-firewall-notice-' + [Guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Force -Path $scratch
function Assert($Condition, $Message) { if (-not $Condition) { throw $Message } }
try {
    $readerScript = Join-Path $PSScriptRoot '..\scripts\Read-WorkflowyNexusFirewall.ps1'
    # The real reader script, but every system/firewall read is fake. No rule
    # operation or non-loopback listener occurs in any fixture.
    & {
        param($readerScript)
        # These fakes are called from another script scope; keep their data in
        # one explicitly named fixture object, never that script's locals.
        $global:NexusFirewallNoticeFixture = [pscustomobject]@{
            bindAddress = '0.0.0.0'; rules = @(); failRead = $false; policyReads = 0
            protocol = 'TCP'; localPort = 'Any'; remoteAddress = 'Any'
        }
        function Get-NetTCPConnection { param($State, $LocalPort) [pscustomobject]@{ LocalAddress = $global:NexusFirewallNoticeFixture.bindAddress; OwningProcess = 8123 } }
        function Get-CimInstance { param($ClassName, $Filter) Assert ($Filter -eq 'ProcessId=8123') 'wrong listener owner'; [pscustomobject]@{ ExecutablePath = 'C:\actual-listener\python.exe' } }
        function Get-NetFirewallApplicationFilter {
            param($PolicyStore, $Program)
            $global:NexusFirewallNoticeFixture.policyReads++
            Assert ($Program -eq 'C:\actual-listener\python.exe') 'selected path substituted for actual listening image'
            if ($global:NexusFirewallNoticeFixture.failRead) { throw 'fake access/read failure' }
            [pscustomobject]@{ Program = $Program }
        }
        function Get-NetFirewallRule {
            param([Parameter(ValueFromPipeline)]$InputObject)
            process { $global:NexusFirewallNoticeFixture.rules }
        }
        function Get-NetFirewallPortFilter {
            param([Parameter(ValueFromPipeline)]$InputObject)
            process { [pscustomobject]@{ Protocol = $global:NexusFirewallNoticeFixture.protocol; LocalPort = $global:NexusFirewallNoticeFixture.localPort } }
        }
        function Get-NetFirewallAddressFilter {
            param([Parameter(ValueFromPipeline)]$InputObject)
            process { [pscustomobject]@{ LocalAddress = 'Any'; RemoteAddress = $global:NexusFirewallNoticeFixture.remoteAddress } }
        }
        function Get-NetFirewallInterfaceFilter {
            param([Parameter(ValueFromPipeline)]$InputObject)
            process { [pscustomobject]@{ InterfaceAlias = 'Any' } }
        }
        function Get-NetFirewallInterfaceTypeFilter {
            param([Parameter(ValueFromPipeline)]$InputObject)
            process { [pscustomobject]@{ InterfaceType = 'Any' } }
        }
        function Get-NetFirewallServiceFilter {
            param([Parameter(ValueFromPipeline)]$InputObject)
            process { [pscustomobject]@{ Service = 'Any' } }
        }
        $allow = [pscustomobject]@{ Enabled = 'True'; Direction = 'Inbound'; Profile = 'Private, Public'; Action = 'Allow' }
        $block = [pscustomobject]@{ Enabled = 'True'; Direction = 'Inbound'; Profile = 'Public'; Action = 'Block' }
        $global:NexusFirewallNoticeFixture.rules = @($allow)
        $first = (& $readerScript -Port 18798) | ConvertFrom-Json
        Assert ($first.state -eq 'allowed') "standing Allow was not recognized: $($first | ConvertTo-Json -Compress)"
        $global:NexusFirewallNoticeFixture.remoteAddress = '192.0.2.0/24'
        Assert (((& $readerScript -Port 18798) | ConvertFrom-Json).state -eq 'unknown') 'restricted Allow was treated as broad WSL access'
        $global:NexusFirewallNoticeFixture.remoteAddress = 'Any'
        $global:NexusFirewallNoticeFixture.protocol = 'UDP'
        Assert (((& $readerScript -Port 18798) | ConvertFrom-Json).state -eq 'unknown') 'UDP-only Allow quieted a TCP notice'
        $global:NexusFirewallNoticeFixture.protocol = 'TCP'
        $global:NexusFirewallNoticeFixture.rules = @($allow, $block)
        Assert (((& $readerScript -Port 18798) | ConvertFrom-Json).state -eq 'blocked') 'Block did not win over Allow'
        $global:NexusFirewallNoticeFixture.rules = @()
        $before = $global:NexusFirewallNoticeFixture.policyReads
        Assert (((& $readerScript -Port 18798) | ConvertFrom-Json).state -eq 'unknown') 'pre-Query-User gap was called reachable'
        Assert ($global:NexusFirewallNoticeFixture.policyReads -eq $before + 1) 'missing Allow was polled/retried'
        $global:NexusFirewallNoticeFixture.failRead = $true
        Assert (((& $readerScript -Port 18798) | ConvertFrom-Json).state -eq 'unknown') 'unreadable evidence did not say unknown'
        $global:NexusFirewallNoticeFixture.bindAddress = '127.0.0.1'
        $before = $global:NexusFirewallNoticeFixture.policyReads
        Assert (((& $readerScript -Port 18798) | ConvertFrom-Json).state -eq 'loopback') 'loopback-only bind was not excluded'
        Assert ($global:NexusFirewallNoticeFixture.policyReads -eq $before) 'loopback-only bind read firewall rules'
    } $readerScript

    $module = Import-Module (Join-Path $PSScriptRoot '..\scripts\WorkflowyNexusDeployment.psm1') -Force -PassThru
    & $module {
        param($scratch)
        $script:noticeState = 'allowed'
        $script:noticeReads = 0
        function Read-NexusFirewallEvidence {
            param($Port)
            $script:noticeReads++
            if ($script:noticeState -eq 'throw') { throw 'fake read failed' }
            [pscustomobject]@{ state = $script:noticeState }
        }
        function Get-NexusSelectedDeployment { [pscustomobject]@{ commit = 'selected'; interpreter = 'selected-python'; environment_path = $scratch } }
        function Get-NexusLaunchSettings { @{ WORKFLOWY_API_KEY = 'fake-only' } }
        function Test-NexusListener { $script:listenerProbes++; return $script:listenerProbes -gt 1 }
        function Start-Process { throw 'Start must use the in-process native binding' }
        function Start-NexusNativeDaemon([object]$Deployment) {
            $script:spawns++
            $child = [pscustomobject]@{
                Id = 123; HasExited = $false; ExitCode = 0
                LogPath = (Join-Path $scratch 'workflowy-mcp-server-123.log'); LoggingError = $null
            }
            $child | Add-Member ScriptMethod Refresh { }
            $child | Add-Member ScriptMethod Dispose { }
            $child
        }
        $script:listenerProbes = 0
        $script:spawns = 0
        $script:noticeState = 'blocked'
        $text = (@(& { $null = Start-NexusSelectedDeployment } 6>&1) | ForEach-Object { "$_" }) -join "`n"
        Assert ($text -match 'NEXUS listener ready' -and $text -match 'Windows Firewall may be blocking WSL agents.*desktop.*click Allow') 'new-listener notice missing or readiness changed'
        Assert (@($text -split "`n" | Where-Object { $_ -like 'NEXUS:*' }).Count -eq 1) 'new start printed more than one notice'
        Assert ($script:spawns -eq 1 -and $script:noticeReads -eq 1) 'start repeated its spawn or evidence read'
        $script:noticeState = 'allowed'
        $text = (@(& { $null = Start-NexusSelectedDeployment } 6>&1) | ForEach-Object { "$_" }) -join "`n"
        Assert ($text -match 'A listener already answers' -and $text -notmatch '(?m)^NEXUS:') 'standing Allow changed existing-listener output'
        foreach ($state in @('blocked', 'unknown', 'throw')) {
            $script:noticeState = $state
            $text = (@(& { $null = Start-NexusSelectedDeployment } 6>&1) | ForEach-Object { "$_" }) -join "`n"
            Assert ($text -match 'A listener already answers' -and $text -match 'desktop.*click Allow') 'existing-listener path lost the action line'
            if ($state -ne 'blocked') { Assert ($text -match 'WSL access is unknown') 'unknown read was asserted blocked/allowed' }
            Assert (@($text -split "`n" | Where-Object { $_ -like 'NEXUS:*' }).Count -eq 1) 'existing start printed more than one notice'
        }
        $before = $script:noticeReads
        $null = Start-NexusSelectedDeployment -DryRun
        Assert ($script:noticeReads -eq $before -and $script:spawns -eq 1) 'dry run read policy or respawned'
    } $scratch

    # Real public entrypoint(s), real bounded reader process, faked firewall
    # file. CIM redirects ALL streams exactly like docs/DEPLOYMENT.md.
    $copy = Join-Path $scratch 'scripts'
    $root = Join-Path $scratch 'deployment'
    $null = New-Item -ItemType Directory -Force -Path $copy, $root
    foreach ($name in @('WorkflowyNexusDeployment.psm1', 'Start-WorkflowyNexusDaemon.ps1', 'Get-WorkflowyNexusDeployment.ps1', 'Restart-WorkflowyNexusDaemon.ps1')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot "..\scripts\$name") -Destination $copy
        Write-NexusFixtureArtifact (Join-Path $copy $name) 'firewall-source'
    }
    $record = @{ schema_version = 1; commit = ('a' * 40); interpreter = 'never-spawned'; environment_path = $root }
    [IO.File]::WriteAllText((Join-Path $root 'selected.json'), ($record | ConvertTo-Json))
    foreach ($scenario in @('blocked', 'allowed', 'unknown', 'failed', 'slow', 'restart')) {
        $state = if ($scenario -eq 'restart') { 'blocked' } else { $scenario }
        $fakeReader = if ($state -eq 'slow') { 'Start-Sleep -Seconds 30' }
            elseif ($state -eq 'failed') { 'exit 7' }
            else { "'{`"state`":`"$state`"}'" }
        $fakeReader = (Get-NexusFixtureRegistrationCommand "firewall-reader-$scenario" -ConsoleWitness) + $fakeReader
        [IO.File]::WriteAllText((Join-Path $copy 'Read-WorkflowyNexusFirewall.ps1'), $fakeReader)
        Write-NexusFixtureArtifact (Join-Path $copy 'Read-WorkflowyNexusFirewall.ps1') "reader-$scenario"
        $run = Join-Path $scratch $scenario
        $null = New-Item -ItemType Directory -Force -Path $run
        [IO.File]::WriteAllText((Join-Path $run 'stdin.txt'), '')
        $wrapper = @'
$ErrorActionPreference = 'Stop'
$server = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$server.Start()
$env:WORKFLOWY_MCP_HTTP_PORT = [string]$server.LocalEndpoint.Port
$env:WORKFLOWY_MCP_HTTP_DIAL_HOST = '127.0.0.1'
$env:WORKFLOWY_BROKER_TOKEN = 'fake-only'
$env:APPDATA = '__RUN__'
$env:USERPROFILE = '__RUN__'
$code = 1
try {
    if ('__SCENARIO__' -eq 'restart') {
        . '__COPY__\Restart-WorkflowyNexusDaemon.ps1'
        $script:controlReads = 0
        function Invoke-NexusControlRequest {
            $script:controlReads++
            if ($script:controlReads -eq 1) { return [pscustomobject]@{ Error = 'fake absent old daemon'; StatusCode = $null; Body = $null } }
            [pscustomobject]@{ Error = $null; StatusCode = 200; Body = [pscustomobject]@{ phase = 'running'; instance_id = 'fake-successor'; pid = 123; daemon = [pscustomobject]@{ commit = ('a' * 40) } } }
        }
        Invoke-NexusRestart -SameVersion -DeploymentRoot '__ROOT__' -ApiKey 'fake-only' -DesktopConfigPath '__RUN__\absent.json'
        $code = 0
    } else {
        & '__COPY__\Start-WorkflowyNexusDaemon.ps1' -DeploymentRoot '__ROOT__' -ApiKey 'fake-only' -DesktopConfigPath '__RUN__\absent.json'
        $code = $LASTEXITCODE
    }
} catch { Write-Output $_.Exception.Message }
finally {
    $server.Stop()
    [IO.File]::WriteAllText('__RUN__\exit.txt', [string]$code)
}
exit $code
'@
        $wrapper = $wrapper.Replace('__RUN__', $run).Replace('__COPY__', $copy).Replace('__ROOT__', $root).Replace('__SCENARIO__', $scenario)
        # WMI does not inherit our process environment. The literal scratch in
        # this first-statement hook owns both wrapper and cmd before work; only
        # then establish the private environment for its reader descendants.
        $isolate = @'
foreach($entry in @(Get-ChildItem Env:WORKFLOWY_*)) {Remove-Item -LiteralPath "Env:$($entry.Name)"}
foreach($name in @('LOCALAPPDATA','APPDATA','USERPROFILE','HOME','XDG_STATE_HOME','XDG_CONFIG_HOME','XDG_DATA_HOME')) {
    [Environment]::SetEnvironmentVariable($name,(Join-Path $env:NEXUS_FIXTURE_SCRATCH $name),'Process')
}
$env:TEMP=Join-Path $env:NEXUS_FIXTURE_SCRATCH 'temp'; $env:TMP=$env:TEMP
'@
        $wrapper = (Get-NexusFixtureRegistrationCommand "firewall-wrapper-$scenario" -RecordParent -ConsoleWitness) + $isolate + "`n" + $wrapper
        [IO.File]::WriteAllText((Join-Path $run 'run.ps1'), $wrapper)
        Write-NexusFixtureArtifact (Join-Path $run 'run.ps1') "wrapper-$scenario"
        $exe = Join-Path $PSHOME 'pwsh.exe'
        $line = '{0}{1}{0} /d /s /c {0}{0}{2}{0} -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {0}{3}{0} >{0}{4}{0} 2>{0}{5}{0} <{0}{6}{0}{0}' -f [char]34,$env:ComSpec,$exe,"$run\run.ps1","$run\stdout.log","$run\stderr.log","$run\stdin.txt"
        $launched = Invoke-NexusFixtureCimCreate -CommandLine $line -Phase "firewall-cmd-$scenario"
        Assert ($launched.ReturnValue -eq 0) "CIM fixture did not detach (ReturnValue=$($launched.ReturnValue))"
        $wrapperProcess = Get-Process -Id $launched.ProcessId -ErrorAction SilentlyContinue
        $deadline = [DateTime]::UtcNow.AddSeconds(25)
        while (-not (Test-Path -LiteralPath (Join-Path $run 'exit.txt'))) {
            if ([DateTime]::UtcNow -gt $deadline) { throw "CIM fixture $scenario did not finish" }
            Start-Sleep -Milliseconds 100
        }
        if ($wrapperProcess) { Assert ($wrapperProcess.WaitForExit(5000)) 'CIM wrapper did not exit after recording completion' }
        $log = [IO.File]::ReadAllText((Join-Path $run 'stdout.log'))
        $errors = [IO.File]::ReadAllText((Join-Path $run 'stderr.log'))
        Assert ([IO.File]::ReadAllText((Join-Path $run 'exit.txt')) -eq '0') "notice changed $scenario exit code: $log $errors"
        if ($state -eq 'allowed') { Assert ($log -notmatch '(?m)^NEXUS:') 'standing Allow added detached output' }
        else {
            Assert (@($log -split "`n" | Where-Object { $_ -like 'NEXUS:*' }).Count -eq 1) "missing/duplicate $scenario notice in detached stdout.log"
            Assert ($log -match 'desktop.*click Allow') 'detached notice lost the action'
            if ($state -ne 'blocked') { Assert ($log -match 'WSL access is unknown') 'failed/slow read was not unknown' }
        }
        if ($scenario -eq 'restart') { Assert ($log -match 'NEXUS is running: commit=') 'Restart did not retain its own success output' }
        $identities=@(Get-NexusFixtureRecordedProcesses $env:NEXUS_FIXTURE_SCRATCH -WithoutJob)
        Assert (@($identities|Where-Object {$_.phase -eq "firewall-wrapper-$scenario"}).Count -eq 1) 'CIM wrapper first-statement identity missing'
        Assert (@($identities|Where-Object {$_.phase -eq "firewall-reader-$scenario"}).Count -eq 1) 'CIM reader first-statement identity missing'
        # Windows can reuse a PID between these sequential cases. Join the
        # exact case/birth/image and provider interval, never PID alone.
        $cmdIdentities=@($identities|Where-Object {$_.pid -eq $launched.ProcessId -and $_.phase -ceq "firewall-cmd-$scenario"})
        Assert ($cmdIdentities.Count -eq 1) 'CIM case-specific cmd identity missing or ambiguous'
        $cmdIdentity=$cmdIdentities[0]
        $methods=@(Get-Content -LiteralPath (Join-Path $ownerScratch 'cim-method-results.jsonl')|
            ForEach-Object {$_|ConvertFrom-Json}|Where-Object {$_.pid -eq $launched.ProcessId -and $_.phase -ceq "firewall-cmd-$scenario"})
        Assert ($methods.Count -eq 1 -and $methods[0].return_value -eq 0) 'real WMI method result is not bound to this case'
        Assert ($cmdIdentity.creation_filetime -ge $methods[0].not_before -and $cmdIdentity.creation_filetime -le $methods[0].returned_at) 'CIM cmd birth is outside the exact provider interval'
        $parentRecord=Get-Content -LiteralPath (Join-Path $ownerScratch "process-records\$($cmdIdentity.pid)-$($cmdIdentity.creation_filetime).json") -Raw|ConvertFrom-Json
        Assert ($parentRecord.spawn_kind -ceq 'CIM-hidden-cmd-recorded-by-first-wrapper-statement' -and
            $parentRecord.pid -eq $cmdIdentity.pid -and $parentRecord.creation_filetime -eq $cmdIdentity.creation_filetime -and
            $parentRecord.executable -ieq $cmdIdentity.executable) 'first-wrapper parent record differs from the exact owned cmd'
        Write-NexusFixtureRecord (Join-Path $env:NEXUS_FIXTURE_SCRATCH 'cim-coverage.jsonl') @{
            scenario=$scenario;creator='real-Win32_Process.Create';hidden_startup=$true;
            explicit_scratch=$true;wrapper_recorded=$true;reader_recorded=$true;cmd_pid=$launched.ProcessId;
            cmd_creation_filetime=$cmdIdentity.creation_filetime;cmd_image=$cmdIdentity.executable;
            provider_not_before=$methods[0].not_before;provider_returned_at=$methods[0].returned_at}
        if ($env:NEXUS_DEPLOYMENT_TEST_EVIDENCE) {
            $destination = Join-Path $env:NEXUS_DEPLOYMENT_TEST_EVIDENCE $scenario
            $null = New-Item -ItemType Directory -Force -Path $destination
            foreach ($name in @('stdout.log', 'stderr.log', 'exit.txt')) { Copy-Item -LiteralPath (Join-Path $run $name) -Destination $destination -Force }
        }
    }
    Write-Output 'firewall notice contract: PASS'
    $contractExit=0
} finally {
    Remove-Variable -Name NexusFirewallNoticeFixture -Scope Global -ErrorAction SilentlyContinue
    # Keep this owned scenario tree, including failure stdout/stderr and exact
    # generated sources. The program's cited-file manifest and C's last-reader
    # release own its removal; finally must not erase an uncollected red.
    try { Complete-NexusFixtureOwnedProcesses -Scratch $ownerScratch -Exclude @($PID) }
    catch { Write-Output $_; $contractExit=1 }
    [IO.File]::WriteAllText((Join-Path $ownerScratch 'exit-code.txt'),[string]$contractExit)
}
