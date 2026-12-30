#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
check_env.py —— 运行环境检测脚本

职责：
    1. 检测系统是否已安装 FFmpeg（先查 PATH，再查 Windows 常见安装目录）；
    2. 尽量读取 FFmpeg 版本号，确认可执行文件真的能跑起来；
    3. 未安装时在控制台输出友好的中文提示，并给出 Windows 下的安装建议。

调用方式：
    python check_env.py            # 在命令行里单独执行（start.bat 会先调它）
    或在 app.py 启动时通过 check_environment() 复用同一套逻辑。

退出码约定：
    0 -> 环境 OK
    1 -> 环境不满足（缺 FFmpeg / 无法执行）
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Windows 下可执行文件名带 .exe，Linux/macOS 不带
FFMPEG_EXE = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
FFPROBE_EXE = "ffprobe.exe" if os.name == "nt" else "ffprobe"

# Windows 上常见的安装位置：用户即使忘了配 PATH，也尽可能帮他把 FFmpeg 找出来
_WINDOWS_HINTS = [
    r"C:\ffmpeg\bin",
    r"C:\ffmpeg",
    r"C:\Program Files\ffmpeg\bin",
    r"C:\Program Files (x86)\ffmpeg\bin",
    r"C:\ProgramData\chocolatey\bin",
    r"%USERPROFILE%\scoop\shims",              # Scoop 安装（scoop install ffmpeg）
    r"%USERPROFILE%\scoop\apps\ffmpeg\current\bin",
    r"%LOCALAPPDATA%\Microsoft\WinGet\Links",  # winget 安装
]

# 安装建议文案（终端里直接照抄即可）
_WINDOWS_TIPS = """
[!] 未检测到可用的 FFmpeg。本项目依赖它把音频转码为 MP3，必须先安装。

  方案一（推荐，Scoop 包管理器，装完自动进 PATH）：
      1) 以普通用户打开 PowerShell，执行：
         Set-ExecutionPolicy RemoteSigned -Scope CurrentUser
         irm get.scoop.sh | iex
      2) 然后执行：
         scoop install ffmpeg
      3) 关掉当前窗口，重新打开一个终端再运行 start.bat

  方案二（winget，Win10 1809+ 自带）：
      winget install --id Gyan.FFmpeg -e

  方案三（手动下载，最通用）：
      1) 打开 https://www.gyan.dev/ffmpeg/builds/ 下载 "ffmpeg-release-essentials.zip"
      2) 解压到例如 C:\\ffmpeg（解压后应有 C:\\ffmpeg\\bin\\ffmpeg.exe）
      3) 把 C:\\ffmpeg\\bin 加入系统环境变量 Path：
         Win 键搜索"环境变量" -> 编辑系统环境变量 -> 环境变量 ->
         选中 Path -> 编辑 -> 新建 -> 填入 C:\\ffmpeg\\bin -> 确定
      4) 重新打开终端，执行 ffmpeg -version 验证

  验证成功的标志：终端执行 `ffmpeg -version` 能打印出版本信息。
"""


def _iter_windows_candidates():
    """遍历 Windows 常见安装目录，产出可能存在的 ffmpeg 路径。"""
    for raw in _WINDOWS_HINTS:
        # 支持 %USERPROFILE% 这类环境变量
        expanded = os.path.expandvars(raw)
        candidate = Path(expanded) / FFMPEG_EXE
        yield candidate

    # 交给 glob 兜底扫一遍常见的盘符根目录，避免用户装在 D:\tools\ffmpeg 之类的位置
    for drive in ("C:", "D:", "E:"):
        root = Path(f"{drive}/")
        if not root.exists():
            continue
        for pattern in ("ffmpeg*/bin/" + FFMPEG_EXE, "tools/ffmpeg*/bin/" + FFMPEG_EXE):
            try:
                for path in root.glob(pattern):
                    yield path
            except OSError:
                continue


def find_ffmpeg() -> str | None:
    """
    查找 ffmpeg 可执行文件的绝对路径。

    查找顺序：
        1. 环境变量 FFMPEG_PATH（用户可显式指定，优先级最高）
        2. 系统 PATH（shutil.which）
        3. Windows 常见安装目录
    返回：
        找到则返回路径字符串，找不到返回 None
    """
    # 1) 允许用户用环境变量直接指定，例如 FFMPEG_PATH=D:\ffmpeg\bin\ffmpeg.exe
    env_path = os.environ.get("FFMPEG_PATH")
    if env_path:
        p = Path(os.path.expandvars(env_path))
        # 既支持传目录，也支持直接传 exe 路径
        if p.is_dir():
            p = p / FFMPEG_EXE
        if p.is_file():
            return str(p)

    # 2) 查 PATH
    which = shutil.which("ffmpeg")
    if which:
        return which

    # 3) Windows 常见目录兜底
    if os.name == "nt":
        for candidate in _iter_windows_candidates():
            if candidate.is_file():
                return str(candidate)

    return None


