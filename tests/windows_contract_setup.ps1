<# Dot-sourced by the original -File contract entries: preserve their scope. #>
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'windows_hidden_fixture.ps1')
$ownerScratch=$env:NEXUS_FIXTURE_SCRATCH
$contractExit=1
foreach($entry in @(Get-ChildItem Env:WORKFLOWY_*)) { Remove-Item -LiteralPath "Env:$($entry.Name)" }
foreach($name in @('LOCALAPPDATA','APPDATA','USERPROFILE','HOME','XDG_STATE_HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','XDG_CACHE_HOME')) {
    [Environment]::SetEnvironmentVariable($name,(Join-Path $ownerScratch $name),'Process')
}
$env:TEMP=Join-Path $ownerScratch 'temp'; $env:TMP=$env:TEMP
$null=New-Item -ItemType Directory -Force -Path $env:TEMP
$env:NEXUS_RESTART_TEST_SCRATCH=$ownerScratch
$env:NEXUS_DEPLOYMENT_TEST_SCRATCH=$ownerScratch
$env:NEXUS_DEPLOYMENT_TEST_EVIDENCE=Join-Path $ownerScratch 'firewall-evidence'
$global:NexusFixtureGit=(Get-Command git.exe -ErrorAction Stop).Source
$global:NexusFixtureGitCount=0
function global:git {
    $global:NexusFixtureGitCount++
    $record=Start-NexusHiddenFixtureProcess -Executable $global:NexusFixtureGit -Arguments $args `
        -WorkingDirectory ([Environment]::CurrentDirectory) -Scratch $env:NEXUS_FIXTURE_SCRATCH -Phase "git-$global:NexusFixtureGitCount"
    $result=Wait-NexusHiddenFixtureProcess $record $env:NEXUS_FIXTURE_SCRATCH
    $global:LASTEXITCODE=$result.ExitCode
    if ($result.Error) { [Console]::Error.Write($result.Error) }
    if ($result.Output) { $result.Output.TrimEnd("`r","`n") -split "`r?`n" }
}
