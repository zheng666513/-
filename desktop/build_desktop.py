#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
构建 BiliAudio 电脑版 exe（PyInstaller 单文件 + 完整性清单）。

用法（在项目根目录）：
    python desktop/build_desktop.py

可选环境变量（会写入 _build_info.py，不提交到公开仓库）：
    BILIAUDIO_UPDATE_URL     例：https://web.example.com/fastdl/desktop/latest
    BILIAUDIO_NODE_TOOL_URL  节点工具 zip 的下载地址
    BILIAUDIO_REPO_URL       项目仓库地址（一键部署跳转）
    UPX_DIR                  可选：upx.exe 所在目录（进一步压缩体积）
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent

DEFAULT_UPDATE_URL = os.environ.get("BILIAUDIO_UPDATE_URL", "https://example.com/fastdl/desktop/latest")
DEFAULT_NODE_TOOL_URL = os.environ.get("BILIAUDIO_NODE_TOOL_URL", "")
DEFAULT_REPO_URL = os.environ.get("BILIAUDIO_REPO_URL", "https://github.com/your-name/your-repo")


def md5_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fp:
        for block in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def write_build_info() -> None:
    content = (
        "# -*- coding: utf-8 -*-\n"
        "# 由 build_desktop.py 自动生成（不要提交到公开仓库）\n"
        f"UPDATE_URL = {DEFAULT_UPDATE_URL!r}\n"
        f"NODE_TOOL_URL = {DEFAULT_NODE_TOOL_URL!r}\n"
        f"REPO_URL = {DEFAULT_REPO_URL!r}\n"
    )
    (ROOT / "_build_info.py").write_text(content, encoding="utf-8")
    print(f"[build] _build_info.py: UPDATE_URL={DEFAULT_UPDATE_URL}")


def write_integrity() -> dict:
    files = {}
    ui = ROOT / "desktop_ui.html"
    files[ui.name] = md5_file(ui)
    manifest = {
        "app": "BiliAudioDesktop",
        "built_at": int(time.time()),
        "files": files,
    }
    (ROOT / "integrity.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[build] integrity.json: {files}")
    return manifest


def main() -> int:
    write_build_info()
    manifest = write_integrity()

    dist_dir = ROOT / "dist"
    build_dir = ROOT / "build"
    for d in (dist_dir, build_dir):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "BiliAudioDesktop",
        "--distpath", str(dist_dir),
        "--workpath", str(build_dir),
        "--specpath", str(build_dir),
        "--add-data", f"{ROOT / 'desktop_ui.html'}{os.pathsep}.",
        "--add-data", f"{ROOT / 'integrity.json'}{os.pathsep}.",
        "--exclude-module", "tkinter",
        "--exclude-module", "_tkinter",
        "--exclude-module", "unittest",
        "--exclude-module", "pydoc",
        "--exclude-module", "doctest",
        "--exclude-module", "sqlite3",
        "--exclude-module", "asyncio",
        "--exclude-module", "multiprocessing",
        "--exclude-module", "xmlrpc",
        "--exclude-module", "lib2to3",
        "--exclude-module", "distutils",
        "--exclude-module", "setuptools",
        "--exclude-module", "pkg_resources",
        "--exclude-module", "PIL",
        "--exclude-module", "numpy",
        str(ROOT / "desktop_app.py"),
    ]
    upx_dir = os.environ.get("UPX_DIR", "").strip()
    upx = Path(upx_dir) / "upx.exe" if upx_dir else None
    if not upx or not upx.is_file():
        upx = shutil.which("upx")
        if upx:
            upx = Path(upx)
    if upx and upx.is_file():
        cmd += ["--upx-dir", str(upx.parent)]
        print(f"[build] 使用 UPX：{upx}")
    else:
        print("[build] 未找到 upx，跳过体积压缩（可设 UPX_DIR）")

    print("[build] PyInstaller 开始构建…")
    res = subprocess.run(cmd, cwd=str(PROJECT))
    if res.returncode != 0:
        print("[build] 构建失败")
        return res.returncode

    exe = dist_dir / "BiliAudioDesktop.exe"
    if not exe.is_file():
        print("[build] 找不到产物 exe")
        return 1
    size = exe.stat().st_size
    digest = md5_file(exe)
    info = {
        "version": "1.0.0",
        "exe": exe.name,
        "size": size,
        "size_mb": round(size / 1048576, 2),
        "md5": digest,
        "built_at": int(time.time()),
        "files": manifest["files"],
        "update_url": DEFAULT_UPDATE_URL,
        "node_tool_url": DEFAULT_NODE_TOOL_URL,
        "repo_url": DEFAULT_REPO_URL,
    }
    (dist_dir / "build_info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[build] 完成：{exe}  {size} bytes ({size / 1048576:.2f} MB)  MD5={digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
