"""Session-scoped WeChat / QQ IPv4 routes. No services, installers or drivers.

Only the temporary route helper requires elevation. UAC and its process wait
run on a private thread, independently of the PAC worker and GUI RPC loop.
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time


# Pins are in the application, not a manifest beside the extracted resources.
# A resource change must deliberately update the pins and pass the package test.
PINS = {
    "SessionDirect.ps1": "1d5e5e9cd376d76285acaccabbd38776bac296384061cf8ab62b383c3b3794d2",
    "SessionDirect.cs": "9e9e5467558edd24d93c04cf717a868885bbab877bb6f526333682d967b14b8b",
    "RouteApi.cs": "91fcefe82e728573987c9dc581cb76c40c6ecc590c00102dda24fa9ff749fe6a",
    "china-ipv4.txt": "58790ccf97a41759d9ce05dca1118b756079956808f4241a29f58358d129e39b",
}

# The one-file extraction directory is writable by the current user. Recheck
# the compiled-in digests *after* UAC, with file locks held until PowerShell
# finishes using the four files. No path is interpolated as PowerShell code.
_BOOTSTRAP = r"""
$ErrorActionPreference = 'Stop'
$env:PSModulePath = [IO.Path]::Combine($PSHOME,'Modules')
function Decode-Path([string]$encoded) {
    [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($encoded))
}
$folder = Decode-Path '__FOLDER__'
$session = Decode-Path '__SESSION__'
$pins = @{__PINS__}
$locks = @()
$sha = [Security.Cryptography.SHA256]::Create()
try {
    $dir = [IO.DirectoryInfo]::new($folder)
    while ($null -ne $dir) {
        if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { exit 19 }
        $dir = $dir.Parent
    }
    foreach ($name in $pins.Keys) {
        $path = [IO.Path]::Combine($folder,$name)
        if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) { exit 19 }
        $file = [IO.File]::Open($path,'Open','Read','Read')
        $locks += $file
        if ($file.Length -gt 4194304) { exit 19 }
        $hash = [BitConverter]::ToString($sha.ComputeHash($file)).Replace('-','')
        if ($hash -ine $pins[$name]) { exit 19 }
    }
    if ([IO.File]::Exists([IO.Path]::Combine($session,'stop')) -or
        [IO.File]::Exists([IO.Path]::Combine($session,'session-direct.stop'))) { exit 0 }
    & ([IO.Path]::Combine($folder,'SessionDirect.ps1')) -ParentId __PID__ -ParentTicks __TICKS__ -SessionPath $session
    if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }
} finally {
    foreach ($file in $locks) { $file.Dispose() }
    $sha.Dispose()
}
"""


def _encoded(value: str) -> str:
    return base64.b64encode(value.encode("utf-16-le")).decode("ascii")


def _bootstrap(resources: Path, session: Path, pid: int, ticks: int) -> str:
    if type(pid) is not int or type(ticks) is not int or not 0 < pid < 2**32 or not 0 < ticks < 2**63:
        raise ValueError("无法确认伴航进程，未启动临时路由。")
    resources = resources.resolve(strict=True)
    for name, expected in PINS.items():
        item = resources / name
        if (item.resolve(strict=True) != item or item.stat().st_size > 4 * 1024 * 1024
                or hashlib.sha256(item.read_bytes()).hexdigest() != expected):
            raise ValueError("内置直连组件校验失败，请修复伴航程序。")
    pins = ";".join(f"'{name}'='{digest}'" for name, digest in PINS.items())
    return (_BOOTSTRAP.replace("__PINS__", pins).replace("__FOLDER__", _encoded(str(resources)))
            .replace("__SESSION__", _encoded(str(session))).replace("__PID__", str(pid))
            .replace("__TICKS__", str(ticks)))


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
    ]


def _run_elevated(resources: Path, session: Path, pid: int, ticks: int) -> int:
    if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
        raise ValueError("临时直连需要 64 位 Windows。")
    standard = Path.home() / ".OrangeDesk/network/sessions"
    if (not re.fullmatch("[0-9a-f]{32}", session.name) or session.parent != standard
            or session.resolve(strict=True) != session):
        raise ValueError("临时直连仅支持当前用户的本地伴航会话。")
    script = _bootstrap(resources, session, pid, ticks)
    if (session / "stop").exists() or (session / "session-direct.stop").exists():
        return 0
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    directory = ctypes.create_unicode_buffer(32768)
    if not 0 < kernel.GetSystemDirectoryW(directory, len(directory)) < len(directory):
        raise ctypes.WinError(ctypes.get_last_error())
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
    shell.ShellExecuteExW.restype = wintypes.BOOL
    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x40 | 0x100 | 0x400  # NOCLOSEPROCESS | NOASYNC | FLAG_NO_UI
    info.lpVerb = "runas"
    info.lpDirectory = directory.value
    info.lpFile = str(Path(directory.value) / "WindowsPowerShell/v1.0/powershell.exe")
    info.lpParameters = subprocess.list2cmdline([
        "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-EncodedCommand", _encoded(script),
    ])
    info.nShow = 0
    if not shell.ShellExecuteExW(ctypes.byref(info)) or not info.hProcess:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        code = wintypes.DWORD()
        if (kernel.WaitForSingleObject(info.hProcess, 0xffffffff) != 0
                or not kernel.GetExitCodeProcess(info.hProcess, ctypes.byref(code))):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value
    finally:
        kernel.CloseHandle(info.hProcess)


def _read(path: Path) -> dict:
    try:
        with path.open("rb") as stream:
            data = stream.read(8193)
        if len(data) <= 8192:
            value = json.loads(data.decode("utf-8-sig"))
            if isinstance(value, dict):
                return value
    except (OSError, ValueError, RecursionError):
        pass
    return {}


class SessionDirect:
    HEARTBEAT_TIMEOUT = 15

    def __init__(self, root: Path, resources: Path, *, writer, run=_run_elevated):
        self._lock = threading.RLock()
        self._resources = resources
        self._writer = writer
        self._run = run
        self._preferences = root / "session-direct-preferences.json"
        self._desired = (not self._preferences.exists()
                         or _read(self._preferences).get("desired_enabled") is True)
        self._target = None
        self._active = None
        self._stopping = False
        self._idle()

    def _set(self, state: str, message: str, count: int = 0):
        self._state = dict(state=state, message=message[:240], count=count, enabled=state == "running")

    def _idle(self):
        if self._desired:
            self._set("stopped", "随伴航启动，需 Windows 管理员授权。停止伴航后清理临时路由。")
        else:
            self._set("disabled", "已关闭微信、QQ 临时直连。")

    def status(self) -> dict:
        with self._lock:
            return dict(self._state, desired_enabled=self._desired)

    def change(self, enabled: bool) -> dict:
        if type(enabled) is not bool:
            raise ValueError("直连开关值无效。")
        with self._lock:
            self._writer(self._preferences, {"desired_enabled": enabled})
            self._desired = enabled
            if enabled:
                self._launch()
            else:
                self._retire()
            return self.status()

    def start(self, session: Path, pid: int, ticks: int):
        with self._lock:
            target = (session, pid, ticks)
            if target == self._target:
                return
            self._target = target
            if self._active:
                self._retire()
            else:
                self._launch()

    def stop(self):
        with self._lock:
            self._target = None
            self._retire()

    def _retire(self):
        if not self._active:
            self._idle()
            return
        self._stopping = True
        try:
            (self._active[0] / "session-direct.stop").touch()
            self._set("stopping", "正在撤销临时路由，请等待当前授权或清理结束。")
        except OSError:
            self._set("error", "无法通知直连助手，请停止本轮伴航。")

    def _launch(self):
        if self._active:
            # Never clear the stop marker while the previous UAC prompt or
            # elevated child is alive. Its completion will reconcile intent.
            return
        if not self._target or not self._desired:
            self._idle()
            return
        session, pid, ticks = self._target
        if not ticks or not pid or (session / "stop").exists():
            self._set("error", "未确认本轮伴航进程，临时直连未启动。")
            return
        try:
            (session / "session-direct.json").unlink(missing_ok=True)
            (session / "session-direct.stop").unlink(missing_ok=True)
            # A fresh object also identifies a retry in the same session.
            # A late read from the previous helper must never update it.
            self._active = (session, pid, ticks)
            self._stopping = False
            self._last_seen = time.monotonic()
            self._set("pending", "请确认 Windows 管理员授权，取消不影响网站分流。")
            threading.Thread(target=self._watch, args=self._active,
                             name="OrangeDesk-session-direct", daemon=True).start()
        except (RuntimeError, OSError):
            self._active = None
            self._set("error", "无法准备临时直连，请稍后重试。")

    def _watch(self, session: Path, pid: int, ticks: int):
        state, message = "error", "直连助手已退出，请检查网络后重新开启。"
        try:
            code = self._run(self._resources, session, pid, ticks)
            last = _read(session / "session-direct.json")
            if code == 19:
                message = "内置直连组件校验失败，已停止操作。"
            elif last.get("state") == "error" and isinstance(last.get("message"), str):
                message = last["message"]
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1223:
                state, message = "cancelled", "授权已取消，网站分流继续运行。可重新开启微信、QQ 直连。"
            else:
                message = "无法启动内置直连助手，请检查安装文件和管理员权限。"
        except ValueError as exc:
            message = str(exc)
        except Exception:
            message = "内置直连助手异常退出，请稍后重试。"
        with self._lock:
            self._active = None
            if self._stopping:
                self._stopping = False
                self._launch()
            else:
                # Cancellation or failure requires explicit retry. Never
                # raise a new UAC prompt on each coordinator poll.
                self._set(state, message)

    def refresh(self):
        with self._lock:
            active = self._active
            if not active or self._stopping:
                return
        record = _read(active[0] / "session-direct.json")
        with self._lock:
            if self._active is not active or self._stopping:
                return
            stamp, count = record.get("updated_at"), record.get("count")
            state, message = record.get("state"), record.get("message")
            if (type(stamp) in (float, int) and 0 < stamp < 1e11 and math.isfinite(stamp)
                    and -2 <= time.time() - stamp < self.HEARTBEAT_TIMEOUT
                    and type(count) is int and 0 <= count < 65536
                    and state in ("running", "waiting", "error", "stopped") and isinstance(message, str)):
                self._last_seen = time.monotonic() - max(0, time.time() - stamp)
                self._set(state, message, count)
            elif time.monotonic() - self._last_seen >= self.HEARTBEAT_TIMEOUT:
                self._set("waiting", "等待管理员授权或路由心跳，暂未确认直连。")
