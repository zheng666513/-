#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
BiliAudio 节点启动器（便携版）

在一台新的 Windows 电脑上：
    1. 用自带的便携 Python 启动后端（app.py）
    2. 用自带的 cloudflared 把本机后端接入隧道 api.example.com
    3. 全程监控，挂了自动重启

工作节点只跑后端并上报 CPU/内存/在线状态，**不再加入公网隧道**：
公网 API（含邮箱验证码、后台数据、任务状态、下载）统一由主节点提供，
避免请求被分到没有邮件配置/没有任务内存状态的工作节点上导致验证码收不到、任务查不到。
（如需调试旧的多副本模式，可显式设置环境变量 BILI_NODE_TUNNEL=1，不建议生产使用。）

用法：
    启动节点.bat                              （安装开机自启 + 后台启动，无窗口）
    python start_node.py                      （前台跑，看着日志）
    python start_node.py --daemon             （后台跑，开机自启用的就是它）
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
PYTHON = BASE / "python" / "python.exe"
CLOUDFLARED = BASE / "cloudflared" / "cloudflared.exe"
FFMPEG = BASE / "ffmpeg" / "ffmpeg.exe"
TUNNEL_ID = "00000000-0000-0000-0000-000000000000"
CREDS = BASE / "cloudflared" / f"{TUNNEL_ID}.json"
PUBLIC_HOST = "api.example.com"
PUBLIC_HEALTH = f"https://{PUBLIC_HOST}/api/health"
LOGS = BASE / "logs"
DAEMON = "--daemon" in sys.argv
PID_FILE = LOGS / "node.pid"
PORT_FIRST = int(os.environ.get("PORT", "8000"))
PORT_TRIES = 30

# 远程更新：每 5 分钟拉一次 https://pages.example.com/node/manifest.json
AUTO_UPDATE = os.environ.get("BILI_AUTO_UPDATE", "1") != "0"
# 只有显式允许时才接公网隧道；默认工作节点不接公网流量（主节点由本机 keepalive 负责）
ENABLE_TUNNEL = (os.environ.get("BILI_NODE_TUNNEL", "0").strip() == "1")
UPDATE_INTERVAL = max(30, int(os.environ.get("BILI_UPDATE_INTERVAL", "300") or 300))
try:
    import node_updater
except Exception:  # noqa: BLE001 —— 更新模块缺失时不影响节点启动
    node_updater = None

