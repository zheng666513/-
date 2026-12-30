#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
app.py —— B 站视频音频提取器（后端）

技术栈：FastAPI + yt-dlp + FFmpeg
流程：前端提交链接（可批量）-> 后台线程跑 yt-dlp 下载音频流 -> FFmpeg 转码为 MP3
      -> 前端轮询任务状态 -> 转换完成后浏览器自动下载。

v2 新增：
    * 音质可选（VBR 0~10 或 320K/192K/128K），动态注入 --audio-quality
    * 输出文件自动命名为 【UP主】标题.mp3，并做 Windows 文件名清洗
    * 支持一次提交多个任务（前端并发调用本接口即可，服务端用信号量限流）

接口一览：
    GET    /                      前端页面
    POST   /api/extract           创建提取任务  body: {"url": "...", "quality": "320K"}
    GET    /api/task/{task_id}    查询任务状态（前端轮询用）
    GET    /api/download/{id}     下载转换好的 MP3（也可带文件名：/api/download/{id}/xxx.mp3）
    GET    /api/health            服务/环境自检
    GET    /api/diag              yt-dlp 版本/路径/依赖自检（排查 404 用）
    GET    /api/me/meta           当前登录账号信息（昵称/头像/会员）
    GET    /api/me/history        最近播放（分页：max_id + view_at）
    GET    /api/me/toview         稍后再看
    GET    /api/me/favorites      收藏夹列表
    GET    /api/me/favorites/{id} 某个收藏夹里的视频（分页：pn）

启动：python app.py    （start.bat 已封装了检测环境 + 装依赖 + 启动的流程）
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import hmac
import importlib
import importlib.metadata
import importlib.util
import io
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import quote, unquote, urlencode, urlparse


class _LazyModule:
    """
    延迟导入重模块（yt-dlp 这类启动要花 1~3 秒、但平时不一定马上用到的库）。

    用法和普通 module 一样（yt_dlp.YoutubeDL 等），第一次访问属性时才真正 import；
    导入只发生一次，之后直接透传。首次调用在解析兜底 / 自检接口里，不占启动时间。
    """

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_mod", None)
        object.__setattr__(self, "_lock", threading.Lock())

    def _load(self) -> Any:
        mod = self._mod
        if mod is None:
            with self._lock:
                mod = self._mod
                if mod is None:
                    mod = importlib.import_module(self._name)
                    object.__setattr__(self, "_mod", mod)
        return mod

    def __getattr__(self, item: str) -> Any:
        return getattr(self._load(), item)

    def __setattr__(self, key: str, value: Any) -> None:
        setattr(self._load(), key, value)

    def __repr__(self) -> str:
        return f"<lazy module {self._name!r}>"


# 第三方依赖：用 try/except 包一层，用户漏装依赖时给中文提示而不是一堆红色堆栈
try:
    import requests
    from fastapi import FastAPI, HTTPException, Request
    from fastapi import Response
    from fastapi.staticfiles import StaticFiles
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.middleware.gzip import GZipMiddleware
    from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
    from pydantic import BaseModel, Field as PydanticField
except ModuleNotFoundError as exc:  # pragma: no cover
    print(f"\n[启动失败] 缺少 Python 依赖：{exc.name}")
    print("请先在当前目录执行：pip install -r requirements.txt")
    print("（直接双击 start.bat 会自动完成这一步）\n")
    sys.exit(1)

# yt-dlp 体积大、导入慢（实测 1~3 秒），改成用到时再加载；
# 启动时用 find_spec 做存在性检查，缺包仍然能立刻提示（见 lifespan）。
yt_dlp = _LazyModule("yt_dlp")

# 复用环境检测脚本，保证"启动前检测"和"命令行检测"是同一套逻辑
import check_env

# 邮件服务（Resend）：邮箱验证码绑定 + 任务完成发下载链接。
# 可选依赖：模块缺失或没配密钥时主流程照常工作，只是邮件功能不可用。
try:
    import mail_service
except Exception as _mail_exc:  # noqa: BLE001
    mail_service = None  # type: ignore[assignment]
    print(f"[邮件] 邮件模块不可用：{_mail_exc}")

# 后台（站点配置 / 管理员 / 事件日志 / 节点心跳 / 人机验证）与节点采集代理
try:
    import admin_store
except Exception as _as_exc:  # noqa: BLE001
    admin_store = None  # type: ignore[assignment]
    print(f"[后台] admin_store 模块不可用：{_as_exc}")
try:
    import node_agent
except Exception as _na_exc:  # noqa: BLE001
    node_agent = None  # type: ignore[assignment]
    print(f"[后台] node_agent 模块不可用：{_na_exc}")


# --------------------------------------------------------------------------- #
# ffmpeg 路径缓存
#
# /api/health 会被看护进程、节点心跳、页面心跳反复调用（实测每秒好几次），
# 而 find_ffmpeg() 每次都要扫一遍 PATH 和几个 Windows 常见目录。
# 找到之后 5 分钟内直接复用；找不到只缓存 30 秒（用户可能刚装上）。
# --------------------------------------------------------------------------- #
_FFMPEG_CACHE: Tuple[float, Optional[str]] = (0.0, None)
_FFMPEG_CACHE_LOCK = threading.Lock()


def _ffmpeg_path_cached() -> Optional[str]:
    """带缓存的 find_ffmpeg()，给高频调用的 health / diag 用。"""
    global _FFMPEG_CACHE
    now = time.time()
    stamp, path = _FFMPEG_CACHE
    if now - stamp < (300.0 if path else 30.0):
        return path
    with _FFMPEG_CACHE_LOCK:
        stamp, path = _FFMPEG_CACHE
        now = time.time()
        if now - stamp < (300.0 if path else 30.0):
            return path
        path = check_env.find_ffmpeg()
        _FFMPEG_CACHE = (now, path)
        return path

# 分片并发下载模块（可选）：缺失时自动退回 yt-dlp，不影响启动
#
# v2 是默认实现（动态分片队列 + 偏移写入 + 相对速率熔断），网页上的 A/B/C 档位依赖它。
# 想退回旧实现：设 BILI_DOWNLOADER=v1
try:
    if (os.environ.get("BILI_DOWNLOADER") or "v2").strip().lower() == "v1":
        import fast_download
        print("[下载器] 使用 v1（等分片，不支持网页档位）")
    else:
        import fast_download_v2 as fast_download
        print("[下载器] 使用 v2（动态分片 + 偏移写入，支持 A/B/C 档位）")
except Exception as _fd_exc:  # pragma: no cover
    fast_download = None  # type: ignore[assignment]
    print(f"[提示] 分片下载模块不可用（{_fd_exc}），将使用 yt-dlp 单连接下载")

# --------------------------------------------------------------------------- #
# 让 B 站请求直连
#
# 机器上如果存在 HTTP(S)_PROXY（抓包工具、加速器、公司网关都会设），
# yt-dlp 会跟着走代理。实测走某代理下载 B 站音频时，连接会卡在
# "Read timed out"（host 是代理的边缘节点，不是 B 站），几十秒就超时失败。
# 本项目只访问 B 站，直连最快，所以默认清掉代理环境变量。
# 需要走代理（例如海外网络）时，设置 BILI_KEEP_PROXY=1 再启动即可。
# --------------------------------------------------------------------------- #
if os.environ.get("BILI_KEEP_PROXY") != "1":
    _cleared = [
        name for name in
        ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
        if os.environ.pop(name, None)
    ]
else:
    _cleared = []

# 统一日志格式：方便在控制台直接看到 yt-dlp 的等效命令行（含 --audio-quality）
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("bili-audio")
if _cleared:
    logger.info("[网络] 已忽略系统代理（%s），B 站直连；如需走代理请设 BILI_KEEP_PROXY=1", ",".join(_cleared))

# 显式出口代理：BILI_PROXY=http://user:pass@host:port
# 部署在海外机房时用得上 —— 一旦 B 站对机房 IP 返回 412 或 CDN 速度极差，
# 把这个变量指向一个国内代理，就能"海外机器 + 国内出口"继续用。
# 与 BILI_KEEP_PROXY 的区别：那个是"跟随系统代理"，这个是"只让 B 站流量走指定代理"。
BILI_PROXY = (os.environ.get("BILI_PROXY") or "").strip()
if BILI_PROXY:
    logger.info("[网络] B 站流量将走指定代理：%s", BILI_PROXY.split("@")[-1])

# --------------------------------------------------------------------------- #
# 路径与常量
# --------------------------------------------------------------------------- #
BASE_DIR = Path(__file__).resolve().parent          # 项目根目录
DOWNLOAD_DIR = BASE_DIR / "downloads"               # 产物目录（每个任务一个子目录）
INDEX_FILE = BASE_DIR / "index.html"                # 前端页面
COOKIE_DIR = BASE_DIR / "cookies"                   # 扫码登录后生成的 cookies.txt 存放目录
COOKIE_DIR.mkdir(parents=True, exist_ok=True)
RUNTIME_COOKIE_FILE = COOKIE_DIR / "bili_runtime_cookies.txt"   # 旧版全局 cookie（仅用于启动时清理）
SESSION_DIR = COOKIE_DIR / "sessions"                            # 每个浏览器会话一份登录态
SESSION_DIR.mkdir(parents=True, exist_ok=True)
# 管理员保险柜：扫码登录一次后把凭证加密存这里，之后输密码即可一键注入
VAULT_FILE = COOKIE_DIR / "vault.json"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# --------------------------------------------------------------------------- #
# 管理员密码
#
# 优先读环境变量 BILI_ADMIN_PASSWORD；没设就用下面这个默认值。
# 密码本身不落盘、不进日志，只用来派生保险柜的加密密钥。
# --------------------------------------------------------------------------- #
ADMIN_PASSWORD = (os.environ.get("BILI_ADMIN_PASSWORD") or "").strip()
ADMIN_TARGET_UNMAE = "zheng叔"          # 只允许一键登录这个账号，防止拿库里的别的号登录

# 允许处理的站点（如需支持更多平台，往这里加域名关键词即可）
ALLOWED_HOST_KEYWORDS = ("bilibili.com", "b23.tv", "acg.tv")

