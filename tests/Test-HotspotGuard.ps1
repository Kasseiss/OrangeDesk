#requires -Version 5.1
# Offline. No UI, proxy, adapter or installed application is altered by these tests.
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$folder=Join-Path ([IO.Path]::GetTempPath()) ('OrangeDeskGuardMock-'+[guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($folder)
. (Join-Path $root 'resources\runtime.ps1') -StateRoot $folder
$cfg=Join-Path $folder 'hotspot-guard.json'
$script:checks=0
$script:nic=[pscustomobject]@{Status='Up';InterfaceType=71;Virtual=$false;HardwareInterface=$true;ifIndex=5;InterfaceGuid=[guid]::NewGuid()}
$script:adapters=@($script:nic)
$script:gateway=[pscustomobject]@{InterfaceIndex=5;NextHop='192.0.2.1'}
$script:defaults=@($script:gateway)
$script:profile=[pscustomobject]@{Name='Test phone';InterfaceIndex=5;IPv4Connectivity='Internet'}
$script:profiles=@($script:profile)
$script:attempts=0
$script:fail=$false
function Get-NetAdapter {param([switch]$Physical,[switch]$IncludeHidden,$ErrorAction)
    $script:attempts++
    if ($script:fail) {throw 'sensitive detail'}
    return $script:adapters
}
function Get-NetRoute {param($AddressFamily,$DestinationPrefix,$PolicyStore,$ErrorAction) return $script:defaults }
function Get-NetConnectionProfile {param($InterfaceIndex,$ErrorAction) return $script:profiles }
function Confirm-Blocked([string]$Title,[scriptblock]$Action={Assert-TrustedHotspot}) {
    try {
        & $Action
    } catch [OperationCanceledException] {
        if ($_.Exception.Message -cne $script:GuardWarning -or $script:StopReason -cne $script:GuardWarning) {throw 'guard warning was not sanitized'}
        $script:checks++
        Write-Host ('PASS '+$Title)
        return
    }
    throw ('Not blocked: '+$Title)
}
try {
    Assert-TrustedHotspot
    Write-AtomicJson $cfg @{enabled=$false}
    Assert-TrustedHotspot
    if ($script:attempts) {throw 'Opt-out queried network identity'}
    $script:checks+=2
    foreach ($broken in @('null','{}','{"enabled":"false"}','{"enabled":true,"fingerprint":"x"}','{"enabled":false','{"enabled":0}',('x'*4097))) {
        [IO.File]::WriteAllText($cfg,$broken,$script:Utf8)
        Confirm-Blocked 'invalid configuration'
    }
    $fp=Get-HotspotFingerprint
    if ($fp -cnotmatch '\A[a-f0-9]{64}\z') {throw 'Invalid fingerprint'}
    Write-AtomicJson $cfg @{enabled=$true;fingerprint=$fp}
    Assert-TrustedHotspot
    $script:checks++
    $script:profile.Name='Campus'
    Confirm-Blocked 'different Wi-Fi profile'
    Confirm-Blocked 'final UI action check' {Test-UiMayAct}
    $script:profile.Name='Test phone'
    $saved=$script:nic.InterfaceGuid
    $script:nic.InterfaceGuid=[guid]::NewGuid()
    Confirm-Blocked 'different physical interface'
    $script:nic.InterfaceGuid=$saved
    $script:nic.InterfaceType=6
    Confirm-Blocked 'wired interface'
    $script:nic.InterfaceType=71
    $script:adapters=@($script:nic,$script:nic)
    Confirm-Blocked 'ambiguous adapters'
    $script:adapters=@()
    Confirm-Blocked 'no adapter'
    $script:adapters=@($script:nic)
    $script:defaults=@()
    Confirm-Blocked 'no default route'
    $script:defaults=@($script:gateway,$script:gateway)
    Confirm-Blocked 'multiple default routes'
    $script:defaults=@($script:gateway)
    $script:gateway.InterfaceIndex=7
    Confirm-Blocked 'wrong gateway'
    $script:gateway.InterfaceIndex=5
    $script:profiles=@()
    Confirm-Blocked 'no network profile'
    $script:profiles=@($script:profile)
    $script:profile.Name=' '
    Confirm-Blocked 'blank profile'
    $script:profile.Name='Test phone'
    $script:profile.IPv4Connectivity='Disconnected'
    Confirm-Blocked 'disconnected profile'
    $script:profile.IPv4Connectivity=$null
    Confirm-Blocked 'unknown profile status'
    $script:profile.IPv4Connectivity='Internet'
    $script:fail=$true
    Confirm-Blocked 'query exception'
    $script:fail=$false
    Assert-TrustedHotspot
    Write-AtomicJson $cfg @{enabled=$false}
    Confirm-Blocked 'setting changed mid-session'
    [IO.File]::Delete($cfg)
    Confirm-Blocked 'settings removed mid-session'
    Write-Host ('ALL '+$script:checks+' HOTSPOT CHECKS PASSED')
} finally {
    if ([IO.File]::Exists($cfg)) { [IO.File]::Delete($cfg) }
    [IO.Directory]::Delete($folder)
}
