#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
BiliAudio 电脑版（Windows 10/11）—— 全本地运行，不占用任何服务器节点。

设计要点
--------
* 只有一个 exe：内置本地 HTTP 服务（127.0.0.1 回环）和全部解析 / 下载 / 转码逻辑，
  不依赖服务器，也不上传任何数据。
* 界面是本地页面，用系统自带的 Edge 以「应用窗口」方式打开（不需要额外装浏览器内核）。
* 启动时先校验内置页面文件的 MD5（integrity.json），再看 exe 自身 MD5 是否与发布清单一致。
* 设置 / 任务进度 / 主题全部本地保存（%LOCALAPPDATA%\\BiliAudioDesktop）。

仅使用 Python 标准库，方便用 PyInstaller 打成尽量小的单文件 exe。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_NAME = "BiliAudioDesktop"
APP_VERSION = "1.0.0"
APP_ID = "biliaudio-desktop"
DEFAULT_PORT = 48321

# 构建时由 build_desktop.py 写入（公开仓库里默认是占位符，不包含个人域名）
try:
    from _build_info import NODE_TOOL_URL, REPO_URL, UPDATE_URL  # type: ignore
except Exception:  # noqa: BLE001
    UPDATE_URL = os.environ.get("BILIAUDIO_UPDATE_URL", "")
    NODE_TOOL_URL = os.environ.get("BILIAUDIO_NODE_TOOL_URL", "")
    REPO_URL = os.environ.get("BILIAUDIO_REPO_URL", "https://github.com/your-name/your-repo")

REPO_URL = os.environ.get("BILIAUDIO_REPO_URL", REPO_URL)
UPDATE_URL = os.environ.get("BILIAUDIO_UPDATE_URL", UPDATE_URL)
NODE_TOOL_URL = os.environ.get("BILIAUDIO_NODE_TOOL_URL", NODE_TOOL_URL)

LICENSE_NAME = "MIT + 禁止商用（Non-Commercial Addendum）"
NOTICE_VERSION = 1
WATERMARK_TEXT = "个人项目 · 免费使用"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BILI_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
SEC_CH_UA = {
    "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


# --------------------------------------------------------------------------- #
# 路径与基础工具
# --------------------------------------------------------------------------- #
def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def resource_dir() -> Path:
    """内置资源所在目录：打包后是 _MEIPASS，源码运行是 desktop/。"""
    base = getattr(sys, "_MEIPASS", "")
    return Path(base) if base else Path(__file__).resolve().parent


def exe_dir() -> Path:
    return Path(sys.executable).resolve().parent if is_frozen() else Path(__file__).resolve().parent


def appdata_dir() -> Path:
    override = os.environ.get("BILIAUDIO_DATA_DIR", "").strip()
    if override:
        d = Path(override)
    else:
        root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        d = Path(root) / "BiliAudioDesktop"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


SETTINGS_FILE = appdata_dir() / "settings.json"
RELEASE_CACHE_FILE = appdata_dir() / "release_cache.json"
WARM_FILE = appdata_dir() / "warm.json"
LOG_FILE = appdata_dir() / "desktop.log"
UPDATES_DIR = appdata_dir() / "updates"


def log(msg: str) -> None:
    try:
        line = f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}\n"
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def md5_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fp:
        for block in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def message_box(text: str, title: str = "BiliAudio 电脑版", error: bool = True) -> None:
    """原生提示框：打包成无控制台 exe 后也能让用户看到致命错误。"""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, str(text), str(title), 0x10 if error else 0x40)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        print(f"{title}: {text}", file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# 设置
# --------------------------------------------------------------------------- #
DEFAULT_CUSTOM_THEME = {
    "accent": "#fb7299",
    "accent2": "#8b5cf6",
    "bg": "#0e1016",
    "panel": "#161922",
    "text": "#eef0f6",
    "radius": 18,
}

DEFAULT_SETTINGS = {
    "theme": "sakura",
    "custom_theme": dict(DEFAULT_CUSTOM_THEME),
    "quality": "0",                 # 0(VBR0) / 320K / 192K / 128K
    "format": "mp3",                # mp3（需要 FFmpeg）/ original（保留原始 M4A）
    "download_dir": "",             # 留空 = 默认「下载/BiliAudioDesktop」
    "concurrency": 4,               # 单任务分片下载连接数 1~8
    "max_parallel_tasks": 2,        # 同时下载的任务数 1~4
    "filename_template": "【{uploader}】{title}",
    "auto_open_folder": False,
    "check_update": True,
    "check_integrity": True,
    "notice_ack": False,
    "ffmpeg_path": "",
    "window_width": 1180,
    "window_height": 780,
}

_SETTINGS_LOCK = threading.Lock()


def _default_download_dir() -> Path:
    home = Path(os.path.expanduser("~"))
    base = home / "Downloads"
    if not base.is_dir():
        base = home
    d = base / "BiliAudioDesktop"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def _sanitize_settings(raw: object) -> dict:
    out = json.loads(json.dumps(DEFAULT_SETTINGS, ensure_ascii=False))
    if not isinstance(raw, dict):
        return out
    for key in DEFAULT_SETTINGS:
        if key == "custom_theme":
            ct = raw.get("custom_theme")
            if isinstance(ct, dict):
                for ck in DEFAULT_CUSTOM_THEME:
                    if ck in ct:
                        out["custom_theme"][ck] = ct[ck]
            continue
        if key in raw:
            out[key] = raw[key]
    # 逐项校验
    if str(out.get("theme") or "") not in (
        "sakura", "ocean", "matcha", "sunset", "violet", "cyber", "mocha", "paper", "custom"
    ):
        out["theme"] = "sakura"
    q = str(out.get("quality") or "0").strip().upper()
    out["quality"] = q if q in ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "320K", "192K", "128K") else "0"
    out["format"] = "original" if str(out.get("format") or "").lower() == "original" else "mp3"
    try:
        out["concurrency"] = max(1, min(8, int(out.get("concurrency") or 4)))
    except (TypeError, ValueError):
        out["concurrency"] = 4
    try:
        out["max_parallel_tasks"] = max(1, min(4, int(out.get("max_parallel_tasks") or 2)))
    except (TypeError, ValueError):
        out["max_parallel_tasks"] = 2
    tpl = str(out.get("filename_template") or "").strip()[:120] or "【{uploader}】{title}"
    out["filename_template"] = tpl
    for k in ("auto_open_folder", "check_update", "check_integrity", "notice_ack"):
        out[k] = bool(out.get(k))
    for k in ("download_dir", "ffmpeg_path"):
        out[k] = str(out.get(k) or "").strip()[:400]
    try:
        out["window_width"] = max(900, min(2400, int(out.get("window_width") or 1180)))
        out["window_height"] = max(600, min(1600, int(out.get("window_height") or 780)))
    except (TypeError, ValueError):
        out["window_width"], out["window_height"] = 1180, 780
    ct = out["custom_theme"]
    for ck in ("accent", "accent2", "bg", "panel", "text"):
        v = str(ct.get(ck) or "")
        if not re.match(r"^#[0-9a-fA-F]{6}$", v):
            ct[ck] = DEFAULT_CUSTOM_THEME[ck]
    try:
        ct["radius"] = max(0, min(28, int(ct.get("radius", 18))))
    except (TypeError, ValueError):
        ct["radius"] = 18
    return out


