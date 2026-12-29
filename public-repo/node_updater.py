#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
BiliAudio 节点远程更新

原理：
    Cloudflare Pages 上放一份「节点文件清单」+ 原文件：
        https://pages.example.com/node/manifest.json
        https://pages.example.com/node/files/<文件名>
    节点启动器每 5 分钟（可调）拉一次清单，比对本地文件的 sha256，
    只下载有变化的文件，校验通过后原子替换，再重启后端。

安全性：
    * 只允许替换 UPDATE_FILES 白名单里的文件，清单里写其它名字直接忽略
      （不可能被诱导去覆盖 cookies/vault.json、python/、ffmpeg/ 等）
    * 每个文件都必须和清单声明的 sha256 完全一致才落盘
    * 先全部下到临时目录、全部校验通过，才逐个原子替换；
      中途任何失败都不会动现有文件
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_MANIFEST_URL = "https://pages.example.com/node/manifest.json"
MANIFEST_URL = os.environ.get("BILI_UPDATE_URL", DEFAULT_MANIFEST_URL)

# 允许远程替换的文件（同时也是本地版本的组成部分）
UPDATE_FILES: Tuple[str, ...] = (
    "app.py",
    "fast_download.py",
    "fast_download_v2.py",
    "check_env.py",
    "index.html",
    "requirements.txt",
    "start_node.py",
    "node_setup.py",
    "node_updater.py",
    "unlock_music.py",
    "mail_service.py",
    # 手机本地转换用的 MP3 编码器（前端懒加载；子目录路径，落盘时会自动建目录）
    "vendor/lame.min.js",
    # 本地 M4A 转 MP4 工具页（静态资源，子目录路径）
    "m4a2mp4/index.html",
    "m4a2mp4/m4a2mp4.js",
    # 后台与节点上报
    "admin_store.py",
    "node_agent.py",
    "admin_web/index.html",
    # 二次元预设背景
    "assets/bg/bg-sakura.jpg",
    "assets/bg/bg-summer-sea.jpg",
    "assets/bg/bg-starry-night.jpg",
    "assets/bg/bg-shrine-dusk.jpg",
    "assets/bg/bg-neon-city.jpg",
)

# 换了这些文件必须重启后端才会生效（index.html 直接由 FileResponse 读盘，不用重启）
RESTART_FILES = {
    "app.py", "fast_download.py", "fast_download_v2.py", "check_env.py",
    "unlock_music.py", "mail_service.py", "admin_store.py", "node_agent.py",
}
# requirements.txt 变了只提醒：节点机是便携 Python，不自动 pip（需要重新打节点包）
DEPS_FILES = {"requirements.txt"}

_MAX_MANIFEST_BYTES = 200_000
_MAX_FILE_BYTES = 3_000_000


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def local_hashes(base: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for name in UPDATE_FILES:
        path = base / name
        out[name] = _file_sha256(path) if path.is_file() else ""
    return out


def local_version(base: Path) -> str:
    """本地节点版本 = 白名单文件哈希的聚合（用于展示/比对）。"""
    hashes = local_hashes(base)
    raw = "|".join(f"{name}={hashes[name]}" for name in UPDATE_FILES)
    return _sha256(raw.encode("utf-8"))[:12]


def _http_get(url: str, timeout: float, max_bytes: int) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "BiliNodeUpdater/1.0",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"响应过大（>{max_bytes}B）")
    return data


def fetch_manifest(url: str = MANIFEST_URL, timeout: float = 20.0) -> Dict[str, Any]:
    raw = _http_get(url, timeout=timeout, max_bytes=_MAX_MANIFEST_BYTES)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("清单不是 JSON 对象")
    return data


def _files_base(manifest_url: str) -> str:
    return manifest_url.rsplit("/", 1)[0] + "/files/"


def check_and_apply(
    base: Path,
    manifest_url: str = MANIFEST_URL,
    log: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    检查并应用更新。

    返回：
        {"updated": bool, "version": str, "changed": [文件名], "need_restart": bool,
         "need_restart_node": bool, "message": str}
    """
    base = Path(base)

    try:
        manifest = fetch_manifest(manifest_url)
    except Exception as exc:  # noqa: BLE001
        return {"updated": False, "changed": [], "message": f"检查更新失败：{exc}"}

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        return {"updated": False, "changed": [], "message": "更新清单为空或格式异常"}

    target_version = str(manifest.get("version") or "")
    local = local_hashes(base)

    pending: List[Tuple[str, str]] = []       # (文件名, 期望 sha256)
    for name, meta in files.items():
        if name not in UPDATE_FILES:          # 白名单之外一律忽略
            continue
        if isinstance(meta, dict):
            want = str(meta.get("sha256") or "")
        else:
            want = str(meta or "")
        want = want.lower()
        if len(want) != 64:
            continue
        if local.get(name, "") != want:
            pending.append((name, want))

    if not pending:
        return {
            "updated": False, "version": target_version, "changed": [],
            "need_restart": False, "need_restart_node": False,
            "message": "已是最新",
        }

    files_base = _files_base(manifest_url)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".update-", dir=str(base)))
    try:
        staged: Dict[str, Path] = {}
        for name, want in pending:
            data = _http_get(f"{files_base}{name}?v={want[:12]}", timeout=30,
                             max_bytes=_MAX_FILE_BYTES)
            got = _sha256(data)
            if got != want:
                raise ValueError(f"{name} 校验不通过（下载内容与清单不一致）")
            path = tmp_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)   # 白名单里可能有子目录（vendor/…）
            path.write_bytes(data)
            staged[name] = path

        changed: List[str] = []
        for name, src in staged.items():
            dst = base / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(src, dst)               # 同盘原子替换
            changed.append(name)

        need_restart = bool(RESTART_FILES & set(changed))
        need_restart_node = bool({"start_node.py", "node_updater.py"} & set(changed))
        note = ""
        if DEPS_FILES & set(changed):
            note = "（requirements.txt 有变化：节点机无法自动装新依赖，需要重新分发节点包）"
        message = f"已更新 {len(changed)} 个文件：{', '.join(sorted(changed))}{note}"
        if log:
            log(f"[更新] {message}")
        return {
            "updated": True, "version": target_version, "changed": sorted(changed),
            "need_restart": need_restart, "need_restart_node": need_restart_node,
            "message": message,
        }
    except Exception as exc:  # noqa: BLE001
        return {"updated": False, "version": target_version, "changed": [],
                "message": f"更新失败（现有文件未改动）：{exc}"}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    import sys

    res = check_and_apply(Path(__file__).resolve().parent, log=print)
    print(res.get("message"))
    print("版本:", res.get("version") or local_version(Path(__file__).resolve().parent))
    if res.get("updated"):
        print("变化文件:", ", ".join(res.get("changed") or []))
    sys.exit(0 if not res.get("message", "").startswith(("检查更新失败", "更新失败")) else 1)
