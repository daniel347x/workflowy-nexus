<# TEST ONLY: file-graph cases invoked after the shared exit controller's setup.
   The generated C# is exactly the current binding plus four observation calls
   and an observer delegate. Removing those calls/delegate and the namespace
   alias reconstructs the original bytes. No product flag or API is replaced. #>

function Invoke-NexusLaunchFileCases([object]$Module,[string]$Python,[string]$Base,[string]$Root,
    [string[]]$Scenarios=@('normal','collision','rename-handle','locked-collision','lifetime','open')) {
    $source=& $Module {$script:NexusNativeLaunchSource}
    $originalPath=Join-Path $Root 'original-current-binding.cs'
    [IO.File]::WriteAllText($originalPath,$source);Write-NexusFixtureArtifact $originalPath 'original-binding-before-observation'
    $observed=$source.Replace('namespace WorkflowyNexus.Native','namespace WorkflowyNexus.FileObserved')
    $seams=@(
        @('logPath = pendingPath;',
          'logPath = pendingPath; NexusLaunchFileProbe.Report("opened", 0, IntPtr.Zero, IntPtr.Zero, logPath);'),
        @('ownedHandles.Add(threadHandle);',
          'ownedHandles.Add(threadHandle); NexusLaunchFileProbe.Report("created", processInfo.dwProcessId, processHandle, threadHandle, logPath);'),
        @('IntPtr lifetime = NativeMethods.CreateFileW(logPath,',
          'NexusLaunchFileProbe.Report("lifetime", processInfo.dwProcessId, processHandle, threadHandle, logPath); IntPtr lifetime = NativeMethods.CreateFileW(logPath,'),
        @('uint resumeResult = NativeMethods.ResumeThread(threadHandle);',
          'NexusLaunchFileProbe.Report("resume", processInfo.dwProcessId, processHandle, threadHandle, logPath); uint resumeResult = NativeMethods.ResumeThread(threadHandle);'))
    foreach($seam in $seams) {
        Assert ([regex]::Matches($observed,[regex]::Escape($seam[0])).Count -eq 1) ('exact native observation seam is unavailable: '+$seam[0])
        $observed=$observed.Replace($seam[0],$seam[1])
    }
    $reconstructed=$observed
    for($index=$seams.Count-1;$index -ge 0;$index--){$reconstructed=$reconstructed.Replace($seams[$index][1],$seams[$index][0])}
    $reconstructed=$reconstructed.Replace('namespace WorkflowyNexus.FileObserved','namespace WorkflowyNexus.Native')
    Assert ($reconstructed -ceq $source) 'observation removal does not reconstruct exact current binding'
    $bridge=@'
public static class NexusLaunchFileProbe {
    public static System.Action<string,uint,System.IntPtr,System.IntPtr,string> Observer;
    public static void Report(string stage,uint pid,System.IntPtr process,System.IntPtr thread,string path) {
        Observer(stage,pid,process,thread,path);
    }
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern System.IntPtr GetStdHandle(int kind);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern bool SetStdHandle(int kind,System.IntPtr handle);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern bool SetHandleInformation(System.IntPtr handle,uint mask,uint flags);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true,CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
    public static extern System.IntPtr CreateSemaphoreW(System.IntPtr attributes,int initial,int maximum,string name);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true,CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
    public static extern System.IntPtr CreateWaitableTimerW(System.IntPtr attributes,bool manual,string name);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true,CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
    public static extern System.IntPtr CreateJobObjectW(System.IntPtr attributes,string name);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true,CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
    public static extern System.IntPtr CreateFileMappingW(System.IntPtr file,System.IntPtr attributes,uint protect,uint maximumHigh,uint maximumLow,string name);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern System.IntPtr CreateIoCompletionPort(System.IntPtr file,System.IntPtr existing,System.IntPtr key,uint concurrency);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern uint GetThreadId(System.IntPtr handle);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    static extern bool GetFileInformationByHandleEx(System.IntPtr handle,int kind,System.IntPtr buffer,uint size);
    public static string FileId(System.IntPtr handle) {
        System.IntPtr buffer=System.Runtime.InteropServices.Marshal.AllocHGlobal(24);
        try {
            if(!GetFileInformationByHandleEx(handle,18,buffer,24))
                throw new System.ComponentModel.Win32Exception(System.Runtime.InteropServices.Marshal.GetLastWin32Error());
            byte[] bytes=new byte[24];System.Runtime.InteropServices.Marshal.Copy(buffer,bytes,0,24);
            return System.Convert.ToHexString(bytes).ToLowerInvariant();
        } finally {System.Runtime.InteropServices.Marshal.FreeHGlobal(buffer);}
    }
}
'@
    $path=Join-Path $Root 'observed-current-binding.cs'
    [IO.File]::WriteAllText($path,($observed+"`n"+$bridge));Write-NexusFixtureArtifact $path 'file-observation-source-before-compile'
    [IO.File]::WriteAllText((Join-Path $Root 'binding-observation-parity.json'),(@{
        original_sha256=[Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($source))).ToLowerInvariant();
        reconstructed_exact=$true;observation_calls=4;product_flags_unchanged=$true;product_api_calls_unchanged=$true;
        qualification_scope='observed current-source binding, not installed revision or an uninstrumented pre-resume observation'}|ConvertTo-Json))
    Add-Type -TypeDefinition ($observed+"`n"+$bridge) -Language CSharp
    $rows=[Collections.Generic.List[object]]::new()
    foreach($scenario in $Scenarios) {
        $case=Join-Path $Root ('powershell-'+$scenario);$null=New-Item -ItemType Directory -Path $case
        $directory=Join-Path $case 'logs'
        if($scenario -eq 'open'){[IO.File]::WriteAllText($directory,'owned path is a file, not a directory')}
        $env:D2_FILE_CASE_ROOT=$case;$env:D2_FILE_SCENARIO=$scenario;$env:WORKFLOWY_LOG_DIR=$directory
        $sentinels=[Collections.Generic.List[object]]::new();$originals=@{};$locks=[Collections.Generic.List[object]]::new()
        $parentHook=$env:__PYVENV_LAUNCHER__
        $state=@{}
        $objectOwners=[Collections.Generic.List[IDisposable]]::new();$objectSpec=''
        $aclBackup=$null;$aclEvidence=$null
        $descriptor=$null
        try {
            foreach($entry in @(@('stdout',-11),@('stderr',-12),@('extra',0))) {
                $stream=[IO.File]::Open((Join-Path $case ('parent-'+$entry[0]+'.bin')),[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::ReadWrite)
                $handle=$stream.SafeFileHandle.DangerousGetHandle()
                Assert ([NexusLaunchFileProbe]::SetHandleInformation($handle,1,1)) 'cannot mark owned sentinel inheritable'
                $sentinels.Add(@{stream=$stream;handle=$handle;file_id_hex=[NexusLaunchFileProbe]::FileId($handle)})
                if($entry[1] -ne 0) {
                    $originals[$entry[1]]=[NexusLaunchFileProbe]::GetStdHandle($entry[1])
                    Assert ([NexusLaunchFileProbe]::SetStdHandle($entry[1],$handle)) 'cannot install owned caller-original sentinel'
                }
            }
            if($scenario -eq 'acl') {
                $null=New-Item -ItemType Directory -Force -Path $directory
                $aclSid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
                $aclBackup=Join-Path $case 'acl-backup.txt'
                & icacls.exe $directory /save $aclBackup /c | Out-Null
                Assert ($LASTEXITCODE -eq 0) 'cannot save owned directory ACL'
                $originalSddl=(Get-Acl -LiteralPath $directory).GetSecurityDescriptorSddlForm('All')
                # Append data alone is denied; WRITE_DAC/WRITE_OWNER/DELETE
                # remain available for exact restoration without elevation.
                & icacls.exe $directory /deny ('*'+$aclSid+':WD') /c | Out-Null
                Assert ($LASTEXITCODE -eq 0) 'cannot apply owned directory ACL denial'
            }
            if($scenario -eq 'objects') {
                $event=[Threading.EventWaitHandle]::new($false,[Threading.EventResetMode]::ManualReset)
                $mutex=[Threading.Mutex]::new($false)
                $pipe=[IO.Pipes.AnonymousPipeServerStream]::new([IO.Pipes.PipeDirection]::Out,[IO.HandleInheritability]::Inheritable)
                $guard=[IO.File]::Open((Join-Path $case 'sentinel-guard.lock'),[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::ReadWrite)
                $guard.WriteByte(71);$guard.Position=0;$guard.Lock(0,1)
                foreach($owner in @($event,$mutex,$pipe,$guard)){$objectOwners.Add($owner)}
                $objects=@{event=$event.SafeWaitHandle.DangerousGetHandle();mutex=$mutex.SafeWaitHandle.DangerousGetHandle();
                    pipe_read=$pipe.ClientSafePipeHandle.DangerousGetHandle();pipe_write=$pipe.SafePipeHandle.DangerousGetHandle();
                    guard=$guard.SafeFileHandle.DangerousGetHandle()}
                $objects['semaphore']=[NexusLaunchFileProbe]::CreateSemaphoreW([IntPtr]::Zero,1,1,$null)
                $objects['waitable_timer']=[NexusLaunchFileProbe]::CreateWaitableTimerW([IntPtr]::Zero,$true,$null)
                $objects['job']=[NexusLaunchFileProbe]::CreateJobObjectW([IntPtr]::Zero,$null)
                $objects['section']=[NexusLaunchFileProbe]::CreateFileMappingW([IntPtr]::new(-1),[IntPtr]::Zero,4,0,4096,$null)
                $objects['io_completion']=[NexusLaunchFileProbe]::CreateIoCompletionPort([IntPtr]::new(-1),[IntPtr]::Zero,[IntPtr]::Zero,1)
                foreach($name in @('semaphore','waitable_timer','job','section','io_completion')) {
                    Assert ($objects[$name] -ne [IntPtr]::Zero) ('cannot create owned native object sentinel: '+$name)
                    $objectOwners.Add([Microsoft.Win32.SafeHandles.SafeWaitHandle]::new($objects[$name],$true))
                }
                $numeric=@{}
                foreach($name in $objects.Keys) {
                    Assert ([NexusLaunchFileProbe]::SetHandleInformation($objects[$name],1,1)) 'cannot mark actual object sentinel inheritable'
                    $numeric[$name]=$objects[$name].ToInt64()
                }
                $parent=[Diagnostics.Process]::GetCurrentProcess()
                $objectSpec=Join-Path $case 'objects.json'
                [IO.File]::WriteAllText($objectSpec,(@{parent=@{pid=$PID;creation_filetime=$parent.StartTime.ToUniversalTime().ToFileTimeUtc();
                    executable=$parent.MainModule.FileName};sentinels=$numeric}|ConvertTo-Json -Depth 8))
                $env:D2_NATIVE_OBJECT_PROBE='Ω 🗡️ = value with spaces'
                $env:D2_NATIVE_OBJECT_EMPTY=''
                $env:D2_NATIVE_OBJECT_COMPLEX='leading = equals, quote " and backslash \ with 雪'
            }
            [NexusLaunchFileProbe]::Observer={param($Stage,$TargetId,$ProcessHandle,$ThreadHandle,$FilePath)
                if($Stage -eq 'opened' -and $scenario -eq 'rename-handle') {
                    $locks.Add([IO.File]::Open($FilePath,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::ReadWrite))
                }
                if($Stage -eq 'created') {
                    $birth=[NexusFixtureNative]::Created($ProcessHandle)
                    $image=[NexusFixtureNative]::Image($ProcessHandle)
                    Assert ($image -ieq $Base) 'file case is not the allowed actual interpreter'
                    $state.pid=[int]$TargetId;$state.birth=$birth;$state.handle=$ProcessHandle
                    Write-NexusFixtureRecord (Join-Path $Scratch 'owned-processes.jsonl') @{
                        schema=1;lane_id=(Split-Path $Scratch -Leaf);phase=('file-powershell-'+$scenario);pid=[int]$TargetId;
                        parent_pid=$PID;creation_filetime=$birth;executable=$image;source_root=$SourceRoot;
                        spawn_kind='observed-current-native-binding';before_resume=$true;job_name=(Get-NexusFixtureJobName $Scratch)}
                    $null=Write-NexusFixtureStationPrecheck $Scratch ('file-'+$scenario) $TargetId $birth $image
                    [IO.File]::WriteAllText((Join-Path $case 'created.json'),(@{pid=[int]$TargetId;creation_filetime=$birth;
                        image=$image;actual_process_handle=$ProcessHandle.ToInt64();primary_thread_handle=$ThreadHandle.ToInt64();
                        primary_thread_id=[NexusLaunchFileProbe]::GetThreadId($ThreadHandle);before_resume=$true}|ConvertTo-Json))
                    Invoke-NexusLaunchFileSnapshot $Python $Base $TargetId $birth (Join-Path $case 'created-snapshot.json') ('file-created-'+$scenario) $objectSpec (Join-Path $case 'created-objects.json')
                    if($scenario -in @('collision','locked-collision')) {
                        $old=Join-Path $directory "workflowy-mcp-server-$TargetId.log"
                        [IO.File]::WriteAllBytes($old,[byte[]](85,48,50,45,67,79,76,76,73,68,69,68,45,79,76,68,0,255,10))
                        if($scenario -eq 'locked-collision'){$locks.Add([IO.File]::Open($old,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::ReadWrite))}
                    }
                }
                if($Stage -eq 'lifetime' -and $scenario -eq 'lifetime') {
                    $locks.Add([IO.File]::Open($FilePath,[IO.FileMode]::Open,[IO.FileAccess]::Write,[IO.FileShare]::Write))
                }
                if($Stage -eq 'resume') {
                    Invoke-NexusLaunchFileSnapshot $Python $Base $TargetId $state.birth (Join-Path $case 'suspended.json') ('file-resume-'+$scenario) $objectSpec (Join-Path $case 'suspended-objects.json')
                }
            }
            [string[]]$argv=@($Python,'-I','-m','windows_launch_file_fixture')
            if($scenario -eq 'objects') {
                $argv+=@('argument Ω 🗡️ with spaces','','quote " and backslash \ and = equals','尾部')
                $expected=@{}
                foreach($entry in [Environment]::GetEnvironmentVariables().GetEnumerator()) {
                    if($entry.Key -ine '__PYVENV_LAUNCHER__'){$expected[[string]$entry.Key]=[string]$entry.Value}
                }
                $expected['__PYVENV_LAUNCHER__']=$Python
                [IO.File]::WriteAllText((Join-Path $case 'create-request.json'),(@{base=$Base;argv=$argv;cwd=$Root;environment=$expected}|ConvertTo-Json -Depth 8))
            }
            $descriptor=[WorkflowyNexus.FileObserved.NexusNativeLauncher]::Start($Base,$argv,$Root,$directory)
            if($scenario -eq 'acl') {
                $errorText=[string]$descriptor.LoggingError
                $aclEvidence=@{binding='powershell';sid=$aclSid;original_sddl=$originalSddl;
                    backup_sha256=(Get-FileHash $aclBackup -Algorithm SHA256).Hash.ToLowerInvariant();
                    winerror=$(if($errorText -match 'WinError 5|0x80070005|Access is denied'){5}else{$null})}
            }
            Await-ExitFile (Join-Path $case 'target.ready.json')
            [IO.File]::WriteAllText((Join-Path $case 'target.go'),'exact owned pre-resume and earliest facts retained')
            $timer=[Diagnostics.Stopwatch]::StartNew()
            while(-not $descriptor.HasExited){Assert ($timer.Elapsed.TotalSeconds -lt 120) 'file case exceeded fixture exit observation budget';Start-Sleep -Milliseconds 20}
            [IO.File]::WriteAllText((Join-Path $case 'observed-exit.json'),(@{
                pid=$descriptor.Id;creation_filetime=$state.birth;image=$Base;exit_code=$descriptor.ExitCode;
                actual_handle_observation=$true;path=$descriptor.LogPath;logging_error=$descriptor.LoggingError}|ConvertTo-Json))
            Assert ($descriptor.ExitCode -eq 0) 'actual file target did not exit normally'
            foreach($lock in $locks){$lock.Dispose()};$locks.Clear()
            $released=$false
            if($descriptor.LogPath) {
                $temporary=$descriptor.LogPath+'.release-check'
                [IO.File]::Move($descriptor.LogPath,$temporary);[IO.File]::Move($temporary,$descriptor.LogPath)
                Copy-Item -LiteralPath $descriptor.LogPath -Destination (Join-Path $case 'canonical.bin')
                $released=$true
            }
            $rows.Add(@{binding='powershell';scenario=$scenario;pid=$descriptor.Id;path=$descriptor.LogPath;
                logging_error=$descriptor.LoggingError;exit_code=$descriptor.ExitCode;actual_handle_observation=$true;
                creation_filetime=$state.birth;image=$Base;
                actual_process_handle=$state.handle.ToInt64();post_exit_file_released=$released;
                observation_kind='reconstructable-current-source-observers';sentinel_ids=@($sentinels|ForEach-Object {$_.file_id_hex});
                parent_std_unchanged=([NexusLaunchFileProbe]::GetStdHandle(-11) -eq $sentinels[0].handle -and [NexusLaunchFileProbe]::GetStdHandle(-12) -eq $sentinels[1].handle);
                parent_hook_before=$parentHook;parent_hook_after=$env:__PYVENV_LAUNCHER__})
            [IO.File]::WriteAllText((Join-Path $Root 'powershell-results.json'),(ConvertTo-Json -InputObject @($rows.ToArray()) -Depth 12))
        } finally {
            foreach($number in $originals.Keys){$null=[NexusLaunchFileProbe]::SetStdHandle($number,$originals[$number])}
            foreach($item in $sentinels){$item.stream.Dispose()}
            foreach($lock in $locks){$lock.Dispose()}
            foreach($owner in $objectOwners){$owner.Dispose()}
            if($scenario -eq 'acl' -and $aclBackup -and (Test-Path -LiteralPath $aclBackup)) {
                & icacls.exe $directory /reset /c | Out-Null
                Assert ($LASTEXITCODE -eq 0) 'cannot reset the fixture ACL to its inherited original'
                $restoredSddl=(Get-Acl -LiteralPath $directory).GetSecurityDescriptorSddlForm('All')
                Assert ($restoredSddl -ceq $originalSddl) 'restored ACL differs from its owned original'
                if($aclEvidence){$aclEvidence['restored_sddl_equal']=$true;$aclEvidence['restored']=$true;[IO.File]::WriteAllText((Join-Path $case 'acl-evidence.json'),($aclEvidence|ConvertTo-Json -Depth 6))}
            }
            if($descriptor){$descriptor.Dispose()}
            [NexusLaunchFileProbe]::Observer=$null
        }
    }
    $env:D2_FILE_ROOT=$Root
    $selection=ConvertTo-Json -InputObject @($Scenarios) -Compress
    $pythonDriver=Start-NexusHiddenFixtureProcess -Executable $Python -Arguments @('-I','-c',("from windows_launch_file_fixture import python_cases; python_cases($selection)")) -WorkingDirectory $Root -Scratch $Scratch -Phase 'file-python-driver'
    $driverHandle=$global:NexusFixtureOwnedHandles[[int]$pythonDriver.pid]
    Assert ([NexusFixtureNative]::WaitForSingleObject($driverHandle,180000) -eq 0) 'Python file cases exceeded fixture observation budget'
    Assert ((Read-ExitCode $driverHandle) -eq 0) 'Python file cases failed; see retained driver output'
    $all=@($rows.ToArray())+@(Get-Content -LiteralPath (Join-Path $Root 'python-results.json') -Raw|ConvertFrom-Json)
    [IO.File]::WriteAllText((Join-Path $Root 'file-results.json'),(ConvertTo-Json -InputObject $all -Depth 15))
}

function Invoke-NexusLaunchFileSnapshot([string]$Python,[string]$Base,[int]$TargetId,[long]$Birth,[string]$Destination,[string]$Phase,
    [string]$ObjectSpec='',[string]$ObjectDestination='') {
    $output=$Destination|ConvertTo-Json -Compress
    $image=$Base|ConvertTo-Json -Compress
    $command="from windows_launch_file_fixture import snapshot; snapshot($TargetId,$Birth,$image,$output)"
    if($ObjectSpec) {
        $spec=$ObjectSpec|ConvertTo-Json -Compress;$objects=$ObjectDestination|ConvertTo-Json -Compress
        $command+="; from windows_launch_file_fixture import object_snapshot; object_snapshot($TargetId,$Birth,$image,$spec,$objects)"
    }
    $script=$Destination+'.command.py';[IO.File]::WriteAllText($script,$command)
    Write-NexusFixtureArtifact $script 'read-only-owned-snapshot-before-execution'
    $null=Invoke-NexusHiddenFixturePython -Executable $Python -Arguments @('-I',$script) -Scratch $Scratch -Phase $Phase
}

function Invoke-NexusOutputFaultCases([object]$Module,[string]$Python,[string]$Base,[string]$Root) {
    & $Module {Initialize-NexusNativeLaunch}
    $rows=[Collections.Generic.List[object]]::new()
    foreach($mode in @('disk-full-injected','io-injected','read-only')) {
        $case=Join-Path $Root ('fault-'+$mode);$null=New-Item -ItemType Directory -Path $case
        $directory=Join-Path $case 'logs'
        $env:D2_FILE_CASE_ROOT=$case;$env:D2_OUTPUT_FAULT=$mode;$env:WORKFLOWY_LOG_DIR=$directory
        $descriptor=$null
        try {
            $descriptor=[WorkflowyNexus.Native.NexusNativeLauncher]::Start($Base,[string[]]@($Python,'-I','-m','windows_launch_file_fixture'),$Root,$directory)
            Await-ExitFile (Join-Path $case 'target.ready.json')
            $early=Get-Content -LiteralPath (Join-Path $case 'target.ready.json') -Raw|ConvertFrom-Json
            $record=Get-ChildItem -LiteralPath (Join-Path $Scratch 'process-records') -Filter "$($early.pid)-*.json" -File|
                ForEach-Object {Get-Content -LiteralPath $_.FullName -Raw|ConvertFrom-Json}|Select-Object -First 1
            Assert ($record.executable -ieq $Base -and $early.console_oracles.no_console -and ($record.uoi_flags -band 1) -eq 0) 'fault target lacks native identity/placement'
            Assert ($descriptor.Id -eq $record.pid) 'fault descriptor observes a different process'
            [IO.File]::WriteAllText((Join-Path $case 'target.go'),'actual interpreter identity and file observations retained')
            $timer=[Diagnostics.Stopwatch]::StartNew()
            while(-not $descriptor.HasExited){Assert ($timer.Elapsed.TotalSeconds -lt 120) 'fault target exceeded fixture exit observation budget';Start-Sleep -Milliseconds 20}
            $row=@{mode=$mode;pid=$descriptor.Id;creation_filetime=$record.creation_filetime;image=$record.executable;
                exit_code=$descriptor.ExitCode;actual_handle_observation=$true;path=$descriptor.LogPath;logging_error=$descriptor.LoggingError;
                binding='exact current C# source, fixture program argv, not public HTTP workload';post_exit_file_released=$false}
            [IO.File]::WriteAllText((Join-Path $case 'observed-exit.json'),($row|ConvertTo-Json))
            Assert ($descriptor.ExitCode -eq 0) 'managed fault target did not exit normally'
            $temporary=$descriptor.LogPath+'.release-check'
            [IO.File]::Move($descriptor.LogPath,$temporary);[IO.File]::Move($temporary,$descriptor.LogPath)
            Copy-Item -LiteralPath $descriptor.LogPath -Destination (Join-Path $case 'canonical.bin')
            $row.post_exit_file_released=$true
            $rows.Add($row)
            [IO.File]::WriteAllText((Join-Path $Root 'fault-results.json'),(ConvertTo-Json -InputObject @($rows.ToArray()) -Depth 12))
        } finally {if($descriptor){$descriptor.Dispose()}}
    }
}