def load_settings() -> dict:
    with _SETTINGS_LOCK:
        try:
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        return _sanitize_settings(raw)


def save_settings(new_settings: dict) -> dict:
    with _SETTINGS_LOCK:
        clean = _sanitize_settings(new_settings)
        try:
            tmp = SETTINGS_FILE.with_name(SETTINGS_FILE.name + ".tmp")
            tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(SETTINGS_FILE)
        except OSError as exc:
            log(f"保存设置失败：{exc}")
        return clean


def update_settings(patch: dict) -> dict:
    cur = load_settings()
    if isinstance(patch, dict):
        for key, value in patch.items():
            if key in DEFAULT_SETTINGS:
                cur[key] = value
    return save_settings(cur)


def download_dir() -> Path:
    cfg = load_settings()
    raw = (cfg.get("download_dir") or "").strip()
    if raw:
        try:
            d = Path(os.path.expandvars(os.path.expanduser(raw)))
            d.mkdir(parents=True, exist_ok=True)
            return d
        except OSError:
            pass
    return _default_download_dir()


# --------------------------------------------------------------------------- #
# FFmpeg 查找
# --------------------------------------------------------------------------- #
def find_ffmpeg(configured: str = "") -> str:
    candidates: list[str] = []
    if configured:
        candidates.append(configured)
    env = (os.environ.get("FFMPEG_PATH") or "").strip()
    if env:
        candidates.append(env)
    near = exe_dir()
    candidates += [str(near / "ffmpeg.exe"), str(near / "ffmpeg" / "bin" / "ffmpeg.exe")]
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(which)
    if os.name == "nt":
        candidates += [
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\ffmpeg\ffmpeg.exe",
            r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
            os.path.expandvars(r"%USERPROFILE%\scoop\shims\ffmpeg.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"),
        ]
    for c in candidates:
        try:
            if c and Path(c).is_file():
                return str(Path(c))
        except OSError:
            continue
    return ""


# --------------------------------------------------------------------------- #
# 完整性校验（内置页面文件 MD5 + exe 自身 MD5）
# --------------------------------------------------------------------------- #
def verify_embedded_integrity() -> list[str]:
    manifest_file = resource_dir() / "integrity.json"
    if not manifest_file.is_file():
        # 源码运行且未生成清单时跳过；打包后缺清单视为异常
        return ["缺少 integrity.json（程序文件可能被篡改或损坏）"] if is_frozen() else []
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["integrity.json 无法解析"]
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict) or not files:
        return ["integrity.json 内容不完整"]
    bad: list[str] = []
    for name, expect in files.items():
        target = resource_dir() / str(name)
        try:
            if not target.is_file() or md5_file(target) != str(expect).lower():
                bad.append(str(name))
        except OSError:
            bad.append(str(name))
    return bad


def self_md5() -> str:
    if not is_frozen():
        return ""
    try:
        return md5_file(Path(sys.executable))
    except OSError:
        return ""


# --------------------------------------------------------------------------- #
# 版本比较 / 更新检查
# --------------------------------------------------------------------------- #
def _ver_tuple(v: str) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", str(v or ""))]
    return tuple((nums + [0, 0, 0, 0])[:4])


def _ver_gt(a: str, b: str) -> bool:
    return _ver_tuple(a) > _ver_tuple(b)


