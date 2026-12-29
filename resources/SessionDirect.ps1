#requires -Version 5.1
[CmdletBinding()]
param([int]$ParentId, [long]$ParentTicks, [string]$SessionPath)

function Initialize-DirectNative {
    $code=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'RouteApi.cs'))+[Environment]::NewLine+[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'SessionDirect.cs'))
    Add-Type -TypeDefinition $code
    [FastOrangeCombined.RouteApi]::CheckLayout()
}

function Test-CompanionParent {
    param([Diagnostics.Process]$Worker)
    try {
        return ($null -ne $Worker -and -not $Worker.HasExited -and $Worker.Id -eq $ParentId -and
            $Worker.StartTime.ToUniversalTime().Ticks -eq $ParentTicks -and
            -not [IO.File]::Exists((Join-Path $SessionPath 'stop')) -and
            -not [IO.File]::Exists((Join-Path $SessionPath 'session-direct.stop')))
    } catch { return $false }
}

function Write-DirectState([string]$State,[string]$Message) {
    $count=0; $direct=0; $conflicts=0
    if ($null -ne $engine) { $count=$engine.Count; $direct=$engine.DirectFlows; $conflicts=$engine.Conflicts }
    $status=[ordered]@{ state=$State; count=$count; message=$Message; direct_flows=$direct; conflicts=$conflicts; updated_at=[DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
    $writer.Write(($status | ConvertTo-Json -Compress))
}

function Find-TrustedChatPid {
    $valid=@{}; $script:WeixinIds=[Collections.Generic.List[int]]::new(); $script:QQId=0
    foreach ($proc in @(Get-Process -Name Weixin,WeChat,WeChatAppEx,QQ,QQNT -ErrorAction SilentlyContinue)) {
        try {
            if (-not [OrangeDesk.SessionDirect.Snapshot]::SameUser($proc)) {continue}
            $path=$proc.MainModule.FileName
            if ($path -notmatch '^[A-Za-z]:\\' -or [IO.Path]::GetFileName($path) -notin @('Weixin.exe','WeChat.exe','WeChatAppEx.exe','QQ.exe','QQNT.exe')) {continue}
            if ([IO.DriveInfo]::new([IO.Path]::GetPathRoot($path)).DriveType -ne 'Fixed') {continue}
            $file=[IO.FileInfo]::new($path)
            $key=$path+'|'+$file.LastWriteTimeUtc.Ticks+'|'+$file.Length
            if (-not $script:Signatures.ContainsKey($key)) {
                $sig=Get-AuthenticodeSignature -LiteralPath $path
                $info=[Diagnostics.FileVersionInfo]::GetVersionInfo($path)
                $name=[IO.Path]::GetFileNameWithoutExtension($path)
                $matchesProduct=($info.OriginalFilename -ieq ($name+'.exe') -or $info.ProductName -in @('Weixin','WeChat','微信','QQ','QQNT','腾讯QQ','WeChatAppEx'))
                if ($script:Signatures.Count -ge 128) { $script:Signatures.Clear() }
                $script:Signatures[$key]=($matchesProduct -and $sig.Status -eq 'Valid' -and
                    $null -ne $sig.SignerCertificate -and
                    $sig.SignerCertificate.Subject -match '(?:^|,\s*)(?:CN|O)="?(?:Tencent(?:\s|$)|深圳市腾讯|腾讯)')
            }
            if ($script:Signatures[$key] -and -not $proc.HasExited) {
                $valid[$proc.Id]=$true
                if ($proc.ProcessName -in @('Weixin','WeChat')) { $script:WeixinIds.Add($proc.Id) }
                if ($proc.ProcessName -in @('QQ','QQNT')) { $script:QQId=$proc.Id }
            }
        } catch { continue }
        finally { $proc.Dispose() }
    }
    return $valid.Keys
}

function Select-SessionGateway($Rows,$Adapters,$Status) {
    if ($Status.VpnReady -ne $true -or [string]::IsNullOrWhiteSpace($Status.Physical)) {return}
    $nic=@($Adapters | Where-Object { $_.Status -eq 'Up' -and $_.HardwareInterface -and -not $_.Virtual -and
        $_.Name -ceq $Status.Physical -and $_.InterfaceDescription -notmatch 'TAP-Windows|VPN|Virtual|TUN Adapter' })
    if ($nic.Count -ne 1) {return}
    $physical=@($Rows | Where-Object { $_.Index -eq $nic[0].ifIndex -and $_.Prefix -eq '0.0.0.0/0' -and $_.Gateway -ne '0.0.0.0' })
    $halves=@($Rows | Where-Object { $_.Prefix -in @('0.0.0.0/1','128.0.0.0/1') })
    if ($physical.Count -ne 1 -or $halves.Count -ne 2 -or $halves[0].Prefix -eq $halves[1].Prefix -or
        $halves[0].Luid -ne $halves[1].Luid -or $halves[0].Index -ne $halves[1].Index -or
        $halves[0].Index -eq $physical[0].Index) {return}
    $tap=@($Adapters | Where-Object { $_.Status -eq 'Up' -and $_.ifIndex -eq $halves[0].Index -and $_.InterfaceDescription -like '*TAP-Windows*' })
    if ($tap.Count -ne 1) {return}
    return [pscustomobject]@{ Route=$physical[0]; Id=([string]$nic[0].InterfaceGuid+'|'+$halves[0].Luid+'|'+$halves[0].Gateway) }
}

function Get-SessionGateway {
    $file=[IO.FileInfo]::new((Join-Path $SessionPath 'split-status.json'))
    if (-not $file.Exists -or $file.Length -gt 4096 -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        ([DateTime]::UtcNow-$file.LastWriteTimeUtc).TotalSeconds -gt 20) {return}
    $value=[IO.File]::ReadAllText($file.FullName) | ConvertFrom-Json
    $snapshot=Select-SessionGateway ([FastOrangeCombined.RouteApi]::Read()) @(Get-NetAdapter -IncludeHidden) $value
    if (-not $snapshot) {return}
    $ips=@(Get-NetIPAddress -InterfaceIndex $snapshot.Route.Index -AddressFamily IPv4 -ErrorAction Stop |
        Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -notmatch '^(0\.|127\.|169\.254\.)' })
    if ($ips.Count -ne 1) {return}
    return [pscustomobject]@{Route=$snapshot.Route; Id=$snapshot.Id; Local=[string]$ips[0].IPAddress}
}

function Start-SessionDirect {
    $ErrorActionPreference='Stop'
    $env:PSModulePath=Join-Path $PSHOME 'Modules'
    $script:Signatures=@{}
    $writer=$null; $engine=$null; $worker=$null; $failed=$false
    try {
        $principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
        if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {throw 'Elevation required.'}
        Initialize-DirectNative
        $worker=[Diagnostics.Process]::GetProcessById($ParentId)
        if (-not (Test-CompanionParent $worker) -or -not [OrangeDesk.SessionDirect.Snapshot]::SameUser($worker) -or
            $worker.MainModule.FileName -ine (Join-Path $PSHOME 'powershell.exe')) {throw 'Invalid companion worker.'}
        $writer=[OrangeDesk.SessionDirect.StatusWriter]::new($SessionPath)
        Write-DirectState 'waiting' '正在核验微信、QQ 和物理网卡。'
        $engine=[OrangeDesk.SessionDirect.Engine]::new([IO.File]::ReadAllLines((Join-Path $PSScriptRoot 'china-ipv4.txt')))
        $seeds=[OrangeDesk.SessionDirect.ServiceAddresses]::new()
        $clock=[Diagnostics.Stopwatch]::StartNew()
        while (Test-CompanionParent $worker) {
            $target=$null
            try { $target=Get-SessionGateway } catch { $target=$null }
            if (-not $target) {
                if (-not $engine.Clear()) {throw 'Unable to release expired routes.'}
                Write-DirectState 'waiting' '等待快橙和物理网卡就绪。'
            } else {
                $pids=[int[]]@(Find-TrustedChatPid)
                $now=[long]$clock.Elapsed.TotalSeconds
                $flows=[OrangeDesk.SessionDirect.Snapshot]::Connections()+$seeds.Read(($target.Id+'|'+$target.Local+'|'+$target.Route.Gateway),$script:WeixinIds.ToArray(),$script:QQId,$now)
                if (-not (Test-CompanionParent $worker)) {break}
                $engine.Sync($target.Route,$target.Id,$target.Local,$pids,$flows,$now)
                if (-not $pids.Count) {Write-DirectState 'waiting' '等待已签名的微信或 QQ 进程。'}
                elseif ($engine.Count -eq 0) {Write-DirectState 'waiting' '正在识别微信、QQ 独用的 IPv4 服务地址。'}
                elseif ($engine.DirectFlows -gt 0) {Write-DirectState 'running' ('已观察到 {0} 条物理网卡连接，维护 {1} 个临时目标。' -f $engine.DirectFlows,$engine.Count)}
                else {Write-DirectState 'running' ('已为 {0} 个目标设置临时直连，等待新连接。' -f $engine.Count)}
            }
            for ($i=0; $i -lt 6 -and (Test-CompanionParent $worker); ++$i) {Start-Sleep -Milliseconds 200}
        }
    } catch { $failed=$true }
    finally {
        if ($engine) {
            for ($retry=0; $retry -lt 3; ++$retry) {
                if ($engine.Clear()) {break}
                Start-Sleep -Milliseconds 150
            }
            if ($engine.Count -gt 0) {$failed=$true}
        }
        if ($writer) {
            try {
                if ($failed) {Write-DirectState 'error' '未能完成临时路由核验，请检查系统权限和网卡状态。'}
                else {Write-DirectState 'stopped' '微信、QQ 临时直连已停止。'}
            } finally {$writer.Dispose()}
        }
        if ($worker) {$worker.Dispose()}
    }
    if ($failed) {return 1}
    return 0
}

if ($MyInvocation.InvocationName -ne '.') {exit (Start-SessionDirect)}
