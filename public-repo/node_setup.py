#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
BiliAudio 节点管理（便携版）

双击「启动节点.bat」时由它完成三件事：
    1. 把节点写进「当前用户」的开机启动项（注册表 HKCU\\...\\Run）
       —— 登录 Windows 后由 pythonw 静默拉起，没有任何黑窗口
    2. 立刻在后台启动节点（同样无窗口）
    3. 等几秒，把状态打印出来

子命令：
    （无）      安装开机自启 + 后台启动 + 显示状态
    --install   只安装开机自启
    --uninstall 删除开机自启
    --start     只后台启动
    --stop      停止节点（连同其子进程）
    --status    查看状态
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
PYTHONW = BASE / "python" / "pythonw.exe"
START_PY = BASE / "start_node.py"
LOGS = BASE / "logs"
STATUS_FILE = LOGS / "node.status"

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "BiliAudioNode"

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000


def _import_start():
    sys.path.insert(0, str(BASE))
    import start_node  # noqa: PLC0415 —— 复用 pid 相关函数
    return start_node


def autostart_command() -> str:
    # 注意：注册表里的路径必须整体加引号，路径可能含空格/中文
    return f'"{PYTHONW}" "{START_PY}" --daemon'


def install_autostart() -> bool:
    if os.name != "nt":
        print("非 Windows 系统，跳过开机自启安装")
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, autostart_command())
        return True
    except OSError as exc:
        print(f"写入开机自启失败：{exc}")
        return False


def uninstall_autostart() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_NAME)
        return True
    except FileNotFoundError:
        return True
    except OSError as exc:
        print(f"删除开机自启失败：{exc}")
        return False


def autostart_installed() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, RUN_NAME)
            return bool(value)
    except OSError:
        return False


def start_daemon() -> str:
    """后台启动（无窗口）。返回 started / already / failed。"""
    sn = _import_start()
    pid = sn.read_pid()
    if pid and sn.pid_alive(pid):
        return "already"
    if not PYTHONW.is_file() or not START_PY.is_file():
        return "failed"

    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    try:
        subprocess.Popen(
            [str(PYTHONW), str(START_PY), "--daemon"],
            cwd=str(BASE),
            creationflags=flags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        print(f"启动失败：{exc}")
        return "failed"
    return "started"


def wait_ready(seconds: int = 25) -> str:
    sn = _import_start()
    deadline = time.time() + seconds
    last = ""
    while time.time() < deadline:
        pid = sn.read_pid()
        if pid and sn.pid_alive(pid):
            try:
                last = STATUS_FILE.read_text(encoding="utf-8").strip()
            except OSError:
                last = ""
            if "[OK] 正常" in last:
                return last
        time.sleep(1)
    return last


def stop_node() -> None:
    sn = _import_start()
    pid = sn.read_pid()
    if not (pid and sn.pid_alive(pid)):
        print("节点当前没有在运行。")
        return
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                   capture_output=True, text=True, encoding="gbk", errors="replace")
    # 清理可能残留的 pid 文件
    try:
        if sn.read_pid() == pid:
            sn.PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    print(f"已停止节点（pid={pid}，含后端和隧道子进程）。")


def show_status() -> None:
    sn = _import_start()
    pid = sn.read_pid()
    alive = bool(pid and sn.pid_alive(pid))
    print(f"节点进程：{'运行中 pid=' + str(pid) if alive else '未运行'}")
    print(f"开机自启：{'已安装（登录后静默后台启动）' if autostart_installed() else '未安装'}")
    try:
        import node_updater
        print(f"节点版本：{node_updater.local_version(BASE)}（每 5 分钟自动检查远程更新）")
    except Exception:  # noqa: BLE001
        pass
    try:
        line = STATUS_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        line = ""
    if line:
        print("最近状态：" + line)


def check_update_now() -> int:
    """立即检查远程更新；有变化就替换文件并重启节点让新代码生效。"""
    try:
        import node_updater
    except Exception as exc:  # noqa: BLE001
        print(f"缺少更新模块 node_updater.py：{exc}")
        return 1

    before = node_updater.local_version(BASE)
    print(f"当前版本：{before}")
    print("检查更新源：https://pages.example.com/node/manifest.json")
    res = node_updater.check_and_apply(BASE, log=None)
    msg = str(res.get("message") or "")
    print(msg)
    if not res.get("updated"):
        ok = msg in ("已是最新",)
        return 0 if ok else 1

    print(f"新版本：{res.get('version')}")
    print(f"变化文件：{', '.join(res.get('changed') or [])}")
    if res.get("need_restart_node"):
        print("注意：启动器文件有变化，重启节点进程后完全生效（当前进程已继续使用旧代码）。")

    sn = _import_start()
    pid = sn.read_pid()
    if res.get("need_restart") and pid and sn.pid_alive(pid):
        print("正在重启节点使新代码生效…")
        stop_node()
        time.sleep(1.5)
        start_daemon()
        line = wait_ready(25)
        if line:
            print(line)
    return 0


def main() -> int:
    args = set(sys.argv[1:])

    if "--stop" in args:
        stop_node()
        return 0
    if "--status" in args:
        show_status()
        return 0
    if "--update" in args:
        return check_update_now()
    if "--uninstall" in args:
        ok = uninstall_autostart()
        print("已移除开机自启。" if ok else "没有找到开机自启项。")
        return 0
    if "--install" in args:
        ok = install_autostart()
        print("已设置开机自启：之后登录 Windows 会在后台自动运行（无窗口）。" if ok else "开机自启设置失败。")
        return 0 if ok else 1
    if "--start" in args:
        print("节点已在运行，无需重复启动。" if start_daemon() == "already" else "已后台启动节点。")
        return 0

    # ---- 默认：安装自启 + 后台启动 + 显示状态 ----
    print("=" * 56)
    print("  BiliAudio 加速节点：安装并后台启动")
    print("=" * 56)

    print("[0/3] 检查远程更新…")
    try:
        import node_updater
        upd = node_updater.check_and_apply(BASE, log=None)
        msg = str(upd.get("message") or "")
        if upd.get("updated"):
            print("      " + msg + "（重启后端后生效）")
        elif msg == "已是最新":
            print("      已是最新版本")
        else:
            print(f"      跳过（{msg}）")
    except Exception as exc:  # noqa: BLE001
        print(f"      跳过（{exc}）")

    print("[1/3] 设置开机自启…")
    if install_autostart():
        print("      已写入当前用户启动项：登录 Windows 后自动在后台运行，无窗口")
    else:
        print("      开机自启未设置成功（不影响本次启动）")

    print("[2/3] 启动节点…")
    result = start_daemon()
    if result == "already":
        print("      节点已在运行，跳过启动")
    elif result == "started":
        print("      已在后台启动（无窗口）")
    else:
        print("      启动失败，请检查文件是否完整解压")
        return 1

    print("[3/3] 等待节点就绪…")
    line = wait_ready(25)
    if line:
        print("      " + line)

    print()
    print("完成：")
    print("  * 节点现在在后台运行，没有窗口，关掉本窗口不影响它")
    print("  * 以后每次开机登录会自动启动，不用再手动打开")
    print("  * 想停止节点：双击「停止节点.bat」")
    print("  * 不想开机自启：双击「卸载开机自启.bat」")
    return 0


if __name__ == "__main__":
    sys.exit(main())
