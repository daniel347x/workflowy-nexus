<# TEST ONLY: delegate installation/freeze/identity/selection to the real product
   installer. Runtime resolution uses the already-allowed base; the install
   artifact argument uses the separately pinned pristine wheel instead of Git.
   Setup tool processes use the existing record-first contained fixture starter.
   No product Start/Restart/native-launch binding is substituted. #>
function Install-NexusFixtureCandidate {
    param([string]$SourceRoot,[string]$Scratch,[string]$Wheel,[string]$Commit,[string]$EvidenceLabel='')
    $manifest=$Wheel+'.manifest.json'
    if(-not (Test-Path -LiteralPath $manifest)){throw 'pristine wheel manifest missing'}
    $pin=Get-Content -LiteralPath $manifest -Raw|ConvertFrom-Json
    if($pin.commit -cne $Commit -or (Get-FileHash $Wheel -Algorithm SHA256).Hash.ToLowerInvariant() -cne $pin.wheel_sha256){throw 'pristine wheel pin differs'}
    $root=Join-Path $Scratch 'deployments'
    $desktop=Join-Path $env:APPDATA 'Claude\claude_desktop_config.json'
    $null=[IO.Directory]::CreateDirectory((Split-Path $desktop -Parent))
    $entry=@{mcpServers=@{workflowy=@{command='workflowy-mcp-shim';args=@();env=@{WORKFLOWY_NEXUS_CONFIG=$env:WORKFLOWY_NEXUS_CONFIG}}}}
    [IO.File]::WriteAllText($desktop,($entry|ConvertTo-Json -Depth 8))
    foreach($path in @((Join-Path $env:USERPROFILE '.claude.json'),(Join-Path $env:USERPROFILE '.mcp.json'),(Join-Path $Scratch 'mcp_servers_cache.json'))){
        $null=[IO.Directory]::CreateDirectory((Split-Path $path -Parent))
        [IO.File]::WriteAllText($path,($entry|ConvertTo-Json -Depth 8))
    }
    $constraints=Join-Path $Scratch 'install-constraints.txt'
    [IO.File]::WriteAllText($constraints,"uvicorn==0.54.0`n")
    Import-Module (Join-Path $SourceRoot 'scripts\WorkflowyNexusDeployment.psm1') -Force
    $module=Get-Module WorkflowyNexusDeployment
    $tool={
        param([string]$Executable,[string[]]$Arguments)
        $argsCopy=@($Arguments)
        if($argsCopy -contains 'install' -and $argsCopy[-1] -like 'git+*'){$argsCopy[-1]=$Wheel}
        $phase='install-tool-'+[Guid]::NewGuid().ToString('N')
        $record=Start-NexusHiddenFixtureProcess -Executable $Executable -Arguments $argsCopy -WorkingDirectory $Scratch -Scratch $Scratch -Phase $phase
        $handle=$global:NexusFixtureOwnedHandles[[int]$record.pid]
        # This wait observes setup only, not a product readiness/shutdown limit.
        if([NexusFixtureNative]::WaitForSingleObject($handle,600000) -ne 0){throw "fixture install tool observation expired: $phase"}
        [uint32]$code=0
        if(-not [NexusFixtureNative]::GetExitCodeProcess($handle,[ref]$code)){throw 'setup exit observation failed'}
        $out=[IO.File]::ReadAllText((Join-Path $Scratch "$phase.stdout.log"))
        $err=[IO.File]::ReadAllText((Join-Path $Scratch "$phase.stderr.log"))
        Write-NexusFixtureRecord (Join-Path $Scratch 'install-tool-results.jsonl') @{phase=$phase;executable=$Executable;arguments=$argsCopy;exit_code=$code;record=$record}
        if($code -ne 0){throw "fixture install tool failed ($code): $phase`n$err`n$out"}
        if($err){Write-Host $err}
        return $out.TrimEnd()
    }.GetNewClosure()
    & $module {
        param($Tool)
        $script:D2OriginalTool=(Get-Command Invoke-NexusTool).ScriptBlock
        $script:D2OriginalRuntime=(Get-Command Get-NexusPythonRuntime).ScriptBlock
        $script:D2Tool=$Tool
        function script:Invoke-NexusTool([string]$Executable,[string[]]$Arguments){ & $script:D2Tool $Executable $Arguments }
        function script:Get-NexusPythonRuntime([string]$DeploymentRoot,[string]$Version,[string]$UvPath){
            [pscustomobject]@{path='C:\Users\danie\AppData\Local\workflowy-nexus\python\3.13.7';interpreter='C:\Users\danie\AppData\Local\workflowy-nexus\python\3.13.7\python.exe';version='3.13.7';python_version='3.13.7'}
        }
    } $tool
    $saved=@{}
    try {
        foreach($name in @('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','UV_CONSTRAINT','UV_NO_PROGRESS','UV_PYTHON_DOWNLOADS','UV_OFFLINE')){
            $saved[$name]=[Environment]::GetEnvironmentVariable($name,'Process')
            [Environment]::SetEnvironmentVariable($name,$null,'Process')
        }
        $env:UV_CONSTRAINT=$constraints;$env:UV_NO_PROGRESS='1';$env:UV_PYTHON_DOWNLOADS='never'
        if($env:D2_OFFLINE_INSTALLER -eq '1'){$env:UV_OFFLINE='1'}
        $uv=(Get-Command uv.exe).Source
        $deployment=Install-NexusDeployment -DeploymentRoot $root -Revision $Commit -Source 'https://127.0.0.1:9/not-contacted.git' -PythonVersion '3.13.7' -UvPath $uv -DesktopConfigPath $desktop
    } finally {
        & $module {
            Set-Item Function:script:Invoke-NexusTool $script:D2OriginalTool
            Set-Item Function:script:Get-NexusPythonRuntime $script:D2OriginalRuntime
        }
        foreach($name in $saved.Keys){[Environment]::SetEnvironmentVariable($name,$saved[$name],'Process')}
    }
    $support=Join-Path $Scratch 'installed-test-support'
    $null=[IO.Directory]::CreateDirectory($support)
    foreach($name in @('windows_fixture_runtime.py','windows_fixture_hooks.py','windows_wsl_instrumentation.py','windows_fixture_cache.py','windows_output_qualification.py','windows_semantic_qualification.py','windows_installed_qualification.py','windows_whole_work.py','windows_startup_qualification.py','windows_broker_qualification.py','windows_launch_file_fixture.py','windows_launch_graph_fixture.py','windows_launch_exit_fixture.py')){
        Copy-Item -LiteralPath (Join-Path $SourceRoot "tests\$name") -Destination $support
        Write-NexusFixtureArtifact (Join-Path $support $name) 'installed-test-support-before-execution'
    }
    $runtime=(Join-Path $support 'windows_fixture_runtime.py')|ConvertTo-Json -Compress
    $observer=(Join-Path $support 'windows_installed_qualification.py')|ConvertTo-Json -Compress
    $manifestJson=$manifest|ConvertTo-Json -Compress
    $deploymentJson=(Join-Path (Split-Path $deployment.environment_path -Parent) 'deployment.json')|ConvertTo-Json -Compress
    $inventoryName=if($EvidenceLabel){"installed-inventory-$EvidenceLabel.json"}else{'installed-inventory.json'}
    $outputJson=(Join-Path $Scratch $inventoryName)|ConvertTo-Json -Compress
    $code="import runpy,json; runpy.run_path($runtime)['install'](); print(json.dumps(runpy.run_path($observer)['installed_inventory']($manifestJson,$deploymentJson,$outputJson)))"
    $null=Invoke-NexusHiddenFixturePython -Executable $deployment.interpreter -Arguments @('-I','-c',$code) -Scratch $Scratch -Phase 'installed-byte-inventory' -BudgetSeconds 180
    $supportJson=$support|ConvertTo-Json -Compress
    $pth=Join-Path $deployment.environment_path 'Lib\site-packages\00-d2-fixture.pth'
    [IO.File]::WriteAllText($pth,"import sys; sys.dont_write_bytecode=True; sys.path.insert(0,$supportJson); import windows_fixture_runtime; windows_fixture_runtime.install()`n")
    Write-NexusFixtureArtifact $pth 'installed-support-bootstrap-no-product-overlay'
    $seams=@{runtime_resolution='existing allowed base, no runtime acquisition';artifact='pristine pinned wheel replaces only Git install argument';setup_tool_start='existing record-first contained starter';installer='actual Install-NexusDeployment freeze identity manifest and Select-NexusDeployment';product_launch='unchanged';desktop_config=$desktop;source_commit=$Commit;wheel=$Wheel;wheel_sha256=$pin.wheel_sha256;support_directory=$support;distinct_release_upgrade=$false}
    $seams.offline_owned_cache=($env:D2_OFFLINE_INSTALLER -eq '1')
    $preparationName=if($EvidenceLabel){"installed-preparation-$EvidenceLabel.json"}else{'installed-preparation.json'}
    [IO.File]::WriteAllText((Join-Path $Scratch $preparationName),($seams|ConvertTo-Json -Depth 8))
    return $deployment
}
