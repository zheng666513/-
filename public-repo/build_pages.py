#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
build_pages.py —— 生成 Cloudflare Pages 用的静态产物目录 dist/

这个项目没有前端构建链（没有 npm/webpack），index.html 本身就是最终产物。
这个脚本只做三件事：
    1. 清空并重建 dist/
    2. 把 index.html 复制成 dist/index.html
    3. 生成 dist/_headers（Cloudflare Pages 的安全/缓存响应头配置）

用法：
    python build_pages.py                                   # 不注入后端地址（页面里手填）
    python build_pages.py --api https://api.example.com
    npx wrangler pages deploy dist --project-name=bilibili-audio

注意：dist 里只放静态前端。Python 后端（yt-dlp + FFmpeg）无法运行在 Pages 上，
需要单独部署，前端在页面上点「设置后端地址」填它的地址即可。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
INDEX = ROOT / "index.html"

# Cloudflare Pages 的 _headers 配置：
#   - 全站加基础安全头
#   - index.html 不缓存，保证每次部署后用户拿到新版本
#   - sw.js 每次都要校验：不校验的话浏览器拿着旧 Service Worker 不放
HEADERS = """/*
  X-Content-Type-Options: nosniff
  X-Frame-Options: DENY
  Referrer-Policy: strict-origin-when-cross-origin
  Permissions-Policy: geolocation=(), microphone=(), camera=()

/index.html
  Cache-Control: no-cache, must-revalidate

/sw.js
  Cache-Control: no-cache, must-revalidate

/node/manifest.json
  Cache-Control: no-cache, must-revalidate

/unlock/index.html
  Cache-Control: no-cache, must-revalidate

/unlock/guard.js
  Cache-Control: no-cache, must-revalidate

/unlock/backend/index.html
  Cache-Control: no-cache, must-revalidate

/unlock/backend/unlock.worker.js
  Cache-Control: public, max-age=86400

/m4a2mp4/index.html
  Cache-Control: no-cache, must-revalidate

/m4a2mp4/m4a2mp4.js
  Cache-Control: public, max-age=600, must-revalidate

/admin/index.html
  Cache-Control: no-cache, must-revalidate

/assets/*
  Cache-Control: public, max-age=86400

/vendor/lame.min.js
  Cache-Control: public, max-age=31536000, immutable
"""

# 远程更新：节点机每 5 分钟拉一次 /node/manifest.json 比对 sha256，
# 有变化的文件才去下载 /node/files/<文件名>。
# 这些文件是「节点包」的程序部分（不含 cookies/vault.json、python/、ffmpeg/ 等）。
NODE_UPDATE_FILES = (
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
    "vendor/lame.min.js",
    "mail_service.py",
    "m4a2mp4/index.html",
    "m4a2mp4/m4a2mp4.js",
    "admin_store.py",
    "node_agent.py",
    "admin_web/index.html",
    "assets/bg/bg-sakura.jpg",
    "assets/bg/bg-summer-sea.jpg",
    "assets/bg/bg-starry-night.jpg",
    "assets/bg/bg-shrine-dusk.jpg",
    "assets/bg/bg-neon-city.jpg",
)


