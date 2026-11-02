<#
.SYNOPSIS
  Read the selected SHA/environment/interpreter, without starting anything.
.DESCRIPTION
  -AsJson emits only JSON on stdout; exit 0 success, 1 missing/unreadable record.
  The same schema is directly readable at <DeploymentRoot>\selected.json.
#>
param([string]$DeploymentRoot, [switch]$AsJson)
$ErrorActionPreference = 'Stop'
try {
    Import-Module (Join-Path $PSScriptRoot 'WorkflowyNexusDeployment.psm1') -Force
    $deployment = Get-NexusSelectedDeployment $DeploymentRoot
    if ($AsJson) { $deployment | ConvertTo-Json -Depth 20 }
    else { $deployment }
    exit 0
} catch { Write-Error -ErrorAction Continue $_; exit 1 }
