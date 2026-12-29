#requires -Version 5.1
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
. (Join-Path $root '源码\CombinedRuntime.ps1')
$script:choice='auto'
$script:adapters=@(
    [pscustomobject]@{Status='Up'; ifIndex=21; InterfaceType=71}
    [pscustomobject]@{Status='Up'; ifIndex=44; InterfaceType=6}
)
function Read-Json {param($path) return @{direct_preference=$script:choice}}
function Get-NetAdapter {
    param([switch]$Physical,[switch]$IncludeHidden)
    if ($Physical) { $script:adapters }
}
function Get-NetRoute {
    param($AddressFamily,$PolicyStore)
    foreach($adapter in $script:adapters) {
        [pscustomobject]@{DestinationPrefix='0.0.0.0/0';NextHop='192.168.2.1';InterfaceIndex=$adapter.ifIndex;InterfaceAlias='test'}
    }
}
function Assert-Ambiguous {
    try {$null=Get-BrowserTarget} catch {if($_.Exception.Message -match '未找到唯一'){return};throw}
    throw 'Unresolved dual gateway must not be guessed.'
}
Assert-Ambiguous
$script:choice='wifi'
if ((Get-BrowserTarget).Index -ne 21) {throw 'Wi-Fi selection'}
$script:choice='ethernet'
if ((Get-BrowserTarget).Index -ne 44) {throw 'Ethernet selection'}
$script:adapters[0].InterfaceType=6
Assert-Ambiguous
$script:choice='wifi'
$script:adapters=@($script:adapters[1])
if ((Get-BrowserTarget).Index -ne 44) {throw 'Unique gateway should work regardless of preference'}
'PASS dual gateway preference, ambiguous matches and single gateway fallback'