# --------------------------------------------------------------------------- #
# 并发上限：按节点硬件自动"拉满"（CPU 核数 / 物理内存）
#
#   BILI_MAX_JOBS 留空 / 0 / auto = 自动：max(2, min(32, CPUx2, 可用内存MB/220))；
#   环境变量填数字 = 固定上限（1~64）；后台"节点参数"里的 max_concurrent_jobs 填 0 也回到自动。
# 每个任务主要在等网络（分片并发）+ 一次几十秒的 ffmpeg（LAME 基本单线程），
# 所以任务级并发按 核数x2 起步，内存按每任务 ~220MB 估算并留 30% 给系统。
# 真正的调度由下面任务结构之后定义的 TaskQueue 完成（公平排队 + 排队位置）。
# --------------------------------------------------------------------------- #
def _detect_capacity() -> Dict[str, int]:
    """探测本机 CPU 核数与物理内存（MB）；探测失败返回 0，由调用方兜底。"""
    try:
        cpu = os.cpu_count() or 2
    except Exception:  # noqa: BLE001
        cpu = 2
    mem_mb = 0
    try:
        if os.name == "nt":
            import ctypes

            class _MEMSTAT(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MEMSTAT()
            st.dwLength = ctypes.sizeof(_MEMSTAT)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            mem_mb = int(st.ullTotalPhys // (1024 * 1024))
        else:
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        mem_mb = int(int(line.split()[1]) // 1024)
                        break
    except Exception:  # noqa: BLE001
        mem_mb = 0
    return {"cpu": max(1, int(cpu)), "mem_mb": int(mem_mb)}


CAPACITY = _detect_capacity()


def _auto_max_jobs() -> int:
    cpu = CAPACITY["cpu"]
    mem_mb = CAPACITY["mem_mb"]
    by_cpu = cpu * 2
    if mem_mb > 0:
        usable_mb = max(512, int(mem_mb * 0.7))
        by_mem = max(2, usable_mb // 220)
        return max(2, min(32, min(by_cpu, by_mem)))
    return max(2, min(32, by_cpu))


def _resolve_max_jobs() -> int:
    raw = (os.environ.get("BILI_MAX_JOBS", "") or "").strip().lower()
    if raw in ("", "0", "auto", "max"):
        return _auto_max_jobs()
    try:
        return max(1, min(64, int(raw)))
    except ValueError:
        return _auto_max_jobs()


MAX_CONCURRENT_JOBS = _resolve_max_jobs()
_current_concurrency = MAX_CONCURRENT_JOBS
# 排队上限：等待队列过长时直接拒绝，避免被一次性灌爆内存
MAX_QUEUE_LEN = max(20, int(os.environ.get("BILI_MAX_QUEUE", "300") or 300))
_MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None
# 兼容旧引用；实际调度由 TaskQueue 负责
_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)


def _set_concurrency(n: int) -> None:
    """热更新最大并发任务数：n<=0 表示自动（按 CPU/内存拉满）；正在跑的任务不受影响。"""
    global _current_concurrency
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 0
    target = _auto_max_jobs() if n <= 0 else max(1, min(64, n))
    if target == _current_concurrency:
        return
    _current_concurrency = target
    q = globals().get("_QUEUE")
    if q is not None:
        def _apply() -> None:
            try:
                q.set_max(target)       # 扩容时立刻把等待中的任务拉起来
            except Exception:  # noqa: BLE001
                pass

        loop = _MAIN_LOOP
        if loop is not None and loop.is_running():
            try:
                if asyncio.get_running_loop() is loop:
                    _apply()
                else:
                    loop.call_soon_threadsafe(_apply)   # 节点心跳线程里调用：切回事件循环再调度
            except RuntimeError:
                loop.call_soon_threadsafe(_apply)
        elif loop is None:
            _apply()
    logger.info("[并发] 最大并发任务数已调整为 %s（CPU %s 核 / 内存 %s MB）",
                target, CAPACITY["cpu"], CAPACITY["mem_mb"] or "?")


def _apply_node_params(params: Any, silent: bool = False) -> None:
    if not isinstance(params, dict):
        return
    try:
        n = int(params.get("max_concurrent_jobs") or 0)
    except (TypeError, ValueError):
        n = 0
    _set_concurrency(n)


# --------------------------------------------------------------------------- #
# 412 风控冷却
#
# B 站 412 是"IP/账号级"的风控，命中后继续请求只会把限制拖得更久。
# 这里做全局冷却：一次命中，后续任务直接快速失败并给出倒计时，
# 不再真的去打 B 站。
# --------------------------------------------------------------------------- #
RISK_COOLDOWN_SEC = 600          # 默认冷却 10 分钟
_RISK_UNTIL = 0.0
_RISK_LOCK = threading.Lock()


def _risk_remain() -> int:
    """距离风控冷却结束还有多少秒（0 表示没在冷却）。"""
    with _RISK_LOCK:
        return max(0, int(_RISK_UNTIL - time.time()))


def _enter_risk_cooldown() -> int:
    """进入/续期风控冷却，返回剩余秒数。"""
    global _RISK_UNTIL
    with _RISK_LOCK:
        _RISK_UNTIL = max(_RISK_UNTIL, time.time() + RISK_COOLDOWN_SEC)
        return int(_RISK_UNTIL - time.time())

# 单次批量上限（前端也会拦，这里再兜一层）
MAX_BATCH_URLS = 20

# 产物保留时长：整批全部转换完成（并发完邮件）后保留 10 分钟，超时自动清理
try:
    _ttl_min = int(os.environ.get("BILI_FILE_TTL_MIN", "10") or 10)
except (TypeError, ValueError):
    _ttl_min = 10
FILE_TTL_MIN = max(1, min(_ttl_min, 24 * 60))
FILE_TTL_SECONDS = FILE_TTL_MIN * 60

# 任务状态 -> 中文阶段名（前端直接展示这个）
STAGE_LABELS = {
    "queued": "排队中",
    "parsing": "解析中",
    "downloading": "下载中",
    "converting": "转换中",
    "done": "完成",
    "error": "失败",
}

# 音质参数白名单：
#   0~10   -> FFmpeg 的 -q:a（VBR 等级），0 为最高音质（LAME V0，约 245kbps）
#   32K~320K -> 固定码率（CBR）
_QUALITY_VBR_RE = re.compile(r"^(?:10|[0-9])$")
_QUALITY_BITRATE_RE = re.compile(r"^(\d{2,3})K(?:BPS)?$")
_DEFAULT_QUALITY = "0"

# yt-dlp 的输出模板：文件名形如 【UP主名称】视频标题.mp3
#   %(uploader,channel,creator|)s
#       -> 依次尝试 uploader / channel / creator 三个字段，全都没有时替换为空串
#   %(title)s -> 视频标题
# 说明：模板里故意写成"【】"包裹，UP 主缺失时会变成"【】标题"，
#       下载完成后 _download_job 会用 _build_final_filename() 再兜底重命名一次，
#       保证最终交付的文件名一定是干净的 【UP主】标题.mp3 或 标题.mp3。
OUTTMPL_TEMPLATE = "【%(uploader,channel,creator|)s】%(title)s.%(ext)s"


# --------------------------------------------------------------------------- #
# 下载档位（网页上的 A / B / C）
#
# 三档都走分片并发下载，区别只在"同时开几条连接"：
#   A 保守：2 条，最接近以前的行为，风控风险最低
#   B 平衡：4 条，实测在慢节点上约为 A 的 2 倍，默认
#   C 激进：6 条 + 更细的分片(512KB)，榨得更狠，但请求更密
# 数值不是拍脑袋：本地限速 60KB/s/连接的对照实验里，2 条 98KB/s、4 条 184KB/s。
# --------------------------------------------------------------------------- #
# 节点加速机（环境变量）：
#   BILI_C_CONCURRENCY   C 档同时打开的连接数，默认 6；节点机设 10~12 才能跑满带宽
#   BILI_C_CHUNK_MB      C 档分片大小（MB），默认 0.5
#   BILI_DEFAULT_PROFILE 请求没带档位时用哪档，默认 b
_C_CONC = max(2, int(os.environ.get("BILI_C_CONCURRENCY", "8") or 8))
_C_CHUNK = max(0.25, float(os.environ.get("BILI_C_CHUNK_MB", "0.5") or 0.5))

DOWNLOAD_PROFILES: Dict[str, Dict[str, Any]] = {
    "a": {"label": "A 保守", "concurrency": 2, "threads": 2, "chunk_mb": 1.0},
    "b": {"label": "B 平衡", "concurrency": 4, "threads": 4, "chunk_mb": 1.0},
    "c": {"label": "C 极速", "concurrency": _C_CONC, "threads": _C_CONC, "chunk_mb": _C_CHUNK},
    # 自动：先按 C 探一枪，被拦就降 B，还不行降 A；下载中途被拦也会降档续传
    "auto": {"label": "自动（C→B→A）", "concurrency": _C_CONC, "threads": _C_CONC,
             "chunk_mb": _C_CHUNK, "order": ["c", "b", "a"]},
}
_env_default_profile = (os.environ.get("BILI_DEFAULT_PROFILE") or "b").strip().lower()
DEFAULT_PROFILE = _env_default_profile if _env_default_profile in DOWNLOAD_PROFILES else "b"


def _normalize_profile(raw: Any) -> str:
    """非法/缺省一律落到 B，避免前端传错值把任务搞挂。"""
    value = str(raw or "").strip().lower()
    return value if value in DOWNLOAD_PROFILES else DEFAULT_PROFILE


# --------------------------------------------------------------------------- #
# 任务状态存储（单进程内存字典，重启即清空；够本地小工具用）
# --------------------------------------------------------------------------- #
@dataclass
class TaskState:
    task_id: str
    status: str = "queued"                 # queued/parsing/downloading/converting/done/error
    progress: float = 0.0                  # 0~100
    message: str = "任务已创建，等待处理…"
    url: str = ""                          # 原始链接（前端列表里展示用）
    quality: str = _DEFAULT_QUALITY        # 归一化后的音质参数，如 "0" / "320K"
    profile: str = DEFAULT_PROFILE         # 下载档位 a/b/c（网页上可选）
    title: str = ""                        # 视频标题
    uploader: str = ""                     # UP 主名称（可能为空）
    filename: str = ""                     # 最终 MP3 文件名（含 .mp3）
    file_path: Optional[Path] = None        # 最终 MP3 的绝对路径
    error: str = ""                        # 错误详情（中文，给前端直接展示）
    error_type: str = ""                    # 错误分类：version/risk/login/network/ffmpeg/unknown
    sid: str = ""                           # 创建该任务的浏览器会话（任务列表按会话隔离）
    notify_email: str = ""                  # 完成时要通知的邮箱（用户在提交时勾了"发到邮箱"）
    emailed: bool = False                   # 下载链接邮件是否已发送
    batch_id: str = ""                      # 同批提交的分组 id（多任务合并成一封邮件）
    batch_total: int = 0                    # 该批预期任务总数
    expire_at: float = 0.0                  # 产物过期时间（整批结束/发信后 FILE_TTL_MIN 分钟）
    download_active: int = 0                # 正在向浏览器传输的下载连接数（自动下载队列用）
    download_seq: int = 0                   # 已结束的真实下载次数（自动下载队列据此放行下一个）
    fast_url: str = ""                      # 国内对象存储高速下载直链（不绕跨境隧道）
    fast_key: str = ""                      # 对象存储内的 key（清理本地过期文件时同步删云端）
    fast_state: str = ""                    # "" / uploading / ready / failed / skip
    seg_start: Optional[float] = None       # 分段下载：起始秒（None=完整视频）
    seg_end: Optional[float] = None         # 分段下载：结束秒
    seg_label: str = ""                     # 分段下载：人类可读标签（0:00 - 15:00）
    duration: int = 0                       # 视频/音频时长（秒）
    client_ip: str = ""                     # 提交该任务的客户端 IP（风控 / 统计）
    queue_pos: int = 0                      # 排队位置：1 起；0 = 未在排队（正在跑或已结束）
    queue_total: int = 0                    # 排队时：同时还在等的任务数
    queued_at: float = 0.0                  # 进入排队队列的时间
    started_at: float = 0.0                 # 真正拿到槽位开始执行的时间
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)   # 最近一次状态变化时间（僵死检测用）


TASKS: Dict[str, TaskState] = {}
_TASKS_LOCK = threading.Lock()             # yt-dlp 在子线程里回调，需要加锁

# 任务表的内存上限：后端是常驻进程，任务只增不减会慢慢吃光内存
# （每个任务还带着 yt-dlp 的日志缓冲）。结束的任务保留 3 小时足够用户回来下载，
# 超过 3 小时的文件本来也已经被 _cleanup_old_files 删掉了。
_FINISHED_STATUS = {"done", "error"}
TASK_KEEP_SEC = 3 * 3600
TASK_KEEP_MAX = 400


def _prune_tasks() -> None:
    """淘汰已结束且超时的任务；数量超上限时按最老的先丢。"""
    now = time.time()
    with _TASKS_LOCK:
        expired = [
            t.task_id for t in TASKS.values()
            if t.status in _FINISHED_STATUS and now - t.updated_at > TASK_KEEP_SEC
        ]
        for task_id in expired:
            TASKS.pop(task_id, None)
        if len(TASKS) > TASK_KEEP_MAX:
            finished = sorted(
                (t for t in TASKS.values() if t.status in _FINISHED_STATUS),
                key=lambda t: t.updated_at,
            )
            for task in finished[: len(TASKS) - TASK_KEEP_MAX]:
                TASKS.pop(task.task_id, None)


def _create_task(sid: str = "") -> TaskState:
    task = TaskState(task_id=uuid.uuid4().hex[:12], sid=sid)
    with _TASKS_LOCK:
        TASKS[task.task_id] = task
    return task


# --------------------------------------------------------------------------- #
# 国内对象存储高速下载通道（EdgeOne Blob 预签名直传）
#   背景：节点到公网的 Cloudflare Tunnel 落在美西边缘（lax/sjc），跨境上行实测只有
#   ~200KB/s，多个任务并发下载时每人只剩几 KB/s。转好的 MP3 改由节点后台直传国内
#   Blob（实测 ~0.6MB/s 上行，7MB 约 12 秒传完），浏览器再从国内域名拉取。
# --------------------------------------------------------------------------- #
FASTDL_BASE = os.environ.get("BILI_FASTDL_BASE", "https://web.example.com/fastdl").rstrip("/")
FASTDL_AUTH = os.environ.get("BILI_FASTDL_AUTH", "change-me-fastdl-auth")
FASTDL_MAX_BYTES = int(os.environ.get("BILI_FASTDL_MAX_MB", "45")) * 1024 * 1024
_FASTDL_LOCK = threading.Lock()
_FASTDL_STARTED: Dict[str, float] = {}


def _fastdl_session():
    s = requests.Session()
    s.trust_env = False          # 直连国内 EdgeOne，不走任何 HTTP_PROXY
    return s


def _fastdl_worker(task_id: str) -> None:
    try:
        task = _get(task_id)
        if not task or task.status != "done" or not task.file_path or not task.file_path.is_file():
            _update(task_id, fast_state="skip")
            return
        size = task.file_path.stat().st_size
        if size < 1024 or size > FASTDL_MAX_BYTES:
            _update(task_id, fast_state="skip")
            return
        key = f"audio/{task_id}-{int(time.time())}-{secrets.token_hex(4)}.mp3"
        data = task.file_path.read_bytes()
        s = _fastdl_session()
        last_err = ""
        for attempt in range(2):
            try:
                rs = s.post(
                    f"{FASTDL_BASE}/sign",
                    json={"key": key, "contentType": "audio/mpeg"},
                    headers={"X-FD-Auth": FASTDL_AUTH},
                    timeout=20,
                )
                if rs.status_code != 200:
                    last_err = f"sign HTTP {rs.status_code}"
                    continue
                put_url = (rs.json() or {}).get("url") or ""
                if not put_url:
                    last_err = "sign missing url"
                    continue
                t0 = time.time()
                rp = s.put(put_url, data=data, headers={"Content-Type": "audio/mpeg"}, timeout=150)
                if rp.status_code in (200, 201):
                    name = task.filename or "audio.mp3"
                    fast_url = f"{FASTDL_BASE}/file?k={quote(key, safe='')}&n={quote(name, safe='')}"
                    _update(task_id, fast_key=key, fast_url=fast_url, fast_state="ready")
                    logger.info("[任务 %s] 已推送国内高速下载通道（%.2fMB，%.1fs）",
                                task_id, size / 1048576, max(0.1, time.time() - t0))
                    return
                last_err = f"PUT HTTP {rp.status_code}"
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(2 * (attempt + 1))
        logger.warning("[任务 %s] 高速通道上传失败（回退原隧道下载）：%s", task_id, last_err[:160])
        _update(task_id, fast_state="failed")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[任务 %s] 高速通道线程异常：%s", task_id, exc)
        _update(task_id, fast_state="failed")


def _maybe_kick_fastdl(task: TaskState) -> None:
    """任务已完成但还没推高速通道时，幂等地启动后台上传线程（不阻塞请求）。"""
    if os.environ.get("BILI_FASTDL", "1") != "1":
        return
    if task.status != "done" or task.fast_state or task.fast_url:
        return
    if task.expire_at and time.time() > task.expire_at:
        return
    now = time.time()
    with _FASTDL_LOCK:
        last = _FASTDL_STARTED.get(task.task_id, 0.0)
        if now - last < 180:        # 同一任务 3 分钟内最多触发一次（失败冷却后允许重试）
            return
        _FASTDL_STARTED[task.task_id] = now
        task.fast_state = "uploading"
    threading.Thread(
        target=_fastdl_worker, args=(task.task_id,), daemon=True, name=f"fastdl-{task.task_id[:8]}"
    ).start()


def _fastdl_delete_keys(keys: List[str]) -> None:
    clean = [k for k in keys if k and k.startswith("audio/")]
    if not clean:
        return
    try:
        s = _fastdl_session()
        s.post(f"{FASTDL_BASE}/del", json={"keys": clean},
               headers={"X-FD-Auth": FASTDL_AUTH}, timeout=20)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# 电脑版（Windows 本地版）发布 / 更新检查
#   - 安装包与版本清单 desktop/latest.json 存在 Blob 存储桶（bili-audio-cache）
#   - 网页下载入口与电脑版客户端都从 /api/desktop/latest 或 /fastdl/desktop/latest 读版本
#   - 管理员在后台网页上传新安装包，并可切换「是否强制更新」
# --------------------------------------------------------------------------- #
DESKTOP_PUBLIC_BASE = (os.environ.get("BILI_PUBLIC_SITE") or "https://web.example.com").rstrip("/")
DESKTOP_RELEASE_FILE = BASE_DIR / "data" / "desktop_release.json"
DESKTOP_LATEST_KEY = "desktop/latest.json"
_DESKTOP_LOCK = threading.Lock()
_DESKTOP_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_DESKTOP_MAX_UPLOAD = 120 * 1024 * 1024


def _desktop_latest_remote_url() -> str:
    return f"{DESKTOP_PUBLIC_BASE}/fastdl/desktop/latest"


def _desktop_file_url(key: str, name: str, content_type: str = "application/octet-stream") -> str:
    return (f"{DESKTOP_PUBLIC_BASE}/fastdl/file?k={quote(key, safe='')}"
            f"&n={quote(name, safe='')}&ct={quote(content_type, safe='')}")


def _desktop_read_local() -> Dict[str, Any]:
    try:
        data = json.loads(DESKTOP_RELEASE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _desktop_save_local(manifest: Dict[str, Any]) -> None:
    try:
        DESKTOP_RELEASE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = DESKTOP_RELEASE_FILE.with_name(DESKTOP_RELEASE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(DESKTOP_RELEASE_FILE)
    except OSError:
        pass


def _desktop_fetch_remote(force: bool = False) -> Optional[Dict[str, Any]]:
    now = time.time()
    with _DESKTOP_LOCK:
        cached = _DESKTOP_CACHE["data"]
        fresh = now - float(_DESKTOP_CACHE["ts"] or 0) < 20.0
    if not force and cached is not None and fresh:
        return dict(cached)
    try:
        s = _fastdl_session()
        r = s.get(_desktop_latest_remote_url(), timeout=6)
        if r.status_code == 200 and "json" in r.headers.get("content-type", ""):
            data = r.json()
            if isinstance(data, dict) and data.get("version"):
                with _DESKTOP_LOCK:
                    _DESKTOP_CACHE.update({"ts": now, "data": data})
                _desktop_save_local(data)
                return dict(data)
    except Exception:  # noqa: BLE001
        pass
    return None


def _desktop_get_release(force: bool = False) -> Dict[str, Any]:
    remote = _desktop_fetch_remote(force=force)
    if remote:
        return remote
    local = _desktop_read_local()
    if local.get("version"):
        return local
    return {"version": "", "notes": "", "force": False, "file": {}, "url": "", "node_tool": {}}


def _fastdl_put_bytes(key: str, data: bytes, content_type: str) -> bool:
    """把字节上传到 Blob（先向 fastdl 云函数申请预签名 PUT 地址，再直传）。"""
    try:
        s = _fastdl_session()
        rs = s.post(
            f"{FASTDL_BASE}/sign",
            json={"key": key, "contentType": content_type},
            headers={"X-FD-Auth": FASTDL_AUTH},
            timeout=20,
        )
        if rs.status_code != 200:
            logger.warning("[存储桶] 申请上传地址失败：HTTP %s %s", rs.status_code, rs.text[:120])
            return False
        put_url = str((rs.json() or {}).get("url") or "")
        if not put_url:
            return False
        rp = s.put(put_url, data=data, headers={"Content-Type": content_type}, timeout=240)
        if rp.status_code not in (200, 201):
            logger.warning("[存储桶] 上传 %s 失败：HTTP %s %s", key, rp.status_code, rp.text[:120])
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("[存储桶] 上传 %s 异常：%s", key, exc)
        return False


def _update(task_id: str, **fields: Any) -> None:
    """线程安全地更新任务字段（进度回调里会频繁调用）。"""
    became_finished = False
    with _TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return
        prev_status = task.status
        for key, value in fields.items():
            setattr(task, key, value)
        if "updated_at" not in fields:
            task.updated_at = time.time()      # 喂给僵死检测的"心跳"
        # 状态首次进入 done/error：统一触发收尾（批次合并邮件 / 10 分钟过期）
        if prev_status not in _FINISHED_STATUS and task.status in _FINISHED_STATUS:
            became_finished = True
    if became_finished:
        threading.Thread(
            target=_task_finished_safe, args=(task_id,), daemon=True, name="task-finish"
        ).start()


def _get(task_id: str) -> Optional[TaskState]:
    with _TASKS_LOCK:
        return TASKS.get(task_id)


# --------------------------------------------------------------------------- #
# 排队系统
#
#   * 正在执行数 < max_running 时立刻开跑；否则进入等待队列，状态保持 queued，
#     queue_pos 实时回写（1 = 下一个就是你）；
#   * 槽位空出时，优先挑「该会话当前在跑任务最少」且最早排队的那个任务 ——
#     同一用户一次贴 20 个链接不会把其他用户堵死；
#   * 后台改"最大并发任务数"时调用 set_max()：扩容会立刻把等待中的任务拉起来；
#   * 队列超过 MAX_QUEUE_LEN 时 /api/extract 直接 429，防止一次性灌爆内存。
# --------------------------------------------------------------------------- #
class TaskQueue:
    def __init__(self, max_running: int) -> None:
        self.max_running = max(1, int(max_running))
        self.running: Dict[str, Dict[str, Any]] = {}
        self.waiting: "deque[str]" = deque()
        self._params: Dict[str, Tuple[Any, ...]] = {}
        self._jobs: Dict[str, "asyncio.Task[Any]"] = {}
        self._lock = threading.RLock()

    # ---- 只读统计（任意线程可调） ----
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": len(self.running),
                "waiting": len(self.waiting),
                "max": self.max_running,
                "cpu": CAPACITY["cpu"],
                "mem_mb": CAPACITY["mem_mb"],
            }

    def waiting_full(self) -> bool:
        with self._lock:
            return len(self.waiting) >= MAX_QUEUE_LEN

    def position(self, task_id: str) -> int:
        with self._lock:
            for idx, tid in enumerate(self.waiting):
                if tid == task_id:
                    return idx + 1
        return 0

    # ---- 以下调度方法只在事件循环线程里调用 ----
    def set_max(self, n: int) -> None:
        with self._lock:
            self.max_running = max(1, int(n))
            # 扩容：尽量把等待中的任务拉起来
            while self.waiting and len(self.running) < self.max_running:
                self._pick_next(launch_only=True)
            self._refresh_positions()

    def submit(self, task_id: str, url: str, quality: str, profile: str, sid: str,
               seg_start: Optional[float] = None, seg_end: Optional[float] = None) -> int:
        """入队。返回排队位置（0 表示立即开跑）。"""
        with self._lock:
            self._params[task_id] = (url, quality, profile, sid, seg_start, seg_end)
            if len(self.running) < self.max_running:
                self._launch(task_id)
                return 0
            self.waiting.append(task_id)
            self._refresh_positions()
            return self.position(task_id)

    def _launch(self, task_id: str) -> None:
        params = self._params.pop(task_id, None)
        if not params:
            return
        self.running[task_id] = {"sid": params[3], "started_at": time.time()}
        loop = asyncio.get_running_loop()
        job = loop.create_task(self._run(task_id, *params))
        self._jobs[task_id] = job
        job.add_done_callback(lambda _fut, tid=task_id: self._jobs.pop(tid, None))

    async def _run(self, task_id: str, url: str, quality: str, profile: str, sid: str,
                   seg_start: Optional[float], seg_end: Optional[float]) -> None:
        _update(
            task_id,
            status="parsing",
            progress=1.0,
            message="已拿到处理槽位，开始解析视频…",
            queue_pos=0,
            started_at=time.time(),
        )
        try:
            await asyncio.to_thread(_download_job, task_id, url, quality, profile, sid,
                                    seg_start, seg_end)
        except Exception:  # noqa: BLE001 —— _download_job 内部已写错误态，这里只兜底日志
            logger.exception("[队列] 任务 %s 执行异常", task_id)
        finally:
            self.release(task_id)

    def release(self, task_id: str) -> None:
        """任务结束（成功/失败）：归还槽位并拉起下一个。"""
        with self._lock:
            self.running.pop(task_id, None)
            while self.waiting and len(self.running) < self.max_running:
                self._pick_next(launch_only=True)
            self._refresh_positions()

    def _pick_next(self, launch_only: bool = False) -> None:
        if not self.waiting:
            return
        load: Dict[str, int] = {}
        for info in self.running.values():
            load[info["sid"]] = load.get(info["sid"], 0) + 1
        best_index = 0
        best_load: Optional[int] = None
        for idx, tid in enumerate(self.waiting):
            sid = self._params.get(tid, ("", "", "", ""))[3]
            cur = load.get(sid, 0)
            if best_load is None or cur < best_load:
                best_load, best_index = cur, idx
                if cur == 0:
                    break
        if launch_only and len(self.running) >= self.max_running:
            return
        chosen = self.waiting[best_index]
        del self.waiting[best_index]
        self._launch(chosen)

    def _refresh_positions(self) -> None:
        total = len(self.waiting)
        running = len(self.running)
        for idx, tid in enumerate(self.waiting):
            pos = idx + 1
            with _TASKS_LOCK:
                task = TASKS.get(tid)
                if not task:
                    continue
                task.queue_pos = pos
                task.queue_total = total
                task.message = (
                    f"排队中 · 第 {pos} 位（共 {total} 个等待，正在处理 {running}/{self.max_running}）"
                )
                task.updated_at = time.time()


_QUEUE = TaskQueue(MAX_CONCURRENT_JOBS)


def _ascii_filename(filename: str, task_id: str) -> str:
    """
    生成一个纯 ASCII、一定带 .mp3 的"兜底文件名"。

    用于两处：
      1) Content-Disposition 里的 filename="..."（老客户端只认这个）
      2) 下载 URL 的最后一段（完全不看响应头的下载器会拿它当文件名）

    中文转不出来就只保留字母/数字/._-，太短则退回 bilibili-audio-<task_id>，
    保证任何情况下都是可读、有后缀的名字，不会出现百分号编码或没后缀的情况。
    """
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename or "").stem.encode("ascii", "ignore").decode())
    stem = stem.strip("._-")[:60]
    if len(re.sub(r"[^A-Za-z0-9]", "", stem)) < 3:
        stem = f"bilibili-audio-{task_id}"
    return f"{stem}.mp3"


def _download_url(task: TaskState) -> str:
    """
    下载地址强制带上 ASCII 文件名 + ".mp3" 后缀。

    安卓自带下载器、微信/QQ 浏览器、部分第三方下载工具根本不看
    Content-Disposition，只把 URL 最后一段当文件名。原来地址是
    /api/download/<task_id>，它们就存成 "22a5be1afcc3"（乱码且没后缀），
    用户必须手动补 .mp3 才能播放。这里把文件名写进路径兜住这类客户端；
    路径用纯 ASCII，避免它们把百分号编码原样当成文件名。
    """
    if not task.filename:
        return f"/api/download/{task.task_id}"
    return f"/api/download/{task.task_id}/{_ascii_filename(task.filename, task.task_id)}"


def _to_public(task: TaskState) -> Dict[str, Any]:
    """把内部状态转成前端需要的 JSON 结构。"""
    if task.status == "done" and not task.fast_url:
        _maybe_kick_fastdl(task)
    return {
        "task_id": task.task_id,
        "status": task.status,
        "stage": STAGE_LABELS.get(task.status, task.status),
        "progress": round(task.progress, 1),
        "message": task.message,
        "url": task.url,
        "quality": task.quality,
        "quality_label": _quality_label(task.quality),
        "profile": task.profile,
        "profile_label": DOWNLOAD_PROFILES.get(task.profile, {}).get("label", task.profile),
        "title": task.title,
        "uploader": task.uploader,
        "filename": task.filename,
        "error": task.error,
        "error_type": task.error_type,
        "download_url": _download_url(task) if task.status == "done" else "",
        "fast_url": task.fast_url if task.status == "done" else "",
        "fast_state": task.fast_state if task.status == "done" else "",
        # 下载链接邮件是否已经发出（前端据此把「发到邮箱」按钮标成已发送）
        "emailed": bool(task.emailed),
        # 是否属于多任务批次：整批完成前由后端合并发送，前端显示"完成后统一发"
        "batch_id": task.batch_id,
        "batch_pending": _batch_pending(task),
        "notify_email": bool(task.notify_email),
        "download_active": int(task.download_active or 0),
        "download_seq": int(task.download_seq or 0),
        # 分段下载信息（完整视频为 None）
        "segment": ({"start": task.seg_start, "end": task.seg_end}
                    if task.seg_start is not None and task.seg_end is not None else None),
        "segment_label": task.seg_label,
        "duration": task.duration,
        # ---- 排队系统 ----
        # 排队位置：1 = 下一个就轮到你；0 = 没在排队
        "queue_position": task.queue_pos if task.status == "queued" else 0,
        "queue_running": _QUEUE.snapshot()["running"],
        "queue_waiting": _QUEUE.snapshot()["waiting"],
        "queue_max": _QUEUE.snapshot()["max"],
        "wait_sec": round(max(0.0, (task.started_at - task.queued_at)), 1) if task.started_at and task.queued_at else 0,
        "elapsed_sec": round(time.time() - (task.started_at or task.created_at), 1),
    }


# --------------------------------------------------------------------------- #
# 文件名清洗 / 音质参数处理
# --------------------------------------------------------------------------- #
# Windows 文件名里不允许出现的字符（外加 0x00-0x1f 控制字符）
_ILLEGAL_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
# Windows 保留设备名，作为文件名会直接创建失败
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _quality_label(quality: str) -> str:
    """把音质参数转成给人看的文案：'0' -> VBR 0；'320K' -> 320K。"""
    return f"VBR {quality}" if quality.isdigit() else quality


def _yt_dlp_quality(quality: str) -> str:
    """
    把用户看到的音质值转成 yt-dlp preferredquality 认识的数值。

    yt-dlp 的 Python API 里 preferredquality 只接受数字：
        * 0~10  -> 内部用 -q:a（VBR，数字越小音质越高）
        * >10   -> 内部用 -b:a {n}k（固定码率）
    命令行 `--audio-quality 192K` 会先剥掉 K 再转成 192，Python API 需要手动做这件事，
    否则传 "192K" 会被当成非法值直接忽略，最终沿用源音频码率（这是实测踩过的坑）。
    """
    return quality[:-1] if quality.upper().endswith("K") else quality


def _normalize_quality(raw: Union[str, int, None]) -> str:
    """
    校验并归一化前端传来的 quality。

    允许的值：
        * 0~10          —— 动态码率等级（FFmpeg -q:a），0 最高
        * 32K~320K      —— 固定码率，大小写不敏感，也接受 320kbps 写法
    其它一律 400，避免把任意字符串拼进 ffmpeg 参数里（注入风险）。
    """
    if raw is None:
        return _DEFAULT_QUALITY

    text = str(raw).strip().upper().replace(" ", "").replace("KBPS", "K")
    if not text:
        return _DEFAULT_QUALITY

    # 先匹配码率写法（带 K），否则 "10" 会被当成 VBR 10
    bitrate_match = _QUALITY_BITRATE_RE.match(text)
    if bitrate_match:
        kbps = int(bitrate_match.group(1))
        if not 32 <= kbps <= 320:
            raise HTTPException(status_code=400, detail="音质参数不合法：比特率需在 32K ~ 320K 之间")
        return f"{kbps}K"

    if _QUALITY_VBR_RE.match(text):
        return str(int(text))      # "05" -> "5"，统一成规范写法

    raise HTTPException(
        status_code=400,
        detail="音质参数不合法：只支持 0-10（VBR 等级）或 320K / 192K / 128K 这类比特率",
    )


def _sanitize_filename_part(text: str, max_len: int = 80) -> str:
    """
    清洗文件名片段：
        * 把 \\ / : * ? " < > | 和控制字符替换成下划线
        * 连续空白压成一个空格
        * 去掉首尾空格与结尾的点（Windows 不允许 "xxx." 结尾）
        * 命中 Windows 保留名时加前缀
        * 超长截断，避免 Windows 260 字符路径限制
    """
    name = _ILLEGAL_FILENAME_CHARS.sub("_", (text or "").strip())
    name = re.sub(r"\s+", " ", name)
    name = name.strip(" .")
    if name.upper() in _WINDOWS_RESERVED:
        name = f"_{name}"
    return name[:max_len].strip(" .")


def _fmt_clock(sec: float) -> str:
    """秒 -> m:ss 或 h:mm:ss（给用户看/文件名用）。"""
    total = max(0, int(round(float(sec or 0))))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _segment_tag(seg_start: Optional[float], seg_end: Optional[float]) -> str:
    """文件名里的分段后缀，如 [00m00s-15m00s]；没有分段返回空串。"""
    if seg_start is None or seg_end is None:
        return ""
    a, b = max(0, int(round(seg_start))), max(0, int(round(seg_end)))
    def part(n: int) -> str:
        h, rem = divmod(n, 3600)
        m, sec = divmod(rem, 60)
        return f"{h:02d}h{m:02d}m{sec:02d}s" if h else f"{m:02d}m{sec:02d}s"
    return f" [{part(a)}-{part(b)}]"


def _build_final_filename(uploader: str, title: str, fallback: str,
                          seg_start: Optional[float] = None,
                          seg_end: Optional[float] = None) -> str:
    """
    生成最终文件名：默认 【UP主名称】视频标题.mp3。
    分段下载会在结尾附加 [00m00s-15m00s]，同一条视频的不同分段互不覆盖。

    降级规则（按优先级）：
        1. 有 UP 主 + 有标题 -> 【UP主】标题.mp3
        2. 只有标题           -> 标题.mp3
        3. 只有 UP 主         -> 【UP主】fallback.mp3
        4. 都没有             -> fallback.mp3（fallback 一般是 task_id）
    """
    up = _sanitize_filename_part(uploader, max_len=40)
    tt = _sanitize_filename_part(title, max_len=80)
    base = _sanitize_filename_part(fallback, max_len=20) or "bilibili_audio"
    tag = _segment_tag(seg_start, seg_end)

    if up and tt:
        stem = f"【{up}】{tt}{tag}"
    elif tt:
        stem = f"{tt}{tag}"
    elif up:
        stem = f"【{up}】{base}{tag}"
    else:
        stem = f"{base}{tag}"
    return f"{stem}.mp3"


def _log_ydl_command(url: str, outtmpl: str, quality: str, ffmpeg_path: Optional[str]) -> None:
    """
    把本次 yt-dlp 的等效命令行打到日志里，方便排查"到底用了什么音质"。

    本项目用的是 yt-dlp 的 Python API（不是 subprocess 调命令行），
    这里把配置字典还原成等价 CLI：--audio-quality {quality} 对应的就是
    postprocessors 里 FFmpegExtractAudio 的 preferredquality 字段。
    """
    parts = [
        "yt-dlp",
        '-f "bestaudio/best"',
        "--no-playlist",
        "-x",
        "--audio-format mp3",
        f"--audio-quality {quality}",
        f'-o "{outtmpl}"',
    ]
    if ffmpeg_path:
        parts.append(f'--ffmpeg-location "{ffmpeg_path}"')
    parts.append(f'"{url}"')
    logger.info("[yt-dlp] %s", " ".join(parts))


def _fmt_speed(bytes_per_sec: Optional[float]) -> str:
    """把字节/秒格式化成人类可读的下载速度。"""
    if not bytes_per_sec:
        return ""
    value = float(bytes_per_sec)
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB/s"


def _classify_error(raw: str) -> tuple[str, str]:
    """
    把 yt-dlp 的英文报错映射成 (error_type, 中文提示)。

    error_type 取值（前端可据此给不同颜色/按钮）：
        version  -> yt-dlp 版本过旧 / 解析规则失效（最常见，先升级）
        risk     -> B 站风控（412 / 频繁请求）
        login    -> 需要登录或大会员
        network  -> 网络超时 / 代理
        ffmpeg   -> FFmpeg 转码失败
        missing  -> 视频不存在 / 已删除
        unknown  -> 兜底
    """
    text = (raw or "").strip()
    low = text.lower()

    # 顺序很重要：先匹配最具体的
    rules: list[tuple[str, str, str]] = [
        ("version", "unsupported url",
         "链接无法识别为 B 站视频。若链接确实有效，多半是 yt-dlp 版本过旧，请执行 pip install -U yt-dlp 升级后重试。"),
        ("version", "requested format is not available",
         "找不到可用的音频流。B 站 playurlv3 规则变动后老版本 yt-dlp 会拼出失效地址，请执行 pip install -U yt-dlp 升级。"),
        # 风控 412 必须排在 "unable to download webpage" 前面，否则 yt-dlp 报的
        # "Unable to download webpage: HTTP Error 412" 会被误判成"视频不存在"，
        # 既不进入风控冷却，前端又收到误导性的 404 提示。
        ("risk", "http error 412",
         "B 站风控拦截（HTTP 412），通常是出口 IP 访问网页被限或缺少 buvid3/登录态。"
         "系统会优先改用官方 playurl 接口解析；若仍失败请稍等几分钟或扫码登录后再试。"),
        ("risk", "error 412",
         "B 站风控拦截（HTTP 412）。系统会优先改用官方 playurl 接口解析；若仍失败请稍后再试。"),
        # 注意：页面/元数据 404 和 CDN 流 404 是两回事，必须先区分开，
        # 且只认精确的 404，避免把网页 412/403 吞成 missing。
        ("missing", "unable to download webpage: http error 404",
         "打不开这个视频页（404）：BV 号可能写错或不完整，也可能视频已被删除、设为私密。请核对链接后重试。"),
        ("missing", "unable to download json metadata: http error 404",
         "拿不到视频信息（404）：视频可能已删除、仅限特定地区，或链接不完整。请核对链接后重试。"),
        ("version", "http error 404",
         "音频流地址返回 404（CDN 拒绝）。常见原因：yt-dlp 版本过旧导致拼出的地址失效，"
         "或该视频的音频流需要登录/大会员。请先 pip install -U yt-dlp；仍失败请扫码登录后重试。"),
        ("version", "404: not found",
         "音频流地址返回 404（CDN 拒绝）。常见原因：yt-dlp 版本过旧导致拼出的地址失效，"
         "或该视频的音频流需要登录/大会员。请先 pip install -U yt-dlp；仍失败请扫码登录后重试。"),
        ("risk", "-352",
         "B 站返回 -352（风控/请求过于频繁）。请降低并发、等待几分钟后重试，或配置登录 cookies。"),
        ("login", "premium member",
         "该清晰度需要大会员才能下载。音频档位通常不受限；若仍报错，请配置登录 cookies "
         "（环境变量 BILI_COOKIES_BROWSER=chrome 或 BILI_COOKIE_FILE 指向 cookies.txt）。"),
        ("login", "become a premium",
         "该清晰度需要大会员才能下载。音频档位通常不受限；若仍报错，请配置登录 cookies "
         "（环境变量 BILI_COOKIES_BROWSER=chrome 或 BILI_COOKIE_FILE 指向 cookies.txt）。"),
        ("login", "sign in to confirm",
         "该视频需要登录态，请配置浏览器 cookies 后重试（环境变量 BILI_COOKIES_BROWSER=chrome）。"),
        ("login", "only available for registered users",
         "该视频需要登录后才能访问，请配置登录 cookies 后重试。"),
        ("login", "http error 403",
         "服务器拒绝访问（403），通常是链接失效或需要登录。建议配置登录 cookies 后重试。"),
        ("missing", "video unavailable",
         "视频不可用，可能已被删除、设为私密或仅限特定地区。"),
        ("network", "timed out",
         "网络超时，请检查网络或代理设置后重试。"),
        ("network", "connection reset",
         "连接被重置，请检查网络或代理后重试。"),
        ("ffmpeg", "ffmpeg",
         "FFmpeg 转码失败，请确认 ffmpeg 已正确安装并在 PATH 中，或通过 FFMPEG_PATH 环境变量指定。"),
    ]
    for etype, keyword, msg in rules:
        if keyword in low:
            return etype, msg

    return "unknown", (text or "处理失败，请查看服务端日志。")



def _cleanup_old_files() -> None:
    """清理过期的临时文件（含每个任务的子目录），避免 downloads 无限增长。

    过期判断以任务状态为准：
      * 已结束且已定过期时间（整批完成/已发信）-> 到 expire_at 就删（默认完成后再留 10 分钟）
      * 已完成但还在等同批其他任务/发信 -> 暂不删除（给 3 小时兜底上限）
      * 仍在处理的任务 -> 不按年龄删（给 12 小时兜底上限）
      * 没有任务记录的孤儿目录（例如服务重启前留下的）-> 按最后修改时间 + 保留时长清理
    """
    now = time.time()
    with _TASKS_LOCK:
        snapshot = {
            tid: (task.status, task.expire_at, task.updated_at)
            for tid, task in TASKS.items()
        }
    stale_fast_keys: List[str] = []
    for path in DOWNLOAD_DIR.iterdir():
        try:
            if path.is_dir():
                info = snapshot.get(path.name)
                if info is not None:
                    status, expire_at, updated_at = info
                    if status in _FINISHED_STATUS:
                        if expire_at > 0:
                            deadline = expire_at
                        else:
                            deadline = updated_at + 3 * 3600   # 等待批次收尾的兜底
                    else:
                        deadline = updated_at + 12 * 3600      # 仍在处理中的兜底
                else:
                    newest = max(
                        (p.stat().st_mtime for p in path.iterdir()),
                        default=path.stat().st_mtime,
                    )
                    deadline = newest + FILE_TTL_SECONDS
                if now > deadline:
                    with _TASKS_LOCK:
                        tk = TASKS.get(path.name)
                        if tk is not None and tk.fast_key:
                            stale_fast_keys.append(tk.fast_key)
                            tk.fast_key = ""
                            tk.fast_url = ""
                    shutil.rmtree(path, ignore_errors=True)
            elif path.is_file():
                st = path.stat()
                if now - st.st_mtime > max(FILE_TTL_SECONDS * 2, 1200):
                    path.unlink(missing_ok=True)
        except OSError:
            # 文件正被占用（例如正在下载）就跳过，不打断主流程
            continue
    if stale_fast_keys:
        threading.Thread(target=_fastdl_delete_keys, args=(stale_fast_keys,), daemon=True).start()


# 清理是纯磁盘 IO（遍历目录 + stat + 可能 rmtree），放在请求里做会卡住事件循环。
# 改成：最多每 5 分钟清一次，且丢进线程里跑，接口立刻返回。
_CLEANUP_INTERVAL = 60.0
_last_cleanup = 0.0
_CLEANUP_LOCK = threading.Lock()


def _maybe_cleanup_async() -> None:
    """节流版清理：到点才真正扫盘，并且不阻塞当前请求。"""
    global _last_cleanup
    now = time.time()
    with _CLEANUP_LOCK:
        if now - _last_cleanup < _CLEANUP_INTERVAL:
            return
        _last_cleanup = now
    threading.Thread(target=_cleanup_old_files, daemon=True, name="cleanup").start()


# --------------------------------------------------------------------------- #
# B 站扫码登录（generate -> poll -> 用同一 Session 换票 -> 写 Netscape cookies.txt）
# --------------------------------------------------------------------------- #
QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
BILI_NAV_URL = "https://api.bilibili.com/x/web-interface/nav"

# 二维码后端直出（可选依赖）：前端 CDN 加载失败时兜底，保证一定有图。
# qrcode + PIL 导入约 0.3~0.6 秒，只有真的请求 /api/qr/image 时才加载。
_QRCODE_AVAILABLE = importlib.util.find_spec("qrcode") is not None

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_BILI_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

# B 站 poll 接口：真实状态码在 data.code 里（不是顶层 code）
QR_CODE_MAP = {
    86101: ("pending", "等待扫码"),
    86090: ("scanned", "已扫码，请在手机上确认"),
    86038: ("expired", "二维码已过期，请刷新"),
    0: ("confirmed", "登录成功"),
}

# 需要落盘的登录凭证
COOKIE_NAMES = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")


@dataclass
class QRLogin:
    """一次扫码会话：必须复用同一个 requests.Session，换票才拿得到 Set-Cookie。"""
    qrcode_key: str
    http: "requests.Session"
    status: str = "pending"
    message: str = "等待扫码"
    qr_url: str = ""                # B 站返回的登录链接（用于后端直出二维码图片）
    last_code: Optional[int] = None  # 上次 poll 到的 data.code，用于只在状态变化时打日志
    created_at: float = field(default_factory=time.time)
    finished: bool = False          # 换票成功标记，防止 ticket 被重复消费


QR_SESSIONS: Dict[str, QRLogin] = {}
QR_COOKIES: Dict[str, Dict[str, str]] = {}      # 兼容旧逻辑，不再作为登录态来源
_LOGIN_LOCK = threading.RLock()

# --------------------------------------------------------------------------- #
# 按浏览器隔离的登录态
#
# 为什么不用全局 LOGIN_STATE：后端是公网可访问的，全局登录态会让任何一台
# 手机打开页面都显示"已登录 zheng叔"，还能直接读收藏夹、用你的 Cookie 下载。
# 现在前端为每个浏览器生成一个随机 sid（localStorage），请求时放在
# X-Bili-Session 头里；扫码换到的 Cookie 只写进这个 sid 对应的文件，
# 别的设备没有这个 sid，就永远看不到、也用不了。
# --------------------------------------------------------------------------- #
SESSION_HEADER = "X-Bili-Session"
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def _sid_from_request(request: Request) -> str:
    """
    取会话 id：优先请求头 X-Bili-Session，其次 query 参数 sid。

    为什么要有 query 兜底：
      页面在 Cloudflare Pages、接口在隧道域名，是跨域。前端只要带自定义请求头，
      浏览器就会先发一个 OPTIONS 预检，而预检是**按 URL 缓存**的——
      /api/task/<每个任务>、/api/me/favorites/<每个收藏夹> 都是不同 URL，
      等于每换一个 URL 就要多付一个隧道往返（实测 1.2~2 秒）。
      GET 请求改用 ?sid= 传会话 id 后就属于"简单请求"，浏览器直接发，不预检。
    """
    raw = (request.headers.get(SESSION_HEADER) or "").strip()
    if not raw:
        try:
            raw = (request.query_params.get("sid") or "").strip()
        except Exception:  # noqa: BLE001 —— 极端情况下拿不到 query，按匿名处理
            raw = ""
    return raw if _SESSION_ID_RE.match(raw) else ""


def _client_ip(request: Request) -> str:
    """真实客户端 IP：经过 Cloudflare 隧道时 request.client.host 是 127.0.0.1，真实 IP 在 CF-Connecting-IP。"""
    try:
        for name in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"):
            val = (request.headers.get(name) or "").strip()
            if val:
                return val.split(",")[0].strip()[:64]
        if request.client and request.client.host:
            return request.client.host[:64]
    except Exception:  # noqa: BLE001
        pass
    return ""


def _public_api_base() -> str:
    """对外可访问的后端地址（用于拼上传背景图等绝对链接）。"""
    env = (os.environ.get("BILI_PUBLIC_API") or "").strip().rstrip("/")
    if env:
        return env
    if mail_service is not None:
        try:
            url = mail_service.public_url()
            if url:
                return url.rstrip("/")
        except Exception:  # noqa: BLE001
            pass
    return "https://api.example.com"


# --------------------------------------------------------------------------- #
# 人机验证策略：登录后免验证，只有「同一 IP 连续/断续活跃满 8 分钟」才弹一次
#
#   * 已登录（当前浏览器会话有 B 站 SESSDATA）：默认直接放行、不需要令牌；
#     同一 IP 的活跃请求（间隔 <= VERIFY_IDLE_GAP 视为连续，累计活跃时长）
#     满 VERIFY_ACTIVE_SEC（默认 480 秒 = 8 分钟）→ 下一次提取需要过一次验证，
#     通过后窗口清零、重新计时（即每活跃 8 分钟最多弹一次）。
#   * 未登录：维持原来的规则（每次提取都要有效验证令牌）。
#   * 活跃时长由 _verify_activity_middleware 在所有 /api/* 请求上累计。
# --------------------------------------------------------------------------- #
VERIFY_ACTIVE_SEC = max(30, int(os.environ.get("BILI_VERIFY_ACTIVE_SEC", "480") or 480))
VERIFY_IDLE_GAP = max(20, int(os.environ.get("BILI_VERIFY_IDLE_GAP", "180") or 180))
VERIFY_MAX_IPS = 4096
_VERIFY_LOCK = threading.RLock()
_IP_VERIFY: Dict[str, Dict[str, Any]] = {}


def _ip_state(ip: str) -> Dict[str, Any]:
    with _VERIFY_LOCK:
        st = _IP_VERIFY.get(ip)
        if st is None:
            if len(_IP_VERIFY) >= VERIFY_MAX_IPS:
                now = time.time()
                for key in [k for k, v in _IP_VERIFY.items() if now - v.get("last", 0.0) > 3600][:512]:
                    _IP_VERIFY.pop(key, None)
            st = {"acc": 0.0, "last": 0.0, "verified_at": 0.0, "last_seen": 0.0, "mode": ""}
            _IP_VERIFY[ip] = st
        return st


def _verify_touch(ip: str) -> None:
    """记一次活跃：相邻请求间隔不超过 VERIFY_IDLE_GAP 时累计活跃秒数，否则窗口清零。"""
    if not ip:
        return
    now = time.time()
    with _VERIFY_LOCK:
        st = _ip_state(ip)
        last = st["last"]
        if last > 0 and (now - last) <= VERIFY_IDLE_GAP:
            st["acc"] = min(st["acc"] + (now - last), 86400.0)
        else:
            st["acc"] = 0.0
        st["last"] = now
        st["last_seen"] = now


def _verify_need(ip: str, logged_in: bool) -> bool:
    """当前 IP 是否需要过一次人机验证（并处理 未登录<->已登录 的状态切换）。"""
    now = time.time()
    with _VERIFY_LOCK:
        st = _ip_state(ip)
        if logged_in:
            if st.get("mode") != "logged":
                # 刚登录（或首次以已登录身份出现）：从此刻开始计 8 分钟窗口
                st["mode"] = "logged"
                st["acc"] = 0.0
                st["verified_at"] = now
                st["last"] = now
            return st["acc"] >= VERIFY_ACTIVE_SEC
        if st.get("mode") != "anon":
            st["mode"] = "anon"
            st["acc"] = 0.0
        return True


def _verify_mark_passed(ip: str) -> None:
    """验证通过：窗口清零，从现在开始重新累计 8 分钟。"""
    if not ip:
        return
    now = time.time()
    with _VERIFY_LOCK:
        st = _ip_state(ip)
        st["acc"] = 0.0
        st["verified_at"] = now
        st["last"] = now


def _is_logged_in(sid: str) -> bool:
    """当前浏览器会话是否已登录（会话里有 B 站 SESSDATA）。"""
    if not sid:
        return False
    try:
        return bool(_session_cookies(sid).get("SESSDATA"))
    except Exception:  # noqa: BLE001
        return False


def _ensure_human_verified(request: Request, token: str, sid: str) -> None:
    """提取前的人机验证：
      * 已登录：免验证；只有同一 IP 连续活跃满 8 分钟才要求过一次验证（通过后重新计时）；
      * 未登录：保持原逻辑（每次提取都要有效验证令牌）。
    令牌无效/过期/用尽统一回 403 并带 X-Verify-Required: 1，前端据此弹出验证框。
    """
    if admin_store is None:
        return
    ip = _client_ip(request)
    logged_in = _is_logged_in(sid)
    if logged_in and not _verify_need(ip, True):
        return
    res = admin_store.consume_verify_token(token, sid)
    if not res.get("ok"):
        if logged_in:
            detail = "同一 IP 连续使用已满 %d 分钟，请再完成一次人机验证（通过后重新计时）" % (VERIFY_ACTIVE_SEC // 60)
        else:
            detail = res.get("error") or "请先完成人机验证"
        raise HTTPException(status_code=403, detail=detail, headers={"X-Verify-Required": "1"})
    _verify_mark_passed(ip)


def _session_file(sid: str) -> Path:
    return SESSION_DIR / f"{sid}.json"


def _load_session(sid: str) -> Dict[str, Any]:
    if not sid:
        return {}
    path = _session_file(sid)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_session(sid: str, cookies: Dict[str, str],
                  uname: str = "", mid: str = "") -> None:
    """把登录凭证写入该会话自己的文件（先写临时文件再替换，避免读到半截）。"""
    if not sid:
        return
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "cookies": cookies,
        "uname": uname,
        "mid": mid or cookies.get("DedeUserID", ""),
        "login_at": time.time(),
    }
    path = _session_file(sid)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _session_cookies(sid: str) -> Dict[str, str]:
    return dict(_load_session(sid).get("cookies") or {})


def _clear_session(sid: str) -> None:
    """退出登录：只清当前会话，不影响其他设备。"""
    if not sid:
        return
    for path in (_session_file(sid), SESSION_DIR / f"{sid}.cookies.txt"):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _session_cookie_file(sid: str) -> Optional[str]:
    """把该会话的 Cookie 写成 yt-dlp 能读的 Netscape 文件（每会话一份，互不覆盖）。"""
    cookies = _session_cookies(sid)
    if not cookies.get("SESSDATA"):
        return None
    path = SESSION_DIR / f"{sid}.cookies.txt"
    _write_netscape_cookies(cookies, path)
    return str(path)


# --------------------------------------------------------------------------- #
# 管理员保险柜（加密存放 zheng叔 的登录凭证）
#
# 目的：换设备/清缓存后不用再掏手机扫码，输一次管理员密码就恢复登录。
# 安全边界：
#   * 文件用 AES-GCM 加密，密钥由管理员密码经 PBKDF2 派生，换机器后密码不对解不开；
#   * 文件权限尽力设为仅本用户可读；
#   * 密码错误不返回任何细节，且做失败计数冷却，防止在线爆破。
# --------------------------------------------------------------------------- #
_VAULT_LOCK = threading.Lock()
_VAULT_FAILS: Dict[str, Any] = {"count": 0, "until": 0.0}
_VAULT_MAX_FAILS = 5
_VAULT_LOCKOUT_SEC = 300
_VAULT_PBKDF2_ROUNDS = 200_000


def _vault_key(password: str, salt: bytes) -> bytes:
    """由密码派生 32 字节密钥（PBKDF2-HMAC-SHA256）。"""
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _VAULT_PBKDF2_ROUNDS, dklen=32)


