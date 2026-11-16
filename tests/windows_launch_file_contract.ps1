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
    public static extern bool CreatePipe(out System.IntPtr read,out System.IntPtr write,System.IntPtr attributes,uint size);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern bool SetHandleInformation(System.IntPtr handle,uint mask,uint flags);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true,CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
    public static extern System.IntPtr CreateEventW(System.IntPtr attributes,bool manual,bool initial,string name);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true,CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
    public static extern System.IntPtr CreateMutexW(System.IntPtr attributes,bool initial,string name);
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
[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
public struct NexusDebugEvent {
    public int code,pid,tid;
    public System.IntPtr file,process,thread,baseOfImage;
    public uint debugInfoOffset,debugInfoSize;
    public System.IntPtr threadLocalBase,startAddress,imageName;
    public ushort unicode;
    public uint padding;
    public ulong reserved0,reserved1,reserved2,reserved3,reserved4,reserved5,reserved6,reserved7;
    public ulong reserved8,reserved9,reserved10,reserved11,reserved12,reserved13,reserved14,reserved15;
    public ulong reserved16,reserved17,reserved18,reserved19,reserved20,reserved21,reserved22,reserved23;
}
[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
public struct NexusBasicInformation {
    public int ExitStatus;
    public System.IntPtr PebBaseAddress;
    public System.UIntPtr AffinityMask;
    public int BasePriority;
    public System.UIntPtr UniqueProcessId;
    public System.UIntPtr InheritedFromUniqueProcessId;
}
public static class NexusDebugProbe {
    [System.Runtime.InteropServices.DllImport("ntdll.dll",SetLastError=true)]
    static extern int NtQueryInformationProcess(System.IntPtr process,int kind,out NexusBasicInformation info,uint size,out uint returnLength);
    public static int ParentPid(System.IntPtr process) {
        NexusBasicInformation info;uint written;
        int status=NtQueryInformationProcess(process,0,out info,48,out written);
        if(status<0) throw new System.ComponentModel.Win32Exception(status);
        return (int)info.InheritedFromUniqueProcessId.ToUInt64();
    }
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern bool WaitForDebugEvent(out NexusDebugEvent e,uint milliseconds);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern bool ContinueDebugEvent(int processId,int threadId,uint continueStatus);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern bool DebugActiveProcess(int processId);
    [System.Runtime.InteropServices.DllImport("kernel32.dll",SetLastError=true)]
    public static extern bool DebugActiveProcessStop(int processId);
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
    if($Scenarios -contains 'launch-fault') {
        Invoke-NexusLaunchFaultCases $Module $Python $Base $Root
        $Scenarios=@($Scenarios|Where-Object {$_ -ne 'launch-fault'})
    }
    if($Scenarios -contains 'public-start') {
        Invoke-NexusPublicStartCase $Python $Base $Root
        $Scenarios=@($Scenarios|Where-Object {$_ -ne 'public-start'})
    }
    if($Scenarios -contains 'public-start-witness') {
        Invoke-NexusPublicStartWitnessCase $Python $Base $Root
        $Scenarios=@($Scenarios|Where-Object {$_ -ne 'public-start-witness'})
    }
    if($Scenarios -contains 'public-shim') {
        Invoke-NexusPublicShimCase $Python $Base $Root
        $Scenarios=@($Scenarios|Where-Object {$_ -ne 'public-shim'})
    }
    if($Scenarios -contains 'public-cim') {
        Invoke-NexusPublicCimCase $Python $Base $Root
        $Scenarios=@($Scenarios|Where-Object {$_ -ne 'public-cim'})
    }
    if($Scenarios.Count -eq 0){return}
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

function Invoke-NexusLaunchFaultCases([object]$Module,[string]$Python,[string]$Base,[string]$Root) {
    <# TEST ONLY: create-to-resume launch fault cells on unchanged bindings.
       Cell (a) uses one real condition, a nonexistent interpreter inside this
       own scratch, so CreateProcessW itself fails; no product edit or flag.
       The C# resume-failure cell has no real condition: every step between
       creation and resume is best-effort by design, so it is recorded as an
       honest limit, never an implied pass. The ctypes cells (real create
       failure plus one labelled injected resume failure in the fixture's
       existing wrapper seam) run in their own hidden Python driver. #>
    $case=Join-Path $Root 'powershell-create-failure'
    $null=New-Item -ItemType Directory -Force -Path $case
    $directory=Join-Path $case 'logs'
    $missing=Join-Path $case 'missing-interpreter\python.exe'
    $stages=Join-Path $case 'observed-stages.jsonl'
    [NexusLaunchFileProbe]::Observer={param($Stage,$TargetId,$ProcessHandle,$ThreadHandle,$FilePath)
        Write-NexusFixtureRecord $stages @{stage=$Stage;pid=[int]$TargetId;path=$FilePath}}
    $errorRecord=$null
    try {
        try {
            $null=[WorkflowyNexus.FileObserved.NexusNativeLauncher]::Start($missing,
                [string[]]@($Python,'-I','-m','windows_launch_file_fixture'),$Root,$directory)
            throw 'create-failure Start unexpectedly returned a descriptor'
        } catch [System.ComponentModel.Win32Exception] {
            $errorRecord=@{type=$_.Exception.GetType().FullName;message=$_.Exception.Message;
                native_error=[int]$_.Exception.NativeErrorCode}
        }
    } finally { [NexusLaunchFileProbe]::Observer=$null }
    Assert $errorRecord 'the technical create error was not retained'
    Assert ($errorRecord.message -like 'CreateProcessW failed for*') ('unexpected start error text: '+$errorRecord.message)
    Assert ($errorRecord.native_error -in @(2,3)) ('unexpected create error code: '+$errorRecord.native_error)
    $stageRows=@(Get-Content -LiteralPath $stages|ForEach-Object {$_|ConvertFrom-Json})
    Assert (@($stageRows|Where-Object {$_.stage -eq 'opened'}).Count -eq 1) 'pending open not observed exactly once'
    Assert (-not @($stageRows|Where-Object {$_.stage -eq 'created'})) 'a child was created despite the CreateProcessW failure'
    $pendingPath=($stageRows|Where-Object {$_.stage -eq 'opened'}|Select-Object -First 1).path
    Assert (-not (Get-ChildItem -LiteralPath $directory -Filter '*.log.tmp' -File -ErrorAction SilentlyContinue)) 'unused pending file survived the failed creation'
    # A fresh CreateNew at the exact recorded pending path proves the product
    # released the name and no binding handle holds delete-pending state on it.
    $recreated=$false
    try { $stream=[IO.File]::Open($pendingPath,[IO.FileMode]::CreateNew);$stream.Close();$recreated=$true }
    catch { $recreated=$false }
    Assert $recreated 'pending name was not fully released after the failed creation'
    Remove-Item -LiteralPath $pendingPath -Force
    $names=@(Get-ChildItem -LiteralPath $directory -File -ErrorAction SilentlyContinue|ForEach-Object {$_.Name})
    [IO.File]::WriteAllText((Join-Path $Root 'launch-fault-powershell.json'),(ConvertTo-Json -InputObject @(
        @{binding='powershell';kind='create-failure';error=$errorRecord;observation_kind='reconstructable-current-source-observers';
            pending_name_recreated_after_failure=$recreated;removed_files=@([IO.Path]::GetFileName($pendingPath));directory_after=$names},
        @{binding='powershell';kind='resume-failure';disposition='honest limit: no real condition fails between creation and resume without a product edit; every intermediate step is best-effort by design';claimed=$false}
    ) -Depth 10))
    $previousRoot=$env:D2_LAUNCH_FAULT_ROOT
    try {
        $env:D2_LAUNCH_FAULT_ROOT=$Root
        $driver=Start-NexusHiddenFixtureProcess -Executable $Python -Arguments @('-I','-c',
            "from windows_launch_file_fixture import launch_fault_cases; launch_fault_cases()") -WorkingDirectory $Root -Scratch $Root -Phase 'launch-fault-python-driver'
        $driverHandle=$global:NexusFixtureOwnedHandles[[int]$driver.pid]
        Assert ([NexusFixtureNative]::WaitForSingleObject($driverHandle,180000) -eq 0) 'Python launch-fault cases exceeded fixture observation budget'
        Assert ((Read-ExitCode $driverHandle) -eq 0) 'Python launch-fault cases failed; see retained driver output'
    } finally { $env:D2_LAUNCH_FAULT_ROOT=$previousRoot }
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

function New-NexusPublicObjectSpec([string]$Case,[int]$OwnerPid) {
    # TEST ONLY: live in the public caller until its unchanged Start returns.
    # The generic object_snapshot owner later duplicates these exact handles.
    if(-not (Get-Variable NexusPublicObjectOwners -Scope Global -ErrorAction SilentlyContinue)) {$global:NexusPublicObjectOwners=@{}}
    $owners=[Collections.Generic.List[IDisposable]]::new()
    $guard=[IO.File]::Open((Join-Path $Case 'sentinel-guard.lock'),[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::ReadWrite)
    $guard.WriteByte(71);$guard.Position=0;$guard.Lock(0,1)
    foreach($item in @($guard)){$owners.Add($item)}
    $objects=@{}
    $objects['event']=[NexusLaunchFileProbe]::CreateEventW([IntPtr]::Zero,$true,$false,$null)
    $objects['mutex']=[NexusLaunchFileProbe]::CreateMutexW([IntPtr]::Zero,$false,$null)
    $pipeRead=[IntPtr]::Zero;$pipeWrite=[IntPtr]::Zero
    Assert ([NexusLaunchFileProbe]::CreatePipe([ref]$pipeRead,[ref]$pipeWrite,[IntPtr]::Zero,0)) 'cannot create public-caller pipe sentinels'
    $owners.Add([Microsoft.Win32.SafeHandles.SafeWaitHandle]::new($pipeRead,$true))
    $owners.Add([Microsoft.Win32.SafeHandles.SafeWaitHandle]::new($pipeWrite,$true))
    $objects['pipe_read']=$pipeRead
    $objects['pipe_write']=$pipeWrite
    $objects['guard']=$guard.SafeFileHandle.DangerousGetHandle()
    $objects['semaphore']=[NexusLaunchFileProbe]::CreateSemaphoreW([IntPtr]::Zero,1,1,$null)
    $objects['waitable_timer']=[NexusLaunchFileProbe]::CreateWaitableTimerW([IntPtr]::Zero,$true,$null)
    $objects['job']=[NexusLaunchFileProbe]::CreateJobObjectW([IntPtr]::Zero,$null)
    $objects['section']=[NexusLaunchFileProbe]::CreateFileMappingW([IntPtr]::new(-1),[IntPtr]::Zero,4,0,4096,$null)
    $objects['io_completion']=[NexusLaunchFileProbe]::CreateIoCompletionPort([IntPtr]::new(-1),[IntPtr]::Zero,[IntPtr]::Zero,1)
    foreach($name in @('event','mutex','semaphore','waitable_timer','job','section','io_completion')) {
        Assert ($objects[$name] -ne [IntPtr]::Zero) ('cannot create public-caller native sentinel: '+$name)
        $owners.Add([Microsoft.Win32.SafeHandles.SafeWaitHandle]::new($objects[$name],$true))
    }
    $numeric=@{}
    foreach($name in $objects.Keys) {
        Assert ([NexusLaunchFileProbe]::SetHandleInformation($objects[$name],1,1)) ('cannot mark public sentinel inheritable: '+$name)
        $numeric[$name]=$objects[$name].ToInt64()
    }
    $parent=[Diagnostics.Process]::GetCurrentProcess()
    Assert ($parent.Id -eq $OwnerPid) 'public object owner PID mismatch'
    $spec=Join-Path $Case 'objects.json'
    [IO.File]::WriteAllText($spec,(@{parent=@{pid=$OwnerPid;creation_filetime=$parent.StartTime.ToUniversalTime().ToFileTimeUtc();
        executable=$parent.MainModule.FileName};sentinels=$numeric}|ConvertTo-Json -Depth 8))
    $global:NexusPublicObjectOwners[$OwnerPid]=$owners
    return $spec
}

function Invoke-NexusPublicStartCase([string]$Python,[string]$Base,[string]$Root) {
    Invoke-NexusPublicCreateCase $Python $Base $Root 'public-start'
}

function Invoke-NexusPublicStartWitnessCase([string]$Python,[string]$Base,[string]$Root) {
    Invoke-NexusPublicCreateCase $Python $Base $Root 'public-start-witness'
}

function Invoke-NexusPublicShimCase([string]$Python,[string]$Base,[string]$Root) {
    Invoke-NexusPublicCreateCase $Python $Base $Root 'public-shim'
}

function Invoke-NexusPublicCimCase([string]$Python,[string]$Base,[string]$Root) {
    Invoke-NexusPublicCreateCase $Python $Base $Root 'public-cim'
}

function Invoke-NexusPublicCreateCase([string]$Python,[string]$Base,[string]$Root,[string]$Kind) {
    Assert ($Kind -in @('public-start','public-shim','public-cim','public-start-witness')) 'unknown public creator proof'
    $Scratch=$Root
    $env:D2_OUTPUT_CENSUS='1'
    $case=Join-Path $Root $Kind;$null=New-Item -ItemType Directory -Force -Path $case
    $env:D2_PUBLIC_OBJECT_CASE=$case
    $objectSpec=Join-Path $case 'objects.json'
    $sourceRoot=$env:NEXUS_RESTART_SOURCE_ROOT
    $deploymentRoot=Split-Path (Split-Path (Split-Path $Python -Parent) -Parent) -Parent
    $witness=($Kind -eq 'public-start-witness')
    $witnessPrevious=@{}
    if($witness) {
        # One continuous witness: the daemon must serve real WSL clients across
        # the NAT boundary and carry the already-delivered semantic corpus and
        # accepted-work hooks. No product flag or setting changes; only this
        # fixture's own private inputs and release points.
        $snapshot=$env:NEXUS_DAEMON_FIXES_SNAPSHOT
        Assert $snapshot 'witness requires the saved full-data snapshot input'
        foreach($name in @('release-job','semantic-release-finalizer','job-completed','drain-observed')) {
            Assert (-not (Test-Path -LiteralPath (Join-Path $Root $name))) ("witness release point pre-exists: "+$name)
        }
        # The exit contract's file-mode overlay list predates the semantic lane:
        # stage its support module into this lane's own overlay copy so the
        # daemon's .pth-time semantic bootstrap can import it before the
        # dependency site's own fixture chain is added. The bytes are this
        # lane's pinned source; no shared file is touched.
        Copy-Item -LiteralPath (Join-Path $SourceRoot 'tests\windows_semantic_qualification.py') `
            -Destination (Join-Path $Root 'source\windows_semantic_qualification.py') -Force
        foreach($entry in @('D2_SEMANTIC_QUALIFICATION','D2_NATIVE_WSL','D2_NATIVE_SNAPSHOT','WORKFLOWY_MCP_HTTP_HOST','D2_NATIVE_LANE')) {
            $witnessPrevious[$entry]=[Environment]::GetEnvironmentVariable($entry,'Process')
        }
        $env:D2_SEMANTIC_QUALIFICATION='1'
        $env:D2_NATIVE_WSL='1'
        $env:D2_NATIVE_SNAPSHOT=$snapshot
        $env:WORKFLOWY_MCP_HTTP_HOST='0.0.0.0'
        $env:D2_NATIVE_LANE=$Root
        try {
            $snapshotJson=$snapshot|ConvertTo-Json -Compress
            $null=Invoke-NexusHiddenFixturePython -Executable $Python -Arguments @('-I','-c',
                ("import json,windows_fixture_cache; print(json.dumps(windows_fixture_cache.prepare($snapshotJson)))")) -Scratch $Root -Phase 'witness-cache-prepare' -BudgetSeconds 240
        } finally { $env:D2_NATIVE_LANE=$witnessPrevious['D2_NATIVE_LANE'] }
    }
    $private=@{};foreach($entry in Get-ChildItem Env:WORKFLOWY_*){$private[$entry.Name]=$entry.Value}
    $encoded=($private|ConvertTo-Json -Compress).Replace("'","''")
    if($Kind -eq 'public-start' -or $Kind -eq 'public-start-witness' -or ($Kind -eq 'public-cim' -and $env:NEXUS_PUBLIC_CIM_WRAPPER -eq '1')) {
        $startScript=if($Kind -eq 'public-cim') {'Restart-WorkflowyNexusDaemon.ps1'} else {'Start-WorkflowyNexusDaemon.ps1'}
        $startSwitches=if($Kind -eq 'public-cim') {'-SameVersion'} else {''}
        $wrapper=Join-Path $case 'public-start.ps1'
        $body=@"
`$ErrorActionPreference='Stop'; `$env:NEXUS_FIXTURE_SCRATCH='$($Root.Replace("'","''"))'; `$env:NEXUS_FIXTURE_PHASE='public-start-caller';
`$p=[Diagnostics.Process]::GetCurrentProcess(); `$d=Join-Path `$env:NEXUS_FIXTURE_SCRATCH 'process-records'; [IO.Directory]::CreateDirectory(`$d)|Out-Null;
`$r=@{schema=1;lane_id='$(Split-Path $Root -Leaf)';phase='public-start-caller';pid=`$PID;parent_pid=$PID;creation_filetime=`$p.StartTime.ToUniversalTime().ToFileTimeUtc();executable=`$p.MainModule.FileName;base_executable=`$null;source_root='$($env:NEXUS_RESTART_SOURCE_ROOT.Replace("'","''"))';port=0;spawn_kind='public-Start-debug-caller'};
[IO.File]::WriteAllText((Join-Path `$d "`$PID-`$(`$r.creation_filetime).json"),(`$r|ConvertTo-Json));
foreach(`$entry in @(Get-ChildItem Env:WORKFLOWY_*)){Remove-Item -LiteralPath "Env:`$(`$entry.Name)"}
`$progressPath='$((Join-Path $case 'wrapper-progress.jsonl').Replace("'","''"))'
function Mark([string]`$stage){[IO.File]::AppendAllText(`$progressPath,(`$stage+"`n"))}
Mark 'registration-complete'
`$debugRelease='$((Join-Path $case 'debug-release').Replace("'","''"))'
while(-not (Test-Path -LiteralPath `$debugRelease)){Start-Sleep -Milliseconds 25}
Mark 'debugger-attached'
`$values='$encoded'|ConvertFrom-Json -AsHashtable
foreach(`$name in `$values.Keys){[Environment]::SetEnvironmentVariable(`$name,[string]`$values[`$name],'Process')}
Mark 'environment-restored'
if([int]`$env:WORKFLOWY_MCP_HTTP_PORT -in @(0,8765,8766)){throw 'private endpoint missing'}
function Assert(`$condition,[string]`$message){if(-not `$condition){throw `$message}}
Mark 'assertion-ready'
. '$((Join-Path $sourceRoot 'tests\windows_launch_file_contract.ps1').Replace("'","''"))'
Mark 'contract-loaded'
Add-Type -Path '$((Join-Path $Root 'observed-current-binding.cs').Replace("'","''"))'
Mark 'binding-compiled'
New-NexusPublicObjectSpec -Case '$($case.Replace("'","''"))' -OwnerPid `$PID
Mark 'objects-created'
& '$((Join-Path $sourceRoot ("scripts\"+$startScript)).Replace("'","''"))' $startSwitches -DeploymentRoot '$($deploymentRoot.Replace("'","''"))' -ApiKey 'd2-exit-fixture-never-connect'
Mark ('start-returned-'+`$LASTEXITCODE)
exit `$LASTEXITCODE
"@
        [IO.File]::WriteAllText($wrapper,$body);Write-NexusFixtureArtifact $wrapper 'public-Start-debug-caller-before-execution'
        $caller=Start-NexusHiddenFixtureProcess -Executable (Join-Path $PSHOME 'pwsh.exe') -Arguments @('-NoProfile','-NonInteractive','-File',$wrapper) `
            -WorkingDirectory (Split-Path $Python -Parent) -Scratch $Root -Phase 'public-start-caller' -Debug
    } elseif($Kind -eq 'public-shim') {
        $caseJson=$case|ConvertTo-Json -Compress
        $driverCode=@"
import os,time
from pathlib import Path
case=Path($caseJson)
while not (case/'debug-release').exists(): time.sleep(.025)
os.environ['D2_PUBLIC_SHIM_OBJECT_CASE']=str(case)
from windows_launch_exit_fixture import shim_driver
shim_driver()
"@
        $driverPath=Join-Path $case 'public-shim-driver-command.py'
        [IO.File]::WriteAllText($driverPath,$driverCode);Write-NexusFixtureArtifact $driverPath 'public-native-shim-driver-before-execution'
        $caller=Start-NexusHiddenFixtureProcess -Executable $Python -Arguments @('-I','-c',$driverCode) `
            -WorkingDirectory (Join-Path $deploymentRoot 'venv') -Scratch $Root -Phase 'public-shim-driver' -Debug
    } else {
        # The real provider creates only this wrapper. Its existing record-first
        # custody completes before the wrapper uses the admitted hidden -Debug
        # starter for the public Start caller and its native event stream.
        $registration=Get-NexusFixtureRegistrationCommand 'public-cim-caller' -RecordParent -ConsoleWitness
        $rootText=$deploymentRoot.Replace("'","''")
        $statusText=(Join-Path $case 'exit-code.txt').Replace("'","''")
        $controllerText=(Join-Path $case 'controller.json').Replace("'","''")
        $cimEnvironment=@{}
        foreach($entry in Get-ChildItem Env:) {
            if($entry.Name -like 'WORKFLOWY_*' -or $entry.Name -like 'D2_*' -or
                $entry.Name -in @('NEXUS_FIXTURE_JOB_NAME','NEXUS_RESTART_SOURCE_ROOT','PYTHONDONTWRITEBYTECODE')) {
                $cimEnvironment[$entry.Name]=$entry.Value
            }
        }
        $cimEncoded=($cimEnvironment|ConvertTo-Json -Compress).Replace("'","''")
        $line='{0}{1}{0} /d /s /c {0}{0}{2}{0} -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {0}{3}{0} >{0}{4}{0} 2>{0}{5}{0} <{0}{6}{0}{0}' -f [char]34,$env:ComSpec,(Join-Path $PSHOME 'pwsh.exe'),(Join-Path $case 'public-cim-restart.ps1'),(Join-Path $case 'stdout.log'),(Join-Path $case 'stderr.log'),(Join-Path $case 'stdin.txt')
        $body=$registration+@"
`$values='$cimEncoded'|ConvertFrom-Json -AsHashtable
`$self=[Diagnostics.Process]::GetCurrentProcess()
`$parent=(Get-CimInstance Win32_Process -Filter "ProcessId=`$PID").ParentProcessId
`$controller=@{pid=`$PID;parent_pid=`$parent;creation_filetime=`$self.StartTime.ToUniversalTime().ToFileTimeUtc();executable=`$self.MainModule.FileName}
[IO.File]::WriteAllText('$controllerText',(`$controller|ConvertTo-Json))
`$env:NEXUS_PUBLIC_CIM_WRAPPER='1'
foreach(`$name in `$values.Keys){[Environment]::SetEnvironmentVariable(`$name,[string]`$values[`$name],'Process')}
if([int]`$env:WORKFLOWY_MCP_HTTP_PORT -in @(0,8765,8766)){throw 'private endpoint missing'}
function Assert(`$condition,[string]`$message){if(-not `$condition){throw `$message}}
. '$((Join-Path $sourceRoot 'tests\windows_launch_file_contract.ps1').Replace("'","''"))'
Add-Type -Path '$((Join-Path $Root 'observed-current-binding.cs').Replace("'","''"))'
`$code=1
try { Invoke-NexusPublicCimCase -Python '$($Python.Replace("'","''"))' -Base '$($Base.Replace("'","''"))' -Root '$($Root.Replace("'","''"))'; `$code=0 }
catch { Write-Output (`$_|Out-String) }
finally { [IO.File]::WriteAllText('$statusText',[string]`$code) }
exit `$code
"@
        $wrapper=Join-Path $case 'public-cim-restart.ps1'
        [IO.File]::WriteAllText($wrapper,$body);Write-NexusFixtureArtifact $wrapper 'actual-CIM-public-create-wrapper-before-execution'
        $stdin=Join-Path $case 'stdin.txt';[IO.File]::WriteAllText($stdin,'')
        $created=Invoke-NexusFixtureCimCreate $line 'public-cim-caller'
        Assert ($created.ReturnValue -eq 0) 'real CIM provider failed to create the public restart controller'
        Await-ExitFile (Join-Path $case 'exit-code.txt')
        return
    }
    $callerThread=$global:NexusFixtureOwnedThreads[$caller.pid]
    $events=[Collections.Generic.List[object]]::new();$candidates=[Collections.Generic.List[object]]::new()
    $targetPid=0;$targetCreatorPid=0;$targetHandle=[IntPtr]::Zero;$targetBirth=[long]0
    $targetExit=$null;$callerExit=$null;$earlyReleased=$false;$drainRequested=$false
    $timer=[Diagnostics.Stopwatch]::StartNew()
    $resumePrevious=[NexusFixtureNative]::ResumeThread($callerThread)
    Assert ($resumePrevious -ne [uint32]::MaxValue) 'cannot resume public caller original thread'
    [IO.File]::WriteAllText((Join-Path $case 'debug-release'),"debugger attached before $Kind")
    [IO.File]::WriteAllText((Join-Path $case 'debug-start.json'),(@{kind=$Kind;caller_pid=$caller.pid;resume_previous_count=$resumePrevious;
        debug_process_flag=1;real_wmi_cim=($Kind -eq 'public-cim');event_loop_thread=[Threading.Thread]::CurrentThread.ManagedThreadId}|ConvertTo-Json))
    $rootResumed=$true
    $waitObservations=0
    $witnessWorkloadReady=$false
    $witnessReleasedFinalizer=$false
    try {
        while($null -eq $targetExit -or $null -eq $callerExit) {
            $event=[NexusDebugEvent]::new()
            $waitObservations++
            $waitResult=[NexusDebugProbe]::WaitForDebugEvent([ref]$event,50)
            $waitError=[Runtime.InteropServices.Marshal]::GetLastWin32Error()
            if($waitObservations -le 5 -or ($waitResult -and $waitObservations -le 20)) {
                Write-NexusFixtureRecord (Join-Path $case 'debug-waits.jsonl') @{sequence=$waitObservations;result=$waitResult;
                    error=$waitError;code=$event.code;pid=$event.pid;tid=$event.tid}
            }
            if(-not $waitResult) {
                if($waitError -ne 121){throw "WaitForDebugEvent failed: $waitError"}
            } else {
                $row=@{code=$event.code;pid=$event.pid;tid=$event.tid;qpc=[Diagnostics.Stopwatch]::GetTimestamp()}
                if($event.code -eq 3) {
                    $row['image']=[NexusFixtureNative]::Image($event.process)
                    $row['creation_filetime']=[NexusFixtureNative]::Created($event.process)
                    $row['parent_pid']=[NexusDebugProbe]::ParentPid($event.process)
                }
                if($event.code -eq 1) {
                    Write-NexusFixtureRecord (Join-Path $case 'debug-exceptions.jsonl') @{pid=$event.pid;tid=$event.tid;
                        exception_code=('0x{0:x8}' -f $event.file.ToInt64());exception_address=('0x{0:x}' -f $event.thread.ToInt64());wait_error=$waitError}
                }
                $events.Add($row)
                if($event.code -eq 3) {
                    if($event.pid -eq $caller.pid) {
                        Assert ($rootResumed) 'public caller original thread was not resumed before event drain'
                        Assert ([NexusDebugProbe]::ContinueDebugEvent($event.pid,$event.tid,0x10002)) 'cannot continue public caller creation event'
                    } elseif($row.image -ieq $Base -and $targetPid -eq 0) {
                        $isTarget=$true
                        if($Kind -eq 'public-shim') {
                            $candidatePath=Join-Path $case ('candidate-'+$event.pid+'-snapshot.json')
                            Invoke-NexusLaunchFileSnapshot $Python $Base $event.pid ([long]$row.creation_filetime) $candidatePath ('public-shim-candidate-'+$event.pid)
                            $candidate=Get-Content -LiteralPath $candidatePath -Raw|ConvertFrom-Json
                            $isTarget=([string]$candidate.command).Contains('--transport http')
                            if(-not $isTarget) {
                                $candidates.Add(@{pid=[int]$event.pid;command=[string]$candidate.command;snapshot=(Split-Path $candidatePath -Leaf)})
                            }
                        }
                        if($isTarget) {
                            $targetPid=$event.pid;$targetBirth=[long]$row.creation_filetime
                            if($Kind -eq 'public-shim') {
                                Assert (Test-Path -LiteralPath $objectSpec) 'actual native shim did not create its exact-parent object probe'
                                $creatorSpec=Get-Content -LiteralPath $objectSpec -Raw|ConvertFrom-Json
                                $targetCreatorPid=[int]$creatorSpec.parent.pid
                            }
                            $targetHandle=[NexusFixtureNative]::OpenProcess(0x101001,$false,$targetPid)
                            Assert ($targetHandle -ne [IntPtr]::Zero) 'cannot retain public target before original resume'
                            Assert ([NexusFixtureNative]::Created($targetHandle) -eq $targetBirth) 'public target birth changed at create event'
                            $global:NexusFixtureOwnedHandles[$targetPid]=$targetHandle
                            $parentPid=if($Kind -eq 'public-shim'){$targetCreatorPid}else{$caller.pid}
                            Write-NexusFixtureRecord (Join-Path $Root 'owned-processes.jsonl') @{schema=1;lane_id=(Split-Path $Root -Leaf);
                                phase="public-$Kind-target-create-event";pid=$targetPid;parent_pid=$parentPid;creation_filetime=$targetBirth;
                                executable=$row.image;source_root=$env:NEXUS_RESTART_SOURCE_ROOT;spawn_kind="$Kind-debug-create-before-original-resume";
                                before_resume=$true;primary_thread_id=$event.tid;job_name=(Get-NexusFixtureJobName $Root)}
                            $created=@{pid=$targetPid;creation_filetime=$targetBirth;image=$row.image;
                                primary_thread_id=$event.tid;before_resume=$true;debug_create_event=$true}
                            if($Kind -eq 'public-shim'){$created['creator_pid']=$targetCreatorPid}
                            [IO.File]::WriteAllText((Join-Path $case 'created.json'),($created|ConvertTo-Json))
                            Invoke-NexusLaunchFileSnapshot $Python $Base $targetPid $targetBirth (Join-Path $case 'created-snapshot.json') "public-$Kind-create" $objectSpec (Join-Path $case 'created-objects.json')
                            Assert ([NexusDebugProbe]::ContinueDebugEvent($event.pid,$event.tid,0x10002)) 'cannot continue public target creation event'
                        } else {
                            Assert ([NexusDebugProbe]::ContinueDebugEvent($event.pid,$event.tid,0x10002)) 'cannot continue non-target interpreter creation event'
                        }
                    } else {
                        Assert ([NexusDebugProbe]::ContinueDebugEvent($event.pid,$event.tid,0x10002)) 'cannot continue descendant creation event'
                    }
                    foreach($handle in @($event.file,$event.process,$event.thread)) {
                        if($handle -ne [IntPtr]::Zero){$null=[NexusFixtureNative]::CloseHandle($handle)}
                    }
                } else {
                    if($event.code -eq 5) {
                        $row['exit_code']=$event.file.ToInt32()
                        if($event.pid -eq $targetPid){$targetExit=$event.file.ToInt32()}
                        if($event.pid -eq $caller.pid){$callerExit=$event.file.ToInt32()}
                    }
                    $continueStatus=0x10002
                    if($event.code -eq 1 -and $event.file.ToInt64() -ne 0x80000003) {
                        # Breakpoints belong to the debugger. Other exceptions go
                        # back through the normal process/OS path, never looped as
                        # though the debugger had handled an access violation.
                        $continueStatus=0x80010001L
                    }
                    Assert ([NexusDebugProbe]::ContinueDebugEvent($event.pid,$event.tid,$continueStatus)) 'cannot continue public debug event'
                }
            }
            if(($waitObservations % 20) -eq 0) {
                [IO.File]::WriteAllText((Join-Path $case 'debug-progress.json'),(@{wait_observations=$waitObservations;
                    last_code=$event.code;last_pid=$event.pid;target_pid=$targetPid;caller_exit=$callerExit;target_exit=$targetExit;
                    early_released=$earlyReleased;drain_requested=$drainRequested;last_wait_error=$waitError}|ConvertTo-Json))
            }
            if($null -ne $callerExit -and $targetPid -eq 0){break}
            if($targetPid -and -not $earlyReleased) {
                $ready=Join-Path $Root "target-$targetPid.ready.json"
                if(Test-Path -LiteralPath $ready) {
                    [IO.File]::WriteAllText((Join-Path $Root "target-$targetPid.go"),'public pre-resume object graph retained')
                    [IO.File]::WriteAllText((Join-Path $Root 'release-held'),'public early graph retained; ordinary held child release')
                    $earlyReleased=$true
                }
            }
            if($witness -and $earlyReleased -and -not $witnessWorkloadReady) {
                [IO.File]::WriteAllText((Join-Path $Root 'witness-ready.json'),(@{
                    port=[int]$env:WORKFLOWY_MCP_HTTP_PORT;target_pid=$targetPid;path='/mcp';
                    note='the WSL observer builds the NAT URL itself'}|ConvertTo-Json))
                $witnessWorkloadReady=$true
            }
            if($null -ne $callerExit -and $targetPid -and -not $drainRequested -and
               (-not $witness -or (Test-Path -LiteralPath (Join-Path $Root 'witness-workload-complete.json')))) {
                $url="http://127.0.0.1:$($env:WORKFLOWY_MCP_HTTP_PORT)/mcp/_nexus/drain";$headers=@{Authorization='Bearer d2-native-fixture-bearer'}
                $snapshot=Invoke-RestMethod -Uri $url -Headers $headers
                Assert ($snapshot.pid -eq $targetPid) "$Kind drain attached to a different process"
                Write-NexusFixtureDaemonIdentity $Root $snapshot
                $drainResponse=Invoke-RestMethod -Method Post -Uri $url -Headers $headers -ContentType 'application/json' -Body (@{protocol=1;expected_instance_id=$snapshot.instance_id}|ConvertTo-Json)
                [IO.File]::WriteAllText((Join-Path $case 'control.json'),(@{url=$url;actual_drain_requested=$true;response=$drainResponse}|ConvertTo-Json -Depth 10))
                $drainRequested=$true
                if($witness) {
                    # The accepted fixture child is released only after the drain
                    # request, so its body observes the draining phase itself.
                    [IO.File]::WriteAllText((Join-Path $Root 'release-job'),'witness: ordinary accepted-work release during drain')
                }
            }
            if($witness -and $drainRequested -and -not $witnessReleasedFinalizer -and
               @(Get-ChildItem -LiteralPath $Root -Filter 'semantic-finalizer-entered-*.json' -File -ErrorAction SilentlyContinue).Count -gt 0) {
                [IO.File]::WriteAllText((Join-Path $Root 'semantic-release-finalizer'),'witness: finalizer entered; ordinary release')
                $witnessReleasedFinalizer=$true
            }
            Assert ($timer.Elapsed.TotalSeconds -lt $(if($witness){480}else{180})) "$Kind debug observation budget exceeded"
        }
    } finally {
        $null=[NexusDebugProbe]::DebugActiveProcessStop($caller.pid)
        if($callerThread -ne [IntPtr]::Zero){$null=[NexusFixtureNative]::CloseHandle($callerThread);$global:NexusFixtureOwnedThreads.Remove($caller.pid)}
        if($witness) {
            foreach($entry in @('D2_SEMANTIC_QUALIFICATION','D2_NATIVE_WSL','D2_NATIVE_SNAPSHOT','WORKFLOWY_MCP_HTTP_HOST')) {
                [Environment]::SetEnvironmentVariable($entry,$witnessPrevious[$entry],'Process')
            }
        }
    }
    Assert ($callerExit -eq 0) "$Kind caller failed: $callerExit"
    Assert ($targetExit -eq 0) "$Kind target did not exit naturally: $targetExit"
    Assert ($targetHandle -ne [IntPtr]::Zero -and $drainRequested) "$Kind target/drain evidence missing"
    Assert ([NexusFixtureNative]::WaitForSingleObject($targetHandle,30000) -eq 0) "$Kind target OS handle did not signal after its exit event"
    [IO.File]::WriteAllText((Join-Path $Root 'release-held'),'public target and create evidence complete')
    $heldFiles=@(Get-ChildItem -LiteralPath $Root -Filter 'held-*.json' -File)
    foreach($heldFile in $heldFiles) {
        $heldInfo=Get-Content -LiteralPath $heldFile.FullName -Raw|ConvertFrom-Json
        $heldRecord=Get-ChildItem -LiteralPath (Join-Path $Root 'process-records') -Filter "$($heldInfo.pid)-*.json" -File|
            ForEach-Object {Get-Content -LiteralPath $_.FullName -Raw|ConvertFrom-Json}|Select-Object -First 1
        if(-not $heldRecord){$heldRecord=$heldInfo}
        $heldHandle=Open-NexusFixtureOwnedHandle $heldRecord
        if($heldHandle -ne [IntPtr]::Zero) {
            Assert ([NexusFixtureNative]::WaitForSingleObject($heldHandle,10000) -eq 0) 'unrelated fixture child did not exit after ordinary release'
            $null=[NexusFixtureNative]::CloseHandle($heldHandle)
        }
    }
    $log=Join-Path (Join-Path $Root 'logs') "workflowy-mcp-server-$targetPid.log"
    $temporary=$log+'.release-check';[IO.File]::Move($log,$temporary);[IO.File]::Move($temporary,$log)
    Copy-Item -LiteralPath $log -Destination (Join-Path $case 'canonical.bin')
    [long]$birth=0;[long]$exited=0;[long]$kernel=0;[long]$user=0
    Assert ([NexusFixtureNative]::GetProcessTimes($targetHandle,[ref]$birth,[ref]$exited,[ref]$kernel,[ref]$user)) 'public target exit time unavailable'
    $censuses=@(Get-ChildItem -LiteralPath $Root -Filter "output-census-$targetPid-*-post-capture.json" -File|ForEach-Object {Get-Content $_.FullName -Raw|ConvertFrom-Json})
    Assert ($censuses.Count -eq 1) 'public target post-adoption census missing'
    $worker=@($censuses[0].python_threads|Where-Object {$_.name -eq 'nexus-output-file'}|ForEach-Object {$_.ident})
    Assert ($worker.Count -eq 1) 'public target output-worker native TID missing from finalization census'
    $workerEvents=@($events|Where-Object {$_.pid -eq $targetPid -and $_.tid -in $worker -and $_.code -in @(2,4)})
    $result=@{schema=1;kind=$Kind;caller_pid=$caller.pid;caller_exit_code=$callerExit;
        target_pid=$targetPid;target_exit_code=$targetExit;creation_filetime=$targetBirth;exit_filetime=$exited;
        actual_handle_observation=$true;post_exit_file_released=$true;actual_drain_requested=$drainRequested;
        object_spec=$objectSpec;events=$events;output_worker_tids=$worker;output_worker_events=$workerEvents;
        canonical_file='canonical.bin';scope="unchanged $Kind through debug create; not installed-release real-WSL or system-wide terminal proof"}
    if($Kind -eq 'public-shim') {
        $result['creator_pid']=$targetCreatorPid
        $result['candidates']=@($candidates.ToArray())
        $result['protocol_result']='protocol-result.json'
        $result['shim_stdout']='shim.stdout.bin'
    } elseif($Kind -eq 'public-cim') {
        $controllerInfo=Get-Content -LiteralPath (Join-Path $case 'controller.json') -Raw|ConvertFrom-Json
        $result['cim_cmd_pid']=[int]$controllerInfo.parent_pid
        $cimObservation=Get-Content -LiteralPath (Join-Path $Root 'cim-create-observations.jsonl')|ForEach-Object {$_|ConvertFrom-Json}|Where-Object {$_.pid -eq $result['cim_cmd_pid']}|Select-Object -First 1
        $result['cim_command_line']=$cimObservation.expected_command_line
        $result['cim_method']='real Win32_Process.Create'
        $result['cim_controller']=$controllerInfo
        $result['actual_production_start']=$true
        $result['substituted_start_step']=$false
    }
    if($witness) {
        # Sensitivity: the planted default-flag console child (and the invisible
        # console comparison) must still fail the independent oracle even with
        # healthy file bytes. Reuses the delivered graph plants unchanged.
        $previousCaseRoot=$env:D2_EXIT_CASE_ROOT
        try {
            $env:D2_EXIT_CASE_ROOT=$Root
            $plants=Start-NexusHiddenFixtureProcess -Executable $Python -Arguments @('-I','-c',
                'from windows_launch_graph_fixture import plants; plants()') -WorkingDirectory $Root -Scratch $Root -Phase 'witness-plants'
            $plantsHandle=$global:NexusFixtureOwnedHandles[[int]$plants.pid]
            Assert ([NexusFixtureNative]::WaitForSingleObject($plantsHandle,180000) -eq 0) 'witness plants driver exceeded observation budget'
            Assert ((Read-ExitCode $plantsHandle) -eq 0) 'witness plants driver failed; see retained output'
        } finally { $env:D2_EXIT_CASE_ROOT=$previousCaseRoot }
        $result['witness']=@{workload_complete_gate=$true
            accepted_released_during_drain=$true
            finalizer_release_after_entered=$witnessReleasedFinalizer
            plants_run=$true
            real_wsl_client='oc_common.WorkflowyHTTP driven from WSL across the NAT boundary'}
    }
    [IO.File]::WriteAllText((Join-Path $case 'result.json'),($result|ConvertTo-Json -Depth 20))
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
