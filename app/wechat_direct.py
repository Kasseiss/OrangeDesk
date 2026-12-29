"""Read and retire the legacy WeChat service. No installation or startup path."""
from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid


class WeChatDirectError(RuntimeError):
    pass


def _read(path: Path) -> dict:
    if path.stat().st_size > 65536:
        raise ValueError("WeChat direct state is too large")
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("invalid WeChat direct state")
    return value


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class WeChatDirect:
    PENDING_SECONDS = 600

    def __init__(self, root: Path, resources: Path, powershell: str, owner_sid,
                 run=None, elevate=None):
        self.root = Path(root).resolve()
        self.directory = self.root / "wechat-direct"
        self.resources = Path(resources)
        self.powershell = powershell
        self.owner_sid = owner_sid
        self.run = run or subprocess.run
        self.elevate = elevate or self._elevate
        self._lock = threading.RLock()
        self._operation = threading.Lock()
        self._pending = None
        self._cache = dict(state="checking", enabled=False, desired_enabled=False,
                           owner_sid="", request_id="", interface_name="",
                           message="旧版微信分流仅支持检查和关闭。")
        # Never replay an old opt-in. Invalidate a pending launch marker so the
        # previous helper's next Assert-Request cannot proceed with that request.
        try:
            request = _read(self.directory / "last-request.json")
            if request.get("state") == "pending" and self._valid_request(request):
                if request["desired_enabled"]:
                    self._finish(request, "cancelled")
                    self._cache.update(message="已取消待处理的旧版微信启用请求。")
                elif 0 <= time.time() - request["started_at"] < self.PENDING_SECONDS:
                    self._pending = request
                    self._cache.update(state="pending", request_id=request["request_id"],
                                       message="等待旧版微信分流关闭结果。")
                else:
                    self._finish(request, "expired")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, WeChatDirectError):
            self._cache.update(state="error", message="无法核对旧版微信分流请求，请检查旧组件状态。")

    def _finish(self, request: dict, state: str) -> None:
        path = self.directory / "last-request.json"
        if _read(path) == request:
            _write(path, dict(request, state=state))

    def _sid(self) -> str:
        sid = self.owner_sid() if callable(self.owner_sid) else self.owner_sid
        if not isinstance(sid, str) or re.fullmatch(r"S-1-(?:\d+-)*\d+", sid) is None:
            raise WeChatDirectError("无法确认当前 Windows 用户。")
        return sid

    def _valid_request(self, value: dict) -> bool:
        try:
            request_id = value["request_id"]
            return (str(uuid.UUID(request_id)) == request_id
                    and value.get("owner_sid") == self._sid()
                    and type(value.get("desired_enabled")) is bool
                    and type(value.get("started_at")) in (int, float)
                    and math.isfinite(value["started_at"]))
        except (KeyError, ValueError, TypeError, AttributeError):
            return False

    @staticmethod
    def _elevate(command: list[str]) -> int:
        if os.name != "nt":
            raise WeChatDirectError("关闭旧版微信分流需要 Windows。")
        shell = ctypes.WinDLL("shell32", use_last_error=True)
        shell.ShellExecuteW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                       ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
        shell.ShellExecuteW.restype = ctypes.c_void_p
        return int(shell.ShellExecuteW(None, "runas", command[0],
                                      subprocess.list2cmdline(command[1:]), None, 0) or 0)

    def _command(self, action: str) -> list[str]:
        if action not in {"Status", "Disable"}:
            raise WeChatDirectError("旧版微信分流只允许检查或关闭。")
        script = self.resources / "Set-WeChatDirect.ps1"
        if not script.is_file():
            raise WeChatDirectError("缺少旧版微信分流检查脚本。")
        if action == "Disable":
            # An elevated close may outlive the temporary directory of a one-file build.
            data = script.read_bytes()
            if not data:
                raise WeChatDirectError("旧版微信分流关闭脚本为空。")
            folder = self.directory / "helpers" / hashlib.sha256(data).hexdigest()
            folder.mkdir(parents=True, exist_ok=True)
            script = folder / script.name
            if not script.is_file() or script.read_bytes() != data:
                temporary = folder / (script.name + "." + uuid.uuid4().hex + ".tmp")
                try:
                    temporary.write_bytes(data)
                    os.replace(temporary, script)
                finally:
                    temporary.unlink(missing_ok=True)
        return [self.powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(script), "-Action", action, "-StateDir", str(self.directory),
                "-OwnerSid", self._sid()]

    def change(self, enabled: bool) -> dict:
        if enabled is not False:
            raise WeChatDirectError("旧版微信分流已停用，仅支持关闭。")
        if not self._operation.acquire(blocking=False):
            raise WeChatDirectError("旧版微信分流正在关闭，请等待操作完成。")
        try:
            self.status()
            with self._lock:
                if self._pending:
                    raise WeChatDirectError("请先完成或取消当前管理员操作。")
                command = self._command("Disable")
                request_id = str(uuid.uuid4())
                request = dict(state="pending", request_id=request_id, started_at=time.time(),
                               owner_sid=self._sid(), desired_enabled=False)
                old = dict(self._cache)
                _write(self.directory / "last-request.json", request)
                self._pending = request
                self._cache.update(state="pending", request_id=request_id,
                                   message="等待管理员授权关闭旧版微信分流。")
            try:
                result = self.elevate(command + ["-RequestId", request_id])
                if not isinstance(result, int) or result <= 32:
                    raise WeChatDirectError("管理员授权已取消或未能启动，未确认旧版组件已关闭。")
            except Exception:
                with self._lock:
                    self._pending = None
                    self._cache = old
                    self._finish(request, "cancelled")
                raise
            return self.status()
        finally:
            self._operation.release()

    def _actual(self, value: dict) -> dict:
        if (not isinstance(value, dict) or value.get("owner_sid") != self._sid()
                or type(value.get("enabled")) is not bool):
            raise ValueError("mismatched WeChat direct status")
        state = value.get("state")
        if state not in {"not-installed", "checking", "pending", "running", "disabled", "error"}:
            raise ValueError("invalid WeChat direct state")
        # A failed change can leave an independently verified old service
        # running. Keep that fact separate from operation success.
        if ((state == "running" and not value["enabled"])
                or (state not in {"running", "error"} and value["enabled"])):
            raise ValueError("inconsistent WeChat direct verification")
        return dict(state=state,
                    enabled=value["enabled"], owner_sid=value["owner_sid"],
                    interface_name=str(value.get("interface_name", ""))[:256],
                    message=str(value.get("message", ""))[:2000])

    def status(self) -> dict:
        with self._lock:
            if not self._pending:
                return dict(self._cache)
            request = self._pending
            try:
                receipt = self.directory / ("request-" + request["request_id"] + ".result.json")
                if not receipt.exists():
                    if time.time() - request["started_at"] < self.PENDING_SECONDS:
                        return dict(self._cache)
                    self._finish(request, "expired")
                    self._cache.update(state="error", enabled=False, message="十分钟内未收到旧版微信分流关闭结果。")
                else:
                    value = _read(receipt)
                    if value.get("request_id") != request["request_id"] or value.get("desired_enabled") is not False:
                        raise ValueError("mismatched disable receipt")
                    actual = self._actual(value)
                    if actual["state"] == "disabled":
                        _write(self.directory / "preferences.json", dict(owner_sid=self._sid(), desired_enabled=False))
                    else:
                        actual["state"] = "error"
                        actual["message"] = actual["message"] or "未确认旧版微信分流已关闭。"
                    self._finish(request, "complete")
                    self._cache.update(actual)
            except (OSError, ValueError, TypeError, WeChatDirectError) as exc:
                self._cache.update(state="error", enabled=False, message="无法核对旧版微信分流关闭结果：" + str(exc))
                try:
                    self._finish(request, "invalid")
                except (OSError, ValueError):
                    pass
            self._pending = None
            return dict(self._cache)

    def _query(self) -> None:
        """Synchronous CLI-only check. The companion does not poll old components."""
        with self._lock:
            if self.status()["state"] == "pending":
                return
            try:
                result = self.run(self._command("Status"), capture_output=True, encoding="utf-8-sig",
                                  errors="replace", timeout=15,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if len(result.stdout) > 65536:
                    raise ValueError("status output is too large")
                value = json.loads(result.stdout)
                actual = self._actual(value)
                if result.returncode and (actual["state"] != "error" or actual["enabled"]):
                    raise ValueError("旧版微信分流状态核验失败")
                if actual["state"] == "error" and not actual["message"]:
                    actual["message"] = str(value.get("error") or "旧版微信分流状态核验失败。")[:2000]
                self._cache.update(actual)
            except (OSError, ValueError, TypeError, subprocess.TimeoutExpired, WeChatDirectError):
                self._cache.update(state="error", enabled=False, message="无法核验旧版微信分流组件的状态。")
