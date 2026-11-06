<# TEST ONLY: real rename API and bounded poisoned-tail source-copy sensitivity.
   No process is created by either launch binding in this file. #>
param([string]$SourceRoot,[string]$Scratch)
$ErrorActionPreference='Stop'
. (Join-Path $SourceRoot 'tests\windows_hidden_fixture.ps1')
$code=1
try {
    $module=Import-Module (Join-Path $SourceRoot 'scripts\WorkflowyNexusDeployment.psm1') -Force -PassThru
    $source=& $module { $script:NexusNativeLaunchSource }
    $allocation='IntPtr buffer = Marshal.AllocHGlobal(bufferSize);'
    $zero='Marshal.Copy(new byte[bufferSize], 0, buffer, bufferSize);'
    if(-not $source.Contains($allocation) -or -not $source.Contains($zero)) {throw 'exact rename allocation seam unavailable'}
    # Keep all API-visible bytes/lengths unchanged. Extra allocated bytes make
    # any over-read deterministic and remain within our own allocation. Current
    # code stops at its explicit NUL; the frozen old geometry reads '?' instead.
    $poisoned=$source.Replace($allocation,'IntPtr buffer = Marshal.AllocHGlobal(bufferSize + 64);').Replace($zero,($zero+@'

                byte[] tail = new byte[64];
                for (int i=0; i<62; i+=2) { tail[i]=63; }
                Marshal.Copy(tail, 0, new IntPtr(buffer.ToInt64() + bufferSize), tail.Length);
'@))
    $old=$poisoned.Replace('namespace WorkflowyNexus.Native','namespace WorkflowyNexus.MissingTerminator').Replace('nameOffset + nameByteCount + sizeof(char)','nameOffset + nameByteCount')
    $current=$poisoned.Replace('namespace WorkflowyNexus.Native','namespace WorkflowyNexus.Terminated')
    foreach($entry in @(@{name='rename-old-source.cs';text=$old},@{name='rename-current-source.cs';text=$current})) {
        $path=Join-Path $Scratch $entry.name
        [IO.File]::WriteAllText($path,$entry.text)
        Write-NexusFixtureArtifact $path 'rename-native-source-copy-before-compile'
        Add-Type -TypeDefinition $entry.text -Language CSharp
    }
    $bridge=@'
using System;
using System.Collections.Generic;
using System.Reflection;
using System.Runtime.InteropServices;
public static class NexusRenameControl {
    public static Dictionary<string,object> Run(Type launcher,string initial,string final) {
        BindingFlags flags=BindingFlags.Static|BindingFlags.NonPublic;
        Type native=launcher.Assembly.GetType(launcher.Namespace+".NativeMethods");
        Type securityType=native.GetNestedType("SECURITY_ATTRIBUTES",BindingFlags.NonPublic);
        object security=Activator.CreateInstance(securityType);
        securityType.GetField("nLength").SetValue(security,Marshal.SizeOf(security));
        object[] open=new object[]{initial,(uint)0x110080,(uint)7,security,(uint)3,(uint)0x80,IntPtr.Zero};
        IntPtr handle=(IntPtr)native.GetMethod("CreateFileW",flags).Invoke(null,open);
        if(handle==new IntPtr(-1)) throw new Exception("own native DELETE/read-attributes open failed");
        try {
            object[] arguments=new object[]{handle,final,0};
            bool renamed=(bool)launcher.GetMethod("RenameFileHandle",flags).Invoke(null,arguments);
            return new Dictionary<string,object>{{"renamed",renamed},{"error",arguments[2]}};
        } finally {native.GetMethod("CloseHandle",flags).Invoke(null,new object[]{handle});}
    }
}
'@
    $bridgePath=Join-Path $Scratch 'rename-reflection-control.cs'
    [IO.File]::WriteAllText($bridgePath,$bridge)
    Write-NexusFixtureArtifact $bridgePath 'native-reflection-control-before-compile'
    Add-Type -TypeDefinition $bridge -Language CSharp
    $rows=@{}
    foreach($entry in @(@{name='missing_terminator';type='WorkflowyNexus.MissingTerminator.NativeMethods';launcher='WorkflowyNexus.MissingTerminator.NexusNativeLauncher'},
                       @{name='terminated';type='WorkflowyNexus.Terminated.NativeMethods';launcher='WorkflowyNexus.Terminated.NexusNativeLauncher'})) {
        $initial=Join-Path $Scratch ($entry.name+'-before.log')
        $final=Join-Path $Scratch ($entry.name+'-after.log')
        $bytes=[Text.Encoding]::UTF8.GetBytes('retained native rename bytes')
        [IO.File]::WriteAllBytes($initial,$bytes)
        $row=[NexusRenameControl]::Run(($entry.launcher -as [type]),[string]$initial,[string]$final)
        $renamed=$row['renamed']
        $row['source_copy']=$true;$row['tail_poison_outside_api_size']=$true
        $rows[$entry.name]=$row
        if($renamed) {$rows[$entry.name]['exact_bytes']=([Convert]::ToHexString([IO.File]::ReadAllBytes($final)) -ceq [Convert]::ToHexString($bytes))}
    }
    [IO.File]::WriteAllText((Join-Path $Scratch 'result.json'),($rows|ConvertTo-Json -Depth 8))
    if($rows.missing_terminator.renamed -or $rows.missing_terminator.error -ne 123) {throw 'native before sensitivity did not expose missing terminator'}
    if(-not $rows.terminated.renamed -or -not $rows.terminated.exact_bytes) {throw 'terminated native rename did not preserve exact file bytes'}
    $code=0
} catch {[IO.File]::WriteAllText((Join-Path $Scratch 'failure.txt'),($_|Out-String))}
finally {
    try {Complete-NexusFixtureOwnedProcesses -Scratch $Scratch -Exclude @($PID)}
    catch {$code=1;[IO.File]::WriteAllText((Join-Path $Scratch 'cleanup-failure.txt'),($_|Out-String))}
    [IO.File]::WriteAllText((Join-Path $Scratch 'exit-code.txt'),[string]$code)
}
exit $code
