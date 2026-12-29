# BiliAudio · B 站音频提取器（网页版 + 电脑版）

> 个人开源项目，**免费使用**。基于 **MIT License + 非商业使用附加条款** 发布，**禁止任何商业用途**。
> 仅供个人学习、研究与备份，请遵守平台协议与法律法规，尊重原作者版权。

支持把 B 站视频的音频提取为 MP3（或保留原始 M4A / FLAC），提供两套形态：

| 形态 | 说明 |
| --- | --- |
| **电脑版（Windows 10 / 11）** | 单文件 exe，**完全本地运行**：解析、分片下载、FFmpeg 转码都在本机完成，**不占用任何服务器节点**，不上传链接或账号信息。 |
| **网页版 + 后端** | FastAPI 后端 + 静态前端，可自建部署；带人机验证、批量任务、扫码登录、邮箱发链接、管理员后台与国内高速下载通道。 |

## ⚠️ 使用风险（请务必阅读）

- 本工具仅用于个人学习、研究与备份；请勿用于商业用途，请勿传播他人作品。
- 高频或异常请求可能触发平台风控，造成**限流、验证码、接口受限甚至账号封禁**；由此产生的一切后果由使用者自行承担，**作者不负责处理账号封禁**，也不承担任何账号或数据损失。
- 音频版权归原作者与平台所有；因使用、分发本工具产生的法律纠纷与作者无关。
- 如果不同意以上内容，请停止使用并删除本项目。

## 功能特性

- **提取**：纯接口解析（`view + playurl`，避开网页 412 风控），多码率音频流，自动优选 443 端口的官方 CDN 并支持备用线路。
- **下载**：分片并发（Range）+ 自动降档重试 + 断点续传；音频缓存可经 Blob 存储 + 302 预签名直链高速下载。
- **输出**：MP3（VBR 0~10 或 320K / 192K / 128K，需要 FFmpeg）或原始 M4A / FLAC。
- **网页版**：批量提交（最多 20 个）、分段裁剪、扫码登录、会员音质、邮箱验证码绑定与合并发信、人机验证（Turnstile / 算术题）、多服务器选择、深浅主题。
- **电脑版**：Kazumi 风格布局、8 套内置主题 + 自定义主题、设置页右下角「帮助」（节点工具下载说明 / 一键部署风险提示）、启动 MD5 完整性校验、检查更新与强制更新、使用须知弹窗（可勾选下次不再提醒）、右下角「个人项目 · 免费使用」水印。
- **管理员后台**：数据概览、节点心跳、下载事件、注册邮箱、页面外观、人机验证、**电脑版安装包上传发布 + 强制更新开关**。

## 目录结构

```
app.py                      FastAPI 后端（解析 / 任务 / 登录 / 后台 / 电脑版发布接口）
index.html                  网页版前端（单文件）
admin_web/index.html        管理员后台页面
admin_store.py              后台数据存储（site.json / 事件 / 节点 / 验证）
mail_service.py             邮件服务（Resend）
node_agent.py / node_updater.py / start_node.py / node_setup.py   节点心跳与自更新
fast_download.py / fast_download_v2.py  分片并发下载器
check_env.py                FFmpeg 环境检测
build_pages.py              生成静态部署目录 dist/
functions/api/[[default]].js          EdgeOne Pages Function：/api/* 反代
cloud-functions/fastdl/[[default]].js Blob 存储云函数：音频 / 电脑版安装包上传下载
desktop/                    电脑版（Windows 本地版）源码、界面与构建脚本
deploy/                     Docker / systemd / cloudflared 部署示例
m4a2mp4/、vendor/           可选的前端工具与第三方库
```

## 快速开始（网页版）

需要 Python 3.11+ 与 FFmpeg。

```bash
pip install -r requirements.txt
python app.py
# 打开 http://127.0.0.1:8000
```

环境变量（可选，复制 `.env.example` 参考）：

