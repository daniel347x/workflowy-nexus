# Read-only, one-shot evidence for the start command. Its caller bounds this
# optional observation; nothing here changes rules or decides startup success.
param([int]$Port)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$WarningPreference = 'SilentlyContinue'
try {
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction Stop)
    if (-not $listeners.Count) { throw 'No listening image could be observed.' }
    $external = @($listeners | Where-Object { -not [Net.IPAddress]::IsLoopback([Net.IPAddress]::Parse($_.LocalAddress)) })
    if (-not $external.Count) {
        @{ state = 'loopback' } | ConvertTo-Json -Compress
        exit 0
    }
    $owners = @($external.OwningProcess | Select-Object -Unique)
    if ($owners.Count -ne 1) { throw 'The non-loopback listener image is ambiguous.' }
    $image = (Get-CimInstance Win32_Process -Filter "ProcessId=$($owners[0])" -ErrorAction Stop).ExecutablePath
    if (-not $image) { throw 'The listening image path is unavailable.' }
    $applications = @(Get-NetFirewallApplicationFilter -PolicyStore ActiveStore -Program $image -ErrorAction Stop)
    $rules = @($applications | Get-NetFirewallRule -ErrorAction Stop | Where-Object {
        [string]$_.Enabled -eq 'True' -and [string]$_.Direction -eq 'Inbound' -and
        [string]$_.Profile -match '\b(Public|Any)\b'
    })
    $allowed = $false
    $blocked = $false
    foreach ($rule in $rules) {
        $portFilter = $rule | Get-NetFirewallPortFilter -ErrorAction Stop
        if ([string]$portFilter.Protocol -notin @('TCP', '6', 'Any', '256')) { continue }
        $matchesPort = $false
        foreach ($entry in @($portFilter.LocalPort)) {
            if ($entry -eq 'Any' -or $entry -eq [string]$Port) { $matchesPort = $true }
            elseif ($entry -match '^(\d+)-(\d+)$' -and $Port -ge [int]$Matches[1] -and $Port -le [int]$Matches[2]) { $matchesPort = $true }
        }
        if (-not $matchesPort) { continue }
        if ([string]$rule.Action -eq 'Block') { $blocked = $true; continue }
        if ([string]$rule.Action -ne 'Allow') { continue }
        # A restricted Allow is not enough evidence to quiet the notice. The
        # normal standing image Allow covers Public TCP without these scopes.
        $addresses = $rule | Get-NetFirewallAddressFilter -ErrorAction Stop
        $interfaces = $rule | Get-NetFirewallInterfaceFilter -ErrorAction Stop
        $interfaceType = $rule | Get-NetFirewallInterfaceTypeFilter -ErrorAction Stop
        $service = $rule | Get-NetFirewallServiceFilter -ErrorAction Stop
        if (@($addresses.LocalAddress) -contains 'Any' -and @($addresses.RemoteAddress) -contains 'Any' -and
            @($interfaces.InterfaceAlias) -contains 'Any' -and [string]$interfaceType.InterfaceType -eq 'Any' -and
            [string]$service.Service -eq 'Any') { $allowed = $true }
    }
    # Block wins over Allow. Missing rules/Allow is deliberately UNKNOWN, not a
    # claim that WSL was probed. In particular this covers the ~2-second gap
    # before Windows creates a new image's Query User Block: no sleep or retry.
    $state = if ($blocked) { 'blocked' } elseif ($allowed) { 'allowed' } else { 'unknown' }
    @{ state = $state } | ConvertTo-Json -Compress
} catch {
    @{ state = 'unknown'; reason = $_.Exception.Message } | ConvertTo-Json -Compress
}
