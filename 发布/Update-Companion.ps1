#requires -Version 5.1
[CmdletBinding()]
param()
$ErrorActionPreference='Stop'
try {
    $source=Join-Path $PSScriptRoot '快橙伴航.exe'
    $install=Join-Path $env:LOCALAPPDATA 'Programs\OrangeDesk'
    $target=Join-Path $install 'OrangeDesk.exe'
    if(-not (Test-Path -LiteralPath $source -PathType Leaf)){throw '找不到随附的快橙伴航.exe。请保持更新器和新版程序在同一个文件夹。'}
    $version=(Get-Item -LiteralPath $source).VersionInfo.ProductVersion
    if($version -ne '1.4.1'){throw '新版程序的版本不正确，更新已停止。'}
    $sourceHash=(Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash
    $expected=(Get-Content -LiteralPath (Join-Path $PSScriptRoot '程序SHA256.txt') -Raw).Trim()
    if($sourceHash -ne $expected){throw '新版程序完整性检查失败，更新已停止。'}
    Write-Host '正在正常关闭旧版伴航并保存程序备份。快橙本体和所选VPN节点保持原状态。'
    if(Test-Path -LiteralPath $target -PathType Leaf) {
        # 安装版的界面不处理命令行。单文件更新后，目录内可能还留有旧版 orange.exe。
        $shutdownExe=$target
        $cli=Join-Path $install 'orange.exe'
        if((Test-Path -LiteralPath $cli -PathType Leaf) -and
           (Test-Path -LiteralPath (Join-Path $install '_internal') -PathType Container) -and
           (Get-Item -LiteralPath $cli).VersionInfo.ProductVersion -eq (Get-Item -LiteralPath $target).VersionInfo.ProductVersion) {
            $shutdownExe=$cli
        }
        $old=Start-Process -FilePath $shutdownExe -ArgumentList @('shutdown','--close-ui') -WindowStyle Hidden -PassThru
        if(-not $old.WaitForExit(60000)){throw '旧版仍在保存或恢复设置，请等待完成后重新运行更新器。'}
        if($old.ExitCode -ne 0){throw '旧版未确认正常退出，尚未替换程序。请在旧版中停止伴航后重试。'}
        $backup=Join-Path $install ('backups\'+(Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
        New-Item -ItemType Directory -Path $backup -Force | Out-Null
        Copy-Item -LiteralPath $target -Destination (Join-Path $backup 'OrangeDesk.exe')
    } else {New-Item -ItemType Directory -Path $install -Force | Out-Null}
    $pending=Join-Path $install ('OrangeDesk.update.'+[Guid]::NewGuid().ToString('N')+'.exe')
    Copy-Item -LiteralPath $source -Destination $pending
    if((Get-FileHash -LiteralPath $pending -Algorithm SHA256).Hash -ne $sourceHash){throw '复制后的程序校验失败，尚未替换旧版。'}
    if(Test-Path -LiteralPath $target){[IO.File]::Replace($pending,$target,[NullString]::Value)}else{[IO.File]::Move($pending,$target)}
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot '网络监测使用说明.txt') -Destination (Join-Path $install '网络监测使用说明.txt')
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Claude出口保护使用说明.txt') -Destination (Join-Path $install 'Claude出口保护使用说明.txt')
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot '微信直连使用说明.txt') -Destination (Join-Path $install '微信直连使用说明.txt')
    foreach($file in @('安装与使用.txt','Bing.html','必应重搜.html')){
        $doc=Join-Path $PSScriptRoot $file
        if(Test-Path -LiteralPath $doc -PathType Leaf){ Copy-Item -LiteralPath $doc -Destination (Join-Path $install $file) }
    }
    Start-Process -FilePath $target -WindowStyle Hidden | Out-Null
    Write-Host '已更新至 1.4.1。使用底部导航切换页面，点击右下角“启动伴航”即可开始分流。'
} catch {Write-Host ('更新未完成：'+$_.Exception.Message) -ForegroundColor Red;exit 1}