def _vault_save(cookies: Dict[str, str], uname: str, mid: str) -> None:
    """把凭证加密写入保险柜。没装 cryptography 就静默跳过（不影响扫码登录本身）。"""
    if not cookies.get("SESSDATA"):
        return
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ModuleNotFoundError:
        logger.warning("[保险柜] 未安装 cryptography，跳过保存（pip install cryptography 可启用一键登录）")
        return

    salt = os.urandom(16)
    nonce = os.urandom(12)
    payload = json.dumps({
        "cookies": cookies,
        "uname": uname,
        "mid": mid or cookies.get("DedeUserID", ""),
        "saved_at": time.time(),
    }, ensure_ascii=False).encode("utf-8")

    blob = AESGCM(_vault_key(ADMIN_PASSWORD, salt)).encrypt(nonce, payload, None)
    data = {
        "v": 1,
        "kdf": "pbkdf2-sha256",
        "rounds": _VAULT_PBKDF2_ROUNDS,
        "salt": base64.b64encode(salt).decode(),
        "nonce": base64.b64encode(nonce).decode(),
        "data": base64.b64encode(blob).decode(),
        "uname": uname,
        "mid": mid or cookies.get("DedeUserID", ""),
    }
    VAULT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = VAULT_FILE.with_name(VAULT_FILE.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(VAULT_FILE)
    try:
        os.chmod(VAULT_FILE, 0o600)      # Windows 上基本无效，Linux 上生效
    except OSError:
        pass
    logger.info("[保险柜] 已加密保存 %s 的登录凭证 | mid=%s", uname or "(未知)", data["mid"])


def _vault_load(password: str) -> Optional[Dict[str, Any]]:
    """用密码解开保险柜；密码错/文件损坏统一返回 None。"""
    if not VAULT_FILE.exists():
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ModuleNotFoundError:
        return None

    try:
        data = json.loads(VAULT_FILE.read_text(encoding="utf-8"))
        salt = base64.b64decode(data["salt"])
        nonce = base64.b64decode(data["nonce"])
        blob = base64.b64decode(data["data"])
    except (OSError, ValueError, KeyError):
        logger.warning("[保险柜] 文件损坏，忽略")
        return None

    try:
        plain = AESGCM(_vault_key(password, salt)).decrypt(nonce, blob, None)
        payload = json.loads(plain.decode("utf-8"))
    except Exception:  # noqa: BLE001 —— 解密失败等同密码错误，不透露原因
        return None
    return payload if isinstance(payload, dict) else None


def _vault_exists() -> bool:
    return VAULT_FILE.exists()


def _vault_sync_from_session(sid: str) -> None:
    """扫码登录成功后自动把该会话凭证存进保险柜，省得以后还要再扫。"""
    sess = _load_session(sid)
    cookies = dict(sess.get("cookies") or {})
    if cookies.get("SESSDATA"):
        _vault_save(cookies, str(sess.get("uname") or ""), str(sess.get("mid") or ""))


def _new_bili_session() -> "requests.Session":
    """
    建一个带浏览器头的 Session（B 站对 UA / Referer 敏感）。

    连接池是速度关键：个人中心一屏要并发打 4~6 个接口，
    每个新 Session 都是一次 TCP + TLS 握手（公网 100~200ms × N），
    挂了 keep-alive 连接池后第二个请求起直接复用连接。
    """
    from requests.adapters import HTTPAdapter

    sess = requests.Session()
    sess.headers.update(_BILI_HEADERS)
    if BILI_PROXY:
        sess.proxies.update({"http": BILI_PROXY, "https": BILI_PROXY})
    adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16,
                          max_retries=0, pool_block=False)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess


def _extract_cookies_from_response(resp, sess) -> Dict[str, str]:
    """
    从 Session 的 cookie jar（含重定向链上的 Set-Cookie）提取登录凭证。

    严格按协议：只认 Set-Cookie 落到 cookie jar 的值，
    绝不从 poll 返回的 data.url 查询参数里抠 SESSDATA。
    """
    jar = {c.name: c.value for c in sess.cookies}
    got = {k: v for k, v in jar.items() if k in COOKIE_NAMES and v}
    if got.get("SESSDATA"):
        return got

    # 兜底：手动扫一遍原始 Set-Cookie 响应头（含 302 历史响应）
    for r in [resp] + list(getattr(resp, "history", None) or []):
        headers = getattr(getattr(r, "raw", None), "headers", None)
        if headers is None or not hasattr(headers, "getlist"):
            continue
        for line in headers.getlist("Set-Cookie"):
            part = line.split(";", 1)[0]
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            if name.strip() in COOKIE_NAMES and value.strip():
                got[name.strip()] = value.strip()
    return got


_COOKIE_WRITE_LOCK = threading.Lock()


def _write_netscape_cookies(cookies: Dict[str, str], path: Optional[Path] = None) -> Path:
    """
    把 cookie 字典写成 yt-dlp 能读的 Netscape 格式文件。

    格式：domain  includeSubdomains  path  secure  expiry  name  value（Tab 分隔）
    并发任务可能同时给同一会话写 cookies.txt：加锁 + 唯一临时文件名 + 原子替换，
    避免 Windows 下 replace 撞到另一个线程正在写的临时文件（WinError 32）。
    """
    target = path or RUNTIME_COOKIE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    expires = int(time.time()) + 30 * 24 * 3600
    lines = [
        "# Netscape HTTP Cookie File",
        "# 由 bilibili-audio-extractor 扫码登录自动生成，请勿手工编辑",
        "",
    ]
    for name in COOKIE_NAMES:
        value = cookies.get(name)
        if not value:
            continue
        value = value.replace("\n", "").replace("\r", "")
        lines.append("\t".join([".bilibili.com", "TRUE", "/", "FALSE", str(expires), name, value]))

    with _COOKIE_WRITE_LOCK:
        tmp = target.with_name(target.name + f".{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(3)}.tmp")
        try:
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp.replace(target)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return target


def ensure_runtime_cookie_file(sid: str = "") -> Optional[str]:
    """
    下载前调用：把**当前浏览器会话**的登录 Cookie 刷成 cookies.txt，返回路径。

    没有会话或未登录就返回 None（匿名下载），绝不回落到其他会话/全局 Cookie。
    """
    return _session_cookie_file(sid)


def _fetch_uname(cookies: Dict[str, str]) -> str:
    """登录后顺便取昵称，失败不影响主流程。"""
    return _nav_snapshot(cookies)[1]


def _nav_snapshot(cookies: Dict[str, str]) -> Tuple[bool, str, str]:
    """
    用给定 cookie 调一次 nav，返回 (是否仍登录, 昵称, mid)。

    用于两个场景：登录成功时取昵称；进程重启时校验 cookies.txt 是否还有效。
    """
    try:
        sess = _new_bili_session()
        for k, v in cookies.items():
            sess.cookies.set(k, v, domain=".bilibili.com")
        data = (sess.get(BILI_NAV_URL, timeout=8).json() or {}).get("data") or {}
        return bool(data.get("isLogin")), str(data.get("uname") or ""), str(data.get("mid") or "")
    except Exception:  # noqa: BLE001
        return False, "", ""


def _mask(value: str, keep: int = 6) -> str:
    """日志脱敏：只露前几位。"""
    if not value:
        return "(空)"
    return value[:keep] + "*" * max(0, min(len(value) - keep, 12))


_WARMED: set = set()
_WARMED_LOCK = threading.Lock()


def _maybe_warm_up(sid: str) -> None:
    """登录成功后异步预热个人中心数据（每个会话只做一次）。"""
    if not sid:
        return
    with _WARMED_LOCK:
        if sid in _WARMED:
            return
        _WARMED.add(sid)
    threading.Thread(target=_warm_up_bili, args=(sid,), daemon=True,
                     name="me-warmup").start()


def _login_payload(sid: str, status: str, message: str, code: int = 0) -> Dict[str, Any]:
    """返回给前端的登录状态：只反映当前会话，不含 Cookie 本身。"""
    sess = _load_session(sid)
    if status == "confirmed" and sess.get("cookies"):
        # 用户还在看"登录成功"的动画，后台已经把 meta/history/收藏夹拉好了
        _maybe_warm_up(sid)
    return {
        "code": code,
        "status": status,
        "message": message,
        "logged_in": bool(sess.get("cookies")),
        "uname": str(sess.get("uname") or ""),
        "mid": str(sess.get("mid") or ""),
    }


def _qr_generate_sync() -> Dict[str, Any]:
    """第一步：向 B 站申请二维码。"""
    sess = _new_bili_session()
    try:
        payload = sess.get(QR_GENERATE_URL, timeout=12).json() or {}
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"无法连接 B 站登录接口：{exc}")

    if payload.get("code") != 0:
        raise HTTPException(
            status_code=502,
            detail=f"B 站二维码接口返回异常：{payload.get('message') or payload.get('code')}",
        )

    data = payload.get("data") or {}
    key = str(data.get("qrcode_key") or "")
    qr_url = str(data.get("url") or "")
    if not key or not qr_url:
        raise HTTPException(status_code=502, detail="B 站二维码接口返回数据不完整")

    now = time.time()
    with _LOGIN_LOCK:
        # 清掉 10 分钟前的旧会话，避免内存堆积
        for stale in [k for k, v in QR_SESSIONS.items() if now - v.created_at > 600]:
            QR_SESSIONS.pop(stale, None)
        QR_SESSIONS[key] = QRLogin(qrcode_key=key, http=sess, qr_url=qr_url)

    logger.info("[扫码登录] 生成二维码 qrcode_key=%s", key[:8] + "***")
    return {"qrcode_key": key, "qr_url": qr_url, "expires_in": 180}


def _qr_poll_sync(key: str, sid: str) -> Dict[str, Any]:
    """第二步 + 第三步：轮询状态；确认后用同一 Session 换票拿 Cookie，并只绑定到当前会话。"""
    if not sid:
        raise HTTPException(status_code=400, detail="会话标识缺失，请刷新页面后重新扫码")
    with _LOGIN_LOCK:
        login = QR_SESSIONS.get(key)
    if not login:
        raise HTTPException(status_code=404, detail="二维码不存在或已过期，请重新生成")

    # 已经换过票：直接回成功，避免重复请求 B 站导致一次性 ticket 被消耗
    if login.finished:
        return _login_payload(sid, "confirmed", "登录成功")

    try:
        payload = login.http.get(QR_POLL_URL, params={"qrcode_key": key}, timeout=12).json() or {}
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"轮询 B 站登录状态失败：{exc}")

    data = payload.get("data") or {}
    code = data.get("code")
    status, message = QR_CODE_MAP.get(code, ("pending", f"未知状态 {code}"))

    # 只在状态变化时打日志，避免每 2 秒刷屏；同时记录 B 站顶层返回，排查风控
    if code != login.last_code:
        logger.info("[扫码登录] poll 状态 | key=%s | data.code=%s | %s",
                    key[:8] + "***", code, message)
        login.last_code = code
    if payload.get("code") not in (0, None):
        logger.warning("[扫码登录] poll 顶层异常 | code=%s | message=%s",
                       payload.get("code"), payload.get("message"))

    if code != 0:
        login.status, login.message = status, message
        return {"code": code, "status": status, "message": message, "logged_in": False}

    # ---------- 第三步：换票（绝对不能省） ----------
    with _LOGIN_LOCK:
        if login.finished:
            return _login_payload(sid, "confirmed", "登录成功")

        cross_url = str(data.get("url") or "")
        cookies: Dict[str, str] = {}
        logger.info("[扫码登录] 扫码已确认，开始换票 | cross_url=%s", (cross_url[:110] or "(空)"))
        if cross_url:
            try:
                # 关键：必须用同一个 Session（带着 poll 得到的 cookie）去 GET 这个跳转地址，
                # ticket 一次性，第一次就得把 Set-Cookie 接住。
                cross_resp = login.http.get(cross_url, timeout=12, allow_redirects=True)
                cookies = _extract_cookies_from_response(cross_resp, login.http)
                logger.info(
                    "[扫码登录] 换票响应 | status=%s | 跳转%d次 | 最终=%s | 拿到=%s",
                    cross_resp.status_code, len(cross_resp.history or []),
                    (cross_resp.url or "")[:80],
                    ",".join(sorted(cookies)) or "(空)",
                )
            except requests.RequestException as exc:
                logger.warning("[扫码登录] 换票请求异常：%s", exc)

        if not cookies.get("SESSDATA"):
            login.status = "error"
            login.message = "换票失败：未从 Set-Cookie 中拿到 SESSDATA"
            logger.error("[扫码登录] 换票失败：Set-Cookie 中没有 SESSDATA，请重试")
            return {"code": -1, "status": "error", "message": login.message, "logged_in": False}

        # 只绑定到发起扫码的这个浏览器会话，其他设备拿不到
        _save_session(sid, cookies)
        _session_cookie_file(sid)          # 立即生成该会话专属的 cookies.txt
        login.finished = True
        login.status = "confirmed"

    uname = _fetch_uname(cookies)
    _save_session(sid, cookies, uname=uname, mid=cookies.get("DedeUserID", ""))
    # 顺手存进保险柜：以后换设备输管理员密码就能一键登录，不用再扫码
    _vault_save(cookies, uname, cookies.get("DedeUserID", ""))
    # 这个会话如果已经绑定了邮箱：把 B 站账号和邮箱关联（以后邮箱登录自动带出 B 站登录态）
    _sync_email_link(sid)

    logger.info(
        "[扫码登录] 登录成功（会话 %s）mid=%s uname=%s SESSDATA=%s",
        sid[:8] + "***", cookies.get("DedeUserID", ""), uname or "(未知)",
        _mask(cookies.get("SESSDATA", "")),
    )
    return _login_payload(sid, "confirmed", "登录成功")


# --------------------------------------------------------------------------- #
# 核心：调用 yt-dlp 下载 + FFmpeg 转码（阻塞逻辑，放线程池里跑）
# --------------------------------------------------------------------------- #
def _build_ydl_options(task_id: str, ffmpeg_path: Optional[str], quality: str,
                       sid: str = "") -> Dict[str, Any]:
    """
    组装 yt-dlp 参数。

    关键点（v2 改动都在这里）：
        outtmpl        -> 【UP主】标题.%(ext)s，放在 downloads/<task_id>/ 独立目录里，
                          批量任务即使同名也不会互相覆盖；下载后再统一清洗文件名
        preferredquality -> ★ 由前端传入的 quality 动态注入 ★
                           Python API 中等价于命令行的 --audio-quality {quality}
                           "0" = VBR 最高音质；"320K"/"192K" = 固定码率
        windowsfilenames -> 让 yt-dlp 先按 Windows 规则替换非法字符，我们再兜底清洗一次
        ffmpeg_location  -> 明确告诉 yt-dlp ffmpeg 在哪（用户没配 PATH 也能跑）
    """
    qlabel = _quality_label(quality)
    task_dir = DOWNLOAD_DIR / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    outtmpl = str(task_dir / OUTTMPL_TEMPLATE)
    def progress_hook(d: Dict[str, Any]) -> None:
        """下载进度回调（运行在 yt-dlp 的工作线程里）。"""
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            percent = (done / total * 100) if total else 0.0
            speed = _fmt_speed(d.get("speed"))
            _update(
                task_id,
                status="downloading",
                # 留 1% 给后面的转码阶段，进度条不会提前满格
                progress=min(percent, 98.0),
                message=f"正在下载音频流 {percent:.1f}% {('· ' + speed) if speed else ''}".strip(),
            )
        elif d.get("status") == "finished":
            _update(
                task_id,
                status="converting",
                progress=99.0,
                message=f"音频流下载完成，正在转码为 MP3（{qlabel}）…",
            )
        elif d.get("status") == "error":
            _update(task_id, status="error", message="下载出错", error="下载过程中断，请重试。")

    def postprocessor_hook(d: Dict[str, Any]) -> None:
        """后处理（转码）回调，用来把状态从"下载中"切到"转换中"。"""
        if d.get("status") == "started":
            _update(
                task_id,
                status="converting",
                progress=99.0,
                message=f"正在用 FFmpeg 转码为 MP3（{qlabel}）…",
            )
        elif d.get("status") == "finished":
            _update(task_id, message="转码完成，正在准备下载…")

    options: Dict[str, Any] = {
        # 只下音频；bestaudio 拿不到时退回 best
        "format": "bestaudio/best",
        # ★ 自动重命名：输出模板直接带【UP主】前缀，每个任务一个独立子目录
        #   downloads/<task_id>/【UP主】标题.%(ext)s
        "outtmpl": outtmpl,
        # 让 yt-dlp 按 Windows 规则先过滤一轮非法字符（\ / : * ? " < > |）
        "windowsfilenames": True,
        # 只要单个视频，忽略合集/播放列表
        "noplaylist": True,
        # 输出干净一些，真正的进度我们自己通过回调拿
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        # ★ B 站防盗链/风控加固：带上和网页一致的 UA + Referer + Origin。
        #   缺 Referer 时部分 CDN 分片会直接 404；yt-dlp 自带的 bilibili IE 也会设，
        #   这里显式再设一遍，老版本/被覆盖时也能兜住。
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.bilibili.com/",
            "Origin": "https://www.bilibili.com",
        },
        # 海外机房部署时指向国内代理（BILI_PROXY），没设就直连
        **({"proxy": BILI_PROXY} if BILI_PROXY else {}),
        # 网络容错：次数不宜太多。B 站对高频请求会直接 412，
        # 重试 10 次反而把风控拖长，这里只留 4 次，卡住时快速失败让用户稍后再试。
        "retries": 4,        "fragment_retries": 4,
        "extractor_retries": 2,
        "socket_timeout": 20,
        "concurrent_fragment_downloads": 2,
        # DASH 分离流场景：bestaudio 走的是 .m4s/.m4a 单独音轨，下完直接转 MP3，无需合并。
        # 如果以后改成 bestvideo+bestaudio，必须开启下面这项让 ffmpeg 把音视频合到一个容器：
        "merge_output_format": "mp4",
        # ★ 音质动态注入：等价于命令行的 -x --audio-format mp3 --audio-quality {quality}
        #   "0"    -> _yt_dlp_quality 得到 "0"   -> ffmpeg -q:a 0（VBR 最高音质，约 245~260kbps）
        #   "192K" -> _yt_dlp_quality 得到 "192" -> ffmpeg -b:a 192k（固定码率）
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": _yt_dlp_quality(quality),
            }
        ],
        # 转码后删除原始音频文件，只保留 MP3
        "keepvideo": False,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
    }

    # 显式指定 ffmpeg 路径（yt-dlp 的 ffmpeg_location 支持传可执行文件全路径）
    # 这样即使用户没把 ffmpeg 加进 PATH，也能正常转码
    if ffmpeg_path:
        options["ffmpeg_location"] = ffmpeg_path

    # ★ 调试开关：设环境变量 BILI_VERBOSE=1 后，yt-dlp 会把每一步请求/格式选择
    #   都打到控制台，是区分"playurl 404"还是"CDN 分片 404"的关键。
    if os.environ.get("BILI_VERBOSE") == "1":
        options["verbose"] = True
        options["quiet"] = False

    # ★ 登录态注入，优先级从高到低：
    #   1) 当前浏览器会话扫码得到的 Cookie -> 该会话专属的 cookies.txt（绝不跨会话复用）
    #   2) BILI_COOKIE_FILE 环境变量，指向手工准备的 Netscape cookies.txt
    #   3) BILI_COOKIES_BROWSER=chrome/edge/firefox，让 yt-dlp 直接读浏览器 cookie
    runtime_cookie = ensure_runtime_cookie_file(sid)
    cookie_file = os.environ.get("BILI_COOKIE_FILE", "").strip()

    if runtime_cookie:
        options["cookiefile"] = runtime_cookie
        logger.info("[yt-dlp] 使用会话 %s 的 cookies：%s", (sid[:8] + "***") if sid else "(匿名)", runtime_cookie)
    elif cookie_file:
        options["cookiefile"] = cookie_file
    else:
        cookies_browser = os.environ.get("BILI_COOKIES_BROWSER", "").strip().lower()
        if cookies_browser:
            options["cookiesfrombrowser"] = (cookies_browser,)

    return options


class _YdlLogger:
    """
    把 yt-dlp 内部输出转发到项目日志，并加上任务前缀。

    即使不开 BILI_VERBOSE，B 站的 "premium member are missing" 这类提示
    也会以 warning 形式进日志，排查时不用再猜。
    """

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id

    def debug(self, msg: str) -> None:
        # yt-dlp 的 debug 会带 [debug] 前缀，量大，只在开了 BILI_VERBOSE 时输出
        if os.environ.get("BILI_VERBOSE") == "1":
            logger.debug("[任务 %s] ytdlp | %s", self.task_id, msg)

    def info(self, msg: str) -> None:
        logger.info("[任务 %s] ytdlp | %s", self.task_id, msg)

    def warning(self, msg: str) -> None:
        logger.warning("[任务 %s] ytdlp | %s", self.task_id, msg)

    def error(self, msg: str) -> None:
        logger.error("[任务 %s] ytdlp | %s", self.task_id, msg)


# --------------------------------------------------------------------------- #
# B 站官方 Web API 纯接口解析（参考 bilibilias：不抓 HTML 视频页，绕开网页 412）
#   1) GET /x/frontend/finger/spi      拿 buvid3（不带 buvid3 调接口极易 412）
#   2) GET /x/web-interface/view       拿标题 / UP 主 / cid / 分 P 列表
#   3) GET /x/player/playurl (fnval)   拿 DASH 纯音频直链 + backupUrl 备用 CDN
# 优势：解析一次 ~0.5s（yt-dlp 抓网页常 5~10s 且当前出口 IP 网页必 412），
# 同时支持多码率、多 CDN 候选和分 P。
# --------------------------------------------------------------------------- #
_API_HTTP_LOCK = threading.Lock()
_API_SESS = None
_API_BUVID: Dict[str, Any] = {"buvid3": "", "ts": 0.0}
_API_INFO_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_API_INFO_LOCK = threading.Lock()
_API_INFO_TTL = 150  # CDN 直链签名有效期通常 1~2 小时，缓存 2.5 分钟兼顾速度与新鲜度


def _api_session():
    global _API_SESS
    with _API_HTTP_LOCK:
        if _API_SESS is None:
            s = _new_bili_session()
            s.trust_env = False
            _API_SESS = s
        return _API_SESS


def _api_headers(bvid: str = "", sid: str = "") -> Dict[str, str]:
    from urllib.parse import parse_qs  # noqa: F401  (局部引入，避免顶部大改)
    ua = BROWSER_UA
    h = {
        "User-Agent": ua,
        "Referer": (f"https://www.bilibili.com/video/{bvid}/" if bvid
                    else "https://www.bilibili.com/"),
        "Origin": "https://www.bilibili.com",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    }
    cookie_jar: Dict[str, str] = {}
    with _API_BUVID_LOCK:
        b3 = _API_BUVID["buvid3"] if time.time() - _API_BUVID["ts"] < 1800 else ""
    if not b3:
        # 冷启动先看盘里有没有上次落盘的 buvid3（长期有效），有就直接用，省掉 SPI 一跳
        try:
            _warm_state_load()
            b3 = str(_ME_BUVID.get("buvid3") or "")
        except Exception:  # noqa: BLE001
            b3 = ""
        if b3:
            with _API_BUVID_LOCK:
                _API_BUVID["buvid3"] = b3
                _API_BUVID["ts"] = time.time()
    if not b3:
        try:
            r = _api_session().get("https://api.bilibili.com/x/frontend/finger/spi",
                                   headers=h, timeout=8)
            if r.status_code == 200 and "json" in r.headers.get("content-type", ""):
                b3 = str(((r.json() or {}).get("data") or {}).get("b_3") or "")
                if b3:
                    with _API_BUVID_LOCK:
                        _API_BUVID["buvid3"] = b3
                        _API_BUVID["ts"] = time.time()
                    # 落盘，下次重启直接复用（写失败不影响本次使用）
                    try:
                        _ME_BUVID["buvid3"] = b3
                        _warm_state_save()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            b3 = ""
    if b3:
        cookie_jar["buvid3"] = b3
    cookie_jar["b_nut"] = str(int(time.time()))
    # 合并当前浏览器会话自己的 Cookie（有 SESSDATA 就能解锁更高音质，不串号）
    try:
        if sid:
            cookie_jar.update({k: v for k, v in _session_cookies(sid).items() if v})
    except Exception:  # noqa: BLE001
        pass
    h["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookie_jar.items() if v)
    return h


_API_BUVID_LOCK = threading.Lock()


class _ApiResolveError(Exception):
    """纯 API 解析失败：risk=True 表示命中风控，调用方决定是否回退/冷却。"""

    def __init__(self, message: str, risk: bool = False):
        super().__init__(message)
        self.risk = risk


def _api_pick_target(url: str) -> Tuple[Dict[str, Any], str, int, str]:
    """从原始 URL 提取 (view参数, bvid, 分P序号, 展开后URL)；支持 BV / av / b23.tv / ?p=N。"""
    from urllib.parse import parse_qs
    u = (url or "").strip()
    m_bv = re.search(r"(BV[0-9A-Za-z]{10})", u)
    m_av = re.search(r"(?:^|[/?=])av(\d+)", u, flags=re.I)
    if not m_bv and not m_av and "b23.tv/" in u.lower():
        sess = _api_session()
        try:
            hr = sess.head(u if u.startswith("http") else "https://" + u,
                           headers=_api_headers(), allow_redirects=True, timeout=10)
            final_u = str(hr.url or "")
            if not re.search(r"BV[0-9A-Za-z]{10}", final_u):
                gr = sess.get(u if u.startswith("http") else "https://" + u,
                              headers=_api_headers(), allow_redirects=True, stream=True, timeout=10)
                final_u = str(gr.url or "")
                gr.close()
            u = final_u
            m_bv = re.search(r"(BV[0-9A-Za-z]{10})", u)
            m_av = re.search(r"(?:^|[/?=])av(\d+)", u, flags=re.I)
        except requests.RequestException as exc:
            raise _ApiResolveError("短链跳转解析失败，请粘贴完整 bilibili.com 链接") from exc
    if not m_bv and not m_av:
        raise _ApiResolveError("没识别出 BV 号或 av 号，请检查链接")
    qs = parse_qs(urlparse(u).query)
    try:
        page_no = max(1, int((qs.get("p") or ["1"])[0]))
    except (TypeError, ValueError):
        page_no = 1
    if m_bv:
        bvid = m_bv.group(1)
        return {"bvid": bvid}, bvid, page_no, u
    aid = m_av.group(1)
    return {"aid": aid}, "", page_no, u


def _api_parse_info(url: str, sid: str = "", quality: str = "0") -> Dict[str, Any]:
    """
    纯接口解析 B 站音频，返回与 yt-dlp info 兼容的 dict：
      url / ext / filesize / http_headers / formats / title / uploader / duration / cid
    并额外附带 `_audios`（全部音频流，每条含 urls 主+备 CDN 列表）。
    """
    params, bvid0, page_no, final_u = _api_pick_target(url)
    cache_key = f"{int(bool(sid and _session_cookies(sid).get('SESSDATA')))}:{final_u}:{page_no}"
    now = time.time()
    with _API_INFO_LOCK:
        hit = _API_INFO_CACHE.get(cache_key)
        if hit and now - hit[0] < _API_INFO_TTL:
            # 浅拷贝并补齐所选音质对应的默认流（缓存的是全量列表，不串音质）
            cached = dict(hit[1])
            pick_c = _pick_stream_for_quality(cached["_audios"], quality)
            cached["url"] = pick_c["url"]
            cached["ext"] = pick_c["ext"]
            cached["filesize"] = pick_c["filesize"]
            return cached

    sess = _api_session()
    hdrs = _api_headers(bvid0, sid)
    bvid = bvid0
    try:
        rv = sess.get("https://api.bilibili.com/x/web-interface/view",
                      params=params, headers=hdrs, timeout=10)
        if rv.status_code == 412:
            raise _ApiResolveError("B 站 view 接口返回 412 风控", risk=True)
        if rv.status_code != 200 or "json" not in rv.headers.get("content-type", ""):
            raise _ApiResolveError(f"视频信息接口异常（HTTP {rv.status_code}）")
        vj = rv.json()
    except _ApiResolveError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _ApiResolveError(f"请求视频信息失败：{type(exc).__name__}") from exc

    if vj.get("code") != 0:
        code = vj.get("code")
        msg = vj.get("message") or ""
        if code in (-412, 412, -352):
            raise _ApiResolveError(f"B 站风控（code={code}）", risk=True)
        raise _ApiResolveError(f"视频信息接口返回错误：{msg or code}")

    vdata = vj.get("data") or {}
    pages = vdata.get("pages") or []
    page = pages[min(page_no - 1, len(pages) - 1)] if pages else {}
    cid = int(page.get("cid") or vdata.get("cid") or 0)
    if not cid:
        raise _ApiResolveError("该视频没有可解析的 cid")
    bvid = str(vdata.get("bvid") or bvid or "")
    title = str(page.get("part") or vdata.get("title") or "").strip() if len(pages) > 1 else str(vdata.get("title") or "").strip()
    uploader = str((vdata.get("owner") or {}).get("name") or "").strip()
    duration = int(page.get("duration") or vdata.get("duration") or 0)
    page_url = f"https://www.bilibili.com/video/{bvid}/?p={page_no}" if page_no > 1 else f"https://www.bilibili.com/video/{bvid}/"
    ref_headers = dict(_api_headers(bvid, sid))
    ref_headers["Referer"] = page_url

    audios: List[Dict[str, Any]] = []
    last_code = 0
    for fnval in (4048, 16, 0):
        try:
            rp = sess.get("https://api.bilibili.com/x/player/playurl",
                          params={"bvid": bvid, "aid": vdata.get("aid"), "cid": cid,
                                  "fnval": fnval, "qn": 112, "fourk": 1},
                          headers=ref_headers, timeout=10)
            if rp.status_code == 412:
                raise _ApiResolveError("B 站 playurl 接口返回 412 风控", risk=True)
            pj = rp.json() if rp.status_code == 200 else {}
        except _ApiResolveError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _ApiResolveError(f"请求播放地址失败：{type(exc).__name__}") from exc
        last_code = pj.get("code", -1)
        pdata = pj.get("data") or {}
        dash_audio = ((pdata.get("dash") or {}).get("audio") or [])
        for a in dash_audio:
            if not isinstance(a, dict):
                continue
            base_u = str(a.get("baseUrl") or a.get("base_url") or "")
            if not base_u.startswith("http"):
                continue
            backups = a.get("backupUrl") or a.get("backup_url") or []
            urls: List[str] = []
            for cand_u in [base_u] + [str(b) for b in backups if b]:
                if cand_u.startswith("http") and cand_u not in urls:
                    urls.append(cand_u)

            # 优先标准 443 端口的官方 CDN（upos-sz-*.bilivideo.com），
            # PCDN 非标端口（:8082 / :4483）部分节点 SSL 握手不稳，放后面做备选。
            def _url_rank(u: str) -> Tuple[int, int]:
                try:
                    pu = urlparse(u)
                    host = (pu.hostname or "").lower()
                    standard_port = 1 if (pu.scheme == "https" and not pu.port) else 0
                    official = 1 if ("bilivideo.com" in host and "mcdn" not in host) else 0
                    return (standard_port + official, 1 if "mcdn" in host else 0)
                except Exception:  # noqa: BLE001
                    return (0, 0)

            urls.sort(key=_url_rank, reverse=True)
            mime = str(a.get("mimeType") or a.get("mime_type") or "audio/mp4").lower()
            codecs = str(a.get("codecs") or "")
            # audio/mp4 + mp4a.40.x -> m4a（AAC）；audio/mp4 若是 flac 则仍标 m4a 不合适，按 codecs 区分
            is_flac = "flac" in codecs.lower() or "flac" in mime
            ext = "flac" if is_flac else ("m4a" if ("mp4" in mime or "mp4a" in codecs) else "webm")
            bw = int(a.get("bandwidth") or 0)
            abr = round(bw / 1000.0, 1) if bw else 0.0
            size = int(bw / 8.0 * duration) if (bw and duration) else 0
            audios.append({
                "id": str(a.get("id") or ""), "ext": ext, "abr": abr,
                "filesize": size, "codecs": codecs, "mime": mime or "audio/mp4",
                "urls": urls, "url": urls[0],
            })
        if audios:
            break
        # 非 DASH（老视频 durl）兜底
        durl = pdata.get("durl") or []
        if durl and isinstance(durl[0], dict):
            u0 = str(durl[0].get("url") or "")
            if u0:
                urls = [u0] + [str(b) for b in (durl[0].get("backup_url") or []) if b and b != u0]
                size = int(durl[0].get("size") or 0)
                audios.append({"id": "durl", "ext": "m4a", "abr": 0.0, "filesize": size,
                               "codecs": "aac", "mime": "audio/mp4", "urls": urls, "url": u0})
                break

    if not audios:
        if last_code in (-404, 62002):
            raise _ApiResolveError("视频不存在或已被删除（code=-404）")
        raise _ApiResolveError(f"播放地址接口未返回音频流（code={last_code}）")

    http_headers = {
        "User-Agent": BROWSER_UA,
        "Referer": page_url,
        "Origin": "https://www.bilibili.com",
    }
    formats = [{
        "format_id": a["id"], "url": a["url"], "ext": a["ext"], "abr": a["abr"],
        "tbr": a["abr"], "acodec": a["codecs"] or "mp4a.40.2", "vcodec": "none",
        "filesize": a["filesize"], "protocol": "https", "http_headers": http_headers,
    } for a in audios]
    pick = _pick_stream_for_quality(audios, quality)
    info = {
        "id": bvid or str(vdata.get("aid") or ""), "bvid": bvid, "cid": cid,
        "title": title, "uploader": uploader, "duration": duration,
        "url": pick["url"], "ext": pick["ext"], "filesize": pick["filesize"],
        "filesize_approx": pick["filesize"],
        "http_headers": http_headers, "formats": formats, "_audios": audios,
    }
    with _API_INFO_LOCK:
        if len(_API_INFO_CACHE) > 300:
            for k, _ in sorted(_API_INFO_CACHE.items(), key=lambda kv: kv[1][0])[:60]:
                _API_INFO_CACHE.pop(k, None)
        _API_INFO_CACHE[cache_key] = (time.time(), info)
    return dict(info)


def _pick_stream_for_quality(audios: List[Dict[str, Any]], quality: str) -> Dict[str, Any]:
    """按网页音质档位（0/320K/192K/128K）从 API 音频流里挑最合适的一条。"""
    # 下载/转码优先 m4a（AAC），flac 只在用户选最高音质且无其他 m4a 时优先
    pool = [a for a in audios if a.get("ext") == "m4a"] or list(audios)
    q = str(quality or "0").strip().upper()
    if q == "128K":
        low = [a for a in pool if float(a.get("abr") or 0) <= 145]
        return max(low or pool, key=lambda a: (float(a.get("abr") or 0) if low else -float(a.get("abr") or 0)))
    if q == "192K":
        mid = [a for a in pool if 140 <= float(a.get("abr") or 0) <= 215]
        return max(mid, key=lambda a: float(a.get("abr") or 0)) if mid else max(pool, key=lambda a: float(a.get("abr") or 0))
    # "0"（原画/最高）和 "320K" 都取最高码率流
    return max(pool, key=lambda a: float(a.get("abr") or 0))


def _fast_once(task_id: str, url: str, quality: str,
               options: Dict[str, Any], task_dir: Path,
               profile: str = DEFAULT_PROFILE, sid: str = "") -> Optional[Dict[str, Any]]:
    """
    快车道单次尝试：优先纯 API（view+playurl）秒级拿音频直链（不抓网页，避开 412），
    失败再回退 yt-dlp；音频流交给 fast_download 分片并发拉，再用 ffmpeg 转 MP3。
    """
    if fast_download is None:
        return None

    # 1) 只解析：优先纯 API；失败回退 yt-dlp（去掉后处理器）
    info: Optional[Dict[str, Any]] = None
    api_exc: Optional[BaseException] = None
    try:
        info = _api_parse_info(url, sid=sid, quality=quality)
    except _ApiResolveError as exc:
        api_exc = exc
        logger.info("[任务 %s] 纯 API 解析未成功（%s），尝试 yt-dlp 解析", task_id, exc)
    except Exception as exc:  # noqa: BLE001
        api_exc = exc
        logger.warning("[任务 %s] 纯 API 解析异常（%s），尝试 yt-dlp", task_id, str(exc)[:120])

    if info is None:
        extract_opts = dict(options)
        extract_opts.pop("postprocessors", None)
        extract_opts["logger"] = _YdlLogger(task_id)
        with yt_dlp.YoutubeDL(extract_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    if not info:
        return None
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        info = entries[0] if entries else info

    audio_url = str(info.get("url") or "")
    if not audio_url:
        logger.info("[任务 %s] 没有直链（可能是多格式），退回 yt-dlp", task_id)
        return None
    # 同一音质的其它 CDN 候选地址（下载失败/SSL 抽风时自动切换）
    alt_urls: List[str] = []
    for _a in (info.get("_audios") or []):
        if isinstance(_a, dict) and _a.get("url") == audio_url:
            alt_urls = [u for u in (_a.get("urls") or []) if isinstance(u, str) and u != audio_url]
            break
    size_hint = int(info.get("filesize") or info.get("filesize_approx") or 0)

    ext = str(info.get("ext") or "m4a")
    src = task_dir / f"source.{ext}"
    task_dir.mkdir(parents=True, exist_ok=True)

    # 2) 分片并发下载（内部有全局并发信号量 + 412 冷却 + 断点续传）
    def _progress(done: int, total: int) -> None:
        if total <= 0:
            return
        pct = 8.0 + 72.0 * min(done / total, 1.0)      # 8% ~ 80% 给下载阶段
        _update(
            task_id,
            status="downloading",
            progress=round(pct, 1),
            message=f"分片下载中 {done / 1024 / 1024:.1f}/{total / 1024 / 1024:.1f} MB",
        )

    headers = dict(info.get("http_headers") or {})
    headers.setdefault("Referer", "https://www.bilibili.com/")
    headers.setdefault("Origin", "https://www.bilibili.com")

    logger.info("[任务 %s] 走分片并发下载 | host=%s | 预估=%s",
                task_id, audio_url.split("/")[2] if "//" in audio_url else "?",
                f"{size_hint / 1024 / 1024:.1f}MB" if size_hint else "未知")

    # 按网页上选的档位传参；v1 不支持这些参数，用 hasattr 探测后自动降级
    prof = DOWNLOAD_PROFILES.get(profile) or DOWNLOAD_PROFILES[DEFAULT_PROFILE]
    supports_tiers = hasattr(fast_download, "_DynamicLimiter")

    # 自动档：C -> B -> A 逐级试探 + 降档续传
    #   1) 正式下载前先用几 KB 的并发请求探一枪（probe_concurrency）
    #   2) 下载中途命中 412，也降到下一档接着下（v2 有断点续传，已下的块不重下）
    tiers = prof.get("order") or [profile if profile in DOWNLOAD_PROFILES else DEFAULT_PROFILE]
    last_risk: Optional[BaseException] = None

    for idx, tier in enumerate(tiers):
        tier_prof = DOWNLOAD_PROFILES[tier]
        is_last = idx == len(tiers) - 1

        dl_kwargs: Dict[str, Any] = {}
        if supports_tiers:
            # 多任务同时跑时，把「全局在飞连接数」按 任务数 × 每任务连接数 放大（封顶 64）：
            # 节点同时在处理多个任务时才能真正吃满带宽 / CPU；只有一个任务时仍按档位额度。
            running_now = max(1, int(_QUEUE.snapshot().get("running") or 1))
            global_conc = min(64, max(tier_prof["concurrency"], tier_prof["concurrency"] * running_now))
            dl_kwargs = {
                "concurrency": global_conc,
                "threads": tier_prof["threads"],
                "chunk_size": int(tier_prof["chunk_mb"] * 1024 * 1024),
            }
            if not is_last:                 # 中间档被拦不进全局冷却，交给降档处理
                dl_kwargs["cooldown_on_412"] = False
            logger.info(
                "[任务 %s] 档位=%s | 并发=%s（全局 %s，在跑任务 %s）| 线程=%s | 分片=%.1fMB",
                task_id, tier_prof["label"], tier_prof["concurrency"], global_conc,
                running_now, tier_prof["threads"], tier_prof["chunk_mb"],
            )

        if len(tiers) > 1 and supports_tiers:
            verdict = fast_download.probe_concurrency(
                audio_url, headers, tier_prof["concurrency"], total=size_hint,
            )
            logger.info("[任务 %s] 自动探测 | 档位=%s | 结果=%s",
                        task_id, tier_prof["label"], verdict)
            # ok=放行；risk=被风控；error=连探测请求都超时（节点基本废了）。
            # 后两种都直接降档；只有最后一档才"不管探测结果，硬着头皮试一次"。
            if verdict != "ok" and not is_last:
                last_risk = fast_download.RiskControlError(
                    f"{tier_prof['label']} 探测{verdict}（并发 {tier_prof['concurrency']}）"
                )
                _update(task_id, message=f"{tier_prof['label']} 探测不通过，降档重试…")
                time.sleep(2 * (idx + 1))   # 2s / 4s，别一直砸
                continue
            _update(task_id, message=f"{tier_prof['label']} 下载中…")

        try:
            fast_download.download(audio_url, src, headers=headers,
                                   progress=_progress, **dl_kwargs)
            break
        except (fast_download.RiskControlError,          # type: ignore[union-attr]
                fast_download.StalledError,              # type: ignore[union-attr]
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError) as exc:
            last_risk = exc
            # 若还有备用 CDN 直链，先换地址在当前档位重试一次（比直接降并发档更快）
            if alt_urls and not isinstance(exc, fast_download.RiskControlError):  # type: ignore[union-attr]
                audio_url = alt_urls.pop(0)
                logger.info("[任务 %s] 切换备用 CDN 直链重试：%s", task_id, audio_url.split("/")[2])
                _update(task_id, message="当前 CDN 节点异常，切换备用线路…")
                try:
                    fast_download.download(audio_url, src, headers=headers,
                                           progress=_progress, **dl_kwargs)
                    break
                except Exception as exc2:  # noqa: BLE001
                    last_risk = exc2
            if is_last or len(tiers) == 1:
                raise last_risk
            # 命中风控、坏节点、连不上——都当成"这档不行"，降一档再来。
            # v2 有断点续传，已下完的块不会重下。
            logger.warning("[任务 %s] %s 不可用（%s），降档重试",
                           task_id, tier_prof["label"], type(exc).__name__)
            _update(task_id, message=f"{tier_prof['label']} 不可用，降档重试…")
            time.sleep(3 * (idx + 1))
    else:
        raise last_risk or RuntimeError("自动降档全部失败")

    # 3) ffmpeg 转 MP3（和 yt-dlp 的 FFmpegExtractAudio 等价）
    ffmpeg_path = check_env.get_ffmpeg_location() or "ffmpeg"
    target_q = _yt_dlp_quality(quality)
    out = task_dir / "converted.mp3"
    cmd = [ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(src), "-vn", "-codec:a", "libmp3lame"]
    # 注意：320K/192K/128K 是固定码率，必须用 -b:a；只有 0~10 才是 VBR 的 -q:a。
    # （之前把 "320" 当成 VBR 传给 -q:a，ffmpeg 会按 qscale 处理，产出只有 0.88MB 的低质量文件）
    if quality.strip().upper().endswith("K"):
        cmd += ["-b:a", f"{target_q}k"]
    else:
        cmd += ["-q:a", str(target_q)]
    cmd.append(str(out))

    _update(task_id, status="converting", progress=85.0, message="正在用 FFmpeg 转码为 MP3…")
    logger.info("[任务 %s] ffmpeg 转码 | %s", task_id, " ".join(cmd[1:]))
    result = subprocess.run(cmd, capture_output=True, timeout=900)
    if result.returncode != 0 or not out.exists():
        logger.warning("[任务 %s] ffmpeg 失败：%s", task_id, result.stderr.decode("utf-8", "ignore")[:300])
        raise RuntimeError("FFmpeg 转码失败")

    try:
        src.unlink(missing_ok=True)
    except OSError:
        pass

    logger.info("[任务 %s] 分片下载+转码完成 | 大小=%.2fMB", task_id, out.stat().st_size / 1024 / 1024)
    return info


def _try_fast_download(task_id: str, url: str, quality: str,
                       options: Dict[str, Any], task_dir: Path,
                       profile: str = DEFAULT_PROFILE, sid: str = "") -> Optional[Dict[str, Any]]:
    """
    快车道入口：最多换 2 次节点。

    B 站每次 playurl 会给出不同 CDN 节点，质量参差不齐（实测 1.5MB/s ~ 7KB/s）。
    所以遇到"慢节点熔断"或读超时，就重新解析一次拿新地址再试，
    两次都不行再退回 yt-dlp 老路径（老路径也会自己重试）。
    """
    last_exc: Optional[BaseException] = None
    for attempt in range(2):
        try:
            return _fast_once(task_id, url, quality, options, task_dir, profile, sid=sid)
        except fast_download.RiskControlError:      # type: ignore[union-attr]
            raise                                    # 风控必须直接失败，不能换节点硬刚
        except (fast_download.StalledError, requests.exceptions.Timeout,
                requests.exceptions.ConnectionError) as exc:  # type: ignore[union-attr]
            last_exc = exc
            logger.warning(
                "[任务 %s] 第 %d 次分片下载遇到坏节点：%s", task_id, attempt + 1, exc,
            )
            # 清掉半成品，避免下次误判成"已下完"
            for stale in task_dir.glob("source.*"):
                try:
                    stale.unlink()
                except OSError:
                    pass
            for stale in task_dir.glob("*.part*"):
                try:
                    stale.unlink()
                except OSError:
                    pass
    raise last_exc or RuntimeError("分片下载失败")


def _cookie_header_from_netscape(path: Optional[str]) -> str:
    """把 yt-dlp 用的 Netscape cookies.txt 拼成 HTTP Cookie 头（给 ffmpeg 远程请求用）。"""
    if not path:
        return ""
    try:
        if not os.path.isfile(path):
            return ""
        jar: Dict[str, str] = {}
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line.startswith("#") or not line.strip():
                    continue
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) < 7:
                    continue
                domain, name, value = parts[0].lower(), parts[5].strip(), parts[6].strip()
                if name and value and ("bilibili" in domain):
                    jar[name] = value
        return "; ".join(f"{k}={v}" for k, v in jar.items())
    except OSError:
        return ""


def _cookie_header_from_dict(cookies: Any) -> str:
    if not isinstance(cookies, dict):
        return ""
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)