LOGS.mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    if not DAEMON:
        try:
            print(line, flush=True)
        except Exception:  # noqa: BLE001 —— pythonw 下 stdout 可能是 None
            pass
    try:
        with open(LOGS / "node.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_pid() -> int:
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _port_in_use(port: int) -> bool:
    """Windows 的 bind 不可靠（别的程序监听 0.0.0.0 时仍可能 bind 成功），
    所以先尝试连通性探测，再试着独占绑定。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name == "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind(("0.0.0.0", port))
            return False
        except OSError:
            return True


def pick_port() -> int:
    """优先用 8000；被占用就往后找，避免和本机已有服务打架。"""
    for port in range(PORT_FIRST, PORT_FIRST + PORT_TRIES):
        if not _port_in_use(port):
            return port
    raise SystemExit(f"从 {PORT_FIRST} 起的 {PORT_TRIES} 个端口都被占用了，请先释放端口")


def write_cf_config(port: int) -> Path:
    """cloudflared 配置：凭据用绝对路径，指向本机后端端口。"""
    cfg = (
        f"tunnel: {TUNNEL_ID}\n"
        f"credentials-file: {json.dumps(str(CREDS))}\n"
        "protocol: http2\n"
        f"ingress:\n"
        f"  - hostname: {PUBLIC_HOST}\n"
        f"    service: http://127.0.0.1:{port}\n"
        f"  - service: http_status:404\n"
    )
    path = BASE / "cloudflared" / "config.generated.yml"
    path.write_text(cfg, encoding="utf-8")
    return path


def http_ok(url: str, timeout: float = 5.0) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001
        return False


def tail(path: Path, limit: int = 20000) -> str:
    try:
        data = path.read_bytes()
        return data[-limit:].decode("utf-8", "replace")
    except OSError:
        return ""


def child_env(port: int) -> dict:
    env = os.environ.copy()
    env.update({
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "NO_BROWSER": "1",                 # 节点机不弹浏览器
        "BILI_NODE_ROLE": os.environ.get("BILI_NODE_ROLE", "worker"),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
        # ---- 跑满带宽：节点机把并发拉高 ----
        # 同时跑 6 个下载任务；C 档全局 10 条 CDN 连接（每任务 10 线程动态补位）
        # 并发上限默认自动（0）：后端按 CPU 核数 / 物理内存推算并拉满；要固定数字就设环境变量
        "BILI_MAX_JOBS": os.environ.get("BILI_MAX_JOBS", "0"),
        "BILI_DEFAULT_PROFILE": os.environ.get("BILI_DEFAULT_PROFILE", "c"),
        "BILI_C_CONCURRENCY": os.environ.get("BILI_C_CONCURRENCY", "10"),
        "BILI_C_CHUNK_MB": os.environ.get("BILI_C_CHUNK_MB", "0.5"),
    })
    if FFMPEG.is_file():
        env["FFMPEG_PATH"] = str(FFMPEG)
    return env


class Node:
    def __init__(self) -> None:
        self.port = pick_port()
        self.cf_config = write_cf_config(self.port)
        self.backend: subprocess.Popen | None = None
        self.tunnel: subprocess.Popen | None = None
        self.tunnel_fatal = ""
        self.enable_tunnel = ENABLE_TUNNEL
        self.started_at = time.time()
        self.public_ok = False
        self.last_public_check = 0.0
        self.backend_ok = False
        self.backend_bad = 0          # 进程活着但接口探不通的连续次数（到 5 就强制重启）
        self.last_logs: dict[str, object] = {}
        # 远程更新：启动 30 秒后检查第一次，之后每 UPDATE_INTERVAL 秒一次
        self.last_update_check = time.time() - UPDATE_INTERVAL + 30
        self.update_failed = ""

    # ---------------- 子进程 ----------------
    def _spawn(self, name: str, args: list[str], env: dict | None = None) -> subprocess.Popen:
        log_file = LOGS / f"{name}.log"
        # 日志只追加不轮转的话，节点常驻几个月能把磁盘写满。
        # 启动子进程前先做一次"超限就改名"的轮转（只留一份 .1）。
        try:
            if log_file.exists() and log_file.stat().st_size > 8 * 1024 * 1024:
                backup = log_file.with_name(log_file.name + ".1")
                if backup.exists():
                    backup.unlink()
                log_file.replace(backup)
        except OSError:
            pass
        fh = open(log_file, "ab")
        fh.write(f"\n===== {datetime.now().isoformat(timespec='seconds')} 启动 {name} =====\n".encode("utf-8"))
        fh.flush()
        creation = 0
        if os.name == "nt":
            creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            args,
            cwd=str(BASE),
            env=env,
            stdout=fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creation,
        )
        self.last_logs[name] = fh
        return proc

    def start_backend(self) -> None:
        if not PYTHON.is_file():
            raise SystemExit(f"找不到便携 Python：{PYTHON}")
        if not (BASE / "app.py").is_file():
            raise SystemExit(f"找不到 app.py：{BASE}")
        self.backend = self._spawn("backend", [str(PYTHON), str(BASE / "app.py")], child_env(self.port))
        log(f"后端启动中  pid={self.backend.pid}  http://127.0.0.1:{self.port}")

    def start_tunnel(self) -> None:
        if not CLOUDFLARED.is_file():
            raise SystemExit(f"找不到 cloudflared：{CLOUDFLARED}")
        if not CREDS.is_file():
            raise SystemExit(f"找不到隧道凭据：{CREDS}")
        self.tunnel = self._spawn(
            "cloudflared",
            [str(CLOUDFLARED), "tunnel", "--config", str(self.cf_config),
             "--no-autoupdate", "run"],
        )
        log(f"隧道连接中  pid={self.tunnel.pid}  -> {PUBLIC_HOST}")

    # ---------------- 健康检查 ----------------
    def check(self) -> None:
        now = time.time()

        if self.backend is None or self.backend.poll() is not None:
            code = None if self.backend is None else self.backend.returncode
            log(f"后端已退出（exit={code}），3 秒后重启")
            self.backend_ok = False
            time.sleep(3)
            self.start_backend()
            return
        self.backend_ok = http_ok(f"http://127.0.0.1:{self.port}/api/health", timeout=3)

        # 进程活着但接口不响应（事件循环卡死、端口被占、依赖加载失败……），
        # 原来的逻辑只会把 backend_ok 置 False 展示成"启动中"，永远不会自愈，
        # 结果就是隧道把请求转过来、origin 没人应答，公网大面积 502。
        # 这里连续 5 次（约 10 秒）探不通就强制重启后端。
        if self.backend_ok:
            self.backend_bad = 0
        else:
            self.backend_bad += 1
            if self.backend_bad >= 5:
                log(f"后端进程存活但接口连续 {self.backend_bad} 次无响应，强制重启")
                self.backend_bad = 0
                self.restart_backend()
                return

        if self.enable_tunnel:
            if self.tunnel is None or self.tunnel.poll() is not None:
                code = None if self.tunnel is None else self.tunnel.returncode
                text = tail(LOGS / "cloudflared.log")
                if ("credentials" in text.lower() and "invalid" in text.lower()) or \
                   "tunnel not found" in text.lower() or "you are not authorized" in text.lower():
                    self.tunnel_fatal = "隧道凭据失效或被删除，请重新生成节点包"
                    log(f"隧道致命错误：{self.tunnel_fatal}")
                    self.tunnel = None
                    return
                log(f"隧道进程已退出（exit={code}），3 秒后重连")
                time.sleep(3)
                if not self.tunnel_fatal:
                    self.start_tunnel()
                return

            if now - self.last_public_check >= 30:
                self.last_public_check = now
                self.public_ok = http_ok(PUBLIC_HEALTH, timeout=8)

        if AUTO_UPDATE and node_updater is not None and now - self.last_update_check >= UPDATE_INTERVAL:
            self.last_update_check = now
            self.apply_update()

    def apply_update(self) -> None:
        """定时检查远程更新；失败多半是网络问题，只在状态变化时记一行，不刷屏。"""
        try:
            res = node_updater.check_and_apply(BASE, log=None)
        except Exception as exc:  # noqa: BLE001
            res = {"updated": False, "message": f"异常：{exc}"}

        if res.get("updated"):
            self.update_failed = ""
            log(f"[更新] 已应用远程更新（版本 {res.get('version')}）：{', '.join(res.get('changed') or [])}")
            if res.get("need_restart_node"):
                log("[更新] 启动器文件有变化：后续重启节点后生效（尝试热重载更新模块）")
                try:
                    import importlib
                    importlib.reload(node_updater)
                except Exception:  # noqa: BLE001
                    pass
            if res.get("need_restart"):
                self.restart_backend()
            return

        msg = str(res.get("message") or "")
        if msg and msg != "已是最新":
            if self.update_failed != msg:
                self.update_failed = msg
                log(f"[更新] {msg}")
        elif self.update_failed:
            self.update_failed = ""
            log("[更新] 更新源已恢复连接")

    def restart_backend(self) -> None:
        """重启后端子进程（保持隧道不动，几秒内恢复对外服务）。"""
        log("[更新] 重启后端以加载新代码…")
        if self.backend is not None and self.backend.poll() is None:
            try:
                self.backend.terminate()
            except OSError:
                pass
        self.backend = None
        self.backend_ok = False
        time.sleep(1.2)
        self.start_backend()

    def tunnel_conns(self) -> int:
        text = tail(LOGS / "cloudflared.log", 40000)
        return text.count("Registered tunnel connection")

    # ---------------- 状态输出 ----------------
    def status_line(self) -> str:
        up = int(time.time() - self.started_at)
        h, m, s = up // 3600, up % 3600 // 60, up % 60
        backend = f"[OK] 正常 :{self.port}" if self.backend_ok else "[..] 启动中"
        if not self.enable_tunnel:
            tunnel = "未启用（工作节点不上公网，由主节点服务）"
            public = "由主节点提供"
        else:
            tunnel = "已停止" if self.tunnel_fatal else f"[OK] 已注册 {self.tunnel_conns()} 条连接"
            public = "[OK] 可访问" if self.public_ok else "[..] 探测中"
        return f"后端 {backend} | 隧道 {tunnel} | 公网 {public} | 运行 {h}:{m:02d}:{s:02d}"

    def stop(self) -> None:
        for proc in (self.tunnel, self.backend):
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        for name, fh in list(self.last_logs.items()):
            try:
                fh.close()
            except OSError:
                pass

    def run(self) -> None:
        log("=" * 60)
        log("BiliAudio 节点启动（加速模式：C 档 10 连接 / 同时 6 个任务）")
        log(f"目录：{BASE}")
        log(f"公网：https://{PUBLIC_HOST}")
        log("=" * 60)
        self.start_backend()
        time.sleep(1.5)
        if self.enable_tunnel:
            self.start_tunnel()
        else:
            log("工作节点模式：只上报节点状态，不加入公网隧道（公网请求由主节点处理）")

        last_print = 0.0
        while True:
            try:
                self.check()
                if time.time() - last_print >= 5:
                    last_print = time.time()
                    line = self.status_line()
                    if not DAEMON:
                        try:
                            sys.stdout.write("\r" + line + "   ")
                            sys.stdout.flush()
                        except Exception:  # noqa: BLE001
                            pass
                    with open(LOGS / "node.status", "w", encoding="utf-8") as fh:
                        fh.write(line + "\n")
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 —— 守护循环不能因为一次检查失败退出
                log(f"巡检异常：{exc}")
            time.sleep(2)


def main() -> int:
    if DAEMON and sys.stdout is not None:
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass

    old = read_pid()
    if old and old != os.getpid() and pid_alive(old):
        log(f"已有节点在运行（pid={old}），本次不重复启动")
        return 0

    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    node = Node()
    try:
        node.run()
    except KeyboardInterrupt:
        log("收到退出信号，正在停止节点…")
    finally:
        node.stop()
        try:
            if read_pid() == os.getpid():
                PID_FILE.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
