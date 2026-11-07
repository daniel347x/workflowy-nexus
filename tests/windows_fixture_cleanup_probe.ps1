<# Deliberate test failure: a child exists before its creator writes a ledger.
   The child remains suspended/hidden; no daemon or upstream work is involved. #>
param([string]$Scratch)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'windows_contract_setup.ps1')
$rejected=$false
try { $null=Register-NexusFixtureCimProcess -ProcessId $PID -Scratch $Scratch -Phase 'not-a-CIM-child' -ParentRecordBudgetMs 1 }
catch {
    if($_.Exception.Message -notmatch 'CIM ownership not established') {throw}
    $rejected=$true
}
if(-not $rejected) {throw 'an unrelated current PID was adopted as a CIM child'}
Write-NexusFixtureRecord (Join-Path $Scratch 'cim-adoption-checks.jsonl') @{
    unrelated_pid_rejected=$rejected;process_still_running=$true;pid=$PID}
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
