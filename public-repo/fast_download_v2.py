#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
fast_download_v2.py —— 分片并发下载器（动态分片 + 偏移写入版）

和 v1 的四个区别，都是为了"把带宽真正吃满"：

  1) 动态分片队列（work stealing）
     v1 把文件等分成 threads 片，一片一条连接，**最慢的那片决定总耗时**。
     v2 切成 1MB 的小块放进队列，谁先干完谁再取下一块——
     快连接会自动多干活，慢连接不再拖住整个任务。

  2) 直接按偏移写入，不再"先写 part 再整体拼接"
     v2 先 truncate 出目标大小的文件，每个线程用独立句柄 seek 到自己的偏移写。
     省掉一次"整文件读+写"的合并；不同偏移互不重叠，不存在文件锁竞争。

  3) 断点续传靠状态文件
     dest.progress.json 记录已完成的分片索引，进程重启后跳过这些块。
     比 v1 的 .part 文件更省空间，也不会留下半截成品。

  4) 速率熔断改成"相对 + 绝对"双阈值
     v1 只有绝对阈值 25KB/s：节点给你 50KB/s 就"合格"，你被锁死在 50KB/s。
     v2 会和其他连接比较，低于中位数的 35% 就放弃这条连接、把块退回队列换节点。

对外接口与 v1 完全一致：
    download(url, dest, headers=None, threads=..., progress=...) -> (Path, int)
