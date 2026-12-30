#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
fast_download.py —— B 站音频流的 Range 分片并发下载器

为什么单独写一个模块：
    yt-dlp 下载 DASH 单文件音轨时是"一条连接从头读到尾"。
    遇到 PCDN 节点按连接限速（实测有的节点只有 90KB/s），单连接就很吃亏。
    这里用 HTTP Range 把文件切成几块并行拉，再把块拼起来，能在不改
    yt-dlp 解析逻辑的前提下把单任务带宽榨出来。

两条硬约束（比速度更重要）：
    1) 全局并发死死卡住：所有任务共用同一个 BoundedSemaphore，
       同一时刻打到 B 站 CDN 的请求不超过 GLOBAL_CONCURRENCY（默认 2）。
       20 个任务只会排队，不会一起冲上去触发 412。
    2) 412 立刻停手：命中 412 就进入全局冷却 + 指数退避，
       冷却期内新任务直接快速失败，绝不"越试封得越久"。

几个实测得到的细节：
    * B 站 PCDN 节点（*.mcdn.bilivideo.cn）**不支持 HEAD**，返回 404。
      所以探测文件大小用 "GET + Range: bytes=0-0"，从 Content-Range 里读 total。
    * 分片请求必须带 Referer / Origin / UA，否则容易被判盗链。
    * 落盘用"每片一个 .part 文件 + 最后按序拼接"：
      崩溃后已下完的分片还在，下次能续；也不会留下半截的成品文件。
