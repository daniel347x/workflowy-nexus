<#
.SYNOPSIS
  Start the selected, installed NEXUS environment; never install or update.
.DESCRIPTION
  Creates its real base interpreter DETACHED in the selected venv context,
  with stdout/stderr on its actual-PID append log before the interpreter runs.
  Returns when the listener answers (or exits nonzero if startup fails). No uv,
  git, GitHub, prompt, new timeout, drain, or running-daemon replacement.
  API/config precedence: parameter, environment, Desktop workflowy env block.
  First installation and explicit updates: Update-WorkflowyNexus.ps1 -Revision
  main (resolved once), or -Revision <full 40-hex SHA>. Updates do not restart.
.PARAMETER DeploymentRoot
  Default: WORKFLOWY_NEXUS_DEPLOYMENT_ROOT or %LOCALAPPDATA%\workflowy-nexus.
.PARAMETER DryRun
  Print the selected SHA/interpreter without starting anything.
#>
param(
    [string]$ApiKey,
    [string]$NexusConfig,
    [string]$DeploymentRoot,
    [string]$DesktopConfigPath,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
try {
    Import-Module (Join-Path $PSScriptRoot 'WorkflowyNexusDeployment.psm1') -Force
    $null = Start-NexusSelectedDeployment @PSBoundParameters
    exit 0
} catch { Write-Error -ErrorAction Continue $_; exit 1 }
