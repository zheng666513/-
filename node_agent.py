#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
node_agent.py —— 节点指标采集与心跳上报

* 采集：CPU 占用（两次采样差值）、内存已用/总量、系统运行时长、进程运行时长、代码版本
* 上报：
    - 主节点（role=primary）：直接写入本机后台存储（admin_store.record_report）
    - 工作节点（role=worker）：POST 到公共 API `/api/node/report`（落回主节点后台）
* 接收后台下发的指令（如 update_files）并执行，结果随下一次心跳回传
* 只需要标准库；Windows 用 ctypes 调 Win32 API，Linux 读 /proc，macOS 尽量降级
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
NODE_ID_FILE = DATA_DIR / "node_id.txt"
DEFAULT_REPORT_URL = "https://api.example.com"

# --------------------------------------------------------------------------- #
# 平台采样
# --------------------------------------------------------------------------- #
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    _k32 = ctypes.windll.kernel32
    _k32.GetTickCount64.restype = ctypes.c_ulonglong

    def _ft(ft: "_FILETIME") -> int:
        return (ft.hi << 32) | ft.lo

    def _cpu_times() -> Optional[tuple]:
        idle, kern, user = _FILETIME(), _FILETIME(), _FILETIME()
        if not _k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            return None
        # kernel 时间已包含 idle
        return _ft(idle), _ft(kern) + _ft(user)

    def _mem_info() -> tuple:
        m = _MEMORYSTATUSEX()
        m.dwLength = ctypes.sizeof(m)
        if not _k32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return 0, 0
        total = int(m.ullTotalPhys)
        return total, total - int(m.ullAvailPhys)

    def _sys_uptime() -> float:
        try:
            return _k32.GetTickCount64() / 1000.0
        except Exception:  # noqa: BLE001
            return 0.0

elif sys.platform.startswith("linux"):
    def _cpu_times() -> Optional[tuple]:
        try:
            with open("/proc/stat", "r", encoding="utf-8") as fh:
                parts = fh.readline().split()
            nums = [int(x) for x in parts[1:]]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            return idle, sum(nums)
        except Exception:  # noqa: BLE001
            return None

    def _mem_info() -> tuple:
        total = avail = 0
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        total = int(line.split()[1]) * 1024
                    elif line.startswith("MemAvailable:"):
                        avail = int(line.split()[1]) * 1024
        except Exception:  # noqa: BLE001
            pass
        return total, max(0, total - avail)

    def _sys_uptime() -> float:
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as fh:
                return float(fh.read().split()[0])
        except Exception:  # noqa: BLE001
            return 0.0

else:
    def _cpu_times() -> Optional[tuple]:
        return None

    def _mem_info() -> tuple:
        return 0, 0

    def _sys_uptime() -> float:
        return 0.0


class _Sampler:
    """保存上一次 CPU 采样，用于算两次之间的占用率。"""

    def __init__(self) -> None:
        self._prev = _cpu_times()

    def sample(self) -> Dict[str, Any]:
        now = time.time()
        cpu = 0.0
        cur = _cpu_times()
        if cur and self._prev:
            d_idle = cur[0] - self._prev[0]
            d_total = cur[1] - self._prev[1]
            if d_total > 0:
                cpu = max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))
        if cur:
            self._prev = cur
        total, used = _mem_info()
        return {
            "cpu": round(cpu, 1),
            "mem_used": used,
            "mem_total": total,
            "uptime": int(_sys_uptime()),
            "ts": now,
        }


# --------------------------------------------------------------------------- #
# 节点身份 / 版本
# --------------------------------------------------------------------------- #
def node_id() -> str:
    env = (os.environ.get("BILI_NODE_ID") or "").strip()
    if env:
        return env[:40]
    try:
        if NODE_ID_FILE.is_file():
            got = NODE_ID_FILE.read_text(encoding="utf-8").strip()
            if got:
                return got[:40]
    except OSError:
        pass
    nid = "node-" + hashlib.sha1((socket.gethostname() + str(uuid.getnode())).encode("utf-8")).hexdigest()[:8]
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        NODE_ID_FILE.write_text(nid, encoding="utf-8")
    except OSError:
        pass
    return nid


def code_version() -> str:
    """用 app.py 的修改时间当"代码版本"，远程更新文件后这里会变。"""
    try:
        m = (BASE_DIR / "app.py").stat().st_mtime
        return time.strftime("%m-%d %H:%M", time.localtime(m))
    except OSError:
        return ""


def _log(msg: str) -> None:
    try:
        print(f"[节点上报] {msg}", flush=True)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# 指令执行