"""

from __future__ import annotations

import os
import random
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
GLOBAL_CONCURRENCY = int(os.environ.get("BILI_CDN_CONCURRENCY", "2"))   # 红线：全局最多 2 个并发请求
MIN_CHUNK = 1 * 1024 * 1024          # 单片最小 1MB，避免头部开销占比过高
MAX_CHUNK = 8 * 1024 * 1024          # 单片最大 8MB，避免单请求拖太久
CHUNK_THREADS = int(os.environ.get("BILI_CHUNK_THREADS", "2"))          # 单任务分几片并行
READ_TIMEOUT = 25
CONNECT_TIMEOUT = 10
BACKOFF = (2, 4, 8)                  # 412/超时的退避秒数
TASK_JITTER = (1.5, 3.0)             # 任务开始前的随机停顿（秒），打散节奏
CHUNK_JITTER = (0.4, 1.2)            # 每个分片请求之间的随机停顿
MIN_RATE_BPS = 25 * 1024             # 低于 25KB/s 视为坏节点，主动熔断换节点

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept-Encoding": "identity",   # 关键：不要 gzip，否则 Range 字节数和偏移会错位
    "Connection": "keep-alive",
}

# 全局信号量：所有任务共享，保证"同一时刻最多 N 个 CDN 请求"
_CDN_SEM = threading.BoundedSemaphore(GLOBAL_CONCURRENCY)

# 412 冷却（进程级），单位：时间戳
_RISK_LOCK = threading.Lock()
_RISK_UNTIL = 0.0
RISK_COOLDOWN = 600


class RiskControlError(RuntimeError):
    """命中 412 / 风控。调用方应该停止继续请求。"""


class DownloadCancelled(RuntimeError):
    """外部要求取消（本项目暂未用到，留给以后接"取消任务"）。"""


class StalledError(RuntimeError):
    """
    节点"能连上但几乎不传数据"。

    B 站 PCDN 节点质量差别极大：好的 1.5MB/s，差的只有几 KB/s，
    而且这种慢节点不会触发 read timeout（一直有零星字节），
    只能靠"速率熔断"主动放弃，换一个新的 playurl（通常换到别的节点）。
    """


def risk_remaining() -> int:
    with _RISK_LOCK:
        return max(0, int(_RISK_UNTIL - time.time()))


def enter_risk_cooldown(seconds: int = RISK_COOLDOWN) -> int:
    global _RISK_UNTIL
    with _RISK_LOCK:
        _RISK_UNTIL = max(_RISK_UNTIL, time.time() + seconds)
        return int(_RISK_UNTIL - time.time())


def _build_session() -> requests.Session:
    """
    整批复用一个 Session：
      * HTTPAdapter 的连接池保证 keep-alive，省掉反复 TCP/TLS 握手；
      * pool_maxsize 要和全局并发匹配，否则池子太小会退化成新建连接。
    """
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=GLOBAL_CONCURRENCY * 2,
                          pool_maxsize=GLOBAL_CONCURRENCY * 2,
                          max_retries=0)      # 重试由我们自己控制，好做退避和冷却
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    sess.headers.update(DEFAULT_HEADERS)
    # 海外部署时可通过 BILI_PROXY 指定国内出口；未设置则直连
    proxy = (os.environ.get("BILI_PROXY") or "").strip()
    if proxy:
        sess.proxies.update({"http": proxy, "https": proxy})
    return sess


# 进程内单例：所有任务共用一个连接池
_SESSION_LOCK = threading.Lock()
_SESSION: Optional[requests.Session] = None


def get_session() -> requests.Session:
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            _SESSION = _build_session()
        return _SESSION


@dataclass
class ProbeResult:
    """探测结果：总大小 + 是否支持 Range。"""
    total_size: int
    accept_ranges: bool
    content_type: str = ""
    final_url: str = ""


def probe(url: str, headers: Optional[Dict[str, str]] = None,
          session: Optional[requests.Session] = None) -> ProbeResult:
    """
    探测文件大小。

    注意：B 站 PCDN 节点对 HEAD 返回 404，所以这里**不用 HEAD**，
    直接发 "Range: bytes=0-0"，从 206 响应的 Content-Range 里取 total。
    """
    sess = session or get_session()
    h = dict(DEFAULT_HEADERS)
    if headers:
        h.update(headers)

    _check_cooldown()
    with _CDN_SEM:                       # 探测也占用全局并发名额
        resp = sess.get(url, headers={**h, "Range": "bytes=0-0"},
                        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), stream=True)
        try:
            if resp.status_code == 412:
                raise RiskControlError("探测请求命中 412")
            content_range = resp.headers.get("Content-Range", "")
            accept = resp.headers.get("Accept-Ranges", "")
            ctype = resp.headers.get("Content-Type", "")

            total = 0
            if resp.status_code == 206 and "/" in content_range:
                total = int(content_range.rsplit("/", 1)[-1] or 0)
            elif resp.status_code == 200:
                total = int(resp.headers.get("Content-Length") or 0)

            if total <= 0:
                raise RuntimeError(f"探测失败：status={resp.status_code} range={content_range!r}")
            return ProbeResult(
                total_size=total,
                accept_ranges=(resp.status_code == 206 or "bytes" in accept.lower()),
                content_type=ctype,
                final_url=resp.url,
            )
        finally:
            resp.close()


def _check_cooldown() -> None:
    remain = risk_remaining()
    if remain > 0:
        raise RiskControlError(f"风控冷却中，还需等待 {remain // 60} 分 {remain % 60} 秒")


def _fetch_chunk(url: str, start: int, end: int, dest: Path,
                 headers: Dict[str, str], session: requests.Session,
                 progress: Optional[Callable[[int], None]] = None) -> int:
    """
    下载 [start, end] 这一段，写到 dest（.part 文件）。

    返回本次写入的字节数。调用方负责在结束时把 .part 改名。
    """
    h = dict(headers)
    h["Range"] = f"bytes={start}-{end}"
    attempt = 0
    while True:
        _check_cooldown()
        try:
            with _CDN_SEM:                       # ★ 全局并发红线：无论多少任务，这里最多 N 个
                # 请求之间加随机停顿，打散固定节律（只对"再来一次"和分片间生效）
                time.sleep(random.uniform(*CHUNK_JITTER))
                resp = session.get(url, headers=h,
                                   timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), stream=True)
                try:
                    if resp.status_code == 412:
                        enter_risk_cooldown()
                        raise RiskControlError("分片请求命中 412，已进入全局冷却")
                    if resp.status_code not in (200, 206):
                        raise RuntimeError(f"分片 {start}-{end} 返回 HTTP {resp.status_code}")

                    written = 0
                    tmp = dest.with_suffix(dest.suffix + ".tmp")
                    last_t = time.time()
                    last_b = 0
                    with open(tmp, "wb") as fp:
                        for block in resp.iter_content(256 * 1024):
                            if not block:
                                continue
                            fp.write(block)
                            written += len(block)
                            if progress:
                                progress(len(block))

                            # ---- 速率熔断：10 秒内平均速度低于 25KB/s 就判为坏节点 ----
                            now = time.time()
                            if now - last_t >= 10:
                                rate = (written - last_b) / (now - last_t)
                                if rate < MIN_RATE_BPS and written < (end - start + 1) * 0.6:
                                    raise StalledError(
                                        f"节点速率过低（{rate/1024:.0f} KB/s），换节点重试"
                                    )
                                last_t, last_b = now, written
                    expected = end - start + 1
                    if resp.status_code == 206 and written != expected:
                        raise RuntimeError(f"分片 {start}-{end} 长度不符：{written} != {expected}")
                    os.replace(tmp, dest)
                    return written
                finally:
                    resp.close()
        except (RiskControlError, StalledError):
            # 风控/坏节点都不值得在同一地址上重试，直接抛给上层换节点
            raise
        except Exception as exc:  # noqa: BLE001
            attempt += 1
            if attempt > len(BACKOFF):
                raise
            wait = BACKOFF[min(attempt - 1, len(BACKOFF) - 1)]
            time.sleep(wait)
            # 重试时把已写坏的 tmp 丢掉（不删 .part，保证其他分片可续）
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def download(url: str,
             dest: Path,
             headers: Optional[Dict[str, str]] = None,
             threads: int = CHUNK_THREADS,
             progress: Optional[Callable[[int, int], None]] = None) -> Tuple[Path, int]:
    """
    分片并发下载到 dest，返回 (路径, 总字节数)。

    参数：
        url      : B 站 CDN 直链（yt-dlp extract_info 出来的 info["url"]）
        dest     : 最终文件路径（比如 downloads/<task>/audio.m4a）
        headers  : 额外请求头（Referer/Origin/UA/Cookie）
        threads  : 分片并行数，实际并发仍受 GLOBAL_CONCURRENCY 限制
        progress : 回调 (已下载字节, 总字节)，用于前端进度条

    落盘策略：
        每个分片写 dest.part<i>，全部完成后按序拼接成 dest。
        已存在且大小正确的 .part 会直接跳过 —— 这就是断点续传。
    """
    sess = get_session()
    h = dict(DEFAULT_HEADERS)
    if headers:
        h.update(headers)

    # 任务开始前随机停一下（1.5~3s），避免一批任务同一秒砸过去
    time.sleep(random.uniform(*TASK_JITTER))

    info = probe(url, headers=h, session=sess)
    total = info.total_size
    if not info.accept_ranges or total <= 0:
        raise RuntimeError("该地址不支持 Range，退回 yt-dlp 下载")

    # 分片大小：max(1MB, total / (threads*4))，再夹在 [1MB, 8MB]
    chunk_size = max(MIN_CHUNK, total // max(1, threads * 4))
    chunk_size = min(chunk_size, MAX_CHUNK)
    # 片数不超过 threads，保证"分几片就并发几片"
    chunk_size = max(chunk_size, (total + threads - 1) // threads)

    ranges = []
    start = 0
    while start < total:
        end = min(start + chunk_size - 1, total - 1)
        ranges.append((start, end))
        start = end + 1

    dest.parent.mkdir(parents=True, exist_ok=True)
    parts = [dest.parent / f"{dest.name}.part{i}" for i in range(len(ranges))]

    # 断点续传：已经下完且大小正确的分片直接跳过
    done_bytes = 0
    pending = []
    for idx, (s, e) in enumerate(ranges):
        expected = e - s + 1
        part = parts[idx]
        if part.exists() and part.stat().st_size == expected:
            done_bytes += expected
            continue
        pending.append(idx)

    if progress:
        progress(done_bytes, total)

    lock = threading.Lock()
    errors: list[BaseException] = []
    downloaded = [done_bytes]

    def worker(idx: int) -> None:
        s, e = ranges[idx]
        part = parts[idx]
        expected = e - s + 1
        try:
            # 每片单独计数，用于进度条
            def _cb(n: int, _lock=lock, _expected=expected, _part=part) -> None:
                with _lock:
                    downloaded[0] += n
                    if progress:
                        progress(min(downloaded[0], total), total)

            file_part = part.with_suffix(part.suffix + ".dl")
            _fetch_chunk(url, s, e, file_part, h, sess, _cb)
            os.replace(file_part, part)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    # 用线程实现"分片并发"；全局信号量保证跨任务也不会超并发
    workers = []
    for idx in pending:
        th = threading.Thread(target=worker, args=(idx,), daemon=True)
        th.start()
        workers.append(th)
    for th in workers:
        th.join()

    if errors:
        # 有片失败：保留已成功的 .part，方便下次续传；抛出第一个错误让上层决定
        raise errors[0]

    # 按序拼接
    tmp_final = dest.with_suffix(dest.suffix + ".merging")
    with open(tmp_final, "wb") as out:
        for part in parts:
            with open(part, "rb") as fp:
                while True:
                    block = fp.read(1024 * 1024)
                    if not block:
                        break
                    out.write(block)
    os.replace(tmp_final, dest)

    for part in parts:
        try:
            part.unlink()
        except OSError:
            pass

    size = dest.stat().st_size
    if size != total:
        raise RuntimeError(f"拼接后大小不符：{size} != {total}")
    return dest, total


if __name__ == "__main__":  # 手动自测：python fast_download.py <url> <out>
    import sys

    if len(sys.argv) < 3:
        print("用法: python fast_download.py <直链> <输出文件>")
        raise SystemExit(1)
    t0 = time.time()
    path, size = download(
        sys.argv[1], Path(sys.argv[2]),
        progress=lambda d, t: print(f"\r{d/1024/1024:.2f}/{t/1024/1024:.2f} MB", end=""),
    )
    print(f"\n完成 {path} {size/1024/1024:.2f} MB，用时 {time.time()-t0:.1f}s")
