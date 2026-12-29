# BiliAudio 电脑版（Windows 10 / 11）

一个**完全本地运行**的 B 站音频提取桌面工具：不占用任何服务器节点，解析、分片下载、FFmpeg 转码全部在本机完成。

- 单文件 exe（约 8MB），双击即用；界面用系统自带 Edge 的「应用窗口」打开，不需要额外安装浏览器内核。
- 界面布局参考 Kazumi：左侧导航 + 卡片式内容 + 设置页右下角「帮助」。
- 内置 8 套主题 + 自定义主题（主色 / 辅色 / 背景 / 卡片 / 文字 / 圆角）。
- 每次启动先核对内置页面 MD5；检查更新时再比对 exe 自身 MD5，发现文件被修改会显著提示并建议重新下载官方版本。
- 支持「检查更新」与管理员后台的**强制更新**开关。
- 支持「使用须知（MIT + 禁止商用 + 使用风险）」弹窗，可勾选「下次不再提醒」。

## 使用

1. 从项目 Release 或官方页面下载 `BiliAudioDesktop.exe`，放到任意文件夹运行。
2. 首次打开会弹出使用须知；同意后即可使用。
3. 粘贴 B 站链接（每行一个，最多 20 个）→ 选择音质 / 输出格式 → 「开始提取」。
4. 任务完成后文件保存在「下载文件夹 / BiliAudioDesktop」；在「下载任务」里可直接打开文件夹或播放。

### 输出格式

- **MP3**：需要本机有 FFmpeg。程序会自动在程序同目录、PATH、`C:\ffmpeg\bin` 等常见位置查找；也可以在「设置 → FFmpeg」里手动指定 `ffmpeg.exe`。找不到 FFmpeg 时会自动保存为原始音频（M4A / FLAC）并在任务里提示。
- **原始音频**：不依赖 FFmpeg，直接保存 B 站提供的 M4A / FLAC 音轨。

## 设置页（右下角帮助）

- **节点工具（可选）**：给想自己部署网页版 / 给其他设备加速的人准备的自建节点工具包，附原因说明与安全性说明（开源可审计、不含个人信息或密钥、提供 MD5）。电脑版本身不需要它。
- **一键部署**：点击后会先弹出风险提示；确认后才跳转到 GitHub 仓库。部署到公网需要服务器、域名、HTTPS，并自行承担合规与安全责任。
- 其他可调项：默认音质、默认格式、下载目录、同时下载任务数（1~4）、单任务连接数（1~8）、文件名模板、完成后打开文件夹、FFmpeg 路径、启动检查更新、退出程序等。

## 完整性校验与更新

- 构建时 `build_desktop.py` 会生成 `integrity.json`，记录内置 `desktop_ui.html` 的 MD5。每次启动会重新计算并比对，不一致则拒绝启动。
- 「检查更新」会请求 `UPDATE_URL`（默认指向部署者的版本清单），比较版本号与 exe 的 MD5：
  - 远端版本更新 → 提示更新（若 `force=true` 则为不可跳过的强制更新）。
  - 远端版本与本机一致但 MD5 不一致 → 判定为「文件被修改」并提示重新下载官方版本。
  - 离线时使用上次缓存清单，同样能发现本机文件被改。
- 更新下载会校验 MD5，校验通过后由旧进程拉起替换助手，等待旧进程退出后覆盖 exe 并重启。

## 从源码构建

```bash
pip install pyinstaller
# 可选：把下面三个变量换成你自己的地址（不设置则为占位符）
set BILIAUDIO_UPDATE_URL=https://web.example.com/fastdl/desktop/latest
set BILIAUDIO_NODE_TOOL_URL=https://web.example.com/fastdl/file?k=desktop%2FBiliAudioNodeTool-1.0.0.zip&n=BiliAudioNodeTool-1.0.0.zip&ct=application%2Fzip
set BILIAUDIO_REPO_URL=https://github.com/your-name/bilibili-audio
python build_desktop.py
# 产物：desktop/dist/BiliAudioDesktop.exe 与 build_info.json（含 MD5 / 大小）
```

也可以直接源码运行调试：

```bash
set BILIAUDIO_NO_WINDOW=1
set BILIAUDIO_PORT=48421
python desktop_app.py
```

## 本地数据位置

`%LOCALAPPDATA%\BiliAudioDesktop\`：`settings.json`（设置 / 主题）、`release_cache.json`（更新缓存）、`warm.json`（buvid 缓存）、`desktop.log`、`window-profile\`（Edge 应用窗口配置）。所有数据只保存在本机，卸载时直接删除该目录即可。

## 许可与风险

本项目基于 **MIT License + 非商业使用附加条款** 发布（详见根目录 `LICENSE`）——免费使用，禁止商用。

> 使用风险：本工具仅供个人学习、研究与备份。高频请求可能触发平台风控，导致限流、验证码、接口受限甚至账号封禁；由此产生的一切后果由使用者自行承担，作者不处理账号封禁，也不承担任何账号或数据损失。
