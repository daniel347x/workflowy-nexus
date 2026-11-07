<# TEST ONLY: no listener, daemon, product launcher, or default-show plant.
   The WMI cmd is suspended/no-window; its initial parameter copy preserves
   command/environment/standard handles and selects the owned desktop before
   any execution, then the first wrapper supplies its actual object witness.
   A placement failure stops in the helper before any risky descendant. #>
. (Join-Path $PSScriptRoot 'windows_contract_setup.ps1')
try {
    $run=Join-Path $ownerScratch 'wmi-probe'
    $null=[IO.Directory]::CreateDirectory($run)
    [IO.File]::WriteAllText((Join-Path $run 'stdin.txt'),'')
    $wrapper=Get-NexusFixtureRegistrationCommand 'wmi-probe-wrapper' -RecordParent -ConsoleWitness
    $wrapper+="`n[IO.File]::WriteAllText('"+$run.Replace("'","''")+"\witness-ready','ready');`n"
    $wrapper+="while(-not (Test-Path -LiteralPath '"+$run.Replace("'","''")+"\release')) {Start-Sleep -Milliseconds 20}; exit 0"
    [IO.File]::WriteAllText((Join-Path $run 'run.ps1'),$wrapper)
    Write-NexusFixtureArtifact (Join-Path $run 'run.ps1') 'WMI-first-wrapper'
    $exe=Join-Path $PSHOME 'pwsh.exe'
    $line='{0}{1}{0} /d /s /c {0}{0}{2}{0} -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {0}{3}{0} >{0}{4}{0} 2>{0}{5}{0} <{0}{6}{0}{0}' -f [char]34,$env:ComSpec,$exe,"$run\run.ps1","$run\stdout.log","$run\stderr.log","$run\stdin.txt"
    $result=Invoke-NexusFixtureCimCreate -CommandLine $line -Phase 'wmi-probe-cmd'
    if($result.ReturnValue -ne 0) {throw "real WMI Create returned $($result.ReturnValue)"}
    if(-not (Test-Path -LiteralPath (Join-Path $run 'witness-ready'))) {throw 'WMI first-wrapper actual witness missing'}
    # Issuer owns the OS handle; this controller opens only an exact ledger identity.
    $row=Get-NexusFixtureRecordedProcesses $ownerScratch -WithoutJob|Where-Object {$_.pid -eq $result.ProcessId}|Select-Object -First 1
    $state='';$h=Open-NexusFixtureOwnedHandle $row ([ref]$state)
    try {
        if($h -eq [IntPtr]::Zero -or $state -ne 'matched-live') {throw 'WMI probe own process handle unavailable before release'}
        [IO.File]::WriteAllText((Join-Path $run 'release'),'release')
        if([NexusFixtureNative]::WaitForSingleObject($h,10000) -ne 0){throw 'WMI probe cmd did not exit'}
        [uint32]$code=0
        if(-not [NexusFixtureNative]::GetExitCodeProcess($h,[ref]$code)) {throw 'WMI probe exit code unavailable'}
        Write-NexusFixtureRecord (Join-Path $ownerScratch 'wmi-probe-exit.jsonl') @{
            pid=$row.pid;creation_filetime=$row.creation_filetime;image=$row.executable;exit_code=$code;actual_owned_handle=$true}
        if($code -ne 0) {throw "WMI probe cmd exited $code"}
    }
    finally {if($h -ne [IntPtr]::Zero){$null=[NexusFixtureNative]::CloseHandle($h)}}
    Write-Output 'WMI isolation probe: PASS'
    $contractExit=0
} finally {
    try {Complete-NexusFixtureOwnedProcesses -Scratch $ownerScratch -Exclude @($PID)}
    catch {Write-Output $_;$contractExit=1}
    [IO.File]::WriteAllText((Join-Path $ownerScratch 'exit-code.txt'),[string]$contractExit)
}
