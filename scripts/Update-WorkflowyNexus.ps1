<#
.SYNOPSIS
  Install/warm and select a chosen NEXUS commit. Never restart anything.
.DESCRIPTION
  -Revision main resolves main ONCE. A full SHA selects exactly that commit.
  A previously installed SHA is selected as-is (offline rollback, no uv/git).
  Each deployment owns Python, a copied dependency environment and a freeze
  receipt outside uv's cache. Existing completed deployments are never rebuilt.
  Desktop and discovered Windows Claude Code shim entries are aligned with the
  selected executable; -ShimConfigPath adds other local JSON host configs.
  First-time adoption is this same command; no existing selection is required.
  Source precedence (update ONLY): -Source, WORKFLOWY_NEXUS_SOURCE, Desktop's
  preserved source env/legacy --from, then the GitHub repository URL.
#>
param(
    [string]$Revision,
    [string]$Source,
    [string]$DeploymentRoot,
    [string]$PythonVersion = '3.13.7',
    [string]$UvPath = 'uv',
    [string]$DesktopConfigPath,
    [string[]]$ShimConfigPath
)
$ErrorActionPreference = 'Stop'
try {
    Import-Module (Join-Path $PSScriptRoot 'WorkflowyNexusDeployment.psm1') -Force
    $deployment = Install-NexusDeployment @PSBoundParameters
    Write-Host "Selected NEXUS $($deployment.commit): $($deployment.environment_path)"
    Write-Host 'Nothing restarted. This selection takes effect on the next daemon/shim start.'
    exit 0
} catch { Write-Error -ErrorAction Continue $_; exit 1 }