def _ffmpeg_headers(ydl_headers: Dict[str, str], cookie_header: str = "") -> Tuple[str, str]:
    """把 yt-dlp 的 http_headers 转成 ffmpeg -headers 文本 + 单独 UA。"""
    out: Dict[str, str] = {}
    ua = BROWSER_UA
    for k, v in (ydl_headers or {}).items():
        if not v:
            continue
        kl = str(k).lower()
        if kl in ("cookie", "host", "content-length", "accept-encoding"):
            continue
        if kl == "user-agent":
            ua = str(v)
            continue
        out[str(k)] = str(v)
    out.setdefault("Referer", "https://www.bilibili.com/")
    out.setdefault("Origin", "https://www.bilibili.com")
    if cookie_header:
        out["Cookie"] = cookie_header
    blob = "".join(f"{k}: {v}\r\n" for k, v in out.items())
    return blob, ua


def _ffmpeg_quality_flags(quality: str) -> List[str]:
    """MP3 音质参数：0~10 用 VBR(-q:a)，xxK 用固定码率(-b:a)。"""
    target_q = _yt_dlp_quality(quality)
    if str(quality).strip().upper().endswith("K"):
        return ["-b:a", f"{target_q}k"]
    return ["-q:a", str(target_q)]


def _ffmpeg_cut_segment(task_id: str, ffmpeg_path: str, src: str,
                        headers_blob: str, user_agent: str,
                        start: float, duration: float, quality: str,
                        out_path: Path, timeout_sec: int = 900) -> Tuple[bool, str]:
    """
    用 ffmpeg 从音频源直接裁剪出 [start, start+duration) 并转成 MP3。
    对 B 站 DASH 远端地址 ffmpeg 会自动发 Range 请求只拉取目标时间附近的数据。
    """
    cmd: List[str] = [ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error"]
    if user_agent:
        cmd += ["-user_agent", user_agent]
    if headers_blob:
        cmd += ["-headers", headers_blob]
    cmd += ["-ss", f"{max(0.0, float(start)):.3f}", "-t", f"{max(0.2, float(duration)):.3f}",
            "-i", str(src), "-vn", "-codec:a", "libmp3lame"]
    cmd += _ffmpeg_quality_flags(quality)
    cmd += ["-progress", "pipe:1", "-nostats", str(out_path)]

    try:
        out_path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="ignore",
        )
    except OSError as exc:
        return False, f"无法启动 ffmpeg：{exc}"

    started = time.time()
    tail: List[str] = []
    last_pct = -1.0
    killed = False
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if line:
                tail.append(line)
                if len(tail) > 24:
                    tail = tail[-24:]
            m = re.match(r"out_time=(\d+):(\d+):([\d.]+)", line)
            if m and duration > 0:
                secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                pct = max(0.0, min(100.0, secs / duration * 100.0))
                if pct - last_pct >= 1.0 or pct >= 99.5:
                    last_pct = pct
                    _update(
                        task_id,
                        status="downloading",
                        progress=round(8.0 + pct * 0.72, 1),
                        message=f"正在按时间段拉取并转换 {pct:.0f}%（{_fmt_clock(start)} - {_fmt_clock(start + duration)}）…",
                    )
            if time.time() - started > timeout_sec:
                killed = True
                proc.kill()
                break
        rc = proc.wait(timeout=20)
    except Exception as exc:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        return False, f"ffmpeg 执行异常：{exc}"
    if killed:
        return False, "ffmpeg 超时"
    if rc != 0:
        err = " | ".join(tail[-4:]) or f"ffmpeg 返回 {rc}"
        return False, err
    if not out_path.is_file() or out_path.stat().st_size < 1024:
        return False, "ffmpeg 输出为空"
    return True, ""


def _extract_info_only(task_id: str, url: str, options: Dict[str, Any],
                       sid: str = "", quality: str = "0") -> Dict[str, Any]:
    """只解析元信息，不下载；优先纯 API（绕开网页 412），失败回退 yt-dlp。"""
    try:
        return _api_parse_info(url, sid=sid, quality=quality)
    except Exception as exc:  # noqa: BLE001
        logger.info("[任务 %s] 分段纯 API 解析未成功（%s），回退 yt-dlp", task_id, str(exc)[:100])
    opts = dict(options)
    opts.pop("postprocessors", None)
    opts["logger"] = _YdlLogger(task_id)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise RuntimeError("解析不到视频信息")
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        info = entries[0] if entries else info
    return info


def _download_segment_job(task_id: str, url: str, quality: str,
                          options: Dict[str, Any], task_dir: Path,
                          profile: str = DEFAULT_PROFILE, sid: str = "",
                          seg_start: float = 0.0, seg_end: float = 1.0) -> None:
    """
    分段下载任务：只处理 [seg_start, seg_end] 时间段，输出独立 MP3 文件。

    优先让 ffmpeg 直接对 B 站音频直链做按时间段读取（只请求需要的 Range 字节）；
    失败时回退为完整下载后裁剪，保证可用性。
    """
    ffmpeg_path = check_env.get_ffmpeg_location() or "ffmpeg"
    seg_dur = max(0.2, float(seg_end) - float(seg_start))
    label = f"{_fmt_clock(seg_start)} - {_fmt_clock(seg_end)}"
    started = time.time()
    _update(task_id, status="parsing", progress=2.0, seg_label=label,
            message=f"正在解析视频信息（分段 {label}）…")

    remain = _risk_remain()
    if remain > 0:
        _update(task_id, status="error", progress=0.0, error_type="risk",
                error=f"B 站风控冷却中（约 {remain // 60} 分 {remain % 60} 秒后解除），请稍后再试。",
                message="风控冷却中")
        return

    try:
        info = _extract_info_only(task_id, url, options, sid=sid, quality=quality)
        uploader = str(info.get("uploader") or info.get("channel") or info.get("creator") or "").strip()
        title = str(info.get("title") or "").strip()
        duration = int(info.get("duration") or 0)
        _update(task_id, title=title, uploader=uploader, duration=duration)
        audio_url = str(info.get("url") or "")
        if not audio_url:
            raise RuntimeError("没有拿到音频直链（可能是特殊格式）")
        headers = dict(info.get("http_headers") or {})
        cookie_hdr = _cookie_header_from_dict(_session_cookies(sid))
        if not cookie_hdr:
            cookie_hdr = _cookie_header_from_netscape(ensure_runtime_cookie_file(sid))
        blob, ua = _ffmpeg_headers(headers, cookie_hdr)
        task_dir.mkdir(parents=True, exist_ok=True)
        out = task_dir / "converted.mp3"

        logger.info("[任务 %s] 分段任务 | 区间=%s | 时长=%.1fs | 音质=%s", task_id, label, seg_dur, _quality_label(quality))
        _update(task_id, status="downloading", progress=6.0,
                message=f"正在按时间段拉取 {label} 并转为 MP3…")
        ok, err = _ffmpeg_cut_segment(
            task_id, ffmpeg_path, audio_url, blob, ua, seg_start, seg_dur, quality,
            out, timeout_sec=max(300, int(seg_dur * 4 + 180)),
        )
        used_remote = ok

        if not ok:
            logger.warning("[任务 %s] 远程分段失败（%s），回退为完整下载后裁剪", task_id, err[:200])
            _update(task_id, message="远程分段失败，回退完整下载后裁剪…")
            try:
                out.unlink(missing_ok=True)
            except OSError:
                pass
            full_mp3: Optional[Path] = None
            # 回退 1：快车道完整下载 + 转码
            if fast_download is not None:
                try:
                    fi = _try_fast_download(task_id, url, quality, options, task_dir, profile, sid=sid)
                    if fi:
                        info = fi
                    cand = task_dir / "converted.mp3"
                    if cand.is_file() and cand.stat().st_size > 1024:
                        full_mp3 = cand
                except Exception as exc:  # noqa: BLE001
                    risk_cls = getattr(fast_download, "RiskControlError", ())
                    if risk_cls and isinstance(exc, risk_cls):
                        raise
                    logger.warning("[任务 %s] 分段回退快车道失败：%s", task_id, exc)
            # 回退 2：yt-dlp 老路径完整下载
            if full_mp3 is None:
                with yt_dlp.YoutubeDL(options) as ydl:
                    info2 = ydl.extract_info(url, download=True)
                if info2:
                    if info2.get("_type") == "playlist":
                        entries = [e for e in (info2.get("entries") or []) if e]
                        info2 = entries[0] if entries else info2
                    info = info2
                mp3s = sorted(
                    (p for p in task_dir.glob("*.mp3") if p.name != "segment_out.mp3"),
                    key=lambda p: p.stat().st_mtime, reverse=True,
                )
                if not mp3s:
                    raise RuntimeError("完整下载后没有找到 MP3，无法裁剪分段")
                full_mp3 = mp3s[0]
            # 本地裁剪完整 MP3
            seg_out = task_dir / "segment_out.mp3"
            _update(task_id, status="converting", progress=78.0,
                    message=f"完整音频已下载，正在裁剪分段 {label}…")
            ok2, err2 = _ffmpeg_cut_segment(
                task_id, ffmpeg_path, str(full_mp3), "", "", seg_start, seg_dur, quality,
                seg_out, timeout_sec=600,
            )
            if not ok2:
                raise RuntimeError(f"裁剪分段失败：{err2}")
            try:
                out.unlink(missing_ok=True)
                os.replace(seg_out, out)
            except OSError as exc:
                raise RuntimeError(f"保存分段文件失败：{exc}")
            for p in list(task_dir.glob("*.mp3")):
                if p != out:
                    try:
                        p.unlink()
                    except OSError:
                        pass
            for p in list(task_dir.glob("source.*")):
                try:
                    p.unlink()
                except OSError:
                    pass

        final_name = _build_final_filename(uploader, title, task_id, seg_start, seg_end)
        target = task_dir / final_name
        if out.name != final_name:
            try:
                if target.exists():
                    target.unlink(missing_ok=True)
                os.replace(out, target)
            except OSError as exc:
                logger.warning("[任务 %s] 分段重命名失败(%s)，沿用原名 %s", task_id, exc, out.name)
                final_name = out.name
                target = out
        size_mb = target.stat().st_size / 1024 / 1024
        qlabel = _quality_label(quality)
        _update(
            task_id,
            status="done", progress=100.0,
            filename=final_name, file_path=target,
            message=f"分段 {label} 完成（{qlabel}），共 {size_mb:.1f} MB → {final_name}",
        )
        logger.info(
            "[任务 %s] 分段完成 | 区间=%s | 方式=%s | 耗时=%.1fs | 大小=%.2fMB | 文件=%s",
            task_id, label, "远程按段拉取" if used_remote else "完整下载后裁剪",
            time.time() - started, size_mb, final_name,
        )
    except yt_dlp.utils.DownloadError as exc:
        error_type, friendly = _classify_error(str(exc))
        if error_type == "risk":
            wait = _enter_risk_cooldown()
            friendly += f"（已自动暂停后续任务 {wait // 60} 分钟，避免把限制拖长）"
        logger.error("[任务 %s] 分段解析/下载失败 | %s", task_id, str(exc)[:300])
        _update(task_id, status="error", error_type=error_type, error=friendly, message="处理失败")
    except Exception as exc:  # noqa: BLE001
        if fast_download is not None and isinstance(exc, getattr(fast_download, "RiskControlError", ())):
            wait = _enter_risk_cooldown()
            logger.warning("[任务 %s] 分段任务命中风控：%s（冷却 %s 秒）", task_id, exc, wait)
            _update(task_id, status="error", progress=0.0, error_type="risk",
                    error=f"{exc}（已自动暂停后续任务 {wait // 60} 分钟）", message="风控冷却中")
            return
        logger.exception("[任务 %s] 分段任务异常", task_id)
        _update(task_id, status="error", error_type="unknown", error=f"分段处理失败：{exc}", message="处理失败")


