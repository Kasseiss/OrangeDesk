#requires -Version 5.1
# Mock only. No elevation, network changes, external requests or config changes.
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$source=@('resources\RouteApi.cs','resources\SessionDirect.cs','tests\SessionDirectHarness.cs') |
    ForEach-Object {[IO.File]::ReadAllText((Join-Path $root $_))}
Add-Type -TypeDefinition ($source -join [Environment]::NewLine)
[OrangeDesk.SessionDirect.SessionHarness]::Run()
. (Join-Path $root 'resources\SessionDirect.ps1')
$adapters=@(
    [pscustomobject]@{ifIndex=5;Name='LAN';Status='Up';HardwareInterface=$true;Virtual=$false;InterfaceDescription='Physical';InterfaceGuid='guid1'}
    [pscustomobject]@{ifIndex=6;Name='USB';Status='Up';HardwareInterface=$true;Virtual=$false;InterfaceDescription='Ethernet';InterfaceGuid='guid2'}
    [pscustomobject]@{ifIndex=15;Name='TAP';Status='Up';HardwareInterface=$false;Virtual=$false;InterfaceDescription='TAP-Windows Adapter';InterfaceGuid='tap'}
)
$rows=@(
    [pscustomobject]@{Index=5;Prefix='0.0.0.0/0';Gateway='192.168.7.1';Luid=555}
    [pscustomobject]@{Index=6;Prefix='0.0.0.0/0';Gateway='192.168.8.1';Luid=666}
    [pscustomobject]@{Index=15;Prefix='0.0.0.0/1';Gateway='192.168.255.1';Luid=333}
    [pscustomobject]@{Index=15;Prefix='128.0.0.0/1';Gateway='192.168.255.1';Luid=333}
)
$status=[pscustomobject]@{Physical='LAN';VpnReady=$true}
if ((Select-SessionGateway $rows $adapters $status).Route.Index -ne 5) {throw 'Physical selection failed.'}
$status.Physical='TAP'
if (Select-SessionGateway $rows $adapters $status) {throw 'TAP cannot be a direct adapter.'}
$status.Physical='LAN'
$status.VpnReady=$false
if (Select-SessionGateway $rows $adapters $status) {throw 'No ready VPN.'}
$status.VpnReady=$true
if (Select-SessionGateway ($rows+@($rows[0])) $adapters $status) {throw 'Duplicate gateway accepted.'}
$rows[3].Prefix='0.0.0.0/1'
if (Select-SessionGateway $rows $adapters $status) {throw 'Duplicate half routes accepted.'}
Write-Output 'PASS physical matching, dual adapters, ambiguous and invalid network states'
$catalog=[OrangeDesk.SessionDirect.ServiceAddresses]::new()
if ($catalog.Read('mock',[int[]]@(),0,0).Count -ne 0) {throw 'No app may trigger DNS.'}
$e=[OrangeDesk.SessionDirect.Engine]::new([IO.File]::ReadAllLines((Join-Path $root 'resources\china-ipv4.txt')))
if (-not $e.Eligible('114.114.114.114') -or $e.Eligible('8.8.8.8')) {throw 'Embedded IPv4 policy failed.'}
Write-Output 'PASS bundled country data and idle service catalog'
