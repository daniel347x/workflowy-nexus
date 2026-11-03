<# Deliberate test failure: a child exists before its creator writes a ledger.
   The child remains suspended/hidden; no daemon or upstream work is involved. #>
param([string]$Scratch)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'windows_contract_setup.ps1')
$exe=Join-Path $PSHOME 'pwsh.exe'
$line=(ConvertTo-NexusFixtureArgument $exe)+' -NoProfile -NonInteractive -Command "Start-Sleep -Seconds 300"'
$job=Get-NexusFixtureJobName $Scratch
$child=[NexusFixtureNative]::Start($exe,$line,$Scratch,(Join-Path $Scratch 'pending.stdout.log'),
    (Join-Path $Scratch 'pending.stderr.log'),$null,$job)
# Intentionally do NOT resume, register or close this child: the external
# observer fails here. Kernel membership must recover its exact identity.
[IO.File]::WriteAllText((Join-Path $Scratch 'pending-child-ready.json'),(@{
    pid=$child.pid;creation_filetime=[NexusFixtureNative]::Created($child.process);job_name=$job;
    suspended=$true;before_heavy_import=$true}|ConvertTo-Json))
while($true) {Start-Sleep -Milliseconds 100}