# --------------------------------------------------------------------------- #
def _run_command(cmd: Dict[str, Any]) -> Dict[str, Any]:
    cid = str(cmd.get("id") or "")
    ctype = str(cmd.get("type") or "")
    try:
        if ctype == "update_files":
            # 主节点的代码是"源头"：远端清单可能比本机旧，绝不能让主节点被清单覆盖回退
            if (os.environ.get("BILI_NODE_ROLE") or "").strip().lower() == "primary" or \
                    (BASE_DIR / "keepalive.py").is_file() and (os.environ.get("BILI_NODE_ROLE") or "") == "":
                if os.environ.get("BILI_ALLOW_SELF_UPDATE") != "1":
                    return {"id": cid, "type": ctype, "ok": True,
                            "message": "主节点不执行远程文件覆盖（先发布新版本；如需强制请设 BILI_ALLOW_SELF_UPDATE=1）"}
            import node_updater  # 懒导入：没这个模块也不影响心跳
            res = node_updater.check_and_apply(BASE_DIR, log=None)
            if res.get("updated"):
                msg = f"已更新 {len(res.get('changed') or [])} 个文件（版本 {res.get('version') or '?'}）"
                if res.get("need_restart"):
                    msg += "，重启后端后生效"
            else:
                msg = str(res.get("message") or "已是最新")
            return {"id": cid, "type": ctype, "ok": True, "message": msg[:200]}
        if ctype == "sync_params":
            return {"id": cid, "type": ctype, "ok": True, "message": "参数已同步"}
    except Exception as exc:  # noqa: BLE001
        return {"id": cid, "type": ctype, "ok": False, "message": f"执行失败：{exc}"[:200]}
    return {"id": cid, "type": ctype, "ok": False, "message": f"未知指令 {ctype}"}


# --------------------------------------------------------------------------- #
# 上报循环
# --------------------------------------------------------------------------- #
def start_agent(
    report_local: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    role: str = "worker",
    report_url: str = "",
    token: str = "",
    on_params: Optional[Callable[[Dict[str, Any]], None]] = None,
    heartbeat_default: int = 30,
) -> None:
    """
    启动后台心跳线程（daemon）。
      report_local: 主节点用，直接回调保存快照并取回指令/参数
      report_url:   工作节点用，POST 到这个地址的 /api/node/report
      on_params:    收到后台参数（最大并发数等）时回调
    """
    nid = node_id()
    host = socket.gethostname()
    hb = max(10, int(heartbeat_default or 30))
    url = (report_url or os.environ.get("BILI_REPORT_URL") or DEFAULT_REPORT_URL).rstrip("/")
    tok = token or (os.environ.get("BILI_NODE_TOKEN") or "")
    state: Dict[str, Any] = {"cmd_result": None, "hb": hb}

    def loop() -> None:
        sampler = _Sampler()
        interval = 5.0                      # 第一次 5 秒后上报，尽快出现在后台
        while True:
            try:
                snap = sampler.sample()
                rep = {
                    "node_id": nid,
                    "name": os.environ.get("BILI_NODE_NAME") or host,
                    "hostname": host,
                    "role": role,
                    "cpu": snap["cpu"],
                    "mem_used": snap["mem_used"],
                    "mem_total": snap["mem_total"],
                    "uptime": snap["uptime"],
                    "process_uptime": int(time.time() - _PROCESS_START),
                    "version": code_version(),
                    "heartbeat": state["hb"],
                }
                if state["cmd_result"]:
                    rep["cmd_result"] = state["cmd_result"]
                    state["cmd_result"] = None

                resp: Optional[Dict[str, Any]] = None
                if report_local is not None:
                    resp = report_local(rep)
                else:
                    resp = _post(url + "/api/node/report", rep, tok)
                if isinstance(resp, dict):
                    if resp.get("heartbeat_seconds"):
                        state["hb"] = max(10, min(120, int(resp["heartbeat_seconds"])))
                    if resp.get("params") and on_params:
                        try:
                            on_params(resp["params"])
                        except Exception as exc:  # noqa: BLE001
                            _log(f"应用参数失败：{exc}")
                    cmds = resp.get("commands") or []
                    for cmd in cmds:
                        if isinstance(cmd, dict):
                            result = _run_command(cmd)
                            state["cmd_result"] = result
                            _log(f"指令 {cmd.get('type')} -> {'成功' if result.get('ok') else '失败'}：{result.get('message')}")
                interval = float(state["hb"])
            except Exception as exc:  # noqa: BLE001 —— 心跳线程绝不能挂
                _log(f"心跳异常：{exc}")
                interval = 20.0
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True, name="node-agent").start()


_PROCESS_START = time.time()


def _post(url: str, payload: Dict[str, Any], token: str = "") -> Optional[Dict[str, Any]]:
    import urllib.request
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", "BiliNodeAgent/1.0")
        if token:
            req.add_header("X-Node-Token", token)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=12) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:  # noqa: BLE001 —— 网络问题静默重试
        return None