def _download_job(task_id: str, url: str, quality: str,
                  profile: str = DEFAULT_PROFILE, sid: str = "",
                  seg_start: Optional[float] = None,
                  seg_end: Optional[float] = None) -> None:
    """
    阻塞式任务体：解析 -> 下载音频 -> FFmpeg 按指定音质转 MP3 -> 自动重命名。
    由 asyncio.to_thread 放到线程里执行，不阻塞事件循环。

    sid：发起任务的浏览器会话，决定用哪一份登录 Cookie（空 = 匿名下载）。
    seg_start/seg_end：分段下载时只处理该时间段，生成单独文件。
    """
    ffmpeg_path = check_env.get_ffmpeg_location()
    options = _build_ydl_options(task_id, ffmpeg_path, quality, sid)
    task_dir = DOWNLOAD_DIR / task_id
    if seg_start is not None and seg_end is not None:
        _download_segment_job(task_id, url, quality, options, task_dir, profile, sid,
                              float(seg_start), float(seg_end))
        return
    started = time.time()

    def took() -> float:
        return time.time() - started

    # yt-dlp 自己的输出也转发到标准日志（带任务前缀）
    options["logger"] = _YdlLogger(task_id)

    _log_ydl_command(url, options["outtmpl"], quality, ffmpeg_path)
    logger.info("-" * 72)
    logger.info(
        "[任务 %s] 开始 | 音质=%s | 档位=%s | ffmpeg=%s",
        task_id, _quality_label(quality),
        DOWNLOAD_PROFILES.get(profile, {}).get("label", profile),
        ffmpeg_path or "(未找到)",
    )
    logger.info("[任务 %s] 链接 | %s", task_id, url)
    _update(task_id, status="parsing", progress=2.0, message="正在解析视频信息…")

    # 风控冷却期内直接失败，不要继续请求 B 站（越试封得越久）
    remain = _risk_remain()
    if remain > 0:
        logger.warning("[任务 %s] 跳过：风控冷却中，剩余 %s 秒", task_id, remain)
        _update(
            task_id,
            status="error",
            progress=0.0,
            error_type="risk",
            error=(
                f"B 站风控冷却中（约 {remain // 60} 分 {remain % 60} 秒后解除）。"
                "刚触发过 412，继续请求只会延长限制，请稍后再试。"
            ),
            message="风控冷却中",
        )
        return

    # 快车道：分片并发下载（BILI_FAST_DOWNLOAD=0 可关闭）
    # 任何异常都退回 yt-dlp 老路径，保证可用性；只有 412 直接失败（避免继续打 B 站）。
    fast_info: Optional[Dict[str, Any]] = None
    if os.environ.get("BILI_FAST_DOWNLOAD", "1") == "1" and fast_download is not None:
        try:
            fast_info = _try_fast_download(task_id, url, quality, options, task_dir, profile, sid=sid)
        except fast_download.RiskControlError as exc:
            wait = _enter_risk_cooldown()
            logger.warning("[任务 %s] 分片下载命中风控：%s（冷却 %s 秒）", task_id, exc, wait)
            _update(
                task_id,
                status="error",
                progress=0.0,
                error_type="risk",
                error=f"{exc}（已自动暂停后续任务 {wait // 60} 分钟）",
                message="风控冷却中",
            )
            return
        except Exception as exc:  # noqa: BLE001 —— 快车道不可用就退回老路
            logger.warning("[任务 %s] 分片下载不可用，退回 yt-dlp 单连接：%s", task_id, exc)
            fast_info = None

    try:
        if fast_info is not None:
            info = fast_info
        else:
            with yt_dlp.YoutubeDL(options) as ydl:
                # extract_info 先拿元信息（标题等），download=True 表示直接下载
                info = ydl.extract_info(url, download=True)

        # 处理播放列表/合集的情况：取第一个条目
        if info and info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            info = entries[0] if entries else info

        info = info or {}
        # UP 主字段常见有三种，按优先级取第一个非空值；取不到就降级为空串
        uploader = str(
            info.get("uploader")
            or info.get("channel")
            or info.get("creator")
            or ""
        ).strip()
        title = str(info.get("title") or "").strip()
        _update(task_id, title=title, uploader=uploader)

        logger.info(
            "[任务 %s] %s | 耗时=%.1fs | 标题=%s | UP主=%s | 时长=%ss | 格式数=%s",
            task_id,
            "分片下载完成（已解析元信息）" if fast_info is not None else "yt-dlp 完成",
            took(), title, uploader or "(空)",
            info.get("duration") or "?", len(info.get("formats") or []),
        )
    except yt_dlp.utils.DownloadError as exc:
        # ★ 排查关键：把原始 URL、音质、完整错误栈都打到日志，
        #   DownloadError.exc_info 里存的是真正引发失败的内部异常（HTTPError 等）。
        ei = getattr(exc, "exc_info", None)
        logger.error(
            "[任务 %s] yt-dlp DownloadError | 耗时=%.1fs | url=%s | quality=%s | msg=%s",
            task_id, took(), url, quality, exc,
        )
        if ei and ei[2]:
            logger.error(
                "[任务 %s] 原始异常栈：\n%s",
                task_id,
                "".join(traceback.format_exception(ei[0], ei[1], ei[2])),
            )
        # 分类映射：404 -> version、412 -> risk、登录态 -> login ……
        error_type, friendly = _classify_error(str(exc))
        if error_type == "risk":
            wait = _enter_risk_cooldown()
            friendly += f"（已自动暂停后续任务 {wait // 60} 分钟，避免把限制拖长）"
            logger.warning("[任务 %s] 命中风控，进入 %s 秒冷却", task_id, wait)
        _update(
            task_id,
            status="error",
            error_type=error_type,
            error=friendly,
            message="处理失败",
        )
        logger.error("[任务 %s] 失败分类=%s | 提示=%s", task_id, error_type, friendly)
        return
    except Exception as exc:  # noqa: BLE001 —— 兜底，避免线程静默崩溃
        logger.exception("[任务 %s] 未预期异常 | 耗时=%.1fs", task_id, took())
        _update(
            task_id,
            status="error",
            error_type="unknown",
            error=f"未预期的错误：{exc}",
            message="处理失败",
        )
        return

    # 转码后的 MP3 在 downloads/<task_id>/ 里，按任务隔离，不会串文件
    mp3_files = sorted(
        (p for p in task_dir.glob("*.mp3")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not mp3_files:
        logger.error(
            "[任务 %s] 未找到转码产物 | 目录=%s | 内容=%s",
            task_id, task_dir, [p.name for p in task_dir.glob("*")],
        )
        _update(
            task_id,
            status="error",
            error_type="ffmpeg",
            error="转换后的 MP3 文件未找到，可能是 FFmpeg 转码失败，请查看控制台日志。",
            message="处理失败",
        )
        return
    produced = mp3_files[0]
    logger.info("[任务 %s] 转码产物 | 耗时=%.1fs | %s | %.2f MB",
                task_id, took(), produced.name, produced.stat().st_size / 1024 / 1024)

    # ★ 自动重命名的最后一步：统一清洗成 【UP主】标题.mp3
    #   outtmpl 已经按这个格式生成，这里再兜底处理"UP主缺失导致 【】标题"
    #   以及标题过长 / 含非法字符的情况，保证最终交付名一定干净。
    final_name = _build_final_filename(uploader, title, task_id)
    target = task_dir / final_name
    if produced.name != final_name:
        if target.exists():
            target.unlink(missing_ok=True)
        try:
            produced.rename(target)
            logger.info("[任务 %s] 重命名 | %s -> %s", task_id, produced.name, final_name)
        except OSError as exc:
            # 极端情况下重命名失败也别丢任务，退回 yt-dlp 生成的文件名
            logger.warning("[任务 %s] 重命名失败(%s)，沿用原名 %s", task_id, exc, produced.name)
            final_name = produced.name
            target = produced

    size_mb = target.stat().st_size / 1024 / 1024
    label = _quality_label(quality)
    _update(
        task_id,
        status="done",
        progress=100.0,
        filename=final_name,
        file_path=target,
        message=f"转换完成（{label}），共 {size_mb:.1f} MB → {final_name}",
    )
    logger.info(
        "[任务 %s] 完成 | 总耗时=%.1fs | 音质=%s | 大小=%.2fMB | 文件=%s",
        task_id, took(), label, size_mb, final_name,
    )
    logger.info("-" * 72)



async def _process(task_id: str, url: str, quality: str,
                   profile: str = DEFAULT_PROFILE, sid: str = "",
                   seg_start: Optional[float] = None,
                   seg_end: Optional[float] = None) -> None:
    """兼容旧调用：交给排队系统提交（真正的执行在 TaskQueue._run 里）。"""
    _QUEUE.submit(task_id, url, quality, profile, sid, seg_start, seg_end)


# --------------------------------------------------------------------------- #
# FastAPI 应用
# --------------------------------------------------------------------------- #
# 任务僵死阈值：B 站 PCDN 节点偶尔会"连上了但一个字节都不发"，
# 某些情况下 TCP 读超时也救不回来（线程卡在底层 socket 上）。
# 超过这个时间没有任何进度变化，就直接判失败，让用户能重试，而不是一直转圈。
TASK_STALL_SEC = int(os.environ.get("BILI_TASK_STALL_SEC", "240"))
_ACTIVE_STATUS = {"parsing", "downloading", "converting"}   # queued（排队）不算僵死，由队列管理


def _task_stall_watchdog() -> None:
    """后台巡检：把长时间没进展的任务标记为失败，顺带淘汰旧任务。"""
    while True:
        time.sleep(30)
        try:
            now = time.time()
            stuck = []
            with _TASKS_LOCK:
                for task in TASKS.values():
                    if task.status in _ACTIVE_STATUS and now - task.updated_at > TASK_STALL_SEC:
                        stuck.append((task.task_id, task.status, now - task.updated_at))
                        task.status = "error"
                        task.error_type = "network"
                        task.error = (
                            "任务超过 %d 分钟没有进展，已自动中止。"
                            "常见原因是 B 站分配的 CDN 节点失效（连接建立但不下发数据）。"
                            "点这一行的「重新提取」再试一次通常会换到正常节点。"
                            % (TASK_STALL_SEC // 60)
                        )
                        task.message = "任务卡住，已中止"
                        task.updated_at = now
            for task_id, status, idle in stuck:
                logger.warning(
                    "[任务 %s] 僵死中止 | 原状态=%s | 静默=%.0fs", task_id, status, idle
                )
                threading.Thread(
                    target=_task_finished_safe, args=(task_id,), daemon=True, name="task-finish"
                ).start()
            _auto_seal_pending_batches()
            _prune_tasks()
        except Exception:  # noqa: BLE001
            logger.exception("僵死巡检线程异常")


def _ytdlp_meta() -> Tuple[str, str]:
    """
    不 import yt_dlp 就拿到版本号和安装路径（启动打印 / 自检用）。

    之前启动时直接 import yt_dlp 只为打印这两行，白白多花 1~3 秒；
    现在优先读发行包元数据（毫秒级），实在拿不到才退回真正导入。
    """
    spec = importlib.util.find_spec("yt_dlp")
    path = str(getattr(spec, "origin", "") or "yt_dlp")
    try:
        version = importlib.metadata.version("yt-dlp")
    except importlib.metadata.PackageNotFoundError:
        try:
            version = str(yt_dlp.version.__version__)
        except Exception:  # noqa: BLE001
            version = "未知"
    return version, path


def _warm_api_session() -> None:
    """
    启动后在后台预热 B 站 API 会话：恢复/申请 buvid3，并提前建好到 api.bilibili.com 的连接。

    只发一个最轻量的 spi 请求（不碰视频信息接口，不会触发风控），但会把
    DNS + TCP + TLS 握手提前做完 —— 实测首单解析时第一个请求能省 1~8 秒。
    """
    try:
        h = _api_headers()
    except Exception:  # noqa: BLE001
        h = {}
    try:
        _api_session().get("https://api.bilibili.com/x/frontend/finger/spi",
                           headers=h or None, timeout=8)
    except Exception:  # noqa: BLE001
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动时做一次环境体检，缺 FFmpeg 就直接退出，避免跑到一半才失败。"""
    print()
    # ★ 第二步排查：启动时把 yt-dlp 版本和路径打出来，确认进程加载的是不是升级后的新版本
    if importlib.util.find_spec("yt_dlp") is None:
        print("[启动失败] 缺少 Python 依赖：yt_dlp")
        print("请先在当前目录执行：pip install -r requirements.txt")
        sys.exit(1)
    _ydl_ver, _ydl_path = _ytdlp_meta()
    print(f"[环境] yt-dlp 版本：{_ydl_ver}")
    print(f"[环境] yt-dlp 路径：{_ydl_path}")
    if importlib.util.find_spec("youtube_dl") is not None:
        print("[环境] 警告：检测到旧包 youtube_dl，可能与 yt-dlp 冲突，建议 pip uninstall youtube_dl")

    if not check_env.check_environment(verbose=True):
        print("[启动失败] 缺少 FFmpeg，服务已终止。请按上面的提示安装后重新运行 start.bat\n")
        sys.exit(1)
    # 清理旧文件是纯磁盘 IO（可能扫很多任务目录），丢到后台线程，不阻塞启动
    threading.Thread(target=_cleanup_old_files, daemon=True, name="startup-cleanup").start()
    # 旧版把登录 Cookie 存在全局文件里，任何访问者都会共用；启动时彻底清掉，
    # 之后登录态一律按浏览器会话（cookies/sessions/<sid>.json）隔离。
    try:
        if RUNTIME_COOKIE_FILE.exists():
            RUNTIME_COOKIE_FILE.unlink()
            print("[安全] 已删除旧的全局 cookies.txt，登录态改为按浏览器会话隔离")
    except OSError as exc:
        print(f"[安全] 删除旧全局 cookies.txt 失败：{exc}")
    # 僵死任务巡检（守护线程，随进程退出）
    threading.Thread(target=_task_stall_watchdog, daemon=True, name="stall-watchdog").start()
    # 后台预热 B 站 API 会话：恢复/申请 buvid3 并提前建好 TLS 连接（失败不影响启动）
    threading.Thread(target=_warm_api_session, daemon=True, name="api-warmup").start()

    # 后台：记住事件循环（热更新并发阈值用）、应用节点参数、启动节点心跳上报
    global _MAIN_LOOP
    _MAIN_LOOP = asyncio.get_running_loop()
    if admin_store is not None:
        _apply_node_params(admin_store.node_params())
    _start_node_agent()
    if not _is_primary_node():
        # 旧版节点包的工作节点会加入公网隧道，导致请求被分到没有邮件配置/任务状态
        # 的工作节点（验证码发不出、任务随机 404）。启动器更新后做一次自动迁移。
        threading.Thread(
            target=_worker_retire_local_tunnel_guard, daemon=True, name="worker-tunnel-off"
        ).start()

    host = os.environ.get("HOST", "127.0.0.1")
    port = os.environ.get("PORT", "8000")
    print(f"[启动成功] 临时文件目录：{DOWNLOAD_DIR}")
    print(f"[启动成功] 请在浏览器打开 http://{host}:{port}\n")
    yield


app = FastAPI(title="B 站音频提取器", version="1.0.0", lifespan=lifespan)

# --------------------------------------------------------------------------- #
# CORS：前端部署到 Cloudflare Pages（pages.example.com）后属于跨域调用，
# 必须显式放行，否则浏览器会拦掉 fetch。
#   * 默认 "*"（只适合本地/自用；公网暴露时建议用环境变量收紧）
#   * 生产可设置：set BILI_ALLOWED_ORIGINS=https://pages.example.com
#   * expose_headers 必须包含 Content-Disposition，否则前端读不到中文文件名
# --------------------------------------------------------------------------- #
_origins_env = os.environ.get("BILI_ALLOWED_ORIGINS", "*")
ALLOWED_ORIGINS = [o.strip() for o in _origins_env.split(",") if o.strip()] or ["*"]

# gzip：个人中心列表是纯 JSON（20 条约 8~14KB），压缩后 2~3KB，
# 手机弱网上首屏能快 100~200ms。必须加在 CORS 之前（内层），
# 保证 CORS 仍是最外层、跨域头不会被丢掉。
# compresslevel 从默认 9 降到 6：JSON 压缩率几乎一样（差 <2%），
# 但 CPU 开销降到三分之一左右，节点机在跑下载时不会被压缩抢走 CPU。
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "Content-Disposition",
        # 音乐解锁后端兜底 /api/unlock 的返回头（前端要读）
        "X-Unlock-Ext", "X-Unlock-Mime", "X-Unlock-Backend",
    ],
    # 预检缓存从默认 600 秒拉到 1 天：POST /api/extract 这类必须预检的请求
    # （JSON 请求体）整个会话只付一次预检往返。
    max_age=86400,
)


# --------------------------------------------------------------------------- #
# 访问日志降噪
#
# 看护进程 + 节点心跳 + 页面心跳每秒都在打 /api/health，再加上跨域 OPTIONS 预检，
# 一天能刷出几十兆日志（实测已 7.5MB），纯写盘开销、排查问题时还把有用信息淹掉。
# 这里把这两类行直接丢掉，其余请求照常记录。
# --------------------------------------------------------------------------- #
class _AccessLogFilter(logging.Filter):
    # 高频轮询（每 0.8~1 秒一次）不写访问日志：一天几万行，纯写盘开销
    _DROP = re.compile(
        r'"(?:OPTIONS|GET) /api/(?:health|site/config|verify/need|tasks?\b|task/[0-9a-f]+)'
    )

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            return not self._DROP.search(record.getMessage())
        except Exception:  # noqa: BLE001 —— 拿不到消息就照常放行，不能影响主流程
            return True


for _log_name in ("uvicorn.access",):
    _target = logging.getLogger(_log_name)
    if not any(isinstance(f, _AccessLogFilter) for f in _target.filters):
        _target.addFilter(_AccessLogFilter())


class AdminLoginRequest(BaseModel):
    password: str = PydanticField(..., description="管理员密码", max_length=200)


class ExtractRequest(BaseModel):
    url: str = PydanticField(..., description="B 站视频链接或 BV 号", max_length=500)
    # 兼容旧前端：不传 quality 时默认 0（最高音质）
    quality: Union[str, int] = PydanticField(
        default=_DEFAULT_QUALITY,
        description="音质：0-10（VBR）或 320K / 192K / 128K（固定码率）",
    )
    # 下载档位：a=2连接 / b=4连接 / c=6连接；不传默认 b
    profile: str = PydanticField(
        default=DEFAULT_PROFILE,
        description="下载档位：a（保守）/ b（平衡，默认）/ c（激进）",
    )
    # 完成后的下载链接要不要发到已绑定邮箱
    notify_email: bool = PydanticField(
        default=False,
        description="转换完成后把下载链接发到当前会话绑定的邮箱",
    )
    # 人机验证通过后签发的令牌（每个批次需要一次验证）
    verify_token: str = PydanticField(default="", max_length=600, description="人机验证令牌")
    # 分段下载：开始秒 / 结束秒；都不传 = 完整视频
    segment_start: Optional[float] = PydanticField(default=None, description="分段开始（秒）")
    segment_end: Optional[float] = PydanticField(default=None, description="分段结束（秒）")
    # 同一批提交（多链接 / 多分段）共用一个 batch_id：整批结束只发一封合并邮件
    batch_id: str = PydanticField(default="", max_length=64, description="同批提交的分组 id")
    batch_total: int = PydanticField(default=0, ge=0, le=MAX_BATCH_URLS, description="该批任务总数")


def _normalize_url(raw: str) -> str:
    """把用户输入规整成合法 URL，并做站点白名单校验。"""
    url = (raw or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="请输入 B 站视频链接")

    # 支持直接粘贴 BV 号 / av 号
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", url):
        url = f"https://www.bilibili.com/video/{url}"
    elif re.fullmatch(r"av\d+", url, flags=re.IGNORECASE):
        url = f"https://www.bilibili.com/video/{url}"
    elif not re.match(r"^https?://", url, flags=re.IGNORECASE):
        url = "https://" + url

    host = (urlparse(url).hostname or "").lower()
    if not any(host.endswith(keyword) for keyword in ALLOWED_HOST_KEYWORDS):
        raise HTTPException(
            status_code=400,
            detail="目前只支持 B 站链接（bilibili.com / b23.tv），请检查后重试。",
        )
    return url


# 首页静态缓存：index.html 约 250KB，每次请求现读盘 + 现压 gzip（实测 ~90ms）。
# 缓存「原文件 + gzip 字节 + ETag」，文件没改（mtime/size 不变）就直接复用；
# 浏览器带 If-None-Match 再访问时只回 304，页面二次打开几乎零等待。
_INDEX_CACHE: Dict[str, Any] = {"stamp": None, "etag": "", "raw": b"", "gzip": b""}
_INDEX_CACHE_LOCK = threading.Lock()


def _get_index_payload() -> Optional[Dict[str, Any]]:
    try:
        st = INDEX_FILE.stat()
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    if _INDEX_CACHE["stamp"] == stamp:
        return _INDEX_CACHE
    with _INDEX_CACHE_LOCK:
        if _INDEX_CACHE["stamp"] == stamp:
            return _INDEX_CACHE
        try:
            raw = INDEX_FILE.read_bytes()
        except OSError:
            return None
        etag = '"' + hashlib.md5(raw).hexdigest() + '"'
        # 压缩只做一次（level 9 体积最小，实测 255KB -> ~70KB）
        gz = gzip.compress(raw, compresslevel=9)
        _INDEX_CACHE.update({
            "stamp": (st.st_mtime_ns, len(raw)),
            "etag": etag,
            "raw": raw,
            "gzip": gz,
        })
        return _INDEX_CACHE


@app.get("/", include_in_schema=False)
async def index(request: Request):
    """返回前端页面（内存缓存 + gzip 预压缩 + ETag 304）。"""
    payload = _get_index_payload()
    if payload is None:
        return JSONResponse({"detail": "index.html 缺失"}, status_code=500)
    etag = str(payload["etag"])
    headers = {
        "ETag": etag,
        "Cache-Control": "no-cache",
        "Vary": "Accept-Encoding",
    }
    inm = request.headers.get("if-none-match") or ""
    if etag in inm or inm.strip() == "*":
        return Response(status_code=304, headers=headers)
    ae = (request.headers.get("accept-encoding") or "").lower()
    if "gzip" in ae:
        headers["Content-Encoding"] = "gzip"
        return Response(content=payload["gzip"], media_type="text/html", headers=headers)
    return Response(content=payload["raw"], media_type="text/html", headers=headers)


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    """
    本地后端也回一个空壳 Service Worker。

    前端无条件注册 /sw.js（部署到 Pages 时由 Pages 提供真正带离线缓存的那份），
    本地后端没有这个路由，浏览器每次打开都会在控制台报一条 404。
    给一个什么都不做的空壳，注册成功、控制台干净，也绝不会缓存本地接口。
    """
    return Response(
        content=(
            "// 本地后端不启用离线缓存（真正的离线壳在 Pages 的 /sw.js）\n"
            "self.addEventListener('install', () => self.skipWaiting());\n"
            "self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));\n"
        ),
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/extract")
async def extract(payload: ExtractRequest, request: Request):
    """创建提取任务，立即返回 task_id；真正的下载在后台线程进行。"""
    url = _normalize_url(payload.url)
    # ★ 音质参数校验：只放行 0-10 或 32K~320K，非法值直接 400
    quality = _normalize_quality(payload.quality)
    profile = _normalize_profile(payload.profile)
    sid = _sid_from_request(request)          # 任务归属当前浏览器会话
    _ensure_human_verified(request, payload.verify_token, sid)   # 已登录免验证；未登录 / 活跃满 8 分钟需令牌
    _maybe_cleanup_async()                    # 顺手清一下旧文件（节流 + 不阻塞事件循环）

    # 队列已满：直接拒绝，避免无限堆积
    if _QUEUE.waiting_full():
        raise HTTPException(status_code=429, detail="当前排队任务过多，请稍后再试")

    # 分段参数校验：要么都不传（完整下载），要么成对传且 0 <= start < end
    seg_start: Optional[float] = None
    seg_end: Optional[float] = None
    if payload.segment_start is not None or payload.segment_end is not None:
        if payload.segment_start is None or payload.segment_end is None:
            raise HTTPException(status_code=400, detail="分段下载需要同时提供开始时间和结束时间")
        try:
            seg_start = float(payload.segment_start)
            seg_end = float(payload.segment_end)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="分段开始/结束时间格式不正确")
        if seg_start < 0 or seg_end <= seg_start:
            raise HTTPException(status_code=400, detail="分段结束时间必须大于开始时间")
        if seg_end - seg_start < 0.5:
            raise HTTPException(status_code=400, detail="单个分段至少需要 0.5 秒")
        if seg_end > 48 * 3600:
            raise HTTPException(status_code=400, detail="分段结束时间超出允许范围")
    seg_label = f"{_fmt_clock(seg_start)} - {_fmt_clock(seg_end)}" if seg_start is not None and seg_end is not None else ""

    # 勾了"完成后发下载链接"且当前会话已绑定邮箱 -> 记到任务上，完成时发信
    notify_email = ""
    if payload.notify_email and mail_service is not None:
        notify_email = mail_service.session_email(sid)

    task = _create_task(sid)
    _update(task.task_id, url=url, quality=quality, profile=profile, notify_email=notify_email,
            seg_start=seg_start, seg_end=seg_end, seg_label=seg_label,
            client_ip=_client_ip(request), queued_at=time.time(), message="排队中…")
    if payload.batch_id:
        _register_batch_task(task, payload.batch_id, payload.batch_total, notify_email)
    logger.info(
        "[请求] 新建任务 task=%s | 音质=%s | 档位=%s | 分段=%s | 会话=%s | 邮件提醒=%s | 客户端=%s | 链接=%s",
        task.task_id, _quality_label(quality),
        DOWNLOAD_PROFILES[profile]["label"],
        seg_label or "完整",
        (sid[:8] + "***") if sid else "(匿名)",
        mail_service.mask_email(notify_email) if notify_email else "关",
        _client_ip(request) or "-", url,
    )
    if admin_store is not None:
        admin_store.log_event("extract", _client_ip(request), url=url, quality=quality,
                              task=task.task_id, sid=sid[:8], profile=profile)

    # 交给排队系统：有空闲槽位立刻开跑，否则进入等待队列并拿到自己的位置（按会话公平调度）
    queue_pos = _QUEUE.submit(task.task_id, url, quality, profile, sid, seg_start, seg_end)
    task = _get(task.task_id) or task
    logger.info("[队列] task=%s 排队位置=%s（在跑 %s / 上限 %s，等待 %s）",
                task.task_id, queue_pos or "立即开跑", _QUEUE.snapshot()["running"],
                _QUEUE.snapshot()["max"], _QUEUE.snapshot()["waiting"])

    # 返回里带上归一化后的音质，前端可以立刻显示用户实际选了什么
    return {
        "task_id": task.task_id,
        "status": task.status,
        "message": task.message,
        "queue_position": queue_pos,
        "queue": _QUEUE.snapshot(),
        "quality": quality,
        "quality_label": _quality_label(quality),
        "profile": profile,
        "profile_label": DOWNLOAD_PROFILES[profile]["label"],
        "download_url": _download_url(task),
        "notify_email": bool(notify_email),
        "batch_id": task.batch_id,
        "batch_total": task.batch_total,
        "segment": ({"start": seg_start, "end": seg_end} if seg_start is not None and seg_end is not None else None),
        "segment_label": seg_label,
    }


@app.get("/api/task/{task_id}")
async def task_status(task_id: str, request: Request):
    """供前端轮询的任务状态接口。任务只对创建它的浏览器会话可见。"""
    task = _get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    sid = _sid_from_request(request)
    if (task.sid or "") != sid:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return _to_public(task)


@app.get("/api/tasks")
async def tasks_batch(ids: str, request: Request):
    """
    批量查询任务状态（前端轮询用）：一次请求查多个任务，替代 N 个并发轮询。
    只返回属于当前浏览器会话的任务，别人的 / 不存在的 id 直接忽略。
    """
    sid = _sid_from_request(request)
    out: Dict[str, Any] = {}
    for raw in (ids or "").split(",")[:80]:
        tid = raw.strip()
        if not tid:
            continue
        task = _get(tid)
        if not task or (task.sid or "") != sid:
            continue
        out[tid] = _to_public(task)
    return {"tasks": out, "queue": _QUEUE.snapshot()}


def _download_mark_start(task_id: str) -> None:
    """记录一次真实下载开始（前端自动下载队列据此控制并发，避免触发浏览器 6 并发上限）。"""
    with _TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is not None:
            task.download_active = int(task.download_active or 0) + 1
            task.updated_at = time.time()


def _download_mark_done(task_id: str) -> None:
    """一次真实下载响应结束（或客户端断开）时调用。"""
    with _TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is not None:
            task.download_active = max(0, int(task.download_active or 0) - 1)
            task.download_seq = int(task.download_seq or 0) + 1
            task.updated_at = time.time()


class _TrackedFileResponse(FileResponse):
    """FileResponse + 结束回调：文件发完或客户端断开都会触发，用来推进自动下载队列。"""

    def __init__(self, *args: Any, on_done: Optional[Any] = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_done = on_done

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._on_done is not None:
                try:
                    self._on_done()
                except Exception:  # noqa: BLE001
                    pass


def _content_disposition(filename: str, task_id: str) -> str:
    """
    同时给出两种文件名，兼容所有客户端：

        filename="bilibili-audio-xxxx.mp3"     ← 老客户端 / 安卓下载器只认这个
        filename*=UTF-8''%E3%80%90UP%E4%B8%BB... ← 现代浏览器优先用这个（中文名）

    Starlette 的 FileResponse 在文件名含中文时只会发 filename*，
    不支持 RFC 5987 的客户端会把整串百分号编码原样当文件名，而且丢了 .mp3 后缀。
    """
    name = filename or f"{task_id}.mp3"
    ascii_name = _ascii_filename(name, task_id)
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


@app.get("/api/download/{task_id}")
async def download(task_id: str, request: Request):
    """返回转换好的 MP3。前端拿到后自动触发浏览器下载。"""
    client = request.client.host if request.client else "-"
    task = _get(task_id)
    if not task:
        logger.warning("[下载] 404 任务不存在 task=%s client=%s", task_id, client)
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    if task.status != "done":
        logger.warning("[下载] 409 任务未完成 task=%s status=%s client=%s", task_id, task.status, client)
        raise HTTPException(status_code=409, detail="文件还没准备好，请稍后再试")

    # 用任务记录里的真实路径（新版本是 downloads/<task_id>/【UP主】标题.mp3）
    mp3_path = task.file_path
    if not mp3_path or not mp3_path.exists():
        # 兼容服务重启前的旧格式；同时兜底在新任务目录里找 mp3
        fallback = list((DOWNLOAD_DIR / task_id).glob("*.mp3"))
        mp3_path = fallback[0] if fallback else DOWNLOAD_DIR / f"{task_id}.mp3"
    if not mp3_path.exists():
        logger.error("[下载] 410 文件不存在 task=%s path=%s", task_id, mp3_path)
        raise HTTPException(status_code=410, detail="文件已被清理，请重新提取")
    if task.expire_at and time.time() > task.expire_at:
        logger.info("[下载] 410 下载链接已过期 task=%s", task_id)
        raise HTTPException(
            status_code=410,
            detail=f"下载链接已过期（文件仅保留 {FILE_TTL_MIN} 分钟），请重新提取",
        )

    # 记录每次下载，方便核对"前端点了但没下到"到底是没请求还是请求失败
    # 前端会先用 Range: bytes=0-0 探活（206），再走原生下载（200/206 分段）
    is_range = bool(request.headers.get("range"))
    logger.info(
        "[下载] %s task=%s client=%s 文件=%s 大小=%.2fMB range=%s",
        "206(Range)" if is_range else "200",
        task_id, client, mp3_path.name,
        mp3_path.stat().st_size / 1024 / 1024,
        request.headers.get("range") or "-",
    )

    if admin_store is not None and not is_range:
        admin_store.log_event("download", _client_ip(request), task=task_id,
                              title=task.filename or mp3_path.name, quality=task.quality)

    # 真实下载（非 Range: bytes=0-0 探活）开始/结束时登记，供前端自动下载队列
    # 控制同时在跑的下载数（浏览器同域最多 6 个并发下载，超过会被丢弃/排队）。
    raw_range = (request.headers.get("range") or "").strip().lower()
    is_probe = raw_range == "bytes=0-0"
    track_download = (not is_probe) and request.method.upper() != "HEAD"
    if track_download:
        _download_mark_start(task_id)

    # 文件名必须自己拼 Content-Disposition：
    # 只发 filename* 的话，安卓下载器/微信浏览器会存成没后缀的乱码名。
    response = _TrackedFileResponse(
        mp3_path,
        media_type="audio/mpeg",
        on_done=(lambda: _download_mark_done(task_id)) if track_download else None,
    )
    response.headers["Content-Disposition"] = _content_disposition(
        task.filename or mp3_path.name, task_id
    )
    # 别让浏览器/中间层靠嗅探改类型，音频就是音频
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/download/{task_id}/{filename:path}", include_in_schema=False)
async def download_with_name(task_id: str, filename: str, request: Request):
    """
    带文件名的下载地址：/api/download/<task_id>/<文件名>.mp3

    路径里的文件名只是给"不认 Content-Disposition"的客户端看的，
    真实的文件名仍以服务端记录为准（同时防目录穿越：filename 不参与拼路径）。
    """
    return await download(task_id, request)


# --------------------------------------------------------------------------- #
# 扫码登录接口
# --------------------------------------------------------------------------- #
@app.get("/api/qr/generate")
async def qr_generate():
    """第一步：申请二维码，返回 qrcode_key 和二维码内容 url。"""
    return await asyncio.to_thread(_qr_generate_sync)


@app.get("/api/qr/poll")
async def qr_poll(qrcode_key: str, request: Request):
    """
    第二/三步：轮询扫码状态；data.code == 0 时立刻用同一 Session 换票拿 Cookie。
    登录态只绑定到请求头 X-Bili-Session 对应的浏览器。
    """
    return await asyncio.to_thread(_qr_poll_sync, qrcode_key, _sid_from_request(request))


def _qr_png_bytes(text: str) -> bytes:
    """
    把登录链接渲染成 PNG 二维码（后端直出，前端不必依赖任何 CDN）。

    用 PNG 而不是 SVG：手机扫码器对 SVG 支持参差，位图更保险；
    box_size=10 时二维码大约 410~500px，176px 显示也足够清晰。
    """
    # 延迟导入：qrcode + PIL 只在真正生成二维码时才加载，不拖慢启动
    import qrcode
    from PIL import Image  # noqa: F401  —— qrcode[pil] 提供，生成 PNG 需要

    qr = qrcode.QRCode(
        version=None,                                  # 自动选择最小版本
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@app.get("/api/qr/image")
async def qr_image(qrcode_key: str):
    """
    返回二维码 SVG 图片。

    前端优先用 qrcode.js 在浏览器里渲染；如果 CDN 加载超时/失败，
    图片地址直接退回这里，保证用户一定看得到二维码。
    """
    if not _QRCODE_AVAILABLE:
        raise HTTPException(status_code=503, detail="服务端未安装 qrcode 库")

    with _LOGIN_LOCK:
        login = QR_SESSIONS.get(qrcode_key)
    if not login or not login.qr_url:
        raise HTTPException(status_code=404, detail="二维码不存在或已过期，请重新生成")

    png = await asyncio.to_thread(_qr_png_bytes, login.qr_url)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.get("/api/login/status")
async def login_status(request: Request):
    """页面刷新后恢复登录态：只看当前浏览器会话，别的设备永远是未登录。"""
    sid = _sid_from_request(request)
    # 会话没登录 B 站、但绑定的邮箱关联过 B 站账号 -> 自动还原登录态（邮箱登录即自动登录 B 站）
    restored = await asyncio.to_thread(_auto_restore_bili_from_email, sid)
    sess = _load_session(sid)
    cookies = dict(sess.get("cookies") or {})
    return {
        "logged_in": bool(cookies.get("SESSDATA")),
        "uname": str(sess.get("uname") or ""),
        "mid": str(sess.get("mid") or ""),
        "login_at": sess.get("login_at") or 0,
        "isolated": True,
        "auto_from_email": bool(restored),
    }


@app.post("/api/logout")
async def logout(request: Request):
    """退出登录：只清当前浏览器会话，不影响其他设备。"""
    sid = _sid_from_request(request)
    if mail_service is not None and sid:
        # 主动退出就不要再被"邮箱登录自动带出 B 站登录态"立刻登回去；下次显式登录会重新打开
        try:
            mail_service.set_session_auto_bili(sid, False)
        except Exception:  # noqa: BLE001
            pass
    _clear_session(sid)
    # 缓存与连接池一起丢掉：换账号后绝不能读到上一个人的列表
    _me_cache_drop(sid)
    with _WARMED_LOCK:
        _WARMED.discard(sid)
    logger.info("[扫码登录] 会话 %s 已退出登录", (sid[:8] + "***") if sid else "(匿名)")
    return {"logged_in": False, "message": "已退出登录"}


@app.post("/api/admin/login")
async def admin_login(payload: AdminLoginRequest, request: Request):
    """
    管理员快速登录：输一次密码，把保险柜里的 zheng叔 凭证注入当前浏览器会话。

    安全要点：
      * 密码错误只回"密码错误"，不区分"没存过账号"与"密码不对"，避免探测；
      * 连续失败 5 次锁定 5 分钟，防止在线爆破；
      * 只允许登录保险柜里那一个账号，不能拿来登别人的号。
    """
    sid = _sid_from_request(request)
    if not sid:
        raise HTTPException(status_code=400, detail="会话标识缺失，请刷新页面后重试")

    try:
        import cryptography  # noqa: F401
    except ModuleNotFoundError:
        raise HTTPException(
            status_code=503,
            detail="服务器缺少 cryptography 库，无法使用一键登录（pip install cryptography 后重启）",
        )

    now = time.time()
    with _VAULT_LOCK:
        if now < float(_VAULT_FAILS.get("until") or 0):
            wait = int(float(_VAULT_FAILS["until"]) - now)
            raise HTTPException(status_code=429, detail=f"密码错误次数过多，请 {wait} 秒后再试")

    pwd = (payload.password or "").strip()
    if not pwd:
        raise HTTPException(status_code=400, detail="请输入管理员密码")

    vault = await asyncio.to_thread(_vault_load, pwd)
    if not vault:
        with _VAULT_LOCK:
            _VAULT_FAILS["count"] = int(_VAULT_FAILS.get("count") or 0) + 1
            if _VAULT_FAILS["count"] >= _VAULT_MAX_FAILS:
                _VAULT_FAILS["until"] = time.time() + _VAULT_LOCKOUT_SEC
                _VAULT_FAILS["count"] = 0
                logger.warning("[管理员] 密码连续错误 %d 次，已锁定 %d 秒",
                               _VAULT_MAX_FAILS, _VAULT_LOCKOUT_SEC)
        detail = "密码错误"
        if not _vault_exists():
            detail = "还没有保存过账号：先扫码登录一次，之后就能用密码一键登录"
        raise HTTPException(status_code=401, detail=detail)

    cookies = dict(vault.get("cookies") or {})
    if not cookies.get("SESSDATA"):
        raise HTTPException(status_code=401, detail="保险柜里的凭证不完整，请重新扫码登录一次")

    # 校验凭证是否还有效（B 站可能已让 cookie 过期）
    is_login, uname, mid = await asyncio.to_thread(_nav_snapshot, cookies)
    if not is_login:
        raise HTTPException(status_code=401, detail="保险柜里的登录已失效，请扫码登录一次以更新")

    _save_session(sid, cookies, uname=uname or str(vault.get("uname") or ""),
                  mid=mid or str(vault.get("mid") or ""))
    _session_cookie_file(sid)
    _sync_email_link(sid)

    with _VAULT_LOCK:
        _VAULT_FAILS["count"] = 0
        _VAULT_FAILS["until"] = 0.0

    logger.info("[管理员] 会话 %s 已用密码一键登录 | uname=%s mid=%s",
                sid[:8] + "***", uname, mid)
    # 一键登录后同样后台预热，打开「我的内容」不用再等首屏
    _maybe_warm_up(sid)
    return {
        "logged_in": True,
        "uname": uname,
        "mid": mid,
        "message": f"已登录：{uname or ADMIN_TARGET_UNMAE}",
    }


@app.get("/api/admin/status")
async def admin_status(request: Request):
    """前端用来决定是否显示「管理员登录」入口（不暴露密码、不暴露账号内容）。"""
    sid = _sid_from_request(request)
    sess = _load_session(sid)
    return {
        "vault_ready": _vault_exists(),
        "target": ADMIN_TARGET_UNMAE,
        "logged_in": bool((sess.get("cookies") or {}).get("SESSDATA")),
        "uname": str(sess.get("uname") or ""),
    }


# --------------------------------------------------------------------------- #
# 个人中心：最近播放 / 收藏夹 / 稍后再看
#
# 这些接口都必须带登录 Cookie（SESSDATA）；收藏夹相关的两个接口还要 WBI 签名
# （B 站给 web 端接口加了 w_rid 校验，不带就返回 -352 风控）。
# 统一返回结构，前端只认 items[]，字段固定为：
#   bvid / title / cover / author / duration / url / extra
# --------------------------------------------------------------------------- #
ME_HISTORY_URL = "https://api.bilibili.com/x/web-interface/history/cursor"
ME_TOVIEW_URL = "https://api.bilibili.com/x/v2/history/toview"
ME_FAV_FOLDERS_URL = "https://api.bilibili.com/x/v3/fav/folder/created/list-all"
ME_FAV_LIST_URL = "https://api.bilibili.com/x/v3/fav/resource/list"
BILI_SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"

# 允许代理的封面域名（防止 /api/me/cover 被当成任意 URL 的代理）
COVER_HOSTS = (".hdslb.com", ".bilivideo.com", ".bilibili.com")

# WBI 签名用的打乱表（B 站前端常量，固定 64 位）
_MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62,
    11, 36, 20, 34, 44, 52,
)
_WBI_CACHE: Dict[str, Any] = {"keys": None, "ts": 0.0}
_WBI_LOCK = threading.Lock()
_ME_BUVID: Dict[str, str] = {}          # buvid3/buvid4 缓存，避免每次请求都去申请

# 冷启动加速：buvid 和 WBI 密钥落盘。
# 服务重启后这两个东西本来要各花一跳去 B 站取，正好卡在用户点开
# 「我的内容」的那一刻。buvid 长期有效，WBI 密钥 10 分钟一换——所以
# 后者只在 5 分钟内复用，过期就重新拉，绝不会拿过期密钥去签名。
_WARM_FILE = COOKIE_DIR / "bili_warm.json"
_WARM_LOADED = False
_WARM_LOAD_LOCK = threading.Lock()
_WBI_REUSE_SEC = 300


def _warm_state_load() -> None:
    global _WARM_LOADED
    with _WARM_LOAD_LOCK:
        if _WARM_LOADED:
            return
        _WARM_LOADED = True
    try:
        data = json.loads(_WARM_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return

    if data.get("buvid3"):
        _ME_BUVID["buvid3"] = str(data["buvid3"])
    if data.get("buvid4"):
        _ME_BUVID["buvid4"] = str(data["buvid4"])

    keys = data.get("wbi_keys")
    ts = float(data.get("wbi_ts") or 0)
    if isinstance(keys, list) and len(keys) == 2 and time.time() - ts < _WBI_REUSE_SEC:
        with _WBI_LOCK:
            _WBI_CACHE["keys"] = (str(keys[0]), str(keys[1]))
            _WBI_CACHE["ts"] = ts


def _warm_state_save() -> None:
    with _WBI_LOCK:
        keys = _WBI_CACHE.get("keys")
        ts = float(_WBI_CACHE.get("ts") or 0)
    payload = {
        "buvid3": _ME_BUVID.get("buvid3", ""),
        "buvid4": _ME_BUVID.get("buvid4", ""),
        "wbi_keys": list(keys) if keys else None,
        "wbi_ts": ts,
    }
    try:
        tmp = _WARM_FILE.with_name(_WARM_FILE.name + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(_WARM_FILE)
    except OSError:
        pass                    # 落盘失败只是慢一点，不影响功能


def _wbi_keys(sess: "requests.Session") -> Tuple[str, str]:
    """
    从 nav 接口拿 img_key / sub_key（10 分钟一换，这里缓存 10 分钟）。

    nav 是唯一一个不需要签名就能拿到 wbi_img 的接口，
    即使未登录也会返回这两把 key。
    """
    with _WBI_LOCK:
        cached = _WBI_CACHE.get("keys")
        if cached and time.time() - float(_WBI_CACHE.get("ts") or 0) < 600:
            return cached  # type: ignore[return-value]

    _warm_state_load()          # 刚重启时先看盘里有没有 5 分钟内的密钥
    with _WBI_LOCK:
        cached = _WBI_CACHE.get("keys")
        if cached and time.time() - float(_WBI_CACHE.get("ts") or 0) < _WBI_REUSE_SEC:
            return cached  # type: ignore[return-value]

    data = (sess.get(BILI_NAV_URL, timeout=(4, 10)).json() or {}).get("data") or {}
    wbi_img = data.get("wbi_img") or {}
    img_url = str(wbi_img.get("img_url") or "")
    sub_url = str(wbi_img.get("sub_url") or "")
    img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
    sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
    if not img_key or not sub_key:
        raise HTTPException(status_code=502, detail="拿不到 B 站 WBI 签名密钥，请稍后重试")

    keys = (img_key, sub_key)
    with _WBI_LOCK:
        _WBI_CACHE["keys"] = keys
        _WBI_CACHE["ts"] = time.time()
    _warm_state_save()
    return keys


def _wbi_sign(params: Dict[str, Any], keys: Tuple[str, str]) -> Dict[str, str]:
    """
    按 B 站规则签名：过滤 !'()* -> 按 key 排序 -> 拼 query -> md5(query + mixin_key)。

    注意必须先过滤再排序拼接，顺序错了服务端会直接判 -352。
    """
    img_key, sub_key = keys
    raw = img_key + sub_key
    mixin_key = "".join(raw[i] for i in _MIXIN_KEY_ENC_TAB if i < len(raw))[:32]

    signed = {str(k): str(v) for k, v in params.items()}
    signed["wts"] = str(int(time.time()))
    cleaned = {
        k: "".join(ch for ch in v if ch not in "!'()*")
        for k, v in sorted(signed.items())
    }
    query = urlencode(cleaned, quote_via=quote)
    cleaned["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return cleaned


# 按浏览器会话复用 Session：连接池 + cookie 热态都要留住。
# key=sid，value=(cookies 指纹, Session, 最后使用时间)
_ME_SESSIONS: Dict[str, Tuple[str, "requests.Session", float]] = {}
_ME_SESSIONS_LOCK = threading.Lock()
_ME_SESSIONS_MAX = 12
_ME_SESSION_IDLE = 1800.0          # 30 分钟没再用就回收（省内存，也避免拿到过期 cookie）


def _me_session(sid: str) -> "requests.Session":
    """带当前会话登录 Cookie 的 Session；没登录直接 401，绝不借用别人的登录态。"""
    cookies = _session_cookies(sid)
    if not cookies.get("SESSDATA"):
        with _ME_SESSIONS_LOCK:
            _ME_SESSIONS.pop(sid, None)
        raise HTTPException(status_code=401, detail="请先扫码登录 B 站")

    fingerprint = hashlib.md5(
        json.dumps(sorted(cookies.items()), ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    now = time.time()
    with _ME_SESSIONS_LOCK:
        hit = _ME_SESSIONS.get(sid)
        if hit and hit[0] == fingerprint and now - hit[2] < _ME_SESSION_IDLE:
            _ME_SESSIONS[sid] = (hit[0], hit[1], now)
            return hit[1]
        # 过期条目顺手清掉，防止内存里堆一堆死 Session
        for key, (_, _, ts) in list(_ME_SESSIONS.items()):
            if now - ts > _ME_SESSION_IDLE:
                _ME_SESSIONS.pop(key, None)

    sess = _new_bili_session()
    for name, value in cookies.items():
        sess.cookies.set(name, value, domain=".bilibili.com")

    if not _ME_BUVID:
        _warm_state_load()          # 上次落盘的 buvid 直接复用，省掉 SPI 那一跳
    if not _ME_BUVID:
        try:
            # 首次申请 buvid 会多一跳，超时压到 4s：拿不到就继续，只是更容易被风控
            spi = (sess.get(BILI_SPI_URL, timeout=4).json() or {}).get("data") or {}
            if spi.get("b_3"):
                _ME_BUVID["buvid3"] = str(spi["b_3"])
            if spi.get("b_4"):
                _ME_BUVID["buvid4"] = str(spi["b_4"])
            if _ME_BUVID:
                _warm_state_save()
        except Exception:  # noqa: BLE001 —— 拿不到也能继续，只是更容易触发风控
            pass
    for name, value in _ME_BUVID.items():
        sess.cookies.set(name, value, domain=".bilibili.com")

    with _ME_SESSIONS_LOCK:
        _ME_SESSIONS[sid] = (fingerprint, sess, now)
        # 会话数超上限：先丢最久没用的那个
        while len(_ME_SESSIONS) > _ME_SESSIONS_MAX:
            oldest = min(_ME_SESSIONS.items(), key=lambda kv: kv[1][2])[0]
            _ME_SESSIONS.pop(oldest, None)
    return sess


# --------------------------------------------------------------------------- #
# 个人中心二级缓存
#
# 为什么需要：B 站这几个接口单次 200~600ms，走 Cloudflare 隧道还要再叠一跳。
# 切「最近播放 / 收藏夹 / 稍后再看」是高频操作，没必要每次真去问 B 站。
#   * 只缓存成功结果，异常不缓存（避免把一次 412 记住 45 秒）
#   * key 带 sid，A 账号的缓存绝不会被 B 账号读到
# --------------------------------------------------------------------------- #
_ME_CACHE: Dict[str, Tuple[float, Any]] = {}
_ME_CACHE_LOCK = threading.Lock()
ME_CACHE_TTL = 60.0                # 列表页缓存 60 秒


def _me_cache_get(key: str) -> Any:
    with _ME_CACHE_LOCK:
        hit = _ME_CACHE.get(key)
        if not hit:
            return None
        expire_at, value = hit
        if time.time() >= expire_at:
            _ME_CACHE.pop(key, None)
            return None
        return value


def _me_cache_put(key: str, value: Any, ttl: float = ME_CACHE_TTL) -> Any:
    now = time.time()
    with _ME_CACHE_LOCK:
        _ME_CACHE[key] = (now + ttl, value)
        # 粗粒度清理：条目数不多（每会话十几个），超过 400 条就清过期
        if len(_ME_CACHE) > 400:
            for k, (exp, _) in list(_ME_CACHE.items()):
                if now >= exp:
                    _ME_CACHE.pop(k, None)
    return value


def _me_cache_drop(sid: str) -> None:
    """退出登录/换账号时清掉该会话全部缓存。"""
    prefix = f"{sid}:"
    with _ME_CACHE_LOCK:
        for key in [k for k in _ME_CACHE if k.startswith(prefix)]:
            _ME_CACHE.pop(key, None)
    with _ME_SESSIONS_LOCK:
        _ME_SESSIONS.pop(sid, None)


def _cached(key: str, producer, ttl: float = ME_CACHE_TTL) -> Any:
    """读缓存，未命中就调用 producer() 并写回（producer 抛异常则不写）。"""
    hit = _me_cache_get(key)
    if hit is not None:
        return hit
    value = producer()
    return _me_cache_put(key, value, ttl)



def _bili_api(sess: "requests.Session", url: str, params: Dict[str, Any],
              wbi: bool = False) -> Dict[str, Any]:
    """
    统一请求 B 站接口：返回 data 字段，出错翻译成中文 HTTPException。

    遇到 -352（风控）且当前没签名，会自动补签名重试一次。
    """
    def _once(sign: bool) -> Dict[str, Any]:
        query = dict(params)
        if sign:
            try:
                query = _wbi_sign(query, _wbi_keys(sess))
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("[个人中心] WBI 签名失败，退回未签名请求：%s", exc)
        # (连接超时, 读取超时)：网络不通时 5 秒就报错，不要干等 12 秒
        resp = sess.get(url, params=query, timeout=(5, 12))
        return resp.json() or {}

    payload = _once(wbi)
    if payload.get("code") == -352 and not wbi:
        logger.info("[个人中心] 命中 -352 风控，补 WBI 签名重试 | %s", url)
        payload = _once(True)

    code = payload.get("code")
    if code == 0:
        data = payload.get("data")
        return data if isinstance(data, dict) else {"list": data or []}

    message = str(payload.get("message") or code)
    if code in (-101, -400, -403):
        raise HTTPException(status_code=401,
                            detail=f"B 站登录状态已失效（{code}），请重新扫码登录")
    if code == -352:
        raise HTTPException(status_code=412,
                            detail="B 站风控拦截（-352），请稍后重试；频繁请求容易被临时限制")
    if code in (53013, 53014):
        raise HTTPException(status_code=403, detail="这个收藏夹不可见，可能是私密收藏夹")
    logger.warning("[个人中心] 接口异常 | %s | code=%s message=%s", url, code, message)
    raise HTTPException(status_code=502, detail=f"B 站接口返回异常：{message}")


def _cover(url: Any) -> str:
    """
    封面地址统一成 https。

    B 站返回的常是 http:// 或 //i0.hdslb.com/...，而我们的页面是 https，
    http 图片会被浏览器当成混合内容直接拦掉（表现就是封面一片空白）。
    """
    text = str(url or "")
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("http://"):
        return "https://" + text[len("http://"):]
    return text


def _progress_text(progress: Any) -> str:
    """把观看进度秒数翻成"看到 X 分钟"，-1 表示已看完。"""
    if progress is None or progress == "":
        return ""
    try:
        sec = int(progress)
    except (TypeError, ValueError):
        return ""
    if sec < 0:
        return "已看完"
    if sec < 10:
        return "刚开始看"
    if sec < 60:
        return f"看到 {sec} 秒"
    if sec < 3600:
        return f"看到 {sec // 60} 分钟"
    return f"看到 {sec // 3600} 小时 {sec % 3600 // 60} 分钟"


def _video_item(bvid: str, title: Any, cover: Any, author: Any,
                duration: Any, extra: str = "") -> Dict[str, Any]:
    """统一成前端要的结构；没有 bvid 的（番剧/已失效）由调用方过滤。"""
    return {
        "bvid": bvid,
        "title": str(title or ""),
        "cover": _cover(cover),
        "author": str(author or ""),
        "duration": int(duration or 0),
        "extra": extra,
        "url": f"https://www.bilibili.com/video/{bvid}",
    }


# --------------------------------------------------------------------------- #
# 同步实现（带 60 秒缓存）
#
# 路由层只做「取 sid -> 丢线程池」，真正的请求逻辑都在下面这几个 _xxx_sync 里，
# 这样缓存、预热、合并首屏可以复用同一份代码，不会出现两套逻辑跑偏。
# --------------------------------------------------------------------------- #
def _me_meta_sync(sid: str) -> Dict[str, Any]:
    def fetch() -> Dict[str, Any]:
        sess = _me_session(sid)
        payload = sess.get(BILI_NAV_URL, timeout=8).json() or {}
        data = payload.get("data") or {}
        if not data.get("isLogin"):
            raise HTTPException(status_code=401, detail="登录状态已失效，请重新扫码登录")
        level_info = data.get("level_info") or {}
        return {
            "uname": str(data.get("uname") or ""),
            "mid": str(data.get("mid") or ""),
            "face": _cover(data.get("face")),
            "vip": bool(data.get("vipStatus")),
            "vip_label": str((data.get("vip_label") or {}).get("text") or ""),
            "level": level_info.get("current_level") or 0,
        }

    # 昵称/头像/等级基本不变，缓存 2 分钟；切页签时不会重复拉
    return _cached(f"{sid}:meta", fetch, ttl=120.0)


def _history_sync(sid: str, max_id: int = 0, view_at: int = 0,
                  ps: int = 20) -> Dict[str, Any]:
    ps = max(1, min(ps, 30))
    max_id = max(0, max_id)
    view_at = max(0, view_at)

    def fetch() -> Dict[str, Any]:
        sess = _me_session(sid)
        data = _bili_api(sess, ME_HISTORY_URL, {
            "ps": ps,
            "max": max_id,
            "view_at": view_at,
            "business": "",
        })

        items: list = []
        for raw in data.get("list") or []:
            hist = raw.get("history") or {}
            bvid = str(hist.get("bvid") or "")
            if not bvid:
                continue
            items.append(_video_item(
                bvid, raw.get("title"), raw.get("cover"),
                raw.get("author_name"), raw.get("duration"),
                _progress_text(raw.get("progress")),
            ))

        cursor = data.get("cursor") or {}
        next_max = int(cursor.get("max") or 0)
        return {
            "items": items,
            "next": {"max_id": next_max, "view_at": int(cursor.get("view_at") or 0)},
            "has_more": bool(next_max),
        }

    return _cached(f"{sid}:history:{max_id}:{view_at}:{ps}", fetch)


def _toview_sync(sid: str) -> Dict[str, Any]:
    def fetch() -> Dict[str, Any]:
        sess = _me_session(sid)
        data = _bili_api(sess, ME_TOVIEW_URL, {"ps": 30})

        items: list = []
        for raw in data.get("list") or []:
            bvid = str(raw.get("bvid") or "")
            if not bvid:
                continue
            owner = raw.get("owner") or {}
            items.append(_video_item(
                bvid, raw.get("title"),
                # 稍后再看接口的封面字段叫 pic（不是 cover），两个都兜一下
                raw.get("cover") or raw.get("pic"),
                owner.get("name"), raw.get("duration"),
                _progress_text(raw.get("progress")),
            ))
        return {"items": items, "has_more": False}

    return _cached(f"{sid}:toview", fetch)


def _fav_folders_sync(sid: str) -> list:
    def fetch() -> list:
        mid = str(_load_session(sid).get("mid") or "")
        sess = _me_session(sid)
        if not mid:
            nav = sess.get(BILI_NAV_URL, timeout=8).json() or {}
            mid = str((nav.get("data") or {}).get("mid") or "")
        if not mid:
            raise HTTPException(status_code=401, detail="拿不到账号 mid，请重新扫码登录")

        data = _bili_api(sess, ME_FAV_FOLDERS_URL, {"up_mid": mid}, wbi=True)
        return [
            {
                "id": f.get("id"),
                "title": str(f.get("title") or "未命名收藏夹"),
                "count": int(f.get("media_count") or 0),
            }
            for f in (data.get("list") or [])
            if f.get("id")
        ]

    # 收藏夹目录变动很少，缓存久一点（3 分钟）
    return _cached(f"{sid}:fav:folders", fetch, ttl=180.0)


def _fav_page_sync(sid: str, media_id: int, pn: int = 1, ps: int = 20) -> Dict[str, Any]:
    pn = max(1, pn)
    ps = max(1, min(ps, 30))

    def fetch() -> Dict[str, Any]:
        sess = _me_session(sid)
        data = _bili_api(sess, ME_FAV_LIST_URL, {
            "media_id": media_id,
            "pn": pn,
            "ps": ps,
            "order": "mtime",
            "type": 0,
            "platform": "web",
        }, wbi=True)

        items: list = []
        for raw in data.get("medias") or []:
            bvid = str(raw.get("bvid") or "")
            if not bvid:            # 已失效视频没有 bvid，直接跳过
                continue
            upper = raw.get("upper") or {}
            cnt = raw.get("cnt_info") or {}
            play = int(cnt.get("play") or 0)
            extra = f"{play} 播放" if play else ""
            items.append(_video_item(
                bvid, raw.get("title"), raw.get("cover"),
                upper.get("name"), raw.get("duration"), extra,
            ))

        info = data.get("info") or {}
        return {
            "items": items,
            "has_more": bool(data.get("has_more")),
            "total": int(info.get("media_count") or 0),
            "title": str(info.get("title") or ""),
            "pn": pn,
        }

    return _cached(f"{sid}:fav:{media_id}:{pn}:{ps}", fetch)


def _warm_up_bili(sid: str) -> None:
    """
    登录成功后预热（后台线程，失败完全静默）。

    第一次打开「我的内容」本来就慢，因为要顺路做几件一次性的事：
    申请 buvid、拉 WBI 密钥、建立 TLS 连接。这些提前做完，
    用户点开弹窗时第一屏就是纯数据请求。
    """
    try:
        sess = _me_session(sid)
        _wbi_keys(sess)
        _me_meta_sync(sid)
        _history_sync(sid, 0, 0, 20)
        folders = _fav_folders_sync(sid)
        if folders:
            _fav_page_sync(sid, int(folders[0]["id"]), 1, 20)
        logger.info("[预热] 会话 %s 个人中心数据已预热", (sid[:8] + "***") if sid else "(匿名)")
    except Exception as exc:  # noqa: BLE001 —— 预热失败不影响登录
        logger.debug("[预热] 跳过：%s", exc)


@app.get("/api/me/meta")
async def me_meta(request: Request):
    """当前登录账号的昵称/头像/会员状态（只读当前浏览器会话）。"""
    sid = _sid_from_request(request)
    return await asyncio.to_thread(_me_meta_sync, sid)


@app.get("/api/me/history")
async def me_history(request: Request, max_id: int = 0, view_at: int = 0, ps: int = 20):
    """
    最近播放（时光机）。分页靠上一页返回的 next.max_id / next.view_at 往后翻。
    """
    sid = _sid_from_request(request)
    return await asyncio.to_thread(_history_sync, sid, max_id, view_at, ps)


@app.get("/api/me/toview")
async def me_toview(request: Request):
    """稍后再看。"""
    sid = _sid_from_request(request)
    return await asyncio.to_thread(_toview_sync, sid)


@app.get("/api/me/favorites")
async def me_favorites(request: Request, with_first: int = 1, ps: int = 20):
    """
    收藏夹目录；默认连第一个收藏夹的第一页视频一起返回。

    为什么要合并：前端打开收藏夹页签原本要「先问目录、再问内容」两跳串行，
    走公网隧道时两跳就是两倍等待。合并成一个响应，首屏少等一整轮。
    """
    sid = _sid_from_request(request)

    def work() -> Dict[str, Any]:
        folders = _fav_folders_sync(sid)
        payload: Dict[str, Any] = {
            "folders": folders,
            "fav_id": None,
            "items": [],
            "has_more": False,
            "pn": 1,
        }
        if folders and with_first:
            media_id = int(folders[0]["id"])
            page = _fav_page_sync(sid, media_id, 1, ps)
            payload.update(
                fav_id=media_id,
                items=page.get("items") or [],
                has_more=bool(page.get("has_more")),
                total=int(page.get("total") or 0),
                title=str(page.get("title") or ""),
            )
        return payload

    return await asyncio.to_thread(work)


@app.get("/api/me/favorites/{media_id}")
async def me_favorite_items(media_id: int, request: Request, pn: int = 1, ps: int = 20):
    """某个收藏夹里的视频（分页）。"""
    sid = _sid_from_request(request)
    return await asyncio.to_thread(_fav_page_sync, sid, media_id, pn, ps)


# --------------------------------------------------------------------------- #
# 封面缓存
#
# 一屏 20 个视频 = 20 次图床请求。以前每个请求都新建连接、每次都回源，
# 手机上体感就是「先白一下再慢慢刷出图」。这里做三件事：
#   1) 进程内 LRU（7 天，上限 400 张 / 32MB）——同一张封面只回源一次
#   2) 并发去重——同一 URL 同时来 8 个请求，只打图床 1 次，其余等结果
#   3) 独立连接池——封面不和接口抢连接，也不影响下载线程
# --------------------------------------------------------------------------- #
_COVER_CACHE: Dict[str, Tuple[float, bytes, str]] = {}
_COVER_INFLIGHT: Dict[str, threading.Event] = {}
_COVER_LOCK = threading.Lock()
_COVER_SESSION: Optional["requests.Session"] = None
_COVER_CACHE_TTL = 7 * 86400
_COVER_CACHE_MAX = 400
_COVER_CACHE_BYTES = 32 * 1024 * 1024
# 图床缩略后缀：列表里 88x52 的位置，320x200 的 webp 已经足够（高清屏也不虚）
_COVER_THUMB = "@320w_200h_1c.webp"
# 取不到封面时返回的透明占位图：
# 网络抖动时如果回 502，浏览器控制台一堆红、图还裂着；
# 回一张极小占位图，页面就是干净的灰块，1 分钟后还能再试。
_COVER_PLACEHOLDER = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="4" height="3">'
    b'<rect width="4" height="3" fill="#00000000"/></svg>'
)


def _cover_session() -> "requests.Session":
    global _COVER_SESSION
    with _COVER_LOCK:
        if _COVER_SESSION is None:
            from requests.adapters import HTTPAdapter

            sess = _new_bili_session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32,
                                  max_retries=0, pool_block=False)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _COVER_SESSION = sess
        return _COVER_SESSION


def _cover_trim() -> None:
    """按条数和总字节双限裁剪（调用方必须已持有 _COVER_LOCK）。"""
    total = sum(len(v[1]) for v in _COVER_CACHE.values())
    while _COVER_CACHE and (len(_COVER_CACHE) > _COVER_CACHE_MAX
                            or total > _COVER_CACHE_BYTES):
        oldest = next(iter(_COVER_CACHE))     # dict 保持插入顺序 -> 最老的在最前
        _, (_, content, _) = _COVER_CACHE.pop(oldest)
        total -= len(content)


def _cover_bytes(url: str) -> Tuple[bytes, str, bool]:
    """返回 (内容, Content-Type, 是否真图)。真图才进长缓存，占位图只短缓存。"""
    now = time.time()
    with _COVER_LOCK:
        hit = _COVER_CACHE.get(url)
        if hit and now - hit[0] < _COVER_CACHE_TTL:
            return hit[1], hit[2], True
        if hit:
            _COVER_CACHE.pop(url, None)

        waiter = _COVER_INFLIGHT.get(url)
        if waiter is None:
            waiter = threading.Event()
            _COVER_INFLIGHT[url] = waiter
            owner = True
        else:
            owner = False

    if not owner:
        # 已经有人在取同一张图，等它的结果，避免 20 个线程同时打图床
        waiter.wait(timeout=15)
        with _COVER_LOCK:
            hit = _COVER_CACHE.get(url)
        if hit:
            return hit[1], hit[2], True

    try:
        # 列表里只显示 88x52，没必要拉 450KB 原图：
        # 图床的 @ 后缀能直接给 webp 缩略图（实测 450KB -> 17KB），
        # 万一某张图不支持后缀，再退回原图，不会因此变成裂图。
        candidates = (url,) if "@" in url else (url + _COVER_THUMB, url)
        for candidate in candidates:
            for attempt in (1, 2):            # 弱网下同一次请求容易丢，给它第二次机会
                try:
                    resp = _cover_session().get(
                        candidate,
                        headers={"Referer": "https://www.bilibili.com/"},
                        timeout=8,
                    )
                except requests.RequestException:
                    if attempt == 2:
                        break
                    time.sleep(0.15)
                    continue
                ctype = resp.headers.get("Content-Type", "")
                if resp.status_code == 200 and ctype.startswith("image/") and resp.content:
                    content = resp.content
                    with _COVER_LOCK:
                        _COVER_CACHE[url] = (time.time(), content, ctype)
                        _cover_trim()
                    return content, ctype, True
                break
    finally:
        if owner:
            with _COVER_LOCK:
                _COVER_INFLIGHT.pop(url, None)
            waiter.set()

    # 实在取不到：给一张透明占位图，页面是灰块而不是裂图，控制台也不会报红
    return _COVER_PLACEHOLDER, "image/svg+xml", False


@app.get("/api/me/cover")
async def me_cover(u: str):
    """
    封面图代理。

    为什么不直接让浏览器加载 i0.hdslb.com：
    B 站图床有防盗链，Referer 是本站（pages.example.com）时直接 403，
    页面上就是一片空白。这里由后端带上 bilibili 的 Referer 去取，再加长缓存。

    SSRF 防护：只允许 B 站自己的图床域名，其它地址一律拒绝。
    """
    parsed = urlparse(u)
    host = (parsed.hostname or "").lower()
    allowed = any(host == h.lstrip(".") or host.endswith(h) for h in COVER_HOSTS)
    if parsed.scheme not in ("http", "https") or not allowed:
        raise HTTPException(status_code=400, detail="非法的封面地址")

    content, ctype, real = await asyncio.to_thread(_cover_bytes, u)

    return Response(
        content=content,
        media_type=ctype,
        headers={
            # 真图 immutable：手机浏览器不再发条件请求，滚动回看 0 延迟；
            # 占位图只缓存 60 秒，用户下次进来还能重新尝试回源
            "Cache-Control": ("public, max-age=604800, immutable" if real
                              else "public, max-age=60"),
            "Content-Length": str(len(content)),
        },
    )


# --------------------------------------------------------------------------- #
# 音乐解锁：POST /api/unlock（浏览器本地解锁失败时的兜底）
#
# 文件全程只在内存里处理：读 body → 解锁 → 直接把结果字节放进响应，
# 上传的加密文件不落盘、转换完成即随请求对象一起丢给 GC（"转换完自动删除"）。
# 不依赖 python-multipart：文件名通过 X-Unlock-Filename 头（URL 编码）传。
# --------------------------------------------------------------------------- #
UNLOCK_MAX_MB = max(1, int(os.environ.get("BILI_UNLOCK_MAX_MB", "80") or 80))
_ILLEGAL_FN_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')


def _safe_download_name(name: str, ext: str) -> str:
    base = (name or "").strip().strip(". ")
    base = _ILLEGAL_FN_RE.sub("_", base)
    base = re.sub(r"\s+", " ", base).strip(" .")
    if len(base) > 80:
        base = base[:80].rstrip(" .")
    if not base:
        base = "unlocked"
    return f"{base}.{ext}" if ext else base


@app.post("/api/unlock")
async def api_unlock(request: Request):
    """解锁上传的加密音乐：ncm / qmc0 / qmc3 / qmcflac / qmcogg / mflac / mgg / tkm / tm*。"""
    try:
        import unlock_music
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"解锁模块不可用：{exc}")

    filename = ""
    try:
        filename = unquote(request.headers.get("X-Unlock-Filename") or "")
    except Exception:  # noqa: BLE001
        filename = ""
    filename = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not filename:
        filename = "upload.bin"

    limit = UNLOCK_MAX_MB * 1024 * 1024
    cl = (request.headers.get("Content-Length") or "").strip()
    if cl.isdigit() and int(cl) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"文件超过 {UNLOCK_MAX_MB}MB 上限：大文件请用浏览器本地解锁（本地不限制大小）",
        )

    # 先按块收进列表，最后一次性 join：bytearray 反复 extend 会不断扩容拷贝，
    # 50MB 的文件能省下几十兆的中间内存和若干次 memcpy。
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(
                status_code=413,
                detail=f"文件超过 {UNLOCK_MAX_MB}MB 上限：大文件请用浏览器本地解锁",
            )
        chunks.append(chunk)
    if not size:
        raise HTTPException(status_code=400, detail="没有收到文件内容")

    payload = b"".join(chunks)
    chunks.clear()          # 立刻释放分块，解锁期间内存里只有一份输入
    del chunks

    res = await asyncio.to_thread(unlock_music.unlock, payload, filename)
    payload = b""           # 输入用完就放，解锁结果和输入不同时占内存
    if not res.get("status"):
        raise HTTPException(status_code=415, detail=str(res.get("message") or "不支持此文件格式"))

    data = res.get("data") or b""
    ext = str(res.get("ext") or "mp3")
    title = str(res.get("title") or "").strip()
    artist = str(res.get("artist") or "").strip()
    base_name = f"{artist} - {title}" if (artist and title) else (title or artist)
    if not base_name:
        base_name = filename.rsplit(".", 1)[0]
    out_name = _safe_download_name(base_name, ext)

    ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", out_name).strip("_") or f"unlocked.{ext}"
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(out_name, safe='')}"
    logger.info("[音乐解锁] 后端兜底成功 | 原文件=%s | 输出=%s | %sB",
                filename[-60:], out_name, len(data))
    return Response(
        content=data,
        media_type=str(res.get("mime") or "application/octet-stream"),
        headers={
            "Content-Disposition": disposition,
            "Content-Length": str(len(data)),
            "Cache-Control": "no-store",
            "X-Unlock-Ext": ext,
            "X-Unlock-Mime": str(res.get("mime") or ""),
            "X-Unlock-Backend": "1",
        },
    )


# --------------------------------------------------------------------------- #
# 手机本地转换（本地模式）
#
# 思路：节点的 CPU 只用来"下载 + FFmpeg 转码"。手机现在跑得动 Web Audio 解码
# 和纯 JS 的 MP3 编码（lamejs + Web Worker），所以把转码整段挪到手机上：
#
#   1) POST /api/local/resolve   —— 只解析，拿到音频直链 + 标题/UP 主，不下载不落盘
#   2) GET  /api/local/stream    —— 音频字节透传（带 Referer，支持 Range），纯转发
#   3) 手机浏览器 fetch 这段字节 -> decodeAudioData 解码 -> Worker 里编码 MP3
#
# 节点只付出"中转字节"的带宽，不经手 FFmpeg，也不写磁盘；音质/文件名与节点模式一致。
# --------------------------------------------------------------------------- #
# 令牌签名密钥：两个节点（主节点 + 长沙节点）都要能校验同一个解析结果，
# 所以用同一个默认密钥，部署方可用环境变量覆盖。
LOCAL_SIGN_SECRET = (os.environ.get("BILI_LOCAL_SECRET") or "bili-audio-local-stream-v1").encode("utf-8")
LOCAL_TOKEN_TTL = 2 * 3600
LOCAL_STREAM_MAX_MB = max(8, int(os.environ.get("BILI_LOCAL_STREAM_MAX_MB", "120") or 120))
# 解析并发不要太高：本地模式一次点 20 首，前端会逐首串行，这里只挡异常并发
_LOCAL_RESOLVE_SEM = threading.BoundedSemaphore(3)
_LOCAL_SESS: Optional["requests.Session"] = None
_LOCAL_SESS_LOCK = threading.Lock()
VENDOR_DIR = BASE_DIR / "vendor"
VENDOR_FILES = {"lame.min.js": "application/javascript; charset=utf-8"}


def _local_sign(url: str, ttl: float = LOCAL_TOKEN_TTL) -> str:
    """把音频直链签成短时令牌：只有本服务解析出来的地址才能被透传。"""
    exp = int(time.time() + ttl)
    raw = base64.urlsafe_b64encode(f"{exp}\n{url}".encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(LOCAL_SIGN_SECRET, raw.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return raw + "." + sig


def _local_verify(token: str) -> Optional[str]:
    """校验令牌并取回音频直链；过期、被改、格式不对一律返回 None。"""
    try:
        raw, sig = (token or "").split(".", 1)
    except ValueError:
        return None
    want = hmac.new(LOCAL_SIGN_SECRET, raw.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, want):
        return None
    try:
        padded = raw + "=" * (-len(raw) % 4)
        exp_s, url = base64.urlsafe_b64decode(padded).decode("utf-8").split("\n", 1)
        if int(exp_s) < time.time():
            return None
        return url
    except Exception:  # noqa: BLE001 —— 畸形令牌直接当无效
        return None


def _local_session() -> "requests.Session":
    """透传音频流用的独立连接池：不和接口/封面抢连接。"""
    global _LOCAL_SESS
    with _LOCAL_SESS_LOCK:
        if _LOCAL_SESS is None:
            _LOCAL_SESS = _new_bili_session()
        return _LOCAL_SESS


class LocalResolveRequest(BaseModel):
    url: str = PydanticField(..., description="B 站视频链接或 BV 号", max_length=500)
    verify_token: str = PydanticField(default="", max_length=600, description="人机验证令牌")


def _pick_local_stream(info: Dict[str, Any]) -> Tuple[str, str, int]:
    """
    从 yt-dlp 的 info 里挑一条"手机浏览器最解得起"的音频流。

    优先 m4a/mp4（AAC）：iOS Safari / 安卓 Chrome 的 decodeAudioData 对 AAC 支持最稳；
    FLAC/opus 很多手机解不了，实在只有这些也照样返回，前端解码失败会降级为直接存原文件。
    """
    stream_url = str(info.get("url") or "")
    ext = str(info.get("ext") or "m4a").lower()
    size = int(info.get("filesize") or info.get("filesize_approx") or 0)
    if not stream_url:
        fmts = [f for f in (info.get("formats") or []) if f and f.get("url")]
        audio = [
            f for f in fmts
            if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")
        ]
        if not audio:
            raise HTTPException(status_code=502, detail="没有找到可用的音频流")
        audio.sort(
            key=lambda f: (
                1 if str(f.get("ext") or "").lower() in ("m4a", "mp4") else 0,
                float(f.get("tbr") or f.get("abr") or 0),
            ),
            reverse=True,
        )
        pick = audio[0]
        stream_url = str(pick.get("url") or "")
        ext = str(pick.get("ext") or ext).lower()
        size = int(pick.get("filesize") or pick.get("filesize_approx") or size or 0)
    if not stream_url:
        raise HTTPException(status_code=502, detail="没有找到可用的音频流")
    if not stream_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=502, detail="音频流地址异常")
    return stream_url, ext, size


def _resolve_local_audio(url: str, sid: str = "") -> Dict[str, Any]:
    """只解析不下载：优先纯 API（秒级、绕开网页 412），返回标题/UP 主/时长 + 签名音频流路径。"""
    api_err: Optional[BaseException] = None
    try:
        info = _api_parse_info(url, sid=sid, quality="0")
        stream_url, ext, size = _pick_local_stream(info)
        logger.info("[本地转换] 纯API解析成功 | %s | %s | 格式=%s | 大小=%s",
                    (info.get("title") or "")[:30], info.get("uploader") or "", ext,
                    f"{size / 1048576:.1f}MB" if size else "?")
        return {
            "title": str(info.get("title") or ""),
            "uploader": str(info.get("uploader") or ""),
            "duration": int(info.get("duration") or 0),
            "ext": ext,
            "size": size,
            "stream": "/api/local/stream?t=" + _local_sign(stream_url),
        }
    except Exception as exc:  # noqa: BLE001
        api_err = exc
        logger.info("[本地转换] 纯 API 解析未成功（%s），尝试 yt-dlp 回退", str(exc)[:120])

    remain = _risk_remain()
    if remain > 0:
        raise HTTPException(
            status_code=429,
            detail=f"纯接口解析暂不可用且节点处于风控冷却（约 {remain // 60} 分 {remain % 60} 秒），请稍后再试",
        )
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "retries": 2,
        # 只要音频流；优先 m4a/mp4（AAC）
        "format": "bestaudio[ext=m4a]/bestaudio[ext=mp4]/bestaudio/best",
        "logger": _YdlLogger("local"),
    }
    cookie = ensure_runtime_cookie_file(sid)
    if cookie:
        opts["cookiefile"] = cookie

    with _LOCAL_RESOLVE_SEM:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as exc:
            error_type, friendly = _classify_error(str(exc))
            logger.warning("[本地转换] 解析失败 | %s | %s", url, str(exc)[:200])
            if error_type == "risk":
                wait = _enter_risk_cooldown()
                raise HTTPException(
                    status_code=429,
                    detail=f"{friendly}（已自动暂停后续任务 {wait // 60} 分钟）",
                )
            # 业务解析失败返回 422：避免 Cloudflare 把源站 502 替换成 HTML 错误页而丢失 detail
            raise HTTPException(status_code=422, detail=friendly)

    if not info:
        raise HTTPException(status_code=422, detail="解析不到视频信息（纯接口与 yt-dlp 均未拿到数据）")
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        info = entries[0] if entries else info

    stream_url, ext, size = _pick_local_stream(info)
    uploader = str(info.get("uploader") or info.get("channel") or info.get("creator") or "").strip()
    title = str(info.get("title") or "").strip()
    duration = int(info.get("duration") or 0)

    logger.info(
        "[本地转换] 解析成功 | %s | %s | 时长=%ss | 大小=%sMB | 格式=%s",
        title[:40] or "(无标题)", uploader[:20] or "(无UP主)", duration,
        f"{size / 1024 / 1024:.1f}" if size else "?",
        ext,
    )
    return {
        "title": title,
        "uploader": uploader,
        "duration": duration,
        "ext": ext,
        "size": size,
        "stream": "/api/local/stream?t=" + _local_sign(stream_url),
    }



# --------------------------------------------------------------------------- #
# 直连 M4A（浏览器直接下载 B 站原始音频）
# --------------------------------------------------------------------------- #
_DIRECT_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_DIRECT_CACHE_LOCK = threading.Lock()
_DIRECT_CACHE_TTL = 300


def _resolve_direct_audio(url: str, sid: str = "") -> Dict[str, Any]:
    """只解析 B 站音频直链列表：优先纯 API（带主+备 CDN 与签名中转兜底），文件由浏览器直连 CDN 下载。"""
    cache_key = f"{int(_is_logged_in(sid))}:{url}"
    with _DIRECT_CACHE_LOCK:
        hit = _DIRECT_CACHE.get(cache_key)
        if hit and (time.time() - hit[0]) < _DIRECT_CACHE_TTL:
            return hit[1]

    try:
        info = _api_parse_info(url, sid=sid, quality="0")
        audios: List[Dict[str, Any]] = []
        seen_primary = set()
        # 按 m4a 优先 + 码率从高到低排列，方便前端与日志查看
        raw_list = sorted(info["_audios"],
                          key=lambda a: (1 if a.get("ext") == "m4a" else 0, float(a.get("abr") or 0)),
                          reverse=True)
        for a in raw_list:
            u0 = a["urls"][0]
            if u0 in seen_primary:
                continue
            seen_primary.add(u0)
            ext = a["ext"]
            if ext == "mp4":
                ext = "m4a"
            # flac 原文件浏览器直接存 .flac（不是 m4a），AAC 统一存 m4a
            audios.append({
                "id": a["id"], "ext": ext, "abr": float(a.get("abr") or 0),
                "filesize": int(a.get("filesize") or 0), "codecs": a.get("codecs") or "",
                "urls": list(a["urls"]),
                # 节点签名透传兜底：浏览器直连 CDN 跨域被拦时可无转码中转字节
                "stream": "/api/local/stream?t=" + _local_sign(u0),
            })
        if audios:
            result = {
                "title": str(info.get("title") or "").strip(),
                "uploader": str(info.get("uploader") or "").strip(),
                "duration": int(info.get("duration") or 0),
                "ext": audios[0]["ext"],
                "audios": audios[:8],
                "via": "api",
            }
            with _DIRECT_CACHE_LOCK:
                _DIRECT_CACHE[cache_key] = (time.time(), result)
                if len(_DIRECT_CACHE) > 200:
                    oldest = sorted(_DIRECT_CACHE.items(), key=lambda kv: kv[1][0])[:50]
                    for k, _ in oldest:
                        _DIRECT_CACHE.pop(k, None)
            logger.info(
                "[直连M4A] 纯API解析成功 | %s | %s | 流数=%s | 最高=%s (%skb)",
                result["title"][:40] or "(无标题)", result["uploader"][:20] or "(无UP主)",
                len(audios), result["audios"][0]["ext"], int(result["audios"][0]["abr"]),
            )
            return result
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.info("[直连M4A] 纯 API 解析未成功（%s），回退 yt-dlp", str(exc)[:120])

    remain = _risk_remain()
    if remain > 0:
        raise HTTPException(
            status_code=429,
            detail=f"纯接口解析暂不可用且节点风控冷却中（约 {remain // 60} 分 {remain % 60} 秒后解除），请稍后再试",
        )
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "retries": 2,
        "format": "bestaudio/best",
        "logger": _YdlLogger("direct"),
    }
    cookie = ensure_runtime_cookie_file(sid)
    if cookie:
        opts["cookiefile"] = cookie

    with _LOCAL_RESOLVE_SEM:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as exc:
            error_type, friendly = _classify_error(str(exc))
            logger.warning("[直连M4A] 解析失败 | %s | %s", url, str(exc)[:200])
            if error_type == "risk":
                wait = _enter_risk_cooldown()
                raise HTTPException(
                    status_code=429,
                    detail=f"{friendly}（已自动暂停后续任务 {wait // 60} 分钟）",
                )
            # 业务解析失败返回 422：避免 Cloudflare 把源站 502 替换成 HTML 错误页而丢失 detail
            raise HTTPException(status_code=422, detail=friendly)

    if not info:
        raise HTTPException(status_code=422, detail="解析不到视频信息（纯接口与 yt-dlp 均未拿到数据）")
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        info = entries[0] if entries else info

    def _valid_url(u: Any) -> bool:
        return isinstance(u, str) and u.startswith(("http://", "https://"))

    cand: List[Dict[str, Any]] = []
    for f in (info.get("formats") or []):
        if not isinstance(f, dict):
            continue
        if f.get("vcodec") not in (None, "none"):
            continue
        if f.get("acodec") in (None, "none"):
            continue
        if not _valid_url(f.get("url")):
            continue
        cand.append(f)
    if not cand and _valid_url(info.get("url")):
        cand.append(info)

    def _score(f: Dict[str, Any]) -> Tuple[int, float]:
        ext = str(f.get("ext") or "").lower()
        abr = float(f.get("abr") or f.get("tbr") or 0)
        return (1 if ext in ("m4a", "mp4") else 0, abr)

    cand.sort(key=_score, reverse=True)

    audios: List[Dict[str, Any]] = []
    seen_urls = set()
    for f in cand:
        u = str(f.get("url") or "")
        if not _valid_url(u) or u in seen_urls:
            continue
        seen_urls.add(u)
        audios.append({
            "id": str(f.get("format_id") or ""),
            "ext": str(f.get("ext") or "m4a").lower(),
            "abr": float(f.get("abr") or f.get("tbr") or 0),
            "filesize": int(f.get("filesize") or f.get("filesize_approx") or 0),
            "codecs": str(f.get("acodec") or ""),
            "urls": [u],
            "stream": "/api/local/stream?t=" + _local_sign(u),
        })
        if len(audios) >= 8:
            break

    if not audios:
        raise HTTPException(status_code=422, detail="没有找到可直连的音频流")

    result = {
        "title": str(info.get("title") or "").strip(),
        "uploader": str(info.get("uploader") or info.get("channel") or info.get("creator") or "").strip(),
        "duration": int(info.get("duration") or 0),
        "ext": audios[0]["ext"],
        "audios": audios,
        "via": "ytdlp",
    }
    with _DIRECT_CACHE_LOCK:
        _DIRECT_CACHE[cache_key] = (time.time(), result)
        if len(_DIRECT_CACHE) > 200:
            oldest = sorted(_DIRECT_CACHE.items(), key=lambda kv: kv[1][0])[:50]
            for k, _ in oldest:
                _DIRECT_CACHE.pop(k, None)
    logger.info(
        "[直连M4A] 解析成功 | %s | %s | 候选流=%s | 最高=%s (%s)",
        result["title"][:40] or "(无标题)", result["uploader"][:20] or "(无UP主)",
        len(audios), audios[0]["ext"], int(audios[0]["abr"]),
    )
    return result


class VideoInfoRequest(BaseModel):
    url: str = PydanticField(..., description="B 站视频链接或 BV 号", max_length=500)


_VIDEO_INFO_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_VIDEO_INFO_LOCK = threading.Lock()
_VIDEO_INFO_TTL = 600


def _fetch_video_info(url: str, sid: str = "") -> Dict[str, Any]:
    """解析视频标题/时长，并尝试读取 UP 主在 B 站分好的章节（view_points）。"""
    now = time.time()
    with _VIDEO_INFO_LOCK:
        hit = _VIDEO_INFO_CACHE.get(url)
        if hit and now - hit[0] < _VIDEO_INFO_TTL:
            return dict(hit[1])
        m0 = re.search(r"BV[0-9A-Za-z]{10}", url)
        if m0:
            hit = _VIDEO_INFO_CACHE.get("bvid:" + m0.group(0))
            if hit and now - hit[0] < _VIDEO_INFO_TTL:
                return dict(hit[1])

    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 15,
        "retries": 2,
        "format": "bestaudio/best",
    }
    cookie = ensure_runtime_cookie_file(sid)
    if cookie:
        opts["cookiefile"] = cookie

    info: Optional[Dict[str, Any]] = None
    try:
        info = _api_parse_info(url, sid=sid, quality="0")
    except Exception as exc:  # noqa: BLE001
        logger.info("[视频信息] 纯 API 解析未成功（%s），回退 yt-dlp", str(exc)[:100])
    if info is None:
        with _LOCAL_RESOLVE_SEM:
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
            except yt_dlp.utils.DownloadError as exc:
                error_type, friendly = _classify_error(str(exc))
                logger.warning("[视频信息] 解析失败 | %s | %s", url, str(exc)[:200])
                if error_type == "risk":
                    # 只是读取章节元信息，不触发全局风控冷却（避免打字时把提取功能一起锁住）
                    raise HTTPException(status_code=429, detail=friendly)
            # 业务解析失败返回 422：避免 Cloudflare 把源站 502 替换成 HTML 错误页而丢失 detail
            raise HTTPException(status_code=422, detail=friendly)

    if not info:
        raise HTTPException(status_code=422, detail="解析不到视频信息（纯接口与 yt-dlp 均未拿到数据）")
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        info = entries[0] if entries else info

    raw_id = str(info.get("id") or "").strip()
    # 短链/多P 视频 yt-dlp 的 id 可能是 "BV1HZKAepEie_p1" 这种带 _pN 后缀的形式，
    # 必须还原成标准 12 位 BV 号，否则下面调用 B 站章节接口会被正则挡掉。
    m_bv = re.search(r"BV[0-9A-Za-z]{10}", raw_id) or re.search(r"BV[0-9A-Za-z]{10}", url)
    bvid = m_bv.group(0) if m_bv else raw_id
    cid = info.get("cid")
    title = str(info.get("title") or "").strip()
    uploader = str(info.get("uploader") or info.get("channel") or info.get("creator") or "").strip()
    duration = int(info.get("duration") or 0)
    chapters: List[Dict[str, Any]] = []

    try:
        sess = _new_bili_session()
        cookie_hdr = _cookie_header_from_dict(_session_cookies(sid))
        if not cookie_hdr:
            cookie_hdr = _cookie_header_from_netscape(cookie)
        headers: Dict[str, str] = _api_headers(bvid if re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid or "") else "", sid)
        if cookie_hdr and "SESSDATA" not in (headers.get("Cookie") or ""):
            headers["Cookie"] = (headers.get("Cookie", "") + "; " + cookie_hdr).strip("; ")
        if re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
            rv = sess.get("https://api.bilibili.com/x/web-interface/view",
                          params={"bvid": bvid}, headers=headers, timeout=10)
            view = rv.json() if rv.status_code == 200 else {}
            data = view.get("data") or {}
            if not cid:
                cid = data.get("cid")
            if not duration:
                duration = int(data.get("duration") or 0)
            if not title:
                title = str(data.get("title") or "")
            if not uploader:
                uploader = str(((data.get("owner") or {}).get("name")) or "")
        if cid:
            rp = sess.get("https://api.bilibili.com/x/player/v2",
                          params={"bvid": bvid, "cid": cid}, headers=headers, timeout=10)
            pdata = (rp.json() if rp.status_code == 200 else {}).get("data") or {}
            raw_points = pdata.get("view_points") or []
            for pt in raw_points if isinstance(raw_points, list) else []:
                if not isinstance(pt, dict):
                    continue
                try:
                    a = int(pt.get("from"))
                    b = int(pt.get("to"))
                except (TypeError, ValueError):
                    continue
                if duration and b > duration:
                    b = duration
                if b <= a:
                    continue
                chapters.append({
                    "start": a,
                    "end": b,
                    "title": str(pt.get("content") or "").strip()[:60],
                })
            chapters.sort(key=lambda x: x["start"])
    except Exception as exc:  # noqa: BLE001 —— 章节拿不到不影响解析
        logger.warning("[视频信息] 读取 UP 主分段失败（忽略）：%s", exc)

    result = {
        "url": url,
        "bvid": bvid,
        "cid": int(cid or 0),
        "title": title,
        "uploader": uploader,
        "duration": duration,
        "chapters": chapters,
    }
    with _VIDEO_INFO_LOCK:
        if len(_VIDEO_INFO_CACHE) > 500:
            oldest = sorted(_VIDEO_INFO_CACHE.items(), key=lambda kv: kv[1][0])[:100]
            for k, _ in oldest:
                _VIDEO_INFO_CACHE.pop(k, None)
        _VIDEO_INFO_CACHE[url] = (now, result)
        if bvid:
            _VIDEO_INFO_CACHE["bvid:" + bvid] = (now, result)
    return dict(result)


@app.post("/api/video/info")
async def video_info(payload: VideoInfoRequest, request: Request):
    """给前端的视频信息接口：时长 + UP 主已分好的章节（用于分段下载自动填入）。"""
    url = _normalize_url(payload.url)
    remain = _risk_remain()
    if remain > 0:
        raise HTTPException(
            status_code=429,
            detail=f"B 站风控冷却中（约 {remain // 60} 分 {remain % 60} 秒后解除），请稍后再试",
        )
    data = await asyncio.to_thread(_fetch_video_info, url, _sid_from_request(request))
    return data


@app.post("/api/local/resolve")
async def local_resolve(payload: LocalResolveRequest, request: Request):
    """手机本地转换第一步：解析视频信息并给出短时音频流地址（不下载、不转码、不落盘）。"""
    url = _normalize_url(payload.url)
    sid = _sid_from_request(request)
    _ensure_human_verified(request, payload.verify_token, sid)   # 本地提取同样要人机验证
    # 不在路由层一刀切拦截风控冷却：纯 API 通道健康时直接放行；
    # 只有纯 API 失败需要回退 yt-dlp 时，解析函数内部才会检查冷却并返回 429。
    meta = await asyncio.to_thread(_resolve_local_audio, url, sid)
    if admin_store is not None:
        admin_store.log_event("local", _client_ip(request), url=url, title=meta.get("title") or "",
                              sid=sid[:8], quality=meta.get("ext") or "")
    return meta



class DirectResolveRequest(BaseModel):
    url: str = PydanticField(..., description="B 站视频链接或 BV 号", max_length=500)
    verify_token: str = PydanticField(default="", max_length=600, description="人机验证令牌")


@app.post("/api/direct/resolve")
async def direct_resolve(payload: DirectResolveRequest, request: Request):
    """直连 M4A：只返回音频直链列表，文件由浏览器直接下载（节点不碰音频字节）。"""
    url = _normalize_url(payload.url)
    sid = _sid_from_request(request)
    _ensure_human_verified(request, payload.verify_token, sid)
    # 纯 API 解析不受网页抓取冷却误伤；仅当回退 yt-dlp 时才在函数内部检查冷却
    meta = await asyncio.to_thread(_resolve_direct_audio, url, sid)
    return meta


def _open_local_upstream(target: str, headers: Dict[str, str]) -> "requests.Response":
    """向上游音频源发起流式 GET；连不上统一翻成 502 中文提示。"""
    try:
        return _local_session().get(target, headers=headers, stream=True, timeout=(8, 30))
    except requests.RequestException as exc:  # noqa: PERF203
        logger.warning("[本地转换] 音频源连接失败：%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="音频源网络超时，请检查网络后重试")


@app.get("/api/local/stream")
async def local_stream(t: str, request: Request):
    """
    音频字节透传（本地模式专用）：节点只转发字节，不解码不转码不落盘。

    * 目标地址来自 HMAC 签名令牌，外部无法用它去拉任意 URL（防 SSRF）
    * 透传 Range / Content-Range，断点续传与浏览器分段请求都能用
    """
    target = _local_verify(t)
    if not target:
        raise HTTPException(status_code=400, detail="音频链接已过期，请重新提交该视频")
    if not target.startswith(("https://", "http://")):
        raise HTTPException(status_code=400, detail="音频地址无效")

    headers = {
        "User-Agent": BROWSER_UA,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
        "Accept": "*/*",
        # 二进制音频流不要压缩，否则 Content-Length 和实际字节数可能不一致
        "Accept-Encoding": "identity",
    }
    rng = (request.headers.get("range") or "").strip()
    if rng:
        headers["Range"] = rng

    resp = await asyncio.to_thread(_open_local_upstream, target, headers)
    status = resp.status_code
    if status in (401, 403, 412):
        resp.close()
        raise HTTPException(status_code=502, detail="B 站拒绝了这次音频请求（可能需要登录或触发了风控），请稍后重试")
    if status not in (200, 206):
        resp.close()
        raise HTTPException(status_code=502, detail=f"音频源返回异常状态（HTTP {status}）")

    limit = LOCAL_STREAM_MAX_MB * 1024 * 1024
    declared = int(resp.headers.get("Content-Length") or 0)
    if declared > limit:
        resp.close()
        raise HTTPException(status_code=413, detail="音频文件超过透传大小上限")

    out_headers: Dict[str, str] = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    for name in ("Content-Range", "Accept-Ranges", "Content-Length"):
        value = resp.headers.get(name)
        if value:
            out_headers[name] = value

    def _iter_bytes():
        sent = 0
        try:
            for chunk in resp.iter_content(64 * 1024):
                if not chunk:
                    continue
                sent += len(chunk)
                if sent > limit:          # 上游没给 Content-Length 时也要有上限
                    break
                yield chunk
        except Exception:  # noqa: BLE001 —— 客户端断开或上游中断，静默结束
            pass
        finally:
            resp.close()

    return StreamingResponse(
        _iter_bytes(),
        status_code=status,
        media_type=resp.headers.get("Content-Type") or "audio/mp4",
        headers=out_headers,
    )


# --------------------------------------------------------------------------- #
# 邮箱绑定 / 验证码登录（Resend）+ 任务完成邮件提醒
#
#   1) POST /api/email/send-code   发 6 位验证码（邮箱 60s/条、每小时 6 条；IP 每小时 20 条）
#   2) POST /api/email/verify      校验验证码 -> 把邮箱绑定到当前浏览器会话（= 邮箱验证码登录）
#   3) 提交任务时带 notify_email=true -> 转换完成后自动把下载链接发到绑定邮箱
#      完成后还可以点任务行上的「发到邮箱」重发：POST /api/task/{id}/notify
# 发信放在后台线程里，不拖慢接口；没配 Resend 密钥时返回明确的中文提示。
# --------------------------------------------------------------------------- #
class EmailSendRequest(BaseModel):
    email: str = PydanticField(..., description="邮箱", max_length=254)


class EmailVerifyRequest(BaseModel):
    email: str = PydanticField(..., description="邮箱", max_length=254)
    code: str = PydanticField(..., description="6 位验证码", max_length=12)


def _mail_ready() -> bool:
    return mail_service is not None and mail_service.available()


def _sync_email_link(sid: str) -> None:
    """
    会话同时有「已绑定邮箱」和「B 站登录态」时，把 B 站账号和邮箱关联起来。

    关联之后，在任何设备上用这个邮箱 + 验证码登录，后端会自动把 B 站登录态
    还原到当前会话（见 _auto_restore_bili_from_email）。
    """
    if mail_service is None or not sid:
        return
    email = mail_service.session_email(sid)
    if not email:
        return
    data = _load_session(sid)
    cookies = dict(data.get("cookies") or {})
    if not cookies.get("SESSDATA"):
        return
    uname = str(data.get("uname") or "")
    mid = str(data.get("mid") or cookies.get("DedeUserID") or "")
    if mail_service.link_bili_account(email, cookies, uname, mid):
        # 显式登录（扫码/管理员/邮箱验证码）过 B 站 -> 重新允许"邮箱登录自动带出"
        mail_service.set_session_auto_bili(sid, True)
        logger.info("[邮箱] 已关联 B 站账号 | 邮箱=%s | UP=%s",
                    mail_service.mask_email(email), uname or "(未知)")


def _auto_restore_bili_from_email(sid: str) -> bool:
    """
    当前会话还没登录 B 站，但它绑定的邮箱关联过 B 站账号 -> 自动还原登录态。
    返回是否真的还原了（调用方据此更新日志/响应）。
    """
    if mail_service is None or not sid:
        return False
    sess = _load_session(sid)
    if (sess.get("cookies") or {}).get("SESSDATA"):
        return False                       # 当前会话已经有 B 站登录态，不动它
    email = mail_service.session_email(sid)
    if not email:
        return False
    if not mail_service.auto_bili_allowed(sid):
        return False                       # 用户主动退过 B 站登录，等下一次显式登录再开
    linked = mail_service.load_bili_account(email)
    if not linked:
        return False
    _save_session(
        sid, linked["cookies"],
        uname=linked["uname"],
        mid=linked["mid"] or linked["cookies"].get("DedeUserID", ""),
    )
    try:
        _session_cookie_file(sid)
    except Exception as exc:  # noqa: BLE001 —— cookie 文件生成失败不影响内存里的会话
        logger.warning("[邮箱] 自动还原后写 cookies.txt 失败：%s", exc)
    logger.info("[邮箱] 邮箱验证码登录，自动还原 B 站登录态 | 邮箱=%s | UP=%s",
                mail_service.mask_email(email), linked["uname"] or "(未知)")
    return True


# --------------------------------------------------------------------------- #
# 批量任务收尾：整批全部转换完 -> 合并成一封邮件发全部下载链接 -> 再保留 10 分钟
#
# 前端同一批提交带同一个 batch_id + batch_total，提交完调用
# POST /api/batch/{batch_id}/seal 告知"实际成功创建了哪些任务"。
# 每个任务结束只登记状态；等这一批全部 done/error 后：
#   * 一次性把所有成功文件的下载链接合并成一封邮件发出（不逐个发）
#   * 从这一刻起每个文件保留 FILE_TTL_MIN 分钟（默认 10 分钟）后清理
# 单任务（重试 / 旧版前端没有 batch_id）走同一套逻辑，只是批次里只有 1 个任务。
# --------------------------------------------------------------------------- #
@dataclass
class BatchState:
    key: str
    batch_id: str
    sid: str
    email: str = ""
    expected_total: int = 0
    task_ids: List[str] = field(default_factory=list)
    sealed: bool = False
    finalized: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


BATCHES: Dict[str, BatchState] = {}
_BATCH_LOCK = threading.Lock()
_BATCH_KEEP_SEC = 6 * 3600
_BATCH_MAX = 500


def _clean_batch_id(raw: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_.:-]+", "", str(raw or ""))[:64]


def _batch_key(sid: str, batch_id: str) -> str:
    return f"{(sid or '')[:64]}|{batch_id}"


def _prune_batches_locked(now: float) -> None:
    stale = [k for k, b in BATCHES.items() if now - b.created_at > _BATCH_KEEP_SEC]
    for k in stale:
        BATCHES.pop(k, None)
    if len(BATCHES) > _BATCH_MAX:
        ordered = sorted(BATCHES.values(), key=lambda b: b.created_at)
        for b in ordered[: len(BATCHES) - _BATCH_MAX]:
            BATCHES.pop(b.key, None)


def _register_batch_task(task: TaskState, raw_batch_id: str,
                         batch_total: int, notify_email: str) -> None:
    batch_id = _clean_batch_id(raw_batch_id)
    if not batch_id:
        return
    try:
        total = int(batch_total or 0)
    except (TypeError, ValueError):
        total = 0
    total = max(1, min(total or 1, MAX_BATCH_URLS))
    key = _batch_key(task.sid, batch_id)
    now = time.time()
    with _BATCH_LOCK:
        _prune_batches_locked(now)
        batch = BATCHES.get(key)
        if batch is not None and batch.finalized:
            return                     # 同一 batch_id 迟到的新任务按单任务处理
        if batch is None:
            batch = BatchState(
                key=key, batch_id=batch_id, sid=task.sid or "",
                email=notify_email or "", expected_total=total,
                created_at=now, updated_at=now,
            )
            BATCHES[key] = batch
        else:
            if total > batch.expected_total:
                batch.expected_total = total
            if notify_email and not batch.email:
                batch.email = notify_email
        if task.task_id not in batch.task_ids:
            batch.task_ids.append(task.task_id)
        batch.updated_at = now
    _update(task.task_id, batch_id=batch_id, batch_total=total)


def _batch_pending(task: TaskState) -> bool:
    """该任务所在批次是否还没收尾（前端据此把按钮显示为"完成后统一发"）。"""
    if not task.batch_id:
        return False
    with _BATCH_LOCK:
        batch = BATCHES.get(_batch_key(task.sid, task.batch_id))
        return bool(batch is not None and not batch.finalized)


def _task_mail_item(task: TaskState) -> Optional[Dict[str, Any]]:
    """已完成任务的邮件条目；文件不在了返回 None。"""
    if task.status != "done":
        return None
    path = task.file_path
    if path is None or not path.exists():
        return None
    size_mb = 0.0
    try:
        size_mb = path.stat().st_size / 1024 / 1024
    except OSError:
        pass
    return {
        "title": task.title or task.filename or "音频",
        "filename": task.filename or path.name,
        "download_path": _download_url(task),
        "size_mb": size_mb,
        "quality_label": _quality_label(task.quality),
    }


def _finalize_batch_tasks(task_ids: List[str], email: str) -> None:
    """一批任务全部结束：统一起算 10 分钟保留期，并把所有下载链接合并成一封邮件。"""
    expire_at = time.time() + FILE_TTL_SECONDS
    tasks: List[TaskState] = []
    for tid in task_ids:
        task = _get(tid)
        if task is None:
            continue
        tasks.append(task)
        _update(tid, expire_at=expire_at)
    done_pairs: List[Tuple[TaskState, Dict[str, Any]]] = []
    failed = 0
    for task in tasks:
        if task.status != "done":
            failed += 1
            continue
        item = _task_mail_item(task)
        if item:
            done_pairs.append((task, item))
    if not email or mail_service is None or not done_pairs:
        return
    ok, msg = mail_service.send_download_links(
        email, [item for _, item in done_pairs], failed_count=failed
    )
    if ok:
        for task, _ in done_pairs:
            _update(task.task_id, emailed=True)
        logger.info(
            "[邮件] 全部转换完成，合并发送 %s 个下载链接 -> %s（失败 %s 个）",
            len(done_pairs), mail_service.mask_email(email), failed,
        )
    else:
        logger.warning(
            "[邮件] 合并下载链接发送失败（%s 个链接）-> %s：%s",
            len(done_pairs), mail_service.mask_email(email), msg,
        )


def _maybe_finalize_batch(key: str) -> None:
    """尝试收尾批次：所有预期任务都已登记且全部结束才发合并邮件（只执行一次）。"""
    with _BATCH_LOCK:
        batch = BATCHES.get(key)
        if batch is None or batch.finalized:
            return
        task_ids = list(batch.task_ids)
        expected = batch.expected_total or len(task_ids)
        if not task_ids:
            return
        if not batch.sealed and len(task_ids) < expected:
            return
    live = [t for t in (_get(tid) for tid in task_ids) if t is not None]
    if any(t.status not in _FINISHED_STATUS for t in live):
        return
    with _BATCH_LOCK:
        batch = BATCHES.get(key)
        if batch is None or batch.finalized:
            return
        if list(batch.task_ids) != task_ids:
            return                     # 又有新任务登记，等它结束时会再次触发
        batch.finalized = True
        batch.updated_at = time.time()
        email = batch.email
    _finalize_batch_tasks(task_ids, email)


def _on_task_finished(task_id: str) -> None:
    """任务进入 done/error 后的统一收尾入口（在后台线程执行）。"""
    task = _get(task_id)
    if task is None:
        return
    if task.batch_id:
        key = _batch_key(task.sid, task.batch_id)
        with _BATCH_LOCK:
            exists = key in BATCHES
        if exists:
            _maybe_finalize_batch(key)
            return
    # 没有 batch_id（单任务 / 重试 / 旧前端）：立即按单元素批次收尾
    _finalize_batch_tasks([task_id], task.notify_email if task.status == "done" else "")


def _task_finished_safe(task_id: str) -> None:
    try:
        _on_task_finished(task_id)
    except Exception:  # noqa: BLE001
        logger.exception("[邮件] 任务完成收尾异常 task=%s", task_id)


def _auto_seal_pending_batches() -> None:
    """兜底：前端漏调 seal（提交中途关页等）时，已登记任务全部结束且 60 秒无新任务后自动封批。"""
    now = time.time()
    candidates: List[str] = []
    with _BATCH_LOCK:
        for batch in BATCHES.values():
            if batch.finalized or batch.sealed or not batch.task_ids:
                continue
            if len(batch.task_ids) >= batch.expected_total:
                continue
            if now - batch.updated_at < 60:
                continue
            candidates.append(batch.key)
    for key in candidates:
        with _BATCH_LOCK:
            batch = BATCHES.get(key)
            if batch is None or batch.finalized or batch.sealed:
                continue
            task_ids = list(batch.task_ids)
        tasks = [_get(tid) for tid in task_ids]
        if any(t is not None and t.status not in _FINISHED_STATUS for t in tasks):
            continue
        with _BATCH_LOCK:
            batch = BATCHES.get(key)
            if batch is None or batch.finalized or batch.sealed:
                continue
            batch.sealed = True
            batch.expected_total = len(batch.task_ids)
            batch.updated_at = time.time()
        _maybe_finalize_batch(key)


def _seal_batch(sid: str, raw_batch_id: str) -> None:
    batch_id = _clean_batch_id(raw_batch_id)
    if not batch_id:
        return
    key = _batch_key(sid, batch_id)
    with _BATCH_LOCK:
        batch = BATCHES.get(key)
        if batch is None or batch.finalized:
            return
        if not batch.sealed:
            batch.sealed = True
            batch.expected_total = len(batch.task_ids)
            batch.updated_at = time.time()
    _maybe_finalize_batch(key)


def _send_task_link_mail(task: TaskState, email: str) -> Tuple[bool, str]:
    """把某个已完成任务的下载链接发到邮箱（单条，手动补发用）。"""
    if mail_service is None:
        return False, "邮件模块不可用"
    if task.status != "done":
        return False, "任务还没完成，完成后才能发送下载链接"
    item = _task_mail_item(task)
    if item is None:
        return False, f"文件已被清理（{FILE_TTL_MIN} 分钟有效期已过），请重新提取"
    ok, msg = mail_service.send_download_links(email, [item], failed_count=0)
    if ok:
        _update(task.task_id, emailed=True)
    return ok, msg


@app.get("/api/email/status")
async def email_status(request: Request):
    """当前浏览器会话的邮箱绑定状态。"""
    sid = _sid_from_request(request)
    email = mail_service.session_email(sid) if (mail_service is not None and sid) else ""
    return {
        "available": _mail_ready(),
        "bound": bool(email),
        "email": mail_service.mask_email(email) if email else "",
    }


@app.post("/api/email/send-code")
async def email_send_code(payload: EmailSendRequest, request: Request):
    """发送 6 位邮箱验证码（Resend）。"""
    if mail_service is None:
        raise HTTPException(status_code=503, detail="邮件模块不可用")
    ip = request.client.host if request.client else ""
    ok, msg, kind = await asyncio.to_thread(mail_service.send_code, payload.email, ip)
    if not ok:
        status = {"rate": 429, "unavailable": 503}.get(kind, 502 if kind == "fail" else 400)
        raise HTTPException(status_code=status, detail=msg)
    logger.info("[邮件] 验证码已发送 -> %s", mail_service.mask_email(str(payload.email).strip().lower()))
    return {"ok": True, "message": msg}


@app.post("/api/email/verify")
async def email_verify(payload: EmailVerifyRequest, request: Request):
    """校验验证码并把邮箱绑定到当前浏览器会话（即邮箱验证码登录）。"""
    if mail_service is None:
        raise HTTPException(status_code=503, detail="邮件模块不可用")
    sid = _sid_from_request(request)
    if not sid:
        raise HTTPException(status_code=400, detail="缺少浏览器会话标识，请刷新页面后重试")
    ok, msg = await asyncio.to_thread(mail_service.verify_code, payload.email, payload.code)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    email = mail_service.bind_session(sid, payload.email)
    if not email:
        raise HTTPException(status_code=400, detail="邮箱格式不正确")
    logger.info("[邮件] 邮箱绑定成功 | 会话=%s*** | 邮箱=%s", sid[:8], mail_service.mask_email(email))

    # 邮箱验证码登录后，B 站登录态自动处理：
    #   1) 当前会话已经扫码登录过 B 站 -> 把 B 站账号记到该邮箱名下（以后邮箱登录自动带出）
    #   2) 当前会话没有 B 站登录态，但该邮箱之前关联过 B 站账号 -> 自动还原登录
    await asyncio.to_thread(_sync_email_link, sid)
    restored = await asyncio.to_thread(_auto_restore_bili_from_email, sid)
    sess = _load_session(sid)
    bili_login = bool((sess.get("cookies") or {}).get("SESSDATA"))
    uname = str(sess.get("uname") or "")
    if bili_login:
        logger.info("[邮箱] 绑定后 B 站登录态就绪 | 自动还原=%s | UP=%s", restored, uname or "?")

    msg = "绑定成功"
    if restored:
        msg = f"绑定成功，已自动登录 B 站：{uname or '已关联账号'}" if uname else "绑定成功，已自动还原 B 站登录态"
    elif bili_login and uname:
        msg = f"绑定成功，已关联 B 站账号：{uname}"
    return {
        "ok": True,
        "message": msg,
        "email": mail_service.mask_email(email),
        "bili_auto_login": bool(restored),
        "bili_logged_in": bili_login,
        "bili_uname": uname,
    }


@app.post("/api/email/unbind")
async def email_unbind(request: Request):
    """解除当前会话的邮箱绑定，同时删除该邮箱与 B 站账号的关联（之后邮箱验证码不再带出 B 站登录）。"""
    sid = _sid_from_request(request)
    if mail_service is not None and sid:
        email = mail_service.session_email(sid)
        mail_service.unbind_session(sid)
        if email:
            mail_service.unlink_bili_account(email)
            logger.info("[邮箱] 解除绑定并删除 B 站账号关联 | 邮箱=%s", mail_service.mask_email(email))
    return {"ok": True}


@app.post("/api/batch/{batch_id}/seal")
async def batch_seal(batch_id: str, request: Request):
    """前端提交完一批任务后调用：告知实际已创建的任务数，触发整批完成检查。"""
    sid = _sid_from_request(request)
    await asyncio.to_thread(_seal_batch, sid, batch_id)
    return {"ok": True}


@app.post("/api/task/{task_id}/notify")
async def task_notify(task_id: str, request: Request):
    """把已完成任务的下载链接发到当前会话绑定的邮箱（可以重复点）。"""
    if mail_service is None:
        raise HTTPException(status_code=503, detail="邮件模块不可用")
    task = _get(task_id)
    sid = _sid_from_request(request)
    if not task or (task.sid or "") != sid:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    if task.batch_id:
        with _BATCH_LOCK:
            batch = BATCHES.get(_batch_key(task.sid, task.batch_id))
        if batch is not None and not batch.finalized:
            raise HTTPException(
                status_code=409,
                detail="本批任务全部完成后会自动合并成一封邮件发送全部下载链接，请稍候",
            )
    email = mail_service.session_email(sid)
    if not email:
        raise HTTPException(status_code=400, detail="请先绑定邮箱")
    ok, msg = await asyncio.to_thread(_send_task_link_mail, task, email)
    if not ok:
        status = 409 if ("没完成" in msg or "已清理" in msg) else 502
        raise HTTPException(status_code=status, detail=msg)
    if admin_store is not None:
        admin_store.log_event("email", _client_ip(request), task=task_id, title=task.filename or "")
    return {"ok": True, "message": f"下载链接已发送到 {mail_service.mask_email(email)}"}


@app.get("/vendor/{name}")
async def vendor_file(name: str):
    """前端懒加载的第三方库（目前只有 MP3 编码器 lamejs），长缓存、不进主页面。"""
    ctype = VENDOR_FILES.get(name)
    if not ctype:
        raise HTTPException(status_code=404, detail="not found")
    path = VENDOR_DIR / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(
        path,
        media_type=ctype,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/api/health")
async def health(request: Request):
    """简单的自检接口，方便排查"服务起来了但环境不对"的问题。"""
    ffmpeg_path = _ffmpeg_path_cached()
    snap = _QUEUE.snapshot()
    return {
        "status": "ok",
        "ffmpeg": ffmpeg_path,
        "ffmpeg_ok": bool(ffmpeg_path),
        "active_tasks": sum(1 for t in TASKS.values() if t.status not in ("done", "error")),
        "running": snap["running"],
        "waiting": snap["waiting"],
        "max_jobs": snap["max"],
        "queue": snap,
        "workers": _current_concurrency,
        "cpu": CAPACITY["cpu"],
        "mem_mb": CAPACITY["mem_mb"],
        "docs": str(request.base_url) + "docs",
    }


_DIAG_NET_SEM = threading.BoundedSemaphore(2)


def _diag_net_sync(sid: str = "") -> Dict[str, Any]:
    """同步探测出口网络（放线程里跑，绝不能阻塞事件循环）。"""
    if not _DIAG_NET_SEM.acquire(timeout=1.0):
        return {"error": "busy", "detail": "已有网络诊断在进行，请稍后再试"}
    try:
        sess = _new_bili_session()
        attached = 0
        for name, value in _session_cookies(sid).items():
            if name and value:
                sess.cookies.set(name, value, domain=".bilibili.com")
                attached += 1

        probe = [
            ("view_api", "https://api.bilibili.com/x/web-interface/view?bvid=BV1fYpn6SEk9"),
            ("home", "https://www.bilibili.com/"),
            ("playurl_page", "https://www.bilibili.com/video/BV1fYpn6SEk9"),
        ]
        results: Dict[str, Any] = {}
        for name, url in probe:
            started = time.time()
            try:
                resp = sess.get(url, timeout=(5, 8))
                text = resp.text or ""
                hit = re.search(r'"code"\s*:\s*(-?\d+)', text)
                results[name] = {
                    "http": resp.status_code,
                    "ms": round((time.time() - started) * 1000),
                    "code": hit.group(1) if (hit and name == "view_api") else "",
                    "head": text[:160].replace("\n", " "),
                }
            except Exception as exc:  # noqa: BLE001
                results[name] = {"error": type(exc).__name__, "detail": str(exc)[:160]}

        ip = ""
        for ip_url in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://api.ip.sb/ip"):
            try:
                ip = (sess.get(ip_url, timeout=4).text or "").strip()[:64]
                if ip:
                    break
            except Exception:  # noqa: BLE001
                continue

        code = str(results.get("view_api", {}).get("code") or "")
        return {
            "public_ip": ip,
            "proxy": BILI_PROXY or "(直连)",
            "cookies_used": attached,
            "view_api_code": code or "unparsed",
            "verdict": (
                "ok" if code == "0"
                else "blocked" if code in ("-412", "-352") or results.get("view_api", {}).get("http") in (412, 403)
                else "unknown"
            ),
            "results": results,
        }
    finally:
        _DIAG_NET_SEM.release()


@app.get("/api/diag/net")
async def diag_net(request: Request):
    """出口网络自检：放到线程池执行，避免同步 HTTP 探测卡住整个后端事件循环。"""
    sid = _sid_from_request(request)
    return await asyncio.to_thread(_diag_net_sync, sid)


@app.get("/api/diag")
async def diag(request: Request):
    """
    yt-dlp 版本/路径自检接口（排查 404 时第一步看这里）。

    最近任务只显示当前浏览器会话自己的，避免公网泄露别人的链接和文件名。
    """
    # 顺便探一下 youtube_dl 旧包是否存在（存在不代表一定劫持，但建议清理）
    try:
        import youtube_dl  # noqa: F401
        ydl_installed = True
        ydl_path = youtube_dl.__file__
    except ImportError:
        ydl_installed = False
        ydl_path = None

    sid = _sid_from_request(request)
    _ydl_ver, _ydl_path = _ytdlp_meta()
    return {
        "yt_dlp_version": _ydl_ver,
        "yt_dlp_path": _ydl_path,
        "youtube_dl_installed": ydl_installed,
        "youtube_dl_path": ydl_path,
        "ffmpeg_path": _ffmpeg_path_cached(),
        "cookies_browser": os.environ.get("BILI_COOKIES_BROWSER", ""),
        "cookies_file": os.environ.get("BILI_COOKIE_FILE", ""),
        "verbose": os.environ.get("BILI_VERBOSE") == "1",
        "active_tasks": sum(
            1 for t in TASKS.values()
            if t.status not in ("done", "error") and (t.sid or "") == sid
        ),
        # 最近 10 个任务：只给当前会话看，公网匿名请求看不到任何人的任务
        "recent_tasks": [
            {
                "task_id": t.task_id,
                "status": t.status,
                "quality": t.quality,
                "url": t.url,
                "filename": t.filename,
                "error": t.error,
                "error_type": t.error_type,
                "file_exists": bool(t.file_path and t.file_path.exists()),
                "age_sec": round(time.time() - t.created_at, 1),
            }
            for t in sorted(TASKS.values(), key=lambda x: x.created_at, reverse=True)
            if (t.sid or "") == sid
        ][:10],
    }


# --------------------------------------------------------------------------- #
# 站点配置 / 人机验证 / 后台接口 / 节点心跳
# --------------------------------------------------------------------------- #
class VerifyAnswerRequest(BaseModel):
    id: str = PydanticField(..., max_length=64)
    answer: str = PydanticField(..., max_length=16)


class VerifyTurnstileRequest(BaseModel):
    token: str = PydanticField(..., max_length=4096)


class AdminSendCodeRequest(BaseModel):
    email: str = PydanticField(..., max_length=120)


class AdminConsoleLoginRequest(BaseModel):
    email: str = PydanticField(..., max_length=120)
    code: str = PydanticField(default="", max_length=16)
    # 旧版密码字段保留兼容解析，但不再用于登录（后台已改为邮箱验证码）
    password: str = PydanticField(default="", max_length=200)


class AdminPasswordChangeRequest(BaseModel):
    old_password: str = PydanticField(..., max_length=200)
    new_password: str = PydanticField(..., max_length=200)


class SettingsSaveRequest(BaseModel):
    settings: Dict[str, Any] = PydanticField(default_factory=dict)


class BackgroundUploadRequest(BaseModel):
    data_url: str = PydanticField(..., max_length=8_000_000)


class NodeCommandRequest(BaseModel):
    type: str = PydanticField(..., max_length=20)


class NodeReportRequest(BaseModel):
    node_id: str = PydanticField(default="", max_length=40)
    name: str = PydanticField(default="", max_length=40)
    hostname: str = PydanticField(default="", max_length=60)
    role: str = PydanticField(default="worker", max_length=20)
    cpu: float = 0.0
    mem_used: float = 0.0
    mem_total: float = 0.0
    uptime: float = 0.0
    process_uptime: float = 0.0
    version: str = PydanticField(default="", max_length=40)
    heartbeat: int = 30
    cmd_result: Optional[Dict[str, Any]] = None


def _require_admin(request: Request) -> Dict[str, Any]:
    if admin_store is None:
        raise HTTPException(status_code=503, detail="后台模块不可用")
    token = (request.headers.get("x-admin-token") or "").strip()
    payload = admin_store.check_admin_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="管理员登录已失效，请重新登录")
    return payload


def _bg_abs_url(cfg: Dict[str, Any], request: Optional[Request] = None) -> Dict[str, Any]:
    """把上传背景的相对路径补成后端绝对地址（前台在 Pages 域名上时也能加载）。"""
    try:
        url = (cfg.get("background") or {}).get("url") or ""
        if url.startswith("/api/site/background/"):
            host = ""
            if request is not None:
                try:
                    host = (request.headers.get("host") or "").lower()
                except Exception:  # noqa: BLE001
                    host = ""
            # 本机调试访问时保持相对路径（同源即可）；公网访问则补成后端绝对地址
            if not host or host.startswith("127.0.0.1") or host.startswith("localhost"):
                pass
            else:
                cfg["background"]["url"] = _public_api_base() + url
    except Exception:  # noqa: BLE001
        pass
    return cfg


def _is_primary_node() -> bool:
    """
    本机是不是「主节点」（负责保存节点数据、后台/配置的权威副本）。
    环境变量 BILI_NODE_ROLE 明确指定时就照它；没设时（老看护进程拉起的后端）默认当主节点。
    工作节点由 start_node.py 统一注入 BILI_NODE_ROLE=worker。
    """
    env = (os.environ.get("BILI_NODE_ROLE") or "").strip().lower()
    if env:
        return env == "primary"
    return True


def _worker_retire_local_tunnel_guard() -> None:
    """
    工作节点一次性迁移：停掉本机误接入公网隧道的 cloudflared 和旧启动器，
    再用新版 start_node.py（不再接公网隧道）重新拉起节点。

    只会在满足全部条件时执行：
      * 当前是工作节点（BILI_NODE_ROLE=worker）
      * 磁盘上的 start_node.py 已是禁用隧道的新版（含 BILI_NODE_TUNNEL 标记）
      * 当前后端是 start_node.py 启动的（logs/node.pid == 父进程 PID）
      * 还没执行过（logs/.worker_tunnel_off_v1 不存在）
    主节点（keepalive 启动）永远不满足这些条件。
    """
    if _is_primary_node():
        return
    try:
        start_script = (BASE_DIR / "start_node.py").read_text(encoding="utf-8")
    except OSError:
        return
    if "BILI_NODE_TUNNEL" not in start_script:
        return
    logs_dir = BASE_DIR / "logs"
    flag = logs_dir / ".worker_tunnel_off_v1"
    if flag.exists():
        return
    try:
        launcher_pid = int((logs_dir / "node.pid").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    if launcher_pid <= 0 or launcher_pid != os.getppid():
        return

    time.sleep(8.0)          # 等后端起来、更新流程结束
    if flag.exists():
        return
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        flag.write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass
    logger.warning("[节点] 检测到旧工作节点仍接入公网隧道，自动迁移为「只上报不接公网」模式…")
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/IM", "cloudflared.exe"],
                           capture_output=True, timeout=10)
        else:
            subprocess.run(["pkill", "-f", "cloudflared"], capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001
        pass
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/PID", str(launcher_pid)],
                           capture_output=True, timeout=10)
        else:
            os.kill(launcher_pid, 15)
    except Exception:  # noqa: BLE001
        pass
    time.sleep(1.2)
    try:
        py = BASE_DIR / "python" / "pythonw.exe"
        if not py.is_file():
            py = Path(sys.executable)
        env = os.environ.copy()
        env["BILI_NODE_ROLE"] = "worker"
        flags = 0
        if os.name == "nt":
            flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                     | getattr(subprocess, "DETACHED_PROCESS", 0)
                     | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        subprocess.Popen(
            [str(py), str(BASE_DIR / "start_node.py"), "--daemon"],
            cwd=str(BASE_DIR), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=flags,
        )
        logger.warning("[节点] 已停止公网隧道并用新版启动器重新拉起工作节点（不再接公网流量）")
    except Exception:  # noqa: BLE001
        logger.exception("[节点] 重新拉起工作节点失败")
    time.sleep(2.0)
    os._exit(0)


def _start_node_agent() -> None:
    """启动节点指标上报线程（主节点写本地库，工作节点 POST 到公共 API）。"""
    if node_agent is None or os.environ.get("BILI_NODE_AGENT") == "0":
        return
    role = "primary" if _is_primary_node() else "worker"
    try:
        hb = admin_store.node_params().get("heartbeat_seconds", 30) if admin_store is not None else 30
        if role == "primary" and admin_store is not None:
            def _local_report(rep: Dict[str, Any]) -> Dict[str, Any]:
                res = admin_store.record_report(rep, "本机")
                res["heartbeat_seconds"] = admin_store.node_params().get("heartbeat_seconds", 30)
                return res
            node_agent.start_agent(report_local=_local_report, role="primary",
                                   on_params=_apply_node_params, heartbeat_default=hb)
            logger.info("[后台] 主节点心跳上报已启动（node_id=%s）", node_agent.node_id())
        else:
            node_agent.start_agent(report_local=None, role=role,
                                   on_params=_apply_node_params, heartbeat_default=hb)
            logger.info("[后台] 工作节点心跳上报已启动（node_id=%s -> %s）", node_agent.node_id(),
                        os.environ.get("BILI_REPORT_URL") or node_agent.DEFAULT_REPORT_URL)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[后台] 启动节点上报失败：%s", exc)


@app.middleware("http")
async def _verify_activity_middleware(request: Request, call_next):
    """把 /api/* 上的活跃请求记到「IP 活跃窗口」（登录用户连续活跃满 8 分钟才需重新验证）。"""
    try:
        path = request.url.path
        if (path.startswith("/api/") and path not in ("/api/health", "/api/site/config")
                and not path.startswith("/api/verify") and not path.startswith("/api/console")):
            _verify_touch(_client_ip(request))
    except Exception:  # noqa: BLE001
        pass
    return await call_next(request)


@app.get("/api/verify/need")
async def verify_need(request: Request):
    """前端提交前询问：现在要不要人机验证？
    已登录 + 同一 IP 活跃未满 8 分钟 → need=False（直接放行，不用弹验证框）；
    未登录 或 已登录但活跃已满 8 分钟 → need=True（前端弹出 Turnstile / 备用算术题）。
    """
    sid = _sid_from_request(request)
    ip = _client_ip(request)
    logged_in = _is_logged_in(sid)
    need = _verify_need(ip, logged_in)
    with _VERIFY_LOCK:
        acc = _ip_state(ip)["acc"]
    return {
        "need": bool(need),
        "logged_in": bool(logged_in),
        "enabled": bool(admin_store is not None),
        "window_sec": VERIFY_ACTIVE_SEC,
        "idle_gap_sec": VERIFY_IDLE_GAP,
        "remaining_sec": max(0, int(round(VERIFY_ACTIVE_SEC - acc))),
        "active_sec": round(acc, 1),
    }


@app.get("/api/site/config")
async def site_config(request: Request):
    """前台公开配置：默认主题编号、背景图、玻璃透明度、人机验证方式、可选服务器列表。"""
    if admin_store is None:
        return {"default_theme": 1, "glass_opacity": 70, "background": {"kind": "none", "url": ""},
                "turnstile": {"enabled": False, "site_key": ""}, "captcha_mode": "challenge",
                "servers": [], "default_profile": DEFAULT_PROFILE, "site_title": "B 站音频提取器"}
    return _bg_abs_url(admin_store.public_config(), request)


@app.get("/api/desktop/latest")
async def desktop_latest():
    """公开：电脑版（Windows 本地版）最新版本信息，网页下载入口与桌面端「检查更新」共用。"""
    return await asyncio.to_thread(_desktop_get_release)


@app.get("/api/site/background/{name}")
async def site_background(name: str):
    """管理员上传的自定义背景图。"""
    if admin_store is None or not re.match(r"^[A-Za-z0-9_.-]+\.(jpg|png|webp|gif)$", name or ""):
        raise HTTPException(status_code=404, detail="not found")
    path = admin_store.BG_DIR / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})


@app.post("/api/verify/start")
async def verify_start(request: Request, fallback: bool = False):
    """人机验证第一步：优先返回 Turnstile 站点 key；fallback=1 或未配置 Turnstile 时出算术题。"""
    if admin_store is None:
        return {"method": "none"}
    if admin_store.turnstile_enabled() and not fallback:
        cfg = admin_store.public_config()
        return {"method": "turnstile", "site_key": cfg["turnstile"]["site_key"]}
    ch = admin_store.new_challenge(_client_ip(request))
    if ch.get("error"):
        raise HTTPException(status_code=429, detail=ch["error"])
    return ch


@app.post("/api/verify/answer")
async def verify_answer(payload: VerifyAnswerRequest, request: Request):
    """提交算术题答案，换一张"人机验证通过"令牌（绑定当前浏览器会话）。"""
    if admin_store is None:
        raise HTTPException(status_code=503, detail="后台模块不可用")
    sid = _sid_from_request(request)
    res = admin_store.check_challenge(payload.id, payload.answer, sid, _client_ip(request))
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "验证失败")
    return {"ok": True, "token": res["token"], "expires_in": admin_store.VERIFY_TOKEN_TTL}


@app.post("/api/verify/turnstile")
async def verify_turnstile(payload: VerifyTurnstileRequest, request: Request):
    """校验 Cloudflare Turnstile 的结果，换本站验证令牌。"""
    if admin_store is None:
        raise HTTPException(status_code=503, detail="后台模块不可用")
    sid = _sid_from_request(request)
    res = admin_store.verify_turnstile(payload.token, _client_ip(request), sid)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "验证失败")
    return {"ok": True, "token": res["token"], "expires_in": admin_store.VERIFY_TOKEN_TTL}


# ------------------------------ 后台控制台：登录 / 概览 ------------------------------ #
@app.post("/api/console/send-code")
async def admin_send_code(payload: AdminSendCodeRequest, request: Request):
    """后台控制台登录第一步：给管理员邮箱发送 6 位验证码。"""
    if admin_store is None:
        raise HTTPException(status_code=503, detail="后台模块不可用")
    if mail_service is None:
        raise HTTPException(status_code=503, detail="邮件模块不可用")
    if not mail_service.available():
        raise HTTPException(status_code=503, detail="当前节点没有配置邮件服务，无法发送验证码")
    admin_email = str(admin_store.admin_settings_view().get("admin_email") or "").strip().lower()
    email = mail_service.normalize_email(payload.email)
    if not email or email != admin_email:
        logger.warning("[后台] 发送验证码被拒（非管理员邮箱）email=%s ip=%s",
                       (payload.email or "")[:60], _client_ip(request))
        raise HTTPException(status_code=400, detail="请输入正确的管理员邮箱")
    ok, msg, kind = await asyncio.to_thread(mail_service.send_code, email, _client_ip(request))
    if not ok:
        status = 429 if kind == "rate" else 503 if kind in ("unavailable", "fail") else 400
        raise HTTPException(status_code=status, detail=msg)
    logger.info("[后台] 已向管理员邮箱发送登录验证码 ip=%s", _client_ip(request))
    return {"ok": True, "message": msg, "email": mail_service.mask_email(email),
            "cooldown": mail_service.EMAIL_COOLDOWN}


@app.post("/api/console/login")
async def admin_console_login(payload: AdminConsoleLoginRequest, request: Request):
    """后台控制台登录（管理员邮箱 + 邮箱验证码）。"""
    if admin_store is None:
        raise HTTPException(status_code=503, detail="后台模块不可用")
    if mail_service is None:
        raise HTTPException(status_code=503, detail="邮件模块不可用")
    admin_email = str(admin_store.admin_settings_view().get("admin_email") or "").strip().lower()
    email = mail_service.normalize_email(payload.email)
    if not email or email != admin_email:
        logger.warning("[后台] 登录失败（邮箱不匹配）email=%s ip=%s",
                       (payload.email or "")[:60], _client_ip(request))
        raise HTTPException(status_code=401, detail="管理员邮箱不正确")
    code = re.sub(r"\D", "", str(payload.code or ""))[:mail_service.CODE_LEN]
    if len(code) != mail_service.CODE_LEN:
        raise HTTPException(status_code=400, detail="请输入 6 位邮箱验证码")
    ok, msg = await asyncio.to_thread(mail_service.verify_code, email, code)
    if not ok:
        logger.warning("[后台] 登录失败（验证码）email=%s ip=%s msg=%s",
                       mail_service.mask_email(email), _client_ip(request), msg)
        raise HTTPException(status_code=401, detail=msg)
    token = admin_store.make_admin_token()
    logger.info("[后台] 管理员验证码登录成功 ip=%s", _client_ip(request))
    return {"ok": True, "token": token, "email": admin_store.admin_settings_view()["admin_email"],
            "ip": _client_ip(request)}


@app.post("/api/console/change-password")
async def admin_change_password(payload: AdminPasswordChangeRequest, request: Request):
    """修改后台管理员密码（旧令牌立即失效，返回新令牌维持当前会话）。"""
    _require_admin(request)
    if admin_store is None:
        raise HTTPException(status_code=503, detail="后台模块不可用")
    ok, msg = admin_store.change_admin_password(payload.old_password, payload.new_password)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    logger.info("[后台] 管理员密码已修改 ip=%s", _client_ip(request))
    return {"ok": True, "message": msg, "token": admin_store.make_admin_token()}


@app.get("/api/console/overview")
async def admin_overview(request: Request):
    _require_admin(request)
    evs = admin_store.read_events(3000)
    return {
        "ip": _client_ip(request),
        "admin_email": admin_store.admin_settings_view()["admin_email"],
        "stats": admin_store.event_stats(evs),
        "nodes": admin_store.list_nodes(),
        "emails_count": len(mail_service.list_bindings()) if mail_service is not None else 0,
        "node_params": admin_store.node_params(),
        "recent": evs[:40],
        "server_time": int(time.time()),
    }


# ------------------------------ 后台控制台：节点 / 指令 / 参数 ------------------------------ #
@app.get("/api/console/nodes")
async def admin_nodes(request: Request):
    _require_admin(request)
    return {"nodes": admin_store.list_nodes(), "params": admin_store.node_params()}


@app.post("/api/console/nodes/{node_id}/command")
async def admin_node_command(node_id: str, payload: NodeCommandRequest, request: Request):
    """给某个节点排队一条指令（update_files = 拉取并应用远程更新）。"""
    _require_admin(request)
    if payload.type not in ("update_files", "sync_params"):
        raise HTTPException(status_code=400, detail="不支持的指令类型")
    if not admin_store.queue_command(node_id, payload.type):
        raise HTTPException(status_code=404, detail="节点不存在（还没上报过心跳）")
    logger.info("[后台] 已为节点 %s 排队指令 %s（操作者 IP=%s）", node_id, payload.type, _client_ip(request))
    return {"ok": True, "message": "指令已排队，节点下次心跳（约 30 秒内）执行"}


@app.post("/api/node/report")
async def node_report(payload: NodeReportRequest, request: Request):
    """节点心跳上报。只有主节点负责落库并下发指令/参数，其它节点回 not_primary 让节点改投。"""
    if admin_store is None:
        return {"ok": False, "not_primary": True}
    if not _is_primary_node():
        return {"ok": False, "not_primary": True}
    res = admin_store.record_report(payload.model_dump(), _client_ip(request))
    res["heartbeat_seconds"] = admin_store.node_params().get("heartbeat_seconds", 30)
    return res


# ------------------------------ 后台控制台：设置 / 背景 ------------------------------ #
@app.get("/api/console/settings")
async def admin_get_settings(request: Request):
    _require_admin(request)
    return admin_store.admin_settings_view()


@app.post("/api/console/settings")
async def admin_save_settings(payload: SettingsSaveRequest, request: Request):
    """保存站点设置：默认主题、背景、玻璃透明度、Turnstile 密钥、服务器列表、节点参数。"""
    _require_admin(request)
    view = admin_store.save_settings(payload.settings or {})
    _apply_node_params(admin_store.node_params())
    logger.info("[后台] 设置已更新 ip=%s", _client_ip(request))
    return {"ok": True, "settings": view, "node_params": admin_store.node_params(),
            "config": _bg_abs_url(admin_store.public_config(), request)}


@app.post("/api/console/background/upload")
async def admin_upload_background(payload: BackgroundUploadRequest, request: Request):
    """上传自定义背景图（base64 data URL），保存后立即设为当前背景。"""
    _require_admin(request)
    ok, res = admin_store.save_background(payload.data_url)
    if not ok:
        raise HTTPException(status_code=400, detail=res)
    logger.info("[后台] 背景图已上传：%s ip=%s", res, _client_ip(request))
    cfg = _bg_abs_url(admin_store.public_config(), request)
    return {"ok": True, "filename": res, "url": (cfg.get("background") or {}).get("url") or "",
            "config": cfg}


# ------------------------------ 后台控制台：电脑版更新发布 ------------------------------ #
class DesktopForceRequest(BaseModel):
    force: bool = False


@app.get("/api/console/desktop/status")
async def admin_desktop_status(request: Request):
    """后台：查看当前电脑版发布清单（含存储桶 / 本地缓存信息）。"""
    _require_admin(request)
    release = await asyncio.to_thread(_desktop_get_release, True)
    return {"release": release, "local": _desktop_read_local(),
            "public_base": DESKTOP_PUBLIC_BASE, "storage": FASTDL_BASE}


@app.post("/api/console/desktop/publish")
async def admin_desktop_publish(request: Request, version: str = "", notes: str = "",
                                force: bool = False, filename: str = ""):
    """后台：上传新的电脑版安装包（原始 exe 请求体）并发布到存储桶。"""
    _require_admin(request)
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="缺少安装包文件")
    if len(body) > _DESKTOP_MAX_UPLOAD:
        raise HTTPException(status_code=413, detail="安装包过大（上限 120MB）")
    if body[:2] != b"MZ":
        raise HTTPException(status_code=400, detail="文件不是有效的 Windows 可执行文件（exe）")
    ver = (version or "").strip()[:40] or time.strftime("%Y.%m.%d")
    if not re.match(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,39}$", ver):
        raise HTTPException(status_code=400, detail="版本号只支持字母、数字、点、下划线和短横线")
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (filename or f"BiliAudioDesktop-{ver}.exe").strip())[:120]
    if not name.lower().endswith(".exe"):
        name += ".exe"
    md5 = hashlib.md5(body).hexdigest()
    key = f"desktop/BiliAudioDesktop-{ver}.exe"
    ok = await asyncio.to_thread(_fastdl_put_bytes, key, body, "application/octet-stream")
    if not ok:
        raise HTTPException(status_code=502, detail="上传安装包到存储桶失败，请确认 fastdl 云函数与存储桶可用")
    current = await asyncio.to_thread(_desktop_get_release, True)
    manifest = {
        "version": ver,
        "notes": (notes or "").strip()[:2000],
        "force": bool(force),
        "published_at": int(time.time()),
        "file": {"key": key, "name": name, "size": len(body), "md5": md5},
        "url": _desktop_file_url(key, name, "application/octet-stream"),
        "node_tool": current.get("node_tool") or _desktop_read_local().get("node_tool") or {},
    }
    ok2 = await asyncio.to_thread(
        _fastdl_put_bytes, DESKTOP_LATEST_KEY,
        json.dumps(manifest, ensure_ascii=False).encode("utf-8"), "application/json",
    )
    if not ok2:
        raise HTTPException(status_code=502, detail="安装包已上传，但版本清单写入失败，请重试")
    _desktop_save_local(manifest)
    with _DESKTOP_LOCK:
        _DESKTOP_CACHE.update({"ts": time.time(), "data": manifest})
    logger.info("[后台] 电脑版更新已发布 | 版本=%s | %.2fMB | md5=%s | 强制=%s",
                ver, len(body) / 1048576, md5, bool(force))
    try:
        if admin_store is not None:
            admin_store.log_event("desktop_publish", _client_ip(request), task="-",
                                  title=f"电脑版 v{ver}", quality="强制" if force else "可选")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "release": manifest}


@app.post("/api/console/desktop/force")
async def admin_desktop_force(payload: DesktopForceRequest, request: Request):
    """后台：只切换当前版本是否「强制更新」（重写 desktop/latest.json）。"""
    _require_admin(request)
    current = await asyncio.to_thread(_desktop_get_release, True)
    if not current.get("version") or not current.get("file"):
        raise HTTPException(status_code=404, detail="还没有已发布的电脑版")
    manifest = dict(current)
    manifest["force"] = bool(payload.force)
    ok = await asyncio.to_thread(
        _fastdl_put_bytes, DESKTOP_LATEST_KEY,
        json.dumps(manifest, ensure_ascii=False).encode("utf-8"), "application/json",
    )
    if not ok:
        raise HTTPException(status_code=502, detail="写入版本清单失败，请稍后重试")
    _desktop_save_local(manifest)
    with _DESKTOP_LOCK:
        _DESKTOP_CACHE.update({"ts": time.time(), "data": manifest})
    logger.info("[后台] 电脑版强制更新已切换为：%s（版本 %s）", bool(payload.force), manifest.get("version"))
    try:
        if admin_store is not None:
            admin_store.log_event("desktop_force", _client_ip(request), task="-",
                                  title=f"v{manifest.get('version')}",
                                  quality="强制更新开" if payload.force else "强制更新关")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "release": manifest}


# ------------------------------ 后台控制台：下载数据 / 邮箱 / IP ------------------------------ #
@app.get("/api/console/events")
async def admin_events(request: Request, limit: int = 200, kind: str = ""):
    _require_admin(request)
    evs = admin_store.read_events(limit, kind)
    return {"events": evs, "stats": admin_store.event_stats()}


@app.get("/api/console/emails")
async def admin_emails(request: Request):
    _require_admin(request)
    return {"emails": mail_service.list_bindings() if mail_service is not None else []}


@app.get("/api/console/ips")
async def admin_ips(request: Request):
    _require_admin(request)
    return {"ips": admin_store.ip_summary(100), "current": _client_ip(request)}


# --------------------------------------------------------------------------- #
# 音乐解锁页面（/unlock/）：和前端同源托管，本机直接跑也能打开
# --------------------------------------------------------------------------- #
UNLOCK_WEB_DIR = BASE_DIR / "unlock_web"
if UNLOCK_WEB_DIR.is_dir():
    try:
        app.mount("/unlock", StaticFiles(directory=str(UNLOCK_WEB_DIR), html=True), name="unlock")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[音乐解锁] 挂载 /unlock 失败：%s", exc)

# --------------------------------------------------------------------------- #
# 本地 M4A 转 MP4（/m4a2mp4/）：纯浏览器端封装，不依赖后端接口，静态托管即可
# --------------------------------------------------------------------------- #
M4A2MP4_DIR = BASE_DIR / "m4a2mp4"
if M4A2MP4_DIR.is_dir():
    try:
        app.mount("/m4a2mp4", StaticFiles(directory=str(M4A2MP4_DIR), html=True), name="m4a2mp4")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[M4A转MP4] 挂载 /m4a2mp4 失败：%s", exc)

# --------------------------------------------------------------------------- #
# 后台控制台（/admin/）与静态资源（/assets/：预设二次元背景等）
# --------------------------------------------------------------------------- #
ADMIN_WEB_DIR = BASE_DIR / "admin_web"
if ADMIN_WEB_DIR.is_dir():
    try:
        app.mount("/admin", StaticFiles(directory=str(ADMIN_WEB_DIR), html=True), name="admin")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[后台] 挂载 /admin 失败：%s", exc)

ASSETS_DIR = BASE_DIR / "assets"
if ASSETS_DIR.is_dir():
    try:
        app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")
    except Exception as exc:  # noqa: BLE001
        logger.warning("[资源] 挂载 /assets 失败：%s", exc)


# --------------------------------------------------------------------------- #
# 直接运行时的入口
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))

    # uvicorn 只在真正启动服务时才需要，放到这里延迟导入，模块导入阶段快 0.5~1 秒
    try:
        import uvicorn
    except ModuleNotFoundError:  # pragma: no cover
        print("\n[启动失败] 缺少 Python 依赖：uvicorn")
        print("请先在当前目录执行：pip install -r requirements.txt")
        sys.exit(1)

    # 延迟 1.2 秒自动打开浏览器；设置 NO_BROWSER=1 可关闭
    if os.environ.get("NO_BROWSER") != "1":
        threading.Timer(
            1.2, lambda: webbrowser.open(f"http://{host}:{port}")
        ).start()

    # 直接传 app 对象（而不是 "app:app" 字符串），避免模块被重复导入、任务状态出现两份
    # reload=False：避免热重载把正在跑的任务状态清空
    uvicorn.run(app, host=host, port=port, reload=False, log_level="info")