| 变量 | 说明 |
| --- | --- |
| `HOST` / `PORT` | 监听地址与端口，默认 `127.0.0.1:8000` |
| `BILI_ADMIN_PASSWORD` | 管理员保险柜密码（**务必自行设置**，不要使用默认值） |
| `BILI_ALLOWED_ORIGINS` | CORS 白名单，默认 `*`；生产建议收敛为你的前端域名 |
| `BILI_FASTDL_BASE` / `BILI_FASTDL_AUTH` | 国内高速下载通道（fastdl 云函数）地址与鉴权密钥 |
| `BILI_PUBLIC_SITE` | 对外站点地址（用于生成电脑版下载链接） |
| `BILI_MAX_JOBS` / `BILI_MAX_QUEUE` | 最大并发任务数（默认按 CPU / 内存自动）与排队上限 |
| `BILI_FILE_TTL_MIN` | 产物保留分钟数，默认 10 |
| `BILI_PROXY` / `BILI_KEEP_PROXY` | B 站流量指定代理 / 是否保留系统代理 |
| `FFMPEG_PATH` | 手动指定 ffmpeg 可执行文件路径 |

## 自建部署（可选）

1. **后端**：`app.py` 可直接跑在服务器 / Docker（见 `Dockerfile`、`docker-compose.yml`、`deploy/`），配合 Cloudflare Tunnel 暴露为 `api.example.com`。
2. **静态前端**：`python build_pages.py --api https://api.example.com` 生成 `dist/`，可部署到 Cloudflare Pages 或 EdgeOne Pages；记得把 `functions/` 与 `edgeone.json` 一并部署，`/api/*` 会反代到后端。
3. **高速下载（可选）**：在 EdgeOne Pages 部署 `cloud-functions/fastdl`，修改其中的 `AUTH` 为你的随机密钥，并把 `BILI_FASTDL_BASE` / `BILI_FASTDL_AUTH` 配到后端。Blob 存储桶默认名 `bili-audio-cache`，包含 `audio/`（音频缓存）与 `desktop/`（电脑版安装包与 `latest.json`）两个前缀。
4. **管理员后台**：`/admin/`，首次启动会在 `data/admin_initial_password.txt` 生成初始管理员密码并写入 `data/site.json`，登录后请立即修改并删除该文件。

> 公开部署意味着任何人都能访问你的服务，请自行做好访问控制、人机验证与日志；公开部署带来的滥用、合规与安全风险由部署者自行承担。

## 电脑版（desktop/）

- 构建与使用详见 [`desktop/README.md`](desktop/README.md)。
- 发布更新：管理员登录后台 → 「电脑版更新」→ 填写版本号 / 更新说明 → 选择 exe → 勾选「是否强制更新」→ 上传并发布。后端会把安装包写入存储桶 `desktop/` 并更新 `desktop/latest.json`；网页版下载入口与电脑版「检查更新」会同步生效。
- 电脑版发布清单格式（`desktop/latest.json`）：

```json
{
  "version": "1.0.1",
  "notes": "更新说明",
  "force": false,
  "published_at": 1790000000,
  "file": {"key": "desktop/BiliAudioDesktop-1.0.1.exe", "name": "BiliAudioDesktop-1.0.1.exe", "size": 8174341, "md5": "..."},
  "url": "https://web.example.com/fastdl/file?k=...&n=...&ct=application%2Foctet-stream",
  "node_tool": {"version": "1.0.0", "url": "...", "md5": "...", "size": 0}
}
```

## 安全说明

- 所有登录 Cookie 按浏览器会话隔离保存在 `cookies/sessions/`，不会跨用户共享；`cookies/`、`data/`、`logs/`、`downloads/`、`mail_config.json`、`.env` 均已在 `.gitignore` 中排除，**不要提交**。
- 公开仓库版本已去除所有个人域名、邮箱、默认密码、隧道 ID 与云函数密钥占位，请按 `.env.example` 自行配置。
- 电脑版不联网上传任何使用数据；仅「检查更新 / 下载节点工具 / 一键部署 / 解析下载 B 站音频」会访问对应网络地址。

## 许可协议

[MIT License + Non-Commercial Addendum](LICENSE)：可自由学习、修改、分享，**禁止商用**，须保留版权与许可声明。

> 小彩蛋：LICENSE 文件末尾藏了一句话，认真读到那里的人会看到。🎵

## 免责声明

本项目与哔哩哔哩（Bilibili）官方无关，仅为个人学习与技术交流用途。因使用本工具产生的一切后果由使用者自行承担。
