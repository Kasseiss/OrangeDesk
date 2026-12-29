"""Legacy shutdown with mocked host dependencies and read-only PS5.1 parameter checks."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import uuid


@unittest.skipUnless(os.name == "nt", "Windows PowerShell 5.1 required")
class WeChatHelperTests(unittest.TestCase):
    SID = "S-1-5-21-11-22-33-1001"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="orange-wechat-ps51-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.state = self.folder / "wechat-direct"
        self.state.mkdir()
        resources = Path(__file__).resolve().parents[1] / "resources"
        shutil.copyfile(resources / "Set-WeChatDirect.ps1", self.folder / "Set-WeChatDirect.ps1")
        self.request_id = str(uuid.uuid4())

    def invoke(self, action="Status", marker=None, sid=None, request=True, state=None, environment=None):
        if marker is not None:
            (self.state / "last-request.json").write_text(json.dumps(marker), encoding="utf-8")
        before = {p.name: p.read_bytes() for p in self.state.iterdir()}
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        command = [str(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", str(self.folder / "Set-WeChatDirect.ps1"), "-SelfTest", "-Action", action,
                   "-StateDir", str(state or self.state), "-OwnerSid", sid or self.SID]
        if request:
            command += ["-RequestId", self.request_id]
        result = subprocess.run(command, capture_output=True, encoding="utf-8-sig", errors="replace",
                                timeout=25, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                env=environment)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.state.iterdir()},
                         "SelfTest must not write status, receipts, or privileged state")
        if action == "Enable":
            return result.returncode, result.stdout
        return result.returncode, json.loads(result.stdout)

    def marker(self, enabled):
        return dict(state="pending", request_id=self.request_id, owner_sid=self.SID, desired_enabled=enabled)

    def test_legacy_enable_is_rejected_at_parameter_binding(self):
        code, output = self.invoke("Enable", self.marker(True))
        self.assertNotEqual(code, 0)
        self.assertNotIn("self-test", output)

    def test_helper_contains_no_installer_command_or_service_startup(self):
        source = (self.folder / "Set-WeChatDirect.ps1").read_text(encoding="utf-8-sig").lower()
        for forbidden in ("start-service", "start-process", "start-scheduledtask", "enable-scheduledtask",
                          "register-scheduledtask", "new-service", "invoke-webrequest", "http://", "https://",
                          "compile-relay", "enable-owned", "add-type", "install-package", "startupType automatic"):
            self.assertNotIn(forbidden.lower(), source)

    def test_status_self_test_does_not_require_a_relay(self):
        code, value = self.invoke(request=False)
        self.assertEqual(code, 0, value)
        self.assertEqual(value["state"], "self-test")
        self.assertFalse(value["desired_enabled"])

    def test_python_child_ps51_with_inherited_ps7_modules_can_read_acl(self):
        ps7 = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "PowerShell/7/Modules"
        if not (ps7 / "Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1").is_file():
            self.skipTest("PowerShell 7 module path fixture is not installed")
        environment = dict(os.environ)
        inherited = environment.get("PSModulePath", "")
        environment["PSModulePath"] = str(ps7) + os.pathsep + inherited
        before = environment["PSModulePath"]
        code, value = self.invoke(request=False, environment=environment)
        self.assertEqual(code, 0, value)
        self.assertEqual(value["state"], "self-test")
        self.assertEqual(environment["PSModulePath"], before)

    def test_disable_current_request_is_accepted(self):
        code, value = self.invoke("Disable", self.marker(False))
        self.assertEqual(code, 0, value)
        self.assertIs(value["desired_enabled"], False)

    def test_superseded_request_refused(self):
        marker = self.marker(False)
        marker["request_id"] = str(uuid.uuid4())
        code, value = self.invoke("Disable", marker)
        self.assertEqual(code, 1)
        self.assertIn("no longer", value["error"])

    def test_opposite_desired_state_refused(self):
        code, value = self.invoke("Disable", self.marker(True))
        self.assertEqual(code, 1)
        self.assertIn("no longer", value["error"])

    def test_other_owner_refused(self):
        marker = self.marker(False)
        marker["owner_sid"] = "S-1-5-21-11-22-33-1002"
        code, value = self.invoke("Disable", marker)
        self.assertEqual(code, 1)
        self.assertIn("no longer", value["error"])

    def test_string_desired_state_refused(self):
        marker = self.marker(True)
        marker["desired_enabled"] = "false"
        code, value = self.invoke("Disable", marker)
        self.assertEqual(code, 1)
        self.assertIn("no longer", value["error"])

    def test_missing_request_refused(self):
        code, value = self.invoke("Disable", request=False)
        self.assertEqual(code, 1)
        self.assertIn("UUID", value["error"])

    def test_wrong_state_directory_refused(self):
        code, value = self.invoke(request=False, state=self.folder)
        self.assertEqual(code, 1)
        self.assertIn("dedicated", value["error"])

    def test_noncanonical_sid_refused(self):
        code, value = self.invoke(sid="S-1-5-18", request=False)
        self.assertEqual(code, 1)
        self.assertIn("user SID", value["error"])

    def run_helper_functions(self, body):
        script = r'''
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$env:PSModulePath=Join-Path $PSHOME 'Modules'
$tokens=$null;$errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile($args[0],[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'Parse error'}
$functions=$ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]},$false)
. ([scriptblock]::Create(($functions | ForEach-Object {$_.Extent.Text}) -join [Environment]::NewLine))
$script:Data=$PSScriptRoot
function Invoke-WebRequest {throw 'Unexpected network access'}
''' + body
        runner = self.folder / "mock-functions.ps1"
        runner.write_text(script, encoding="utf-8-sig")
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                 "-File", str(runner), str(self.folder / "Set-WeChatDirect.ps1")],
                                capture_output=True, encoding="utf-8-sig", errors="replace", timeout=20,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_legacy_state_and_shutdown_use_only_verified_owned_components(self):
        results = self.run_helper_functions(r'''
$OwnerSid='S-1-5-21-11-22-33-1001'
$RequestId=''
$script:Bin='C:\mock-bin'
$script:Data='C:\mock-data'
$script:ServiceName='ProxiFyreService'
$script:TaskName='OrangeDesk-WeChatDirect'
function Get-OwnerMarker {if($case -in @('absent','foreign')){return $null};return @{owner_sid=$OwnerSid}}
function Get-ProxiService {return $script:svc}
function Get-ProxiExe {return 'C:\mock-proxi\ProxiFyre.exe'}
function Get-ScheduledTask {return $script:tsk}
function Assert-Protected {}
function Assert-Request {if($case -eq 'stale'){throw 'Stale request'}}
function Read-Json {
    return @{owner_sid=$OwnerSid;proxi_exe='C:\mock-proxi\ProxiFyre.exe';relay_exe='C:\mock-bin\WeChatDirectRelay.exe'
        proxi_exe_sha256='good';proxi_config_sha256='good'}
}
function Get-Hash([string]$Path){if($case -eq 'modified' -and $Path.EndsWith('app-config.json')){return 'bad'};return 'good'}
function Set-Service([string]$Name,[string]$StartupType){
    if($Name -ne $script:ServiceName -or $StartupType -ne 'Manual'){throw 'Unexpected service modification'}
    $script:svc.StartMode='Manual';$script:changes+='manual'
}
function Stop-Service([string]$Name){
    if($Name -ne $script:ServiceName){throw 'Unexpected service stop'}
    $script:svc.State='Stopped';$script:changes+='stop-service'
}
function Get-Service {
    $obj=[pscustomobject]@{}
    $obj | Add-Member ScriptMethod WaitForStatus {param($status,$timeout)}
    return $obj
}
function Disable-ScheduledTask {
    $script:tsk.Settings.Enabled=$false
    if($script:tsk.State -ne 'Running'){$script:tsk.State='Disabled'}
    $script:changes+='disable-task'
}
function Stop-ScheduledTask {$script:tsk.State='Disabled';$script:changes+='stop-task'}
$out=@{}
foreach($case in @('absent','disabled','active','missing','auto','foreign','modified','other-task','stale')){
    $script:changes=@()
    $script:svc=@{State='Running';StartMode='Auto'}
    $script:tsk=@{State='Running';Settings=@{Enabled=$true};Principal=@{UserId='SYSTEM'}
        Actions=@(@{Execute='C:\mock-bin\WeChatDirectRelay.exe';Arguments='"C:\mock-data\relay-config.json"'})}
    if($case -eq 'auto'){$script:svc.State='Stopped'}
    if($case -in @('disabled','auto')){$script:tsk.State='Disabled';$script:tsk.Settings.Enabled=$false}
    if($case -in @('absent','disabled','missing')){$script:svc=$null}
    if($case -eq 'absent'){$script:tsk=$null}
    if($case -eq 'other-task'){$script:tsk.Actions[0].Execute='C:\other.exe'}
    $before='error';$after='error'
    try{
        $Action='Status';$before=(Get-Actual).state
        if($script:changes.Count){throw 'Status must not modify anything'}
        $Action='Disable';Stop-Owned;$after=(Get-Actual).state
    }catch{}
    $out[$case]=@{before=$before;after=$after;changes=$script:changes}
}
$out | ConvertTo-Json -Depth 5 -Compress
''')
        for name in ("absent", "disabled"):
            self.assertEqual(results[name]["before"], "not-installed" if name == "absent" else "disabled")
            self.assertEqual(results[name]["after"], "disabled")
            self.assertEqual(results[name]["changes"], [])
        for name in ("active", "missing", "auto"):
            self.assertEqual(results[name]["before"], "running")
            self.assertEqual(results[name]["after"], "disabled")
        self.assertEqual(results["active"]["changes"], ["manual", "stop-service", "disable-task", "stop-task"])
        self.assertEqual(results["auto"]["changes"], ["manual"])
        self.assertEqual(results["missing"]["changes"], ["disable-task", "stop-task"])
        for name in ("foreign", "modified", "other-task", "stale"):
            self.assertEqual(results[name]["after"], "error", name)
            self.assertEqual(results[name]["changes"], [], name)


if __name__ == "__main__":
    unittest.main()