def _http_json(url: str, headers: dict | None = None, timeout: float = 8.0) -> dict:
    h = {"User-Agent": f"BiliAudioDesktop/{APP_VERSION}", "Accept": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(2 * 1024 * 1024)
    obj = json.loads(data.decode("utf-8", "replace"))
    return obj if isinstance(obj, dict) else {}


def _read_release_cache() -> dict:
    try:
        data = json.loads(RELEASE_CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_release_cache(manifest: dict) -> None:
    try:
        tmp = RELEASE_CACHE_FILE.with_name(RELEASE_CACHE_FILE.name + ".tmp")
        tmp.write_text(json.dumps({"fetched_at": int(time.time()), "manifest": manifest},
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(RELEASE_CACHE_FILE)
    except OSError:
        pass


def check_update(force_remote: bool = True) -> dict:
    """检查更新 + 判断本机 exe 是否被改动（与本机版本对应的发布 MD5 比对）。"""
    result = {
        "current": APP_VERSION,
        "latest": "",
        "has_update": False,
        "force": False,
        "notes": "",
        "url": "",
        "md5": "",
        "size": 0,
        "tampered": False,
        "offline": True,
        "checked_at": int(time.time()),
        "node_tool": {},
        "repo_url": REPO_URL,
    }
    remote: dict | None = None
    if force_remote and UPDATE_URL:
        try:
            sep = "&" if "?" in UPDATE_URL else "?"
            remote = _http_json(f"{UPDATE_URL}{sep}_={int(time.time())}", timeout=6.0)
        except Exception as exc:  # noqa: BLE001
            log(f"检查更新失败：{exc}")
            remote = None
    cache = _read_release_cache()
    cached_manifest = cache.get("manifest") if isinstance(cache.get("manifest"), dict) else {}
    if remote and remote.get("version"):
        _write_release_cache(remote)
        result["offline"] = False
    elif cached_manifest.get("version"):
        remote = cached_manifest

    my_md5 = self_md5()
    # 离线也能发现被改：缓存里记录过「当前版本」的官方 MD5
    if cached_manifest.get("version") == APP_VERSION and my_md5:
        official = str(((cached_manifest.get("file") or {}).get("md5")) or "").lower()
        if official and official != my_md5.lower():
            result["tampered"] = True

    if remote and remote.get("version"):
        latest = str(remote.get("version") or "")
        file_info = remote.get("file") if isinstance(remote.get("file"), dict) else {}
        result.update({
            "latest": latest,
            "force": bool(remote.get("force")),
            "notes": str(remote.get("notes") or ""),
            "url": str(remote.get("url") or ""),
            "md5": str(file_info.get("md5") or "").lower(),
            "size": int(file_info.get("size") or 0),
            "node_tool": remote.get("node_tool") if isinstance(remote.get("node_tool"), dict) else {},
            "offline": result["offline"] and not force_remote,
        })
        if latest == APP_VERSION and my_md5 and result["md5"] and my_md5.lower() != result["md5"]:
            result["tampered"] = True
        result["has_update"] = _ver_gt(latest, APP_VERSION)
    return result


def _download_update_file(url: str, expected_md5: str, dest: Path) -> None:
    UPDATES_DIR.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": f"BiliAudioDesktop/{APP_VERSION}"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    h = hashlib.md5()
    with opener.open(req, timeout=30) as resp, open(part, "wb") as fp:
        while True:
            block = resp.read(256 * 1024)
            if not block:
                break
            fp.write(block)
            h.update(block)
    got = h.hexdigest().lower()
    if expected_md5 and got != expected_md5.lower():
        try:
            part.unlink()
        except OSError:
            pass
        raise RuntimeError(f"下载的更新包 MD5 不一致（期望 {expected_md5}，实际 {got}），已丢弃")
    if part.stat().st_size < 100 * 1024:
        try:
            part.unlink()
        except OSError:
            pass
        raise RuntimeError("下载的更新包异常（体积过小）")
    part.replace(dest)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            SYNCHRONIZE = 0x00100000
            handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not handle:
                return False
            wait = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
            ctypes.windll.kernel32.CloseHandle(handle)
            return wait != 0  # WAIT_OBJECT_0 = 已退出
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _clean_child_env() -> dict:
    """PyInstaller 单文件程序再拉起自身时，清掉会干扰子进程解包的 _PYI_* 环境变量。"""
    env = dict(os.environ)
    for key in list(env.keys()):
        if key.startswith("_PYI_") or key == "_MEIPASS2":
            env.pop(key, None)
    return env


def apply_update_and_restart(update: dict) -> None:
    """下载并校验新版本，然后拉起替换助手并退出当前进程。"""
    url = str(update.get("url") or "")
    md5 = str(update.get("md5") or "")
    latest = str(update.get("latest") or "")
    if not url or not md5:
        raise RuntimeError("更新信息不完整，请稍后重试")
    if not is_frozen():
        raise RuntimeError("源码运行模式不支持自动替换 exe，请直接更新源码")
    target = UPDATES_DIR / f"BiliAudioDesktop-{latest or 'new'}.exe"
    _download_update_file(url, md5, target)
    exe = str(Path(sys.executable).resolve())
    # 关键：替换助手必须从「另一个临时副本」启动。
    # 如果助手直接从正在运行的 exe（也就是要被覆盖的目标）启动，Windows 会锁住该 exe，
    # 导致替换时永远报 WinError 32（另一个程序正在使用此文件）。
    helper_exe = UPDATES_DIR / f"helper-{int(time.time())}.exe"
    try:
        shutil.copy2(exe, helper_exe)
    except OSError as exc:
        raise RuntimeError(f"准备更新助手失败：{exc}") from exc
    args = [str(helper_exe), "--apply-update", str(target), str(os.getpid()), exe]
    helper = subprocess.Popen(args, close_fds=True, env=_clean_child_env())
    log(f"已下载更新 {latest}（{target.stat().st_size} bytes），启动替换助手 pid={helper.pid}：{target}")
    threading.Timer(1.2, lambda: os._exit(0)).start()


def _cleanup_updates_dir() -> None:
    """清理上次更新残留的助手副本 / 旧安装包（正在被占用的跳过，下次再清）。"""
    try:
        if not UPDATES_DIR.is_dir():
            return
        now = time.time()
        for p in UPDATES_DIR.iterdir():
            try:
                if not p.is_file():
                    continue
                if not (p.name.startswith("helper-") or p.name.startswith("BiliAudioDesktop-")):
                    continue
                if p.suffix.lower() != ".exe":
                    continue
                if now - p.stat().st_mtime > 60:
                    p.unlink()
            except OSError:
                continue
    except OSError:
        pass


def _apply_update_helper(new_path: str, old_pid: int, target_exe: str) -> None:
    """由旧 exe 拉起的助手进程：等旧进程退出 → 覆盖 exe → 启动新版本。"""
    src = Path(new_path)
    dst = Path(target_exe)
    log(f"更新助手启动 pid={os.getpid()}，等待旧进程 {old_pid} 退出…")
    # 等旧进程退出（最多 20 秒）
    for _ in range(80):
        if not _pid_alive(old_pid):
            break
        time.sleep(0.25)
    ok = False
    last_err = ""
    for _ in range(30):
        try:
            shutil.copy2(src, dst)
            ok = True
            break
        except OSError as exc:
            last_err = str(exc)
            time.sleep(0.4)
    try:
        src.unlink()
    except OSError:
        pass
    log(f"更新助手：替换{'成功' if ok else '失败 ' + last_err}")
    if not ok:
        message_box(f"更新替换失败，请手动下载最新版本覆盖：\n{last_err}")
        sys.exit(1)
    try:
        subprocess.Popen([str(dst)], close_fds=True, env=_clean_child_env())
        log("更新助手：已启动新版本，助手退出")
    except OSError as exc:
        message_box(f"已更新，但启动新版本失败，请手动打开：\n{exc}")
    sys.exit(0)


# --------------------------------------------------------------------------- #
# Bilibili 解析（纯本地，不经过任何服务器）
# --------------------------------------------------------------------------- #
class ParseError(Exception):
    def __init__(self, message: str, risk: bool = False) -> None:
        super().__init__(message)
        self.risk = risk


_PARSE_CACHE: dict[str, tuple[float, dict]] = {}
_PARSE_LOCK = threading.Lock()
_PARSE_TTL = 150.0
_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_AV_RE = re.compile(r"(?:^|[/?=])av(\d+)", re.I)
_BUVID: dict = {"buvid3": "", "ts": 0.0}
_BUVID_LOCK = threading.Lock()
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get_json(url: str, headers: dict, timeout: float = 10.0) -> dict:
    req = urllib.request.Request(url, headers=headers)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(4 * 1024 * 1024)
            return json.loads(raw.decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 412:
            raise ParseError("B 站接口返回 412 风控，请稍后再试", risk=True) from exc
        raise ParseError(f"请求 B 站接口失败（HTTP {exc.code}）") from exc
    except ParseError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ParseError(f"请求 B 站接口失败：{type(exc).__name__}") from exc


def _load_warm() -> dict:
    try:
        data = json.loads(WARM_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_warm(data: dict) -> None:
    try:
        WARM_FILE.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def _buvid3() -> str:
    with _BUVID_LOCK:
        if _BUVID["buvid3"] and time.time() - _BUVID["ts"] < 1800:
            return str(_BUVID["buvid3"])
    warm = _load_warm()
    if warm.get("buvid3"):
        with _BUVID_LOCK:
            _BUVID["buvid3"] = str(warm["buvid3"])
            _BUVID["ts"] = time.time()
        return str(warm["buvid3"])
    try:
        j = _http_get_json("https://api.bilibili.com/x/frontend/finger/spi",
                           {**BILI_HEADERS, **SEC_CH_UA}, timeout=8)
        b3 = str((j.get("data") or {}).get("b_3") or "")
        if b3:
            with _BUVID_LOCK:
                _BUVID["buvid3"] = b3
                _BUVID["ts"] = time.time()
            warm["buvid3"] = b3
            _save_warm(warm)
        return b3
    except ParseError:
        return ""


def _api_headers(bvid: str = "") -> dict:
    h = dict(BILI_HEADERS)
    h.update(SEC_CH_UA)
    h["Referer"] = f"https://www.bilibili.com/video/{bvid}/" if bvid else "https://www.bilibili.com/"
    jar = {}
    b3 = _buvid3()
    if b3:
        jar["buvid3"] = b3
    jar["b_nut"] = str(int(time.time()))
    h["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
    return h


def _pick_audio(audios: list[dict], quality: str = "0") -> dict:
    pool = [a for a in audios if a.get("ext") == "m4a"] or list(audios)
    q = str(quality or "0").strip().upper()
    if q == "128K":
        low = [a for a in pool if float(a.get("abr") or 0) <= 145]
        return max(low or pool, key=lambda a: (float(a.get("abr") or 0) if low else -float(a.get("abr") or 0)))
    if q == "192K":
        mid = [a for a in pool if 140 <= float(a.get("abr") or 0) <= 215]
        return max(mid, key=lambda a: float(a.get("abr") or 0)) if mid else max(pool, key=lambda a: float(a.get("abr") or 0))
    return max(pool, key=lambda a: float(a.get("abr") or 0))


def _expand_short_link(url: str) -> str:
    if _BVID_RE.search(url) or _AV_RE.search(url):
        return url
    u = url.strip()
    if "b23.tv" not in u.lower():
        return u
    target = u if u.startswith("http") else "https://" + u
    try:
        req = urllib.request.Request(target, headers={"User-Agent": UA})
        with _OPENER.open(req, timeout=10) as resp:
            final = resp.geturl()
        return final or target
    except Exception:  # noqa: BLE001
        return target


def parse_bilibili(url: str, quality: str = "0") -> dict:
    """解析 B 站视频音频直链（view + playurl），带 150 秒缓存。"""
    raw = (url or "").strip()
    if not raw:
        raise ParseError("请输入 B 站视频链接或 BV 号")
    expanded = _expand_short_link(raw)
    m_bv = _BVID_RE.search(expanded)
    m_av = _AV_RE.search(expanded)
    if not m_bv and not m_av:
        raise ParseError("没有识别到 BU 号或 av 号，请检查链接")
    page_no = 1
    mp = re.search(r"[?&]p=(\d+)", expanded)
    if mp:
        try:
            page_no = max(1, int(mp.group(1)))
        except ValueError:
            page_no = 1
    cache_key = f"{expanded if m_bv else 'av:' + m_av.group(1)}#{page_no}"
    with _PARSE_LOCK:
        hit = _PARSE_CACHE.get(cache_key)
        if hit and time.time() - hit[0] < _PARSE_TTL:
            return dict(hit[1])

    bvid0 = m_bv.group(1) if m_bv else ""
    params = {"bvid": bvid0} if bvid0 else {"aid": m_av.group(1)}
    headers = _api_headers(bvid0)
    vj = _http_get_json("https://api.bilibili.com/x/web-interface/view?" + urllib.parse.urlencode(params), headers)
    code = vj.get("code")
    if code != 0:
        if code in (-412, 412, -352):
            raise ParseError(f"B 站风控（code={code}）", risk=True)
        raise ParseError(f"视频信息接口返回错误：{vj.get('message') or code}")
    vdata = vj.get("data") or {}
    pages = vdata.get("pages") or []
    page = pages[min(page_no - 1, len(pages) - 1)] if pages else {}
    cid = int(page.get("cid") or vdata.get("cid") or 0)
    if not cid:
        raise ParseError("该视频没有可解析的音轨（cid 为空）")
    bvid = str(vdata.get("bvid") or bvid0 or "")
    title = (str(page.get("part") or "").strip() if len(pages) > 1 else "") or str(vdata.get("title") or "").strip()
    parts = len(pages)
    if len(pages) > 1 and page.get("part"):
        title = str(page.get("part") or "").strip()
    uploader = str((vdata.get("owner") or {}).get("name") or "").strip()
    duration = int(page.get("duration") or vdata.get("duration") or 0)
    page_url = f"https://www.bilibili.com/video/{bvid}/?p={page_no}" if page_no > 1 else f"https://www.bilibili.com/video/{bvid}/"
    ref_headers = _api_headers(bvid)
    ref_headers["Referer"] = page_url

    audios: list[dict] = []
    last_code = 0
    for fnval in (4048, 16, 0):
        qs = urllib.parse.urlencode({
            "bvid": bvid, "aid": vdata.get("aid"), "cid": cid,
            "fnval": fnval, "qn": 112, "fourk": 1,
        })
        pj = _http_get_json("https://api.bilibili.com/x/player/playurl?" + qs, ref_headers)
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
            urls: list[str] = []
            for cand in [base_u] + [str(b) for b in backups if b]:
                if cand.startswith("http") and cand not in urls:
                    urls.append(cand)

            def _rank(u: str) -> tuple:
                try:
                    pu = urllib.parse.urlparse(u)
                    host = (pu.hostname or "").lower()
                    std_port = 1 if (pu.scheme == "https" and not pu.port) else 0
                    official = 1 if ("bilivideo.com" in host and "mcdn" not in host) else 0
                    return (std_port + official, 1 if "mcdn" in host else 0)
                except Exception:  # noqa: BLE001
                    return (0, 0)

            urls.sort(key=_rank, reverse=True)
            mime = str(a.get("mimeType") or a.get("mime_type") or "audio/mp4").lower()
            codecs = str(a.get("codecs") or "")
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
            raise ParseError("视频不存在或已被删除（code=-404）")
        raise ParseError(f"播放地址接口未返回音频流（code={last_code}）")

    pick = _pick_audio(audios, quality)
    info = {
        "bvid": bvid, "cid": cid, "page": page_no, "pages": parts,
        "title": title, "uploader": uploader, "duration": duration,
        "audios": audios, "pick": pick,
        "http_headers": {"User-Agent": UA, "Referer": page_url, "Origin": "https://www.bilibili.com"},
    }
    with _PARSE_LOCK:
        if len(_PARSE_CACHE) > 200:
            for k, _ in sorted(_PARSE_CACHE.items(), key=lambda kv: kv[1][0])[:50]:
                _PARSE_CACHE.pop(k, None)
        _PARSE_CACHE[cache_key] = (time.time(), info)
    return dict(info)


# --------------------------------------------------------------------------- #
# 任务与本地下载 / 转码
# --------------------------------------------------------------------------- #
class CancelledError(Exception):
    pass


_TASKS: dict[str, dict] = {}
_TASKS_LOCK = threading.Lock()
_TASK_ORDER: list[str] = []
_SLOT_COND = threading.Condition()
_ACTIVE_TASKS = 0


def _new_task(url: str, quality: str, fmt: str) -> dict:
    task_id = hashlib.md5(f"{time.time()}-{url}-{os.urandom(4).hex()}".encode()).hexdigest()[:12]
    task = {
        "id": task_id, "url": url, "quality": quality, "format": fmt,
        "status": "queued", "progress": 0.0, "message": "排队中…",
        "title": "", "uploader": "", "duration": 0, "bvid": "",
        "filename": "", "file_path": "", "error": "", "note": "",
        "size_total": 0, "size_done": 0, "speed": 0.0,
        "created_at": time.time(), "updated_at": time.time(),
        "cancel": False,
    }
    with _TASKS_LOCK:
        _TASKS[task_id] = task
        _TASK_ORDER.append(task_id)
        while len(_TASK_ORDER) > 80:
            old = _TASK_ORDER.pop(0)
            old_task = _TASKS.get(old)
            if old_task and old_task["status"] in ("done", "error", "cancelled"):
                _TASKS.pop(old, None)
    return task


def _task_public(task: dict) -> dict:
    keep = ("id", "url", "quality", "format", "status", "progress", "message", "title", "uploader",
            "duration", "bvid", "filename", "file_path", "error", "note", "size_total", "size_done",
            "speed", "created_at", "updated_at")
    return {k: task.get(k) for k in keep}


def _update_task(task_id: str, **fields) -> None:
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
        if not task:
            return
        task.update(fields)
        task["updated_at"] = time.time()


def _sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:150] or "audio"


def _build_filename(tpl: str, uploader: str, title: str, ext: str) -> str:
    base = (tpl or "【{uploader}】{title}").format(uploader=uploader or "", title=title or "audio")
    if not uploader:
        base = base.replace("【】", "")
    base = _sanitize_filename(base)
    return f"{base}.{ext}"


def _unique_path(folder: Path, name: str) -> Path:
    dest = folder / name
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    for i in range(1, 500):
        cand = folder / f"{stem} ({i}){suffix}"
        if not cand.exists():
            return cand
    return folder / f"{stem}-{int(time.time())}{suffix}"


def _http_range_probe(urls: list[str], headers: dict) -> tuple[int, list[str], bool]:
    """探测文件大小并筛出可用 CDN；返回 (total, 可用urls, 是否支持Range)。"""
    working: list[str] = []
    total = 0
    ranges_ok = False
    last_err: Exception | None = None
    for u in urls:
        try:
            h = dict(headers)
            h["Range"] = "bytes=0-0"
            req = urllib.request.Request(u, headers=h)
            with _OPENER.open(req, timeout=12) as resp:
                status = getattr(resp, "status", 200)
                cr = resp.headers.get("Content-Range") or ""
                cl = resp.headers.get("Content-Length") or ""
                resp.read(64)
            working.append(u)
            if status == 206 and "/" in cr:
                try:
                    total = int(cr.rsplit("/", 1)[-1])
                except ValueError:
                    total = 0
                ranges_ok = True
            elif status == 200 and cl.isdigit() and not total:
                total = int(cl)
            if total and ranges_ok:
                break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            continue
    if not working and last_err is not None:
        raise RuntimeError(f"所有 CDN 线路均不可用：{type(last_err).__name__}")
    # 把可用的放前面，其余保留为备用
    rest = [u for u in urls if u not in working]
    return total, working + rest, ranges_ok


def _download_streaming(url: str, headers: dict, dest: Path, task_id: str, total_hint: int) -> int:
    """单连接下载（不支持 Range 时的兜底）。"""
    req = urllib.request.Request(url, headers=dict(headers))
    done = 0
    last_ts = 0.0
    with _OPENER.open(req, timeout=30) as resp, open(dest, "wb") as fp:
        total = int(resp.headers.get("Content-Length") or total_hint or 0)
        while True:
            block = resp.read(256 * 1024)
            if not block:
                break
            with _TASKS_LOCK:
                t = _TASKS.get(task_id)
                if t and t.get("cancel"):
                    raise CancelledError()
            fp.write(block)
            done += len(block)
            now = time.time()
            if now - last_ts >= 0.3:
                last_ts = now
                pct = min(80.0, (done / total) * 80.0) if total else 0.0
                _update_task(task_id, size_done=done, size_total=total,
                             progress=round(pct, 1), status="downloading",
                             message=f"下载中 {done / 1048576:.1f}/{total / 1048576:.1f} MB" if total else f"下载中 {done / 1048576:.1f} MB")
    return done


def _download_ranged(urls: list[str], headers: dict, dest: Path, task_id: str,
                     concurrency: int, total: int) -> None:
    """分片并发下载（Range）：写满预分配的临时文件，支持断点重试 / 切换 CDN。"""
    chunk = 1024 * 1024
    blocks = [(s, min(s + chunk - 1, total - 1)) for s in range(0, total, chunk)]
    with open(dest, "wb") as fp:
        fp.truncate(total)
    q: "queue.Queue[int]" = queue.Queue()
    for i in range(len(blocks)):
        q.put(i)
    lock = threading.Lock()
    state = {"done": 0, "url_idx": 0, "last_pub": 0.0, "speed_ts": time.time(), "speed_base": 0}
    errors: list[BaseException] = []
    stop = threading.Event()

    def add_bytes(n: int) -> None:
        with lock:
            state["done"] += n
            done = state["done"]
            now = time.time()
            if now - state["last_pub"] >= 0.3:
                state["last_pub"] = now
                dt = max(0.001, now - state["speed_ts"])
                speed = (done - state["speed_base"]) / dt
                state["speed_ts"], state["speed_base"] = now, done
                pct = min(80.0, done / total * 80.0)
                _update_task(task_id, size_done=done, size_total=total, speed=round(speed, 1),
                             status="downloading", progress=round(pct, 1),
                             message=f"下载中 {done / 1048576:.1f}/{total / 1048576:.1f} MB · {speed / 1048576:.2f} MB/s")

    def worker() -> None:
        while not stop.is_set():
            try:
                idx = q.get_nowait()
            except queue.Empty:
                return
            s, e = blocks[idx]
            pos = s
            attempts = 0
            while pos <= e:
                with _TASKS_LOCK:
                    t = _TASKS.get(task_id)
                    if t and t.get("cancel"):
                        stop.set()
                        return
                with lock:
                    url = urls[state["url_idx"] % len(urls)]
                h = dict(headers)
                h["Range"] = f"bytes={pos}-{e}"
                try:
                    req = urllib.request.Request(url, headers=h)
                    with _OPENER.open(req, timeout=20) as resp:
                        status = getattr(resp, "status", 200)
                        if status == 200 and s > 0:
                            # 服务器忽略了 Range，交给单连接兜底
                            raise RuntimeError("NO_RANGE")
                        if status not in (200, 206):
                            raise RuntimeError(f"HTTP {status}")
                        with open(dest, "r+b") as fp:
                            fp.seek(pos)
                            while pos <= e:
                                buf = resp.read(256 * 1024)
                                if not buf:
                                    break
                                if pos + len(buf) - 1 > e:
                                    buf = buf[: e - pos + 1]
                                fp.write(buf)
                                pos += len(buf)
                                add_bytes(len(buf))
                    if pos <= e:
                        raise RuntimeError("连接提前断开")
                except Exception as exc:  # noqa: BLE001
                    if stop.is_set():
                        return
                    if "NO_RANGE" in str(exc):
                        errors.append(RuntimeError("NO_RANGE"))
                        stop.set()
                        return
                    attempts += 1
                    with lock:
                        state["url_idx"] += 1
                    if attempts > 4:
                        errors.append(exc)
                        stop.set()
                        return
                    time.sleep(0.35 * attempts)

    threads = [threading.Thread(target=worker, daemon=True, name=f"dl-{task_id[:6]}-{i}")
               for i in range(max(1, min(concurrency, len(blocks))))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    with _TASKS_LOCK:
        t = _TASKS.get(task_id)
        cancelled = bool(t and t.get("cancel"))
    if cancelled:
        raise CancelledError()
    if errors:
        raise errors[0]


def _ffmpeg_convert(src: Path, dst: Path, quality: str, ffmpeg: str) -> bool:
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
           "-vn", "-codec:a", "libmp3lame"]
    q = str(quality or "0").strip().upper()
    if q.endswith("K"):
        num = re.sub(r"\D", "", q) or "192"
        cmd += ["-b:a", f"{num}k"]
    else:
        cmd += ["-q:a", str(q)]
    cmd.append(str(dst))
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=1800, creationflags=CREATE_NO_WINDOW)
    except Exception as exc:  # noqa: BLE001
        log(f"ffmpeg 执行异常：{exc}")
        return False
    return res.returncode == 0 and dst.exists() and dst.stat().st_size > 0


def _run_task(task_id: str) -> None:
    global _ACTIVE_TASKS
    task = None
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
    if not task:
        return
    tmp_dir = appdata_dir() / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    src_path: Path | None = None
    out_path: Path | None = None
    try:
        cfg = load_settings()
        _update_task(task_id, status="parsing", progress=1.0, message="正在解析视频信息…")
        info = parse_bilibili(task["url"], task["quality"])
        pick = _pick_audio(info["audios"], task["quality"])
        title, uploader = info.get("title") or "", info.get("uploader") or ""
        _update_task(task_id, title=title, uploader=uploader, duration=info.get("duration") or 0,
                     bvid=info.get("bvid") or "", status="downloading", progress=5.0,
                     message="正在探测音频流…")
        headers = dict(info.get("http_headers") or {})
        headers.setdefault("User-Agent", UA)
        headers.setdefault("Referer", "https://www.bilibili.com/")
        headers.setdefault("Origin", "https://www.bilibili.com")
        urls = [u for u in (pick.get("urls") or []) if isinstance(u, str) and u.startswith("http")]
        if not urls:
            raise RuntimeError("没有可用的音频直链")
        ext = str(pick.get("ext") or "m4a").lower()
        src_path = tmp_dir / f"{task_id}-source.{ext}"
        total, urls, ranges_ok = _http_range_probe(urls, headers)
        concurrency = max(1, min(8, int(cfg.get("concurrency") or 4)))
        if ranges_ok and total > 1:
            _update_task(task_id, size_total=total, progress=5.0,
                         message=f"分片下载中（{concurrency} 连接）…")
            try:
                _download_ranged(urls, headers, src_path, task_id, concurrency, total)
            except RuntimeError as exc:
                if "NO_RANGE" not in str(exc):
                    raise
                ranges_ok = False
        if not (ranges_ok and total > 1 and src_path.exists() and src_path.stat().st_size == total):
            # 单连接兜底
            _update_task(task_id, status="downloading", progress=6.0, message="单连接下载中…")
            done = _download_streaming(urls[0], headers, src_path, task_id, total)
            _update_task(task_id, size_done=done, size_total=done)
        with _TASKS_LOCK:
            t = _TASKS.get(task_id)
            if t and t.get("cancel"):
                raise CancelledError()

        # 输出文件名与格式
        want_mp3 = str(task.get("format") or "mp3") == "mp3"
        ffmpeg = find_ffmpeg(str(cfg.get("ffmpeg_path") or ""))
        note = ""
        out_ext = ext
        if want_mp3:
            if ffmpeg:
                tmp_mp3 = tmp_dir / f"{task_id}-out.mp3"
                _update_task(task_id, status="converting", progress=84.0,
                             message="正在用 FFmpeg 转为 MP3…")
                ok = _ffmpeg_convert(src_path, tmp_mp3, task["quality"], ffmpeg)
                if ok:
                    out_ext = "mp3"
                    out_path = tmp_mp3
                else:
                    note = "FFmpeg 转码失败，已保留原始音频"
                    out_path = src_path
            else:
                note = "未检测到 FFmpeg，已保存为原始音频（可在设置里指定 ffmpeg.exe 后重试）"
                out_path = src_path
        else:
            out_path = src_path

        folder = download_dir()
        name = _build_filename(str(cfg.get("filename_template") or ""), uploader, title, out_ext)
        final = _unique_path(folder, name)
        _update_task(task_id, status="converting", progress=96.0, message="正在保存文件…")
        shutil.move(str(out_path), str(final))
        out_path = final
        src_path = None if final == src_path else src_path

        size = final.stat().st_size
        _update_task(task_id, status="done", progress=100.0, message="完成",
                     filename=final.name, file_path=str(final), size_total=size, size_done=size,
                     note=note, speed=0.0)
        if cfg.get("auto_open_folder"):
            try:
                subprocess.Popen(["explorer", "/select,", str(final)])
            except OSError:
                pass
        log(f"任务完成 {task_id} -> {final} ({size} bytes) {note}")
    except CancelledError:
        _update_task(task_id, status="cancelled", message="已取消")
    except ParseError as exc:
        _update_task(task_id, status="error", error=str(exc), message=f"解析失败：{exc}")
    except Exception as exc:  # noqa: BLE001
        log(f"任务失败 {task_id}: {exc}\n{traceback.format_exc()}")
        _update_task(task_id, status="error", error=str(exc), message=f"失败：{exc}")
    finally:
        for p in (src_path, out_path):
            try:
                if p and p.exists() and p.parent == tmp_dir:
                    p.unlink()
            except OSError:
                pass
        with _SLOT_COND:
            _ACTIVE_TASKS = max(0, _ACTIVE_TASKS - 1)
            _SLOT_COND.notify_all()


def submit_task(url: str, quality: str = "", fmt: str = "") -> dict:
    global _ACTIVE_TASKS
    cfg = load_settings()
    q = (quality or cfg.get("quality") or "0").strip()
    f = "original" if str(fmt or cfg.get("format") or "mp3").lower() == "original" else "mp3"
    task = _new_task(url.strip(), q, f)
    task_id = task["id"]

    def runner() -> None:
        global _ACTIVE_TASKS
        while True:
            with _SLOT_COND:
                limit = max(1, min(4, int(load_settings().get("max_parallel_tasks") or 2)))
                if _ACTIVE_TASKS < limit:
                    _ACTIVE_TASKS += 1
                    break
                _SLOT_COND.wait(timeout=1.0)
            with _TASKS_LOCK:
                t = _TASKS.get(task_id)
                if not t or t.get("cancel"):
                    with _SLOT_COND:
                        _ACTIVE_TASKS = max(0, _ACTIVE_TASKS - 1)
                        _SLOT_COND.notify_all()
                    return
        _run_task(task_id)

    threading.Thread(target=runner, daemon=True, name=f"task-{task_id[:6]}").start()
    return _task_public(task)


# --------------------------------------------------------------------------- #
# 本地 HTTP 服务
# --------------------------------------------------------------------------- #
_UI_CACHE: dict = {"stamp": None, "raw": b"", "gzip": b"", "etag": ""}
_UI_LOCK = threading.Lock()
_SERVER: ThreadingHTTPServer | None = None
_STOP_EVENT = threading.Event()


def _ui_payload() -> dict | None:
    path = resource_dir() / "desktop_ui.html"
    try:
        st = path.stat()
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    if _UI_CACHE["stamp"] == stamp:
        return _UI_CACHE
    with _UI_LOCK:
        if _UI_CACHE["stamp"] == stamp:
            return _UI_CACHE
        raw = path.read_bytes()
        _UI_CACHE.update({
            "stamp": (st.st_mtime_ns, len(raw)),
            "raw": raw,
            "gzip": gzip.compress(raw, compresslevel=9),
            "etag": '"' + md5_bytes(raw) + '"',
        })
        return _UI_CACHE


def _license_info() -> dict:
    return {
        "app": APP_NAME,
        "version": APP_VERSION,
        "license": LICENSE_NAME,
        "notice_version": NOTICE_VERSION,
        "watermark": WATERMARK_TEXT,
        "repo_url": REPO_URL,
        "update_url": UPDATE_URL,
        "node_tool_url": NODE_TOOL_URL,
    }


class LocalHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "BiliAudioDesktop/" + APP_VERSION

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 —— 静默访问日志
        return

    # ---- helpers ----
    def _send_bytes(self, status: int, data: bytes, content_type: str,
                    extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_json(self, status: int, obj: object) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, data, "application/json; charset=utf-8",
                         {"Cache-Control": "no-store"})

    def _read_json(self, limit: int = 1024 * 1024) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            return {}
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
            return obj if isinstance(obj, dict) else {}
        except ValueError:
            return {}

    def _resource_ok(self) -> bool:
        if self.headers.get("X-BiliAudio-Desktop") == APP_ID:
            return True
        # 允许同源页面请求（Sec-Fetch-Site: same-origin）以及旧客户端（无该头）
        origin = (self.headers.get("Origin") or "").strip()
        if origin and not re.match(r"^http://(127\.0\.0\.1|localhost)(:\d+)?$", origin):
            return False
        return True

    # ---- GET ----
    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            if path in ("/", "/index.html"):
                payload = _ui_payload()
                if payload is None:
                    self._send_bytes(500, b"desktop_ui.html missing", "text/plain; charset=utf-8")
                    return
                headers = {"Cache-Control": "no-cache", "ETag": payload["etag"], "Vary": "Accept-Encoding"}
                if payload["etag"] in (self.headers.get("If-None-Match") or ""):
                    self._send_bytes(304, b"", "text/html; charset=utf-8", headers)
                    return
                if "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
                    headers["Content-Encoding"] = "gzip"
                    self._send_bytes(200, payload["gzip"], "text/html; charset=utf-8", headers)
                else:
                    self._send_bytes(200, payload["raw"], "text/html; charset=utf-8", headers)
                return
            if path == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon")
                return
            if path == "/api/ping":
                self._send_json(200, {"ok": True, "app": APP_ID, "version": APP_VERSION, "pid": os.getpid()})
                return
            if path == "/api/settings":
                cfg = load_settings()
                ff = find_ffmpeg(str(cfg.get("ffmpeg_path") or ""))
                self._send_json(200, {
                    "ok": True, "settings": cfg, "defaults": DEFAULT_SETTINGS,
                    "ffmpeg": {"path": ff, "found": bool(ff)},
                    "downloads_dir": str(download_dir()),
                    "data_dir": str(appdata_dir()),
                    "app": _license_info(),
                })
                return
            if path == "/api/tasks":
                with _TASKS_LOCK:
                    tasks = [_task_public(_TASKS[i]) for i in _TASK_ORDER if i in _TASKS]
                tasks.reverse()
                self._send_json(200, {"ok": True, "tasks": tasks})
                return
            if path.startswith("/api/task/"):
                tid = path[len("/api/task/"):].strip("/")
                with _TASKS_LOCK:
                    task = _TASKS.get(tid)
                if not task:
                    self._send_json(404, {"ok": False, "detail": "任务不存在"})
                    return
                self._send_json(200, {"ok": True, "task": _task_public(task)})
                return
            if path == "/api/update/check":
                res = check_update(force_remote=True)
                res["node_tool_url"] = NODE_TOOL_URL
                self._send_json(200, {"ok": True, "update": res})
                return
            if path == "/api/parse":
                url = (qs.get("url") or [""])[0]
                quality = (qs.get("quality") or ["0"])[0]
                try:
                    info = parse_bilibili(url, quality)
                    pick = _pick_audio(info["audios"], quality)
                    self._send_json(200, {"ok": True, "title": info["title"], "uploader": info["uploader"],
                                          "duration": info["duration"], "pick": pick})
                except ParseError as exc:
                    self._send_json(400, {"ok": False, "detail": str(exc)})
                return
            self._send_json(404, {"ok": False, "detail": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            log(f"GET {self.path} 异常：{exc}\n{traceback.format_exc()}")
            try:
                self._send_json(500, {"ok": False, "detail": str(exc)})
            except Exception:  # noqa: BLE001
                pass

    # ---- POST ----
    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if not self._resource_ok():
                self._send_json(403, {"ok": False, "detail": "forbidden"})
                return
            if path == "/api/settings":
                patch = self._read_json()
                cfg = update_settings(patch)
                ff = find_ffmpeg(str(cfg.get("ffmpeg_path") or ""))
                self._send_json(200, {"ok": True, "settings": cfg,
                                      "ffmpeg": {"path": ff, "found": bool(ff)},
                                      "downloads_dir": str(download_dir())})
                return
            if path == "/api/extract":
                body = self._read_json()
                url = str(body.get("url") or "").strip()
                if not url:
                    self._send_json(400, {"ok": False, "detail": "缺少链接"})
                    return
                task = submit_task(url, str(body.get("quality") or ""), str(body.get("format") or ""))
                self._send_json(200, {"ok": True, "task": task})
                return
            if path.startswith("/api/task/"):
                rest = path[len("/api/task/"):].strip("/").split("/")
                tid = rest[0] if rest else ""
                action = rest[1] if len(rest) > 1 else ""
                with _TASKS_LOCK:
                    task = _TASKS.get(tid)
                if not task:
                    self._send_json(404, {"ok": False, "detail": "任务不存在"})
                    return
                if action == "cancel":
                    with _TASKS_LOCK:
                        task["cancel"] = True
                    self._send_json(200, {"ok": True})
                    return
                if action == "open":
                    fp = str(task.get("file_path") or "")
                    if not fp or not Path(fp).exists():
                        self._send_json(400, {"ok": False, "detail": "文件不存在或已被移动"})
                        return
                    if os.name == "nt":
                        subprocess.Popen(["explorer", "/select,", fp])
                    else:
                        webbrowser.open(Path(fp).parent.as_uri())
                    self._send_json(200, {"ok": True})
                    return
                if action == "play":
                    fp = str(task.get("file_path") or "")
                    if not fp or not Path(fp).exists():
                        self._send_json(400, {"ok": False, "detail": "文件不存在或已被移动"})
                        return
                    if os.name == "nt":
                        os.startfile(fp)  # type: ignore[attr-defined]
                    else:
                        webbrowser.open(Path(fp).as_uri())
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"ok": False, "detail": "unknown action"})
                return
            if path == "/api/tasks/clear":
                with _TASKS_LOCK:
                    for tid in list(_TASK_ORDER):
                        t = _TASKS.get(tid)
                        if t and t["status"] in ("done", "error", "cancelled"):
                            _TASKS.pop(tid, None)
                            _TASK_ORDER.remove(tid)
                self._send_json(200, {"ok": True})
                return
            if path == "/api/update/apply":
                upd = check_update(force_remote=True)
                if not upd.get("url") or not upd.get("md5"):
                    self._send_json(400, {"ok": False, "detail": "当前没有可用的更新或更新信息不完整"})
                    return
                try:
                    apply_update_and_restart(upd)
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {"ok": False, "detail": str(exc)})
                    return
                self._send_json(200, {"ok": True, "message": "正在更新并重启…"})
                return
            if path == "/api/quit":
                self._send_json(200, {"ok": True})
                threading.Timer(0.25, _shutdown_server).start()
                return
            self._send_json(404, {"ok": False, "detail": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            log(f"POST {self.path} 异常：{exc}\n{traceback.format_exc()}")
            try:
                self._send_json(500, {"ok": False, "detail": str(exc)})
            except Exception:  # noqa: BLE001
                pass


def _shutdown_server() -> None:
    try:
        if _SERVER is not None:
            _SERVER.shutdown()
            _SERVER.server_close()
    except Exception:  # noqa: BLE001
        pass
    _STOP_EVENT.set()


# --------------------------------------------------------------------------- #
# 启动窗口（Edge 应用模式）
# --------------------------------------------------------------------------- #
def find_edge() -> str:
    env = (os.environ.get("EDGE_PATH") or "").strip()
    cands = [env] if env else []
    if os.name == "nt":
        for root in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
            if root:
                cands.append(os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"))
    which = shutil.which("msedge") or shutil.which("microsoft-edge")
    if which:
        cands.append(which)
    for c in cands:
        try:
            if c and Path(c).is_file():
                return c
        except OSError:
            continue
    return ""


def open_window(port: int) -> None:
    if os.environ.get("BILIAUDIO_NO_WINDOW") == "1":
        return
    cfg = load_settings()
    url = f"http://127.0.0.1:{port}/"
    edge = find_edge()
    if edge:
        profile = appdata_dir() / "window-profile"
        args = [
            edge, f"--app={url}", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check",
            f"--window-size={int(cfg.get('window_width') or 1180)},{int(cfg.get('window_height') or 780)}",
            "--disable-features=Translate,msEdgeSplitScreen",
        ]
        try:
            subprocess.Popen(args, close_fds=True)
            return
        except OSError as exc:
            log(f"启动 Edge 窗口失败：{exc}")
    webbrowser.open(url)


def ping_existing(port: int) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping",
                                     headers={"User-Agent": f"{APP_ID}/{APP_VERSION}"})
        with _OPENER.open(req, timeout=1.2) as resp:
            obj = json.loads(resp.read().decode("utf-8", "replace"))
            return bool(isinstance(obj, dict) and obj.get("app") == APP_ID)
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    # 更新替换助手模式：等旧进程退出 → 覆盖 exe → 启动新版本
    if "--apply-update" in sys.argv:
        idx = sys.argv.index("--apply-update")
        try:
            new_path, old_pid, target_exe = sys.argv[idx + 1], int(sys.argv[idx + 2]), sys.argv[idx + 3]
        except (IndexError, ValueError):
            sys.exit(2)
        _apply_update_helper(new_path, old_pid, target_exe)
        return 0

    # 0) 清理上次更新残留的助手副本（不影响本次启动）
    _cleanup_updates_dir()

    # 1) 每次启动先核对内置文件 MD5（防止文件被改）
    bad = verify_embedded_integrity()
    if bad:
        log(f"完整性校验失败：{bad}")
        message_box("程序完整性校验失败，以下文件可能被修改或损坏：\n"
                    + "、".join(bad) + "\n\n为安全起见已停止启动，请重新从官方渠道下载。")
        return 2

    # 2) 已有实例在运行：直接再打开一个窗口即可
    port = int(os.environ.get("BILIAUDIO_PORT") or DEFAULT_PORT)
    if ping_existing(port):
        open_window(port)
        return 0

    # 3) 启动本地服务
    global _SERVER
    server = None
    bound_port = port
    for p in range(port, port + 12):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", p), LocalHandler)
            bound_port = p
            break
        except OSError:
            continue
    if server is None:
        message_box("本地端口被占用，无法启动本地服务。请关闭占用 48321 端口程序后重试。")
        return 1
    _SERVER = server
    log(f"本地服务已启动 http://127.0.0.1:{bound_port}/ （版本 {APP_VERSION}）")
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                     daemon=True, name="local-http").start()

    # 4) 打开界面窗口（Edge --app），无 Edge 时退回默认浏览器
    open_window(bound_port)

    # 5) 常驻直到「退出程序」
    try:
        while not _STOP_EVENT.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 —— 无控制台模式下给用户一个看得见的提示
        try:
            log(f"启动异常：{exc}\n{traceback.format_exc()}")
        except Exception:  # noqa: BLE001
            pass
        message_box(f"程序启动失败：{exc}")
        sys.exit(1)