def get_ffmpeg_version(ffmpeg_path: str, timeout: float = 10.0) -> str | None:
    """
    执行 `ffmpeg -version` 拿到首行版本信息。
    这一步能验证"文件存在但无法运行"的情况（例如缺 DLL、架构不匹配）。
    """
    try:
        # Windows 下要隐藏弹出的黑框
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        result = subprocess.run(
            [ffmpeg_path, "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if result.returncode != 0:
        return None

    first_line = (result.stdout or "").strip().splitlines()
    return first_line[0] if first_line else "ffmpeg (版本未知)"


def _ffmpeg_check_cache_file() -> Path:
    """校验结果缓存文件（放系统临时目录，不污染项目目录）。"""
    return Path(tempfile.gettempdir()) / "bili_audio_ffmpeg_check.json"


def _ffmpeg_stamp(ffmpeg_path: str) -> list | None:
    """用「绝对路径 + 大小 + 修改时间」标识一个 ffmpeg 可执行文件。"""
    try:
        p = Path(ffmpeg_path).resolve()
        st = p.stat()
        return [str(p), int(st.st_size), int(st.st_mtime)]
    except OSError:
        return None


# 同一个 ffmpeg 文件校验成功后，7 天内不再重复拉起子进程。
# 为什么：Windows 上杀毒软件会扫每次启动的 exe，实测 `ffmpeg -version`
# 单次就要 3 秒多；而服务每次启动都会 check_environment()，白白拖慢启动。
_FFMPEG_OK_TTL = 7 * 24 * 3600


def get_ffmpeg_version_cached(ffmpeg_path: str, force: bool = False) -> str | None:
    """
    get_ffmpeg_version 的带缓存版本：文件没变（路径/大小/mtime 一致）就直接复用上次结果。
    首次运行、文件被替换、缓存过期或设了 BILI_FFMPEG_VERIFY=1 时会重新执行校验。
    """
    stamp = _ffmpeg_stamp(ffmpeg_path)
    if not stamp:
        return None
    cache_file = _ffmpeg_check_cache_file()
    now = time.time()
    if not force and os.environ.get("BILI_FFMPEG_VERIFY") != "1":
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if (isinstance(data, dict) and data.get("stamp") == stamp
                    and data.get("version")
                    and 0 <= now - float(data.get("ts") or 0) < _FFMPEG_OK_TTL):
                return str(data["version"])
        except (OSError, ValueError, TypeError):
            pass
    version = get_ffmpeg_version(ffmpeg_path)
    if version:
        try:
            cache_file.write_text(
                json.dumps({"stamp": stamp, "ts": now, "version": version}),
                encoding="utf-8",
            )
        except OSError:
            pass
    return version


def check_environment(verbose: bool = True) -> bool:
    """
    对外主函数：检测环境是否满足运行条件。

    参数：
        verbose=True 时打印检测过程和中文提示
    返回：
        True  -> 环境 OK
        False -> 缺 FFmpeg 或无法执行
    """
    if verbose:
        print("=" * 62)
        print("  环境检测：FFmpeg")
        print("=" * 62)

    ffmpeg_path = find_ffmpeg()

    if not ffmpeg_path:
        if verbose:
            print("  [X] 未找到 ffmpeg" + (".exe" if os.name == "nt" else ""))
            if os.name == "nt":
                print(_WINDOWS_TIPS)
            else:
                print("\n  请安装：sudo apt install ffmpeg  /  brew install ffmpeg\n")
        return False

    version = get_ffmpeg_version_cached(ffmpeg_path)
    if not version:
        if verbose:
            print(f"  [!] 找到了 FFmpeg 文件，但无法正常执行：{ffmpeg_path}")
            print("      可能是文件损坏、缺少依赖库或与当前系统架构不匹配。")
            print("      建议重新安装一次（Scoop: scoop install ffmpeg）。\n")
        return False

    if verbose:
        print(f"  [√] 已找到 FFmpeg：{ffmpeg_path}")
        print(f"  [√] 版本信息：{version}")
        # ffprobe 一般随 ffmpeg 一起分发，缺失不致命，仅提示
        if not shutil.which("ffprobe"):
            print("  [i] 顺带提示：PATH 中未找到 ffprobe（不影响本项目的 MP3 转换）")
        print("=" * 62)
        print()

    return True


def get_ffmpeg_location() -> str | None:
    """
    返回可直接交给 yt-dlp 的 ffmpeg 路径。

    yt-dlp 的 ffmpeg_location 参数既接受"目录"，也接受"可执行文件全路径"。
    这里统一返回全路径，兼容那些不叫 ffmpeg.exe 的自定义二进制。
    """
    return find_ffmpeg()


if __name__ == "__main__":
    ok = check_environment(verbose=True)
    if not ok:
        print("[失败] 环境检测未通过，程序无法启动。\n")
        sys.exit(1)
    print("[通过] 环境检测通过，可以启动服务了。\n")
    sys.exit(0)
