#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('Status','Disable')][string]$Action='Status',
    [Parameter(Mandatory)][string]$StateDir,
    [Parameter(Mandatory)][string]$OwnerSid,
    [string]$RequestId,
    [switch]$SelfTest
)
$ErrorActionPreference='Stop'
$utf8=[Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding=$utf8
$OutputEncoding=$utf8
# This dedicated management process needs only native Windows system modules.
# Python may inherit PS7 module paths; contain that inheritance here, before
# any cmdlet autoload. No registry, parent-process or machine setting changes.
$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules')
$script:Data=Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'OrangeDeskWeChatDirect'
$script:Bin=Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'OrangeDeskWeChatDirect'
$script:TaskName='OrangeDesk-WeChatDirect'
$script:ServiceName='ProxiFyreService'
$script:VerifiedRequest=$false
$script:ParametersValidated=$false
$script:Mutex=$null
$script:Held=$false
$exitCode=0

function Local-Path([string]$Value) {
    if([string]::IsNullOrWhiteSpace($Value) -or $Value -notmatch '^[A-Za-z]:[\\/]' -or $Value.Contains([string][char]0)){throw 'An absolute local drive path is required.'}
    $p=[IO.Path]::GetFullPath($Value)
    $part=$p
    while($part){
        if(Test-Path -LiteralPath $part){if((Get-Item -LiteralPath $part -Force).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Reparse-point paths are not supported.'}}
        $parent=[IO.Path]::GetDirectoryName($part.TrimEnd('\'))
        if($parent -eq $part){break};$part=$parent
    }
    return $p
}
function Read-Json([string]$Path) {
    $null=Local-Path $Path
    $file=Get-Item -LiteralPath $Path -Force
    if($file.PSIsContainer -or $file.Length -gt 65536){throw 'JSON metadata exceeds the 64KB limit.'}
    $stream=$null;$reader=$null
    try{$stream=[IO.File]::Open($Path,'Open','Read',([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete));$reader=[IO.StreamReader]::new($stream,[Text.Encoding]::UTF8,$true);return ($reader.ReadToEnd() | ConvertFrom-Json)}
    finally{if($reader){$reader.Dispose()}elseif($stream){$stream.Dispose()}}
}
function Write-Json([string]$Path,$Value) {
    $null=Local-Path $Path
    $tmp=$Path+'.'+[guid]::NewGuid().ToString('N')+'.tmp'
    try{
        [IO.File]::WriteAllText($tmp,(ConvertTo-Json -InputObject $Value -Depth 10),$utf8)
        if([IO.File]::Exists($Path)){[IO.File]::Replace($tmp,$Path,[NullString]::Value)}else{[IO.File]::Move($tmp,$Path)}
    }finally{if([IO.File]::Exists($tmp)){[IO.File]::Delete($tmp)}}
}
function Get-Hash([string]$Path){$null=Local-Path $Path;return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()}
function Assert-Request {
    $r=Read-Json (Join-Path $StateDir 'last-request.json')
    if($r.state -cne 'pending' -or $r.request_id -cne $RequestId -or $r.owner_sid -cne $OwnerSid -or
        $r.desired_enabled -isnot [bool] -or $r.desired_enabled -or $Action -ne 'Disable'){throw 'This request is no longer the current pending operation.'}
}
function Assert-Protected([string]$Path){
    $null=Local-Path $Path
    $acl=Get-Acl -LiteralPath $Path
    $owner=$acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    if($owner -notin @('S-1-5-18','S-1-5-32-544')){throw 'Privileged component ownership is invalid.'}
    $write=[Security.AccessControl.FileSystemRights]::WriteData -bor [Security.AccessControl.FileSystemRights]::AppendData -bor [Security.AccessControl.FileSystemRights]::WriteExtendedAttributes -bor [Security.AccessControl.FileSystemRights]::WriteAttributes -bor [Security.AccessControl.FileSystemRights]::Delete -bor [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles -bor [Security.AccessControl.FileSystemRights]::ChangePermissions -bor [Security.AccessControl.FileSystemRights]::TakeOwnership
    foreach($rule in $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])){
        if($rule.AccessControlType -eq 'Allow' -and ($rule.FileSystemRights -band $write) -ne 0 -and $rule.IdentityReference.Value -notin @('S-1-5-18','S-1-5-32-544')){throw 'Privileged component is writable by an untrusted identity.'}
    }
}
function Get-OwnerMarker {
    $path=Join-Path $script:Data 'install-owner.json'
    if(-not (Test-Path -LiteralPath $path)){return $null}
    Assert-Protected $script:Data;Assert-Protected $path
    $m=Read-Json $path
    if($m.owner_sid -cne $OwnerSid -or $m.component -cne 'OrangeDesk-WeChatDirect'){throw 'This component belongs to a different owner.'}
    return $m
}
function Get-ProxiService {return Get-CimInstance Win32_Service -Filter "Name='ProxiFyreService'"}
function Get-ProxiExe($Service){
    if(-not $Service){throw 'ProxiFyre service is not installed.'}
    $raw=[string]$Service.PathName
    if($raw -match '^"([^"]+)"(?:\s.*)?$'){$p=$matches[1]}elseif($raw -match '^([^"\r\n]+?\.exe)(?:\s.*)?$'){$p=$matches[1]}else{throw 'Invalid ProxiFyre service image path.'}
    $p=Local-Path $p
    $expected=Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'ProxiFyre\ProxiFyre.exe'
    if($p -ine $expected -or -not [IO.File]::Exists($p)){throw 'ProxiFyre is not installed at the expected protected location.'}
    Assert-Protected (Split-Path -Parent $p);Assert-Protected $p
    return $p
}

function Get-OwnedComponents {
    # A same-named service or task on its own is never proof of ownership.
    $owner=Get-OwnerMarker
    $service=Get-ProxiService
    $task=Get-ScheduledTask -TaskPath '\' -TaskName $script:TaskName -ErrorAction SilentlyContinue
    if(-not $owner){
        if($service -or $task){throw '无法确认旧版微信服务或任务归本用户的伴航所有，未做更改。'}
        return @{state='not-installed'}
    }
    $serviceActive=$service -and ($service.State -ne 'Stopped' -or $service.StartMode -eq 'Auto')
    $taskActive=$task -and ($task.State -ne 'Disabled' -or $task.Settings.Enabled)
    if(-not $serviceActive -and -not $taskActive){return @{state='disabled'}}

    $manifest=Join-Path $script:Data 'manifest.json'
    Assert-Protected $manifest
    $m=Read-Json $manifest
    if($m.owner_sid -cne $OwnerSid){throw '旧版微信分流记录不属于当前用户。'}
    if($serviceActive){
        $exe=Get-ProxiExe $service
        $config=Join-Path (Split-Path -Parent $exe) 'app-config.json'
        Assert-Protected $config
        if($m.proxi_exe -ine $exe -or (Get-Hash $exe) -cne $m.proxi_exe_sha256 -or
           (Get-Hash $config) -cne $m.proxi_config_sha256){throw '旧版微信服务文件或配置已改变，无法确认归属。'}
    }
    if($taskActive){
        $relay=Join-Path $script:Bin 'WeChatDirectRelay.exe'
        $relayConfig=Join-Path $script:Data 'relay-config.json'
        if(@($task.Actions).Count -ne 1 -or $task.Actions[0].Execute -ine $relay -or
           $task.Actions[0].Arguments -cne ('"'+$relayConfig+'"') -or
           $task.Principal.UserId -notin @('SYSTEM','S-1-5-18') -or $m.relay_exe -ine $relay){
            throw '旧版微信转发任务与记录不符，无法确认归属。'
        }
    }
    return @{state='running';serviceActive=$serviceActive;taskActive=$taskActive;service=$service;task=$task}
}

function Stop-Owned {
    $owned=Get-OwnedComponents
    if($owned.serviceActive){
        Assert-Request
        if($owned.service.StartMode -eq 'Auto'){Set-Service -Name $script:ServiceName -StartupType Manual}
        if($owned.service.State -ne 'Stopped'){
            Assert-Request
            Stop-Service -Name $script:ServiceName
            (Get-Service -Name $script:ServiceName).WaitForStatus('Stopped',[TimeSpan]::FromSeconds(30))
        }
    }
    if($owned.taskActive){
        Assert-Request
        Disable-ScheduledTask -TaskPath '\' -TaskName $script:TaskName | Out-Null
        if($owned.task.State -eq 'Running'){
            Assert-Request
            Stop-ScheduledTask -TaskPath '\' -TaskName $script:TaskName
            $until=[DateTime]::UtcNow.AddSeconds(15)
            do{
                $task=Get-ScheduledTask -TaskPath '\' -TaskName $script:TaskName
                if($task.State -ne 'Running'){break}
                Start-Sleep -Milliseconds 200
            }while([DateTime]::UtcNow -lt $until)
        }
    }
}

function Get-Actual {
    $state=(Get-OwnedComponents).state
    if($Action -eq 'Disable' -and $state -eq 'not-installed'){$state='disabled'}
    $messages=@{
        'not-installed'='未发现旧版微信分流组件。'
        'disabled'='旧版微信分流组件已关闭。'
        'running'='旧版微信分流组件仍在运行或设为自动启动，请关闭旧版组件。'
    }
    return [ordered]@{state=$state;enabled=($state -eq 'running');owner_sid=$OwnerSid;request_id=$RequestId
        desired_enabled=$false;message=$messages[$state];updated_at=[DateTime]::UtcNow.ToString('o')}
}

try{
    Import-Module -Name ([IO.Path]::Combine($PSHOME,'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1')) -ErrorAction Stop
    $StateDir=Local-Path $StateDir
    if([IO.Path]::GetFileName($StateDir.TrimEnd('\')) -ine 'wechat-direct'){throw 'StateDir must be the dedicated wechat-direct directory.'}
    $sid=[Security.Principal.SecurityIdentifier]::new($OwnerSid)
    if($sid.Value -cne $OwnerSid -or $OwnerSid -notmatch '^S-1-5-21-(?:\d+-){3}\d+$'){throw 'A canonical Windows user SID is required.'}
    if($Action -eq 'Disable'){
        $id=[guid]::Empty
        if(-not [guid]::TryParseExact($RequestId,'D',[ref]$id) -or $id -eq [guid]::Empty -or $id.ToString('D') -cne $RequestId){throw 'A canonical nonzero request UUID is required.'}
    }
    $script:ParametersValidated=$true
    if($SelfTest){
        if($Action -eq 'Disable'){Assert-Request}
        $null=Get-Acl -LiteralPath $PSHOME
        $result=[ordered]@{state='self-test';enabled=$false;owner_sid=$OwnerSid;request_id=$RequestId;desired_enabled=$false}
    }elseif($Action -eq 'Status'){
        $result=Get-Actual
    }else{
        $identity=[Security.Principal.WindowsIdentity]::GetCurrent()
        $principal=[Security.Principal.WindowsPrincipal]::new($identity)
        if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'Administrator authorization is required.'}
        $script:Mutex=[Threading.Mutex]::new($false,('Local\OrangeDeskWeChatDirect-'+$OwnerSid))
        try{$script:Held=$script:Mutex.WaitOne(60000)}catch [Threading.AbandonedMutexException]{$script:Held=$true}
        if(-not $script:Held){throw '另一个旧版微信分流操作仍在进行，请稍后重试。'}
        Assert-Request
        $script:VerifiedRequest=$true
        Stop-Owned
        $result=Get-Actual
        if($result.state -ne 'disabled' -or $result.enabled){throw '未确认旧版微信服务和转发任务均已关闭。'}
    }
}catch{
    $failure=$_.Exception.Message
    $exitCode=1
    $result=[ordered]@{state='error';enabled=$false;owner_sid=$OwnerSid;request_id=$RequestId;desired_enabled=$false
        message=$failure;error=$failure;updated_at=[DateTime]::UtcNow.ToString('o')}
    if($script:VerifiedRequest){try{$result.enabled=[bool](Get-Actual).enabled}catch{}}
}finally{
    if(-not $SelfTest -and $script:ParametersValidated -and $Action -eq 'Disable'){
        try{
            # A stale operation may emit its own receipt, never overwrite the latest status.
            $receipt=Join-Path $StateDir ('request-'+$RequestId+'.result.json')
            if(-not [IO.File]::Exists($receipt)){Write-Json $receipt $result}
            if($script:VerifiedRequest){Assert-Request;Write-Json (Join-Path $StateDir 'status.json') $result}
        }catch{$exitCode=1}
    }
    if($script:Held){$script:Mutex.ReleaseMutex()}
    if($script:Mutex){$script:Mutex.Dispose()}
}
$result | ConvertTo-Json -Depth 10 -Compress
exit $exitCode