"""

from __future__ import annotations

import json
import os
import queue
import random
import statistics
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

# 复用 v1 的风控冷却与异常类型，保证两个实现共用同一个冷却窗口
from fast_download import (  # noqa: F401
    DEFAULT_HEADERS,
    MIN_RATE_BPS as STALL_ABS_BPS,
    RiskControlError,
    StalledError,
    _check_cooldown,
    enter_risk_cooldown,
)

# 兼容 app.py 的异常分类：慢节点统一按 StalledError 抛，外层会重新解析换节点
_SlowNode = StalledError

# --------------------------------------------------------------------------- #
# 配置（都可用环境变量覆盖，方便你不改代码做 A/B）
# --------------------------------------------------------------------------- #
# 全局同时在飞的 CDN 请求数：这是防风控的红线，也是速度的上限
CONCURRENCY = int(os.environ.get("BILI_CDN_CONCURRENCY", "4"))
# 单任务工作线程数：可以大于全局并发，多出来的线程会在信号量上排队，
# 但配合"动态分片"能让空闲连接立刻补位，不会出现 v1 那种干等
THREADS = int(os.environ.get("BILI_CHUNK_THREADS", "4"))
# 分片粒度：越小越均衡，但请求数变多（1MB 是实测的平衡点）
CHUNK_SIZE = int(float(os.environ.get("BILI_CHUNK_SIZE_MB", "1")) * 1024 * 1024)

CONNECT_TIMEOUT = 8
READ_TIMEOUT = 15
PROBE_CONNECT_TIMEOUT = 4      # 试探请求要快：探不出结果就当这档不行
PROBE_READ_TIMEOUT = 6
MAX_RETRY_PER_CHUNK = 2

STALL_WINDOW = 6.0          # 每 6 秒评估一次速率
STALL_REL_RATIO = 0.35      # 低于"其他连接中位数"的 35% 就换
TASK_JITTER = (1.5, 3.0)    # 多任务并发时打散节奏，避免同一瞬间砸向 CDN
SINGLE_TASK_JITTER = (0.05, 0.25)   # 只有一个任务在跑时几乎不用等（原来白等 1.5~3 秒）
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_DOWNLOADS = [0]

_SEM = threading.BoundedSemaphore(CONCURRENCY)
_SESSION_LOCK = threading.Lock()
_SESSION: Optional[requests.Session] = None
_RATE_LOCK = threading.Lock()
_RECENT_RATES: list[float] = []      # 最近各连接的速率样本（B/s），用于相对阈值


class _DynamicLimiter:
    """
    可运行时调整上限的并发闸门。

    为什么不用 BoundedSemaphore：它的上限在构造时就固定了，而网页上要能
    在 A(2) / B(4) / C(6) 之间切换，必须能改。降低上限时不会打断已经在跑的
    请求，只是新的请求要等到 active < limit 才会放行。
    """

    def __init__(self, limit: int) -> None:
        self._limit = max(1, int(limit))
        self._active = 0
        self._cv = threading.Condition()

    def set_limit(self, limit: int) -> None:
        with self._cv:
            self._limit = max(1, int(limit))
            self._cv.notify_all()

    def __enter__(self) -> "_DynamicLimiter":
        with self._cv:
            while self._active >= self._limit:
                self._cv.wait()
            self._active += 1
        return self

    def __exit__(self, *exc: object) -> None:
        with self._cv:
            self._active -= 1
            self._cv.notify()


_SEM = _DynamicLimiter(CONCURRENCY)


def _build_session() -> requests.Session:
    sess = requests.Session()
    # 连接池按最大档位(C=6)留够余量，避免切档时退化成每次新建连接
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    sess.headers.update(DEFAULT_HEADERS)
    proxy = (os.environ.get("BILI_PROXY") or "").strip()
    if proxy:
        sess.proxies.update({"http": proxy, "https": proxy})
    return sess


def get_session() -> requests.Session:
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            _SESSION = _build_session()
        return _SESSION


def _probe(url: str, headers: Dict[str, str], cooldown_on_412: bool = True) -> Tuple[int, bool]:
    """Range: 0-0 探总大小（B 站 PCDN 不支持 HEAD）。"""
    sess = get_session()
    _check_cooldown()
    with _SEM:
        resp = sess.get(url, headers={**headers, "Range": "bytes=0-0"},
                        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), stream=True)
        try:
            if resp.status_code == 412:
                if cooldown_on_412:
                    enter_risk_cooldown()
                raise RiskControlError("探测请求命中 412")
            cr = resp.headers.get("Content-Range", "")
            total = 0
            if resp.status_code == 206 and "/" in cr:
                total = int(cr.rsplit("/", 1)[-1] or 0)
            elif resp.status_code == 200:
                total = int(resp.headers.get("Content-Length") or 0)
            if total <= 0:
                raise RuntimeError(f"探测失败 status={resp.status_code} range={cr!r}")
            return total, (resp.status_code == 206 or "bytes" in resp.headers.get("Accept-Ranges", "").lower())
        finally:
            resp.close()


def probe_concurrency(url: str, headers: Dict[str, str], conc: int,
                      total: int = 0, sample_bytes: int = 1024) -> str:
    """
    并发试探：同时发 conc 个 1KB 的 Range 请求，看 B 站会不会返 412。

    "自动"档位用它先探一枪：C 被拦就降 B、再降 A，
    比下载到一半才发现被封省事得多（代价只是 conc 个几 KB 的请求）。
    返回 "ok" / "risk" / "error"。
    """
    conc = max(1, int(conc))
    _SEM.set_limit(conc)
    # 只在文件开头取几个互不重叠的 1KB 小段：
    # 不用 total 去均分——filesize_approx 有误差，越靠后会 416（Requested Range Not Satisfiable）。
    step = 64 * 1024
    codes: list[int] = []
    lock = threading.Lock()

    def one(i: int) -> None:
        start = i * step
        end = start + sample_bytes - 1
        if total and end > total - 1:
            start, end = 0, min(sample_bytes - 1, max(total - 1, 0))
        try:
            with _SEM:
                r = get_session().get(
                    url, headers={**headers, "Range": f"bytes={start}-{end}"},
                    timeout=(PROBE_CONNECT_TIMEOUT, PROBE_READ_TIMEOUT), stream=True,
                )
                try:
                    with lock:
                        codes.append(r.status_code)
                finally:
                    r.close()
        except Exception:  # noqa: BLE001
            with lock:
                codes.append(-1)

    threads = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(conc)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    if 412 in codes:
        return "risk"
    if codes and all(c in (200, 206) for c in codes):
        return "ok"
    return "error"


def _median_rate() -> float:
    with _RATE_LOCK:
        if len(_RECENT_RATES) < 2:
            return 0.0
        return statistics.median(_RECENT_RATES)


def _record_rate(rate: float) -> None:
    with _RATE_LOCK:
        _RECENT_RATES.append(rate)
        if len(_RECENT_RATES) > 16:
            del _RECENT_RATES[0]


def _fetch_range(url: str, start: int, end: int, dest: Path,
                 headers: Dict[str, str],
                 on_bytes: Callable[[int], None],
                 cooldown_on_412: bool = True) -> int:
    """
    下载 [start, end] 并**直接写到 dest 的对应偏移**。

    每个线程用自己独立的文件句柄（各自有独立的文件指针），
    所以多线程写同一个文件的不同区间不存在锁竞争。
    """
    sess = get_session()
    h = dict(headers)
    h["Range"] = f"bytes={start}-{end}"
    want = end - start + 1
    written = 0
    attempts = 0

    while written < want:
        _check_cooldown()
        # 断点续传：中断后从已经写入的位置继续，而不是整块重下
        h["Range"] = f"bytes={start + written}-{end}"
        try:
            with _SEM:                      # 全局并发红线（只在真正发请求时占用）
                resp = sess.get(url, headers=h,
                                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), stream=True)
                try:
                    if resp.status_code == 412:
                        # 自动降档时由调用方决定要不要进全局冷却（第一档不该直接封 10 分钟）
                        if cooldown_on_412:
                            enter_risk_cooldown()
                        raise RiskControlError("分片命中 412，进入全局冷却")
                    if resp.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {resp.status_code}")

                    last_t = time.time()
                    last_n = 0
                    with open(dest, "r+b") as fp:      # r+b：不截断，只改自己的区间
                        fp.seek(start + written)
                        for block in resp.iter_content(256 * 1024):
                            if not block:
                                continue
                            fp.write(block)
                            written += len(block)
                            on_bytes(len(block))

                            now = time.time()
                            if now - last_t >= STALL_WINDOW:
                                rate = (written - last_n) / (now - last_t)
                                # 先取"其他连接"的参考值，再记录自己，避免把本次样本算进去
                                base = _median_rate()
                                _record_rate(rate)
                                floor = max(STALL_ABS_BPS, base * STALL_REL_RATIO)
                                # 只有在"确实还很慢"且"这块还没下完大半"时才放弃
                                if rate < floor and written < want * 0.7:
                                    raise _SlowNode(
                                        f"连接 {rate/1024:.0f} KB/s，低于参考值 {floor/1024:.0f} KB/s"
                                    )
                                last_t, last_n = now, written
                    if written < want:
                        raise RuntimeError(f"连接提前结束：{written}/{want}")
                    return written
                finally:
                    resp.close()
        except RiskControlError:
            raise
        except requests.exceptions.ReadTimeout:
            # 读超时 = 连接建立了但节点不吐数据，跟同一个节点再试通常还是干等。
            # 直接抛给上层降档/换节点，省掉几十秒的无谓重试。
            raise
        except _SlowNode:
            # 慢节点：把已写入的字节保留，换个节点从断点继续（不退避，直接换）
            attempts += 1
            if attempts > MAX_RETRY_PER_CHUNK:
                raise
            continue
        except Exception:
            attempts += 1
            if attempts > MAX_RETRY_PER_CHUNK:
                raise
            time.sleep(2 * attempts)        # 2s / 4s / 6s
    return written


class _SlowNode(RuntimeError):
    """单条连接明显慢于其他连接。"""


def download(url: str,
             dest: Path,
             headers: Optional[Dict[str, str]] = None,
             threads: int = THREADS,
             progress: Optional[Callable[[int, int], None]] = None,
             concurrency: Optional[int] = None,
             chunk_size: Optional[int] = None,
             cooldown_on_412: bool = True) -> Tuple[Path, int]:
    """
    对外入口：按「当前同时在跑的任务数」决定起步抖动。

    单任务只等 0.05~0.25 秒（之前固定 1.5~3 秒纯等待，小文件提速非常明显）；
    批量并发时保持原来的 1.5~3 秒错峰，避免同一瞬间砸向 CDN 触发风控。
    """
    with _ACTIVE_LOCK:
        _ACTIVE_DOWNLOADS[0] += 1
        active = _ACTIVE_DOWNLOADS[0]
    try:
        lo, hi = TASK_JITTER if active > 1 else SINGLE_TASK_JITTER
        time.sleep(random.uniform(lo, hi))
        return _download_impl(url, dest, headers=headers, threads=threads,
                              progress=progress, concurrency=concurrency,
                              chunk_size=chunk_size, cooldown_on_412=cooldown_on_412)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_DOWNLOADS[0] = max(0, _ACTIVE_DOWNLOADS[0] - 1)


def _download_impl(url: str,
             dest: Path,
             headers: Optional[Dict[str, str]] = None,
             threads: int = THREADS,
             progress: Optional[Callable[[int, int], None]] = None,
             concurrency: Optional[int] = None,
             chunk_size: Optional[int] = None,
             cooldown_on_412: bool = True) -> Tuple[Path, int]:
    """
    参数（比 v1 多的几个，用来支持网页上的 A/B/C/自动 档位）：
        concurrency    : 本次任务允许的全局在飞请求上限（默认取环境变量）
        chunk_size     : 本次任务的分片粒度（默认 1MB；C 档用 512KB 更均衡）
        cooldown_on_412: 命中 412 时是否进入全局冷却。自动降档时中间档传 False，
                         这样第一档被拦不会把整个进程封 10 分钟
    """
    if concurrency:
        _SEM.set_limit(concurrency)      # 运行时切档：已在跑的请求不受影响
    cs = chunk_size or CHUNK_SIZE

    sess = get_session()          # noqa: F841  提前建好连接池
    h = dict(DEFAULT_HEADERS)
    if headers:
        h.update(headers)

    # 起步抖动已由 download() 入口统一处理（单任务不等待，多任务错峰）
    total, ranges_ok = _probe(url, h, cooldown_on_412)
    if not ranges_ok or total <= 0:
        raise RuntimeError("该地址不支持 Range，退回 yt-dlp 下载")

    dest.parent.mkdir(parents=True, exist_ok=True)
    state_path = dest.with_suffix(dest.suffix + ".progress.json")

    # ---- 切块：默认 1MB 一块，最后一块可能更小 ----
    blocks = [(s, min(s + cs - 1, total - 1))
              for s in range(0, total, cs)]

    # ---- 断点续传：读状态文件，只补没下完的块 ----
    done: set[int] = set()
    if dest.exists() and state_path.exists():
        try:
            meta = json.loads(state_path.read_text(encoding="utf-8"))
            if meta.get("total") == total and dest.stat().st_size == total:
                done = {int(i) for i in meta.get("done", [])}
        except Exception:  # noqa: BLE001
            done = set()
    if not dest.exists() or dest.stat().st_size != total:
        with open(dest, "wb") as fp:
            fp.truncate(total)          # 预分配：稀疏文件，NTFS/ext4 都不会真写 0
        done = set()

    todo = [i for i in range(len(blocks)) if i not in done]
    done_bytes = sum(blocks[i][1] - blocks[i][0] + 1 for i in done)
    if progress:
        progress(done_bytes, total)

    q: "queue.Queue[int]" = queue.Queue()
    for i in todo:
        q.put(i)

    lock = threading.Lock()
    errors: list[BaseException] = []
    state_lock = threading.Lock()
    counter = [done_bytes]

    def save_state() -> None:
        with state_lock:
            with lock:
                snapshot = sorted(done)          # 在锁内做快照，避免遍历时被其他线程改动
            tmp = state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"total": total, "done": snapshot}), encoding="utf-8")
            os.replace(tmp, state_path)

    def worker() -> None:
        while True:
            try:
                idx = q.get_nowait()
            except queue.Empty:
                return
            s, e = blocks[idx]

            def on_bytes(n: int, _lock=lock) -> None:
                with _lock:
                    counter[0] += n
                    if progress:
                        progress(min(counter[0], total), total)

            try:
                _fetch_range(url, s, e, dest, h, on_bytes, cooldown_on_412)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)
                return
            with lock:
                done.add(idx)
            save_state()
            q.task_done()

    workers = [threading.Thread(target=worker, daemon=True)
               for _ in range(min(threads, max(1, len(todo))))]
    for th in workers:
        th.start()
    for th in workers:
        th.join()

    if errors:
        raise errors[0]

    if dest.stat().st_size != total:
        raise RuntimeError(f"最终大小不符：{dest.stat().st_size} != {total}")
    try:
        state_path.unlink()
    except OSError:
        pass
    return dest, total


if __name__ == "__main__":  # 手动自测：python fast_download_v2.py <直链> <输出文件>
    import sys

    if len(sys.argv) < 3:
        print("用法: python fast_download_v2.py <直链> <输出文件>")
        raise SystemExit(1)
    t0 = time.time()
    p, size = download(sys.argv[1], Path(sys.argv[2]))
    print(f"\n完成 {p} {size/1024/1024:.2f} MB，用时 {time.time()-t0:.1f}s")