def build_node_updates(dist: Path, root: Path) -> None:
    node_dir = dist / "node"
    files_dir = node_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    files = {}
    for name in NODE_UPDATE_FILES:
        src = root / name
        if not src.is_file():
            print(f"[警告] 缺少节点文件 {name}，远程更新清单跳过它")
            continue
        data = src.read_bytes()
        out_path = files_dir / name
        out_path.parent.mkdir(parents=True, exist_ok=True)   # 白名单里可能有子目录（vendor/…）
        out_path.write_bytes(data)
        files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}

    version = hashlib.sha256(
        json.dumps(files, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:12]
    manifest = {"version": version, "updated_at": int(time.time()), "files": files}
    (node_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[远程更新] node/manifest.json 版本 {version}（{len(files)} 个文件）")

# Service Worker：只缓存页面外壳（index.html），接口请求一律放行。
# 策略 stale-while-revalidate：
#   先立刻返回缓存（用户 0 等待，哪怕到 Cloudflare 的链路要 3 秒），
#   同时后台拉最新版写回缓存，下次打开就是新的。
# 版本号由 build_pages.py 按 index.html 内容哈希生成：
#   每次部署内容变了 -> sw.js 内容变 -> 浏览器更新 SW -> 清掉旧缓存。
SW_TEMPLATE = """/* 由 build_pages.py 生成，不要手改 */
const VERSION = '__VERSION__';
const CACHE = 'bili-shell-' + VERSION;
const SHELL = '/index.html';

// 取回来的页面必须包成「干净 Response」再入缓存：
// Cloudflare Pages 访问 /index.html 会 308 跳到 /，跟随后的响应带 redirected 标记，
// 直接喂给导航请求 Chrome 会判 ERR_FAILED；同时去掉压缩头避免二次解码。
function cleanHtml(text) {
  return new Response(text, {
    status: 200,
    headers: { 'Content-Type': 'text/html; charset=utf-8' },
  });
}

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    try {
      const resp = await fetch('/', { cache: 'reload' });
      if (resp.ok) {
        const cache = await caches.open(CACHE);
        await cache.put(SHELL, cleanHtml(await resp.text()));
      }
    } catch (_) { /* 离线安装失败：下次导航再补缓存 */ }
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k.startsWith('bili-shell-') && k !== CACHE).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // 只接管首页外壳的导航：/unlock/、/m4a2mp4/ 是独立页面，
  // 不能因为 req.mode === 'navigate' 就把它们也换成首页缓存（否则点进去还是首页）
  const isShell = url.pathname === '/' || url.pathname === SHELL;
  if (!isShell) return;

  // 后台更新：从网络拉最新页面写回缓存。
  // 注意 waitUntil 必须在事件同步阶段调用（放进 async 里 await 之后会抛
  // InvalidStateError，页面直接 ERR_FAILED），所以这里先同步启动再登记。
  const network = (async () => {
    try {
      const resp = await fetch(req.url, { cache: 'no-store' });
      if (!resp || !resp.ok) return resp;
      const html = await resp.text();
      const clean = cleanHtml(html);
      const cache = await caches.open(CACHE);
      await cache.put(SHELL, clean.clone());
      return clean;
    } catch (_) {
      return null;
    }
  })();

  event.waitUntil(network.then(() => undefined));

  event.respondWith((async () => {
    const cached = await caches.match(SHELL);
    if (cached) return cached;          // 有缓存立刻返回，网络更新在后台继续
    const fresh = await network;
    return fresh || new Response('offline', {
      status: 503,
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
    });
  })());
});
"""


def inject_default_api(html: str, api_base: str) -> str:
    """
    把默认后端地址注入到页面里（window.__DEFAULT_API__）。

    前端读取顺序：localStorage 里用户手填的 > 这里的默认值 > 同源。
    只允许 http/https，避免把任意字符串塞进 <script> 造成 XSS。
    """
    if not api_base:
        return html
    if not re.match(r"^https?://[^\s\"'<>]+$", api_base):
        print(f"[警告] --api 不是合法地址，已忽略：{api_base}")
        return html

    snippet = f'  <script>window.__DEFAULT_API__ = "{api_base}";</script>\n'
    if "</title>" not in html:
        print("[警告] 页面里找不到 </title>，跳过注入")
        return html
    return html.replace("</title>", "</title>\n" + snippet, 1)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 Cloudflare Pages 用的 dist/")
    parser.add_argument(
        "--api",
        default=os.environ.get("BILI_API_BASE", ""),
        help="注入默认后端地址，例如 https://api.example.com（也可用环境变量 BILI_API_BASE）",
    )
    args = parser.parse_args()
    api_base = (args.api or "").strip().rstrip("/")

    if not INDEX.exists():
        print("[失败] 找不到 index.html")
        return 1

    # 1) 清空重建，避免上次的残留文件被打包进去
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    # 2) 复制前端单文件，并按需注入默认后端地址
    html = INDEX.read_text(encoding="utf-8")
    html = inject_default_api(html, api_base)
    (DIST / "index.html").write_text(html, encoding="utf-8")

    # 2.5) 生成 Service Worker（版本号 = 页面内容哈希，内容一变就触发浏览器更新）
    version = hashlib.sha1((DIST / "index.html").read_bytes() + b"sw-v2").hexdigest()[:10]
    (DIST / "sw.js").write_text(SW_TEMPLATE.replace("__VERSION__", version), encoding="utf-8")

    # 2.6) 节点远程更新清单（/node/manifest.json + /node/files/*）
    build_node_updates(DIST, ROOT)

    # 2.7) 音乐解锁页（/unlock/）：复制解锁核心 + 页面并注入默认后端地址
    unlock_src = ROOT / "unlock_web"
    if unlock_src.is_dir():
        shutil.copytree(unlock_src, DIST / "unlock")
        for page in (DIST / "unlock" / "index.html", DIST / "unlock" / "backend" / "index.html"):
            if page.is_file():
                page.write_text(
                    inject_default_api(page.read_text(encoding="utf-8"), api_base),
                    encoding="utf-8",
                )
    else:
        print("[警告] 缺少 unlock_web/，跳过音乐解锁页面")

    # 2.8) 前端懒加载的第三方库（手机本地转换用的 MP3 编码器）
    vendor_src = ROOT / "vendor"
    if vendor_src.is_dir():
        shutil.copytree(vendor_src, DIST / "vendor")
    else:
        print("[警告] 缺少 vendor/，手机本地转换将无法加载 MP3 编码器")

    # 2.9) 本地 M4A 转 MP4 工具页（/m4a2mp4/，纯前端，不依赖后端）
    m4a_src = ROOT / "m4a2mp4"
    if m4a_src.is_dir():
        shutil.copytree(m4a_src, DIST / "m4a2mp4")
    else:
        print("[警告] 缺少 m4a2mp4/，本地 M4A 转 MP4 页面不会部署")

    # 2.10) 后台控制台（/admin/）：注入默认后端地址后一起部署
    admin_src = ROOT / "admin_web"
    if admin_src.is_dir():
        shutil.copytree(admin_src, DIST / "admin")
        admin_index = DIST / "admin" / "index.html"
        if admin_index.is_file():
            admin_index.write_text(
                inject_default_api(admin_index.read_text(encoding="utf-8"), api_base),
                encoding="utf-8",
            )
    else:
        print("[警告] 缺少 admin_web/，后台页面不会部署到静态站")

    # 2.11) 预设二次元背景（/assets/bg/）
    assets_src = ROOT / "assets"
    if (assets_src / "bg").is_dir():
        shutil.copytree(assets_src, DIST / "assets")
    else:
        print("[警告] 缺少 assets/bg/，后台预设背景图不会部署")

    # 2.9) EdgeOne Pages Functions（/api/* 反代到后端）+ edgeone.json
    #      直接上传类型需要把 functions 目录与 edgeone.json 一起放在部署包根目录。
    func_src = ROOT / "functions"
    if func_src.is_dir():
        shutil.copytree(func_src, DIST / "functions")
    edgeone_cfg = ROOT / "edgeone.json"
    if edgeone_cfg.is_file():
        shutil.copy2(edgeone_cfg, DIST / "edgeone.json")

    # 3) 写入响应头配置
    (DIST / "_headers").write_text(HEADERS, encoding="utf-8")

    # 4) 打印产物清单，方便核对
    total = 0
    print("[完成] dist/ 已生成：")
    for f in sorted(DIST.iterdir()):
        if f.is_dir():
            sub = sum(p.stat().st_size for p in f.rglob("*") if p.is_file())
            print(f"    {f.name + '/':16} {sub/1024:8.1f} KB")
            total += sub
            continue
        size = f.stat().st_size
        total += size
        print(f"    {f.name:16} {size/1024:8.1f} KB")
    print(f"    合计 {total/1024:.1f} KB")
    print()
    if api_base:
        print(f"默认后端地址：{api_base}")
    else:
        print("默认后端地址：未注入（用户在页面里点「设置后端地址」填写）")
    print()
    print("下一步：npx wrangler pages deploy dist --project-name=bilibili-audio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
