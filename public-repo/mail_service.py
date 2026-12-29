#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
mail_service.py —— 邮箱验证码绑定登录 + 任务完成后的下载链接提醒（Resend 发信）

设计要点
--------
* 发信走 Resend HTTPS API（https://api.resend.com/emails），不依赖本机 SMTP；
  密钥只从环境变量 `RESEND_API_KEY` 或本地 `mail_config.json` 读取，绝不写进
  前端、绝不进节点更新清单（那是公开的）。
* 验证码：6 位数字、10 分钟有效、最多试 6 次；只存 HMAC 摘要不存明文；
  同邮箱 60 秒 1 条、每小时 6 条，同 IP 每小时 20 条（防止被当发信机刷）。
* 绑定关系按浏览器会话（前端已有的 bili_sid）保存：同一邮箱可在多台设备各自
  用验证码登录；换设备重新收码即可。
* 任务完成邮件里的下载链接是现成的 `/api/download/...`，整批转换完成后
  保留 10 分钟有效（文件和任务记录都会被定时清理，邮件里已写明）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "mail_config.json"
STORE_DIR = BASE_DIR / "data"
STORE_FILE = STORE_DIR / "mail_store.json"

RESEND_API_URL = "https://api.resend.com/emails"
DEFAULT_FROM = "BiliAudio <noreply@example.com>"
DEFAULT_PUBLIC_URL = "https://api.example.com"

CODE_TTL = 10 * 60             # 验证码 10 分钟有效
LINK_TTL_MINUTES = 10          # 下载链接/文件保留 10 分钟（整批转换完成后起算）
CODE_LEN = 6
CODE_MAX_ATTEMPTS = 6
EMAIL_COOLDOWN = 60            # 同一邮箱 60 秒内只能发一条
EMAIL_HOURLY_MAX = 6           # 同一邮箱每小时最多 6 条
IP_HOURLY_MAX = 20             # 同一 IP 每小时最多 20 条
SESSION_KEEP_SEC = 180 * 24 * 3600   # 绑定记录保留 180 天

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$")

_lock = threading.RLock()
_send_lock = threading.Lock()
_cfg_cache: Optional[Dict[str, str]] = None
_cfg_mtime: float = -1.0


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def _load_file_config() -> Dict[str, Any]:
    try:
        if CONFIG_FILE.is_file():
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:  # noqa: BLE001 —— 配置坏了就当没配，不影响主服务
        pass
    return {}


def _config() -> Dict[str, str]:
    """读取配置（环境变量优先于 mail_config.json）；文件改动后自动重载。"""
    global _cfg_cache, _cfg_mtime
    try:
        mtime = CONFIG_FILE.stat().st_mtime if CONFIG_FILE.is_file() else 0.0
    except OSError:
        mtime = 0.0
    if _cfg_cache is None or mtime != _cfg_mtime:
        file_cfg = _load_file_config()
        _cfg_cache = {
            "key": str(os.environ.get("RESEND_API_KEY") or file_cfg.get("resend_api_key") or "").strip(),
            "from": str(os.environ.get("BILI_MAIL_FROM") or file_cfg.get("from") or DEFAULT_FROM).strip(),
            "public_url": str(
                os.environ.get("BILI_PUBLIC_URL") or file_cfg.get("public_url") or DEFAULT_PUBLIC_URL
            ).strip().rstrip("/"),
        }
        _cfg_mtime = mtime
    return _cfg_cache


def available() -> bool:
    """是否配置了发信密钥。"""
    return bool(_config()["key"])


def public_url() -> str:
    return _config()["public_url"]


# --------------------------------------------------------------------------- #
# 本地存储（data/mail_store.json：codes / sessions / sent）
# --------------------------------------------------------------------------- #
def _default_store() -> Dict[str, Any]:
    return {"codes": {}, "sessions": {}, "sent": {}, "linked": {}}


def _load_store() -> Dict[str, Any]:
    try:
        data = json.loads(STORE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in ("codes", "sessions", "sent", "linked"):
                if not isinstance(data.get(key), dict):
                    data[key] = {}
            return data
    except Exception:  # noqa: BLE001 —— 文件不存在或损坏都从空开始
        pass
    return _default_store()


def _save_store(store: Dict[str, Any]) -> None:
    try:
        STORE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STORE_FILE.with_name(STORE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STORE_FILE)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 校验与限流
# --------------------------------------------------------------------------- #
def normalize_email(raw: Any) -> Optional[str]:
    """规整并校验邮箱；不合法返回 None。"""
    text = str(raw or "").strip().lower()
    if not text or len(text) > 254 or not EMAIL_RE.match(text):
        return None
    return text


def mask_email(email: str) -> str:
    """展示用的脱敏邮箱：ab***@example.com"""
    name, sep, domain = str(email or "").partition("@")
    if not sep:
        return "***"
    head = name[:2] if len(name) > 2 else name[:1]
    return f"{head}***@{domain}"


def _code_hash(email: str, code: str) -> str:
    """验证码只存摘要（用发信密钥做 pepper，文件泄露也拿不到验证码）。"""
    pepper = _config()["key"] or "bili-mail-local"
    return hmac.new(pepper.encode("utf-8"), f"{email}\n{code}".encode("utf-8"), hashlib.sha256).hexdigest()


def _prune_sent(sent: Dict[str, list], now: float) -> None:
    for key in list(sent.keys()):
        arr = [float(t) for t in (sent.get(key) or []) if now - float(t) < 3600]
        if arr:
            sent[key] = arr
        else:
            sent.pop(key, None)


def _rate_error(store: Dict[str, Any], email: str, ip: str) -> str:
    now = time.time()
    sent = store.setdefault("sent", {})
    _prune_sent(sent, now)

    email_times = sent.get("e:" + email, [])
    if email_times and now - email_times[-1] < EMAIL_COOLDOWN:
        wait = int(EMAIL_COOLDOWN - (now - email_times[-1])) + 1
        return f"发送太频繁，请 {wait} 秒后再试"
    if len(email_times) >= EMAIL_HOURLY_MAX:
        return "这个邮箱 1 小时内验证码次数已达上限，请过一会儿再试"
    if ip:
        ip_times = sent.get("ip:" + ip, [])
        if len(ip_times) >= IP_HOURLY_MAX:
            return "当前网络获取验证码过于频繁，请稍后再试"
    return ""


def _record_sent(store: Dict[str, Any], email: str, ip: str) -> None:
    now = time.time()
    sent = store.setdefault("sent", {})
    sent.setdefault("e:" + email, []).append(now)
    if ip:
        sent.setdefault("ip:" + ip, []).append(now)


# --------------------------------------------------------------------------- #
# Resend 发信
# --------------------------------------------------------------------------- #
def _send(to_email: str, subject: str, html_body: str, text_body: str) -> Tuple[bool, str]:
    cfg = _config()
    key = cfg["key"]
    if not key:
        return False, "邮件服务未配置（缺少 Resend API Key）"
    try:
        resp = requests.post(
            RESEND_API_URL,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={
                "from": cfg["from"],
                "to": [to_email],
                "subject": subject,
                "html": html_body,
                "text": text_body,
            },
            timeout=(5, 20),
        )
    except requests.RequestException as exc:
        return False, f"邮件服务连接失败（{type(exc).__name__}）"
    if resp.status_code in (200, 201):
        return True, ""
    detail = ""
    try:
        payload = resp.json() or {}
        detail = str(payload.get("message") or payload.get("error") or "")
    except Exception:  # noqa: BLE001
        detail = (resp.text or "")[:160]
    return False, f"邮件服务返回 {resp.status_code}：{detail[:140]}"


def _mail_shell(title: str, body_html: str) -> str:
    """统一邮件版式：白色卡片 + 粉色主色，兼容常见邮箱客户端。"""
    return (
        '<!DOCTYPE html><html><body style="margin:0;padding:24px 12px;background:#f4f5f8;">'
        '<div style="max-width:520px;margin:0 auto;background:#ffffff;border-radius:16px;'
        'padding:28px 26px;font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\','
        '\'PingFang SC\',\'Microsoft YaHei\',sans-serif;color:#1f2937;line-height:1.65;">'
        '<div style="font-size:16px;font-weight:700;color:#fb7299;margin-bottom:14px;">🎧 BiliAudio</div>'
        f'<div style="font-size:17px;font-weight:700;color:#111827;margin-bottom:12px;">{title}</div>'
        f'{body_html}'
        '<div style="margin-top:24px;padding-top:14px;border-top:1px solid #eef0f4;'
        'font-size:12px;color:#9ca3af;line-height:1.7;">'
        '这是一封系统自动发送的邮件，请勿直接回复。<br/>如非本人操作，可忽略本邮件。</div>'
        '</div></body></html>'
    )


def _code_mail(code: str) -> Tuple[str, str, str]:
    subject = "BiliAudio 邮箱验证码"
    html_body = _mail_shell(
        "邮箱验证码",
        '<p style="margin:0 0 10px;font-size:14px;color:#374151;">你正在绑定邮箱 / 登录 BiliAudio，'
        f'验证码如下（10 分钟内有效）：</p>'
        '<div style="margin:14px 0;padding:14px 0;text-align:center;background:#fff1f5;'
        'border:1px solid #ffd0dd;border-radius:12px;font-size:30px;font-weight:700;'
        f'letter-spacing:8px;color:#e11d63;">{code}</div>'
        '<p style="margin:0;font-size:13px;color:#6b7280;">绑定后，转换完成的音频下载链接可以直接发到这个邮箱，'
        '点一下就能下载。</p>',
    )
    text_body = (
        f"BiliAudio 邮箱验证码：{code}\n"
        "10 分钟内有效。\n"
        "绑定后，转换完成的音频下载链接会直接发到这个邮箱，点开即可下载。\n"
        "如非本人操作，请忽略本邮件。"
    )
    return subject, html_body, text_body


def _links_mail(items: List[Dict[str, Any]], failed_count: int = 0) -> Tuple[str, str, str]:
    """把 1 个或多个已完成文件的下载信息合并成一封邮件。"""
    n = len(items)
    if n == 1:
        first = items[0]
        subject = f"【BiliAudio】已转换完成：{(first.get('title') or first.get('filename') or '音频')[:48]}"
        heading = "你的音频已经转换完成 🎉"
        intro = ""
    else:
        subject = f"【BiliAudio】已转换完成，共 {n} 个文件"
        heading = f"你的 {n} 个音频已经全部转换完成 🎉"
        intro = (
            '<p style="margin:0 0 14px;font-size:13px;color:#4b5563;">'
            '全部下载链接汇总在这一封邮件里，点按钮即可下载（手机上建议逐个点开保存）。</p>'
        )

    cards: List[str] = []
    for idx, item in enumerate(items, 1):
        safe_title = html.escape(str(item.get("title") or item.get("filename") or "音频"))
        safe_name = html.escape(str(item.get("filename") or ""))
        q = html.escape(str(item.get("quality_label") or ""))
        try:
            size_mb = float(item.get("size_mb") or 0)
        except (TypeError, ValueError):
            size_mb = 0.0
        size_text = f"{size_mb:.1f} MB" if size_mb else ""
        meta = " · ".join(x for x in (safe_name, q, size_text) if x)
        url = str(item.get("url") or "")
        safe_url = html.escape(url, quote=True)
        prefix = f"{idx}. " if n > 1 else ""
        meta_html = f'<p style="margin:0 0 10px;font-size:12px;color:#9ca3af;">{meta}</p>' if meta else ""
        cards.append(
            f'<div style="margin:0 0 12px;padding:14px 16px;border:1px solid #ffe0ea;'
            f'border-radius:12px;background:#fff8fb;">'
            f'<p style="margin:0 0 4px;font-size:14px;font-weight:700;color:#111827;">'
            f'{prefix}{safe_title}</p>'
            f'{meta_html}'
            f'<a href="{safe_url}" style="display:inline-block;padding:9px 18px;border-radius:9px;'
            f'background:#fb7299;color:#ffffff;font-size:13px;font-weight:600;text-decoration:none;">'
            f'下载 MP3</a>'
            f'<p style="margin:8px 0 0;font-size:11px;word-break:break-all;color:#6b7280;">'
            f'点不开可复制链接：<a href="{safe_url}" style="color:#e11d63;">{html.escape(url)}</a></p>'
            f'</div>'
        )
    fail_note = ""
    if failed_count > 0:
        fail_note = (
            f'<p style="margin:0 0 12px;font-size:12px;color:#b45309;">'
            f'另有 {failed_count} 个任务未能完成，可回原页面重试。</p>'
        )
    html_body = _mail_shell(
        heading,
        f'{intro}{fail_note}{"".join(cards)}'
        '<p style="margin:12px 0 0;font-size:12px;color:#6b7280;">手机点按钮会直接开始下载；'
        '如果按钮点不开，可复制每个文件下面的链接到浏览器打开。</p>'
        f'<p style="margin:12px 0 0;font-size:12px;color:#9ca3af;">'
        f'下载链接 {LINK_TTL_MINUTES} 分钟内有效，过期请回页面重新提取。</p>',
    )
    lines = [f"BiliAudio 已转换完成，共 {n} 个文件（下载链接 {LINK_TTL_MINUTES} 分钟内有效）：", ""]
    for idx, item in enumerate(items, 1):
        title = str(item.get("title") or item.get("filename") or "音频")
        filename = str(item.get("filename") or "")
        q = str(item.get("quality_label") or "")
        try:
            size_mb = float(item.get("size_mb") or 0)
        except (TypeError, ValueError):
            size_mb = 0.0
        size_text = f"{size_mb:.1f} MB" if size_mb else ""
        meta = "，".join(x for x in (q, size_text) if x)
        lines.append(f"{idx}. {title}")
        lines.append(f"   文件：{filename}" + (f"（{meta}）" if meta else ""))
        lines.append(f"   下载链接：{item.get('url') or ''}")
    if failed_count > 0:
        lines.append(f"另有 {failed_count} 个任务未能完成，可回原页面重试。")
    text_body = "\n".join(lines).strip() + "\n"
    return subject, html_body, text_body


# --------------------------------------------------------------------------- #
# 对外业务接口
# --------------------------------------------------------------------------- #
def send_code(email_raw: Any, ip: str = "") -> Tuple[bool, str, str]:
    """
    发送验证码。返回 (ok, message, kind)，
    kind ∈ {"ok", "bad", "rate", "fail", "unavailable"}，供上层映射 HTTP 状态码。
    """
    email = normalize_email(email_raw)
    if not email:
        return False, "邮箱格式不正确，请检查后重试", "bad"
    if not available():
        return False, "当前节点没有配置邮件服务，请联系管理员", "unavailable"

    # 发信期间串行：避免同一邮箱并发点两次拿到两条码
    with _send_lock:
        with _lock:
            store = _load_store()
            err = _rate_error(store, email, ip or "")
            if err:
                return False, err, "rate"
        code = f"{secrets.randbelow(10 ** CODE_LEN):0{CODE_LEN}d}"
        subject, html_body, text_body = _code_mail(code)
        ok, detail = _send(email, subject, html_body, text_body)
        if not ok:
            return False, detail or "验证码发送失败，请稍后重试", "fail"
        with _lock:
            store = _load_store()
            now = time.time()
            store["codes"][email] = {
                "h": _code_hash(email, code),
                "exp": now + CODE_TTL,
                "attempts": 0,
                "sent_at": now,
            }
            _record_sent(store, email, ip or "")
            _save_store(store)
        return True, "验证码已发送，10 分钟内有效，请查收邮箱（含垃圾箱）", "ok"


def verify_code(email_raw: Any, code_raw: Any) -> Tuple[bool, str]:
    """校验验证码；成功即作废（一次性）。"""
    email = normalize_email(email_raw)
    code = re.sub(r"\D", "", str(code_raw or ""))[:CODE_LEN]
    if not email:
        return False, "邮箱格式不正确"
    if len(code) != CODE_LEN:
        return False, "请输入 6 位数字验证码"

    with _lock:
        store = _load_store()
        codes = store.setdefault("codes", {})
        rec = codes.get(email)
        if not isinstance(rec, dict):
            return False, "请先获取验证码"
        if time.time() > float(rec.get("exp") or 0):
            codes.pop(email, None)
            _save_store(store)
            return False, "验证码已过期，请重新获取"
        if int(rec.get("attempts") or 0) >= CODE_MAX_ATTEMPTS:
            return False, "验证码错误次数过多，请重新获取"
        if not hmac.compare_digest(_code_hash(email, code), str(rec.get("h") or "")):
            rec["attempts"] = int(rec.get("attempts") or 0) + 1
            _save_store(store)
            left = CODE_MAX_ATTEMPTS - rec["attempts"]
            return False, f"验证码不正确，还可以再试 {max(0, left)} 次"
        codes.pop(email, None)
        _save_store(store)
        return True, "验证成功"


def bind_session(sid: str, email_raw: Any, auto_bili: bool = True) -> Optional[str]:
    """把邮箱绑定到浏览器会话；返回规整后的邮箱（无效返回 None）。"""
    email = normalize_email(email_raw)
    if not sid or not email:
        return None
    with _lock:
        store = _load_store()
        sessions = store.setdefault("sessions", {})
        now = time.time()
        sessions[sid] = {"email": email, "at": now, "auto": bool(auto_bili)}
        # 顺手清理 180 天前的旧绑定
        for key in [k for k, v in sessions.items()
                    if isinstance(v, dict) and now - float(v.get("at") or 0) > SESSION_KEEP_SEC]:
            sessions.pop(key, None)
        _save_store(store)
    return email


def session_email(sid: str) -> str:
    """取某会话绑定的邮箱；没有返回空串。"""
    if not sid:
        return ""
    with _lock:
        store = _load_store()
        rec = (store.get("sessions") or {}).get(sid)
    if isinstance(rec, dict):
        return normalize_email(rec.get("email")) or ""
    return ""


def auto_bili_allowed(sid: str) -> bool:
    """该会话是否允许"邮箱验证码登录后自动带出 B 站登录态"（退出 B 站登录后置 False）。"""
    if not sid:
        return False
    with _lock:
        store = _load_store()
        rec = (store.get("sessions") or {}).get(sid)
    if not isinstance(rec, dict):
        return False
    return rec.get("auto", True) is not False


def set_session_auto_bili(sid: str, allowed: bool) -> None:
    """切换该会话的"自动带出 B 站登录态"开关（只影响已绑定邮箱的会话）。"""
    if not sid:
        return
    with _lock:
        store = _load_store()
        rec = (store.get("sessions") or {}).get(sid)
        if isinstance(rec, dict) and (rec.get("auto", True) is not False) != bool(allowed):
            rec["auto"] = bool(allowed)
            _save_store(store)


def unbind_session(sid: str) -> None:
    if not sid:
        return
    with _lock:
        store = _load_store()
        sessions = store.setdefault("sessions", {})
        if sessions.pop(sid, None) is not None:
            _save_store(store)


def build_download_url(path: str) -> str:
    """把后端的相对下载地址补成公网绝对地址（邮件里点开就能下）。"""
    raw = str(path or "")
    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    if not raw.startswith("/"):
        raw = "/" + raw
    return _config()["public_url"] + raw


def send_download_links(
    email_raw: Any,
    items: List[Dict[str, Any]],
    failed_count: int = 0,
) -> Tuple[bool, str]:
    """发送"全部转换完成，点击下载"邮件：1 个或多个文件合并成一封。"""
    email = normalize_email(email_raw)
    if not email:
        return False, "邮箱无效"
    if not available():
        return False, "当前节点没有配置邮件服务"
    prepared: List[Dict[str, Any]] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        path = str(raw.get("download_path") or raw.get("url") or "")
        if not path:
            continue
        try:
            size_mb = float(raw.get("size_mb") or 0)
        except (TypeError, ValueError):
            size_mb = 0.0
        prepared.append({
            "title": str(raw.get("title") or ""),
            "filename": str(raw.get("filename") or ""),
            "url": build_download_url(path),
            "size_mb": size_mb,
            "quality_label": str(raw.get("quality_label") or ""),
        })
    if not prepared:
        return False, "没有可发送的下载链接"
    subject, html_body, text_body = _links_mail(prepared, failed_count=max(0, int(failed_count or 0)))
    ok, detail = _send(email, subject, html_body, text_body)
    if not ok:
        return False, detail or "邮件发送失败"
    return True, "下载链接已发送"


def send_download_link(
    email_raw: Any,
    title: str,
    filename: str,
    download_path: str,
    size_mb: float = 0.0,
    quality_label: str = "",
) -> Tuple[bool, str]:
    """兼容旧调用：发送单个文件的下载链接邮件。"""
    return send_download_links(
        email_raw,
        [{
            "title": title,
            "filename": filename,
            "download_path": download_path,
            "size_mb": size_mb,
            "quality_label": quality_label,
        }],
    )


# --------------------------------------------------------------------------- #
# 邮箱 ↔ B 站账号关联
#
# 场景：同一个浏览器里已经「扫码/管理员登录 B 站」并且「绑定了邮箱」时，把 B 站登录
# Cookie 和邮箱关联起来（加密后落盘）。以后在任何设备上用这个邮箱 + 验证码登录，
# 后端会自动把 B 站登录态还原到当前会话 —— 不用再扫一次码。
#
# 说明：
#   * 落盘的 Cookie 用发信密钥派生出的密钥做「HMAC-SHA256 计数器流加密 + HMAC 校验」，
#     不是明文；文件损坏/被改校验不过直接当没有关联。
#   * 用户主动「退出登录 B 站」会把该会话的 auto 标记置 False（不会立刻又被自动登回去）；
#     之后重新扫码登录或者重新用邮箱验证码登录会再次打开。
#   * 解除邮箱绑定会同时删掉关联，B 站登录态不再能通过邮箱取回。
# --------------------------------------------------------------------------- #
def _link_key() -> bytes:
    material = (_config()["key"] or "bili-email-link") + "|bili-account-link-v1"
    return hashlib.pbkdf2_hmac("sha256", material.encode("utf-8"), b"biliaudio-email-link", 20000, dklen=32)


def _xor_stream(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    counter = 0
    off = 0
    while off < len(data):
        block = hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        n = min(32, len(data) - off)
        for i in range(n):
            out[off + i] = data[off + i] ^ block[i]
        off += n
        counter += 1
    return bytes(out)


def _seal(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    key = _link_key()
    nonce = secrets.token_bytes(16)
    enc = _xor_stream(key, nonce, raw)
    tag = hmac.new(key, b"tag" + nonce + enc, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(nonce + tag + enc).decode("ascii")


def _unseal(token: str) -> Optional[Any]:
    try:
        blob = base64.urlsafe_b64decode(str(token).encode("ascii"))
        if len(blob) < 33:
            return None
        nonce, tag, enc = blob[:16], blob[16:32], blob[32:]
        key = _link_key()
        want = hmac.new(key, b"tag" + nonce + enc, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, want):
            return None
        return json.loads(_xor_stream(key, nonce, enc).decode("utf-8"))
    except Exception:  # noqa: BLE001 —— 数据坏了就当作没有关联
        return None


# 只保存这几个登录必需的 Cookie（bili_jct 用于投币等写操作，DedeUserID 用于识别账号）
_LINK_COOKIES = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")


def link_bili_account(email_raw: Any, cookies: Dict[str, Any], uname: str = "", mid: str = "") -> bool:
    """把「这个邮箱 <-> 这个 B 站账号」关联起来（覆盖旧关联）。"""
    email = normalize_email(email_raw)
    keep = {k: str(cookies[k]) for k in _LINK_COOKIES if cookies and cookies.get(k)}
    if not email or not keep.get("SESSDATA"):
        return False
    blob = _seal({"cookies": keep, "uname": uname or "", "mid": mid or keep.get("DedeUserID", "")})
    with _lock:
        store = _load_store()
        store.setdefault("linked", {})[email] = {"blob": blob, "at": time.time()}
        _save_store(store)
    return True


def load_bili_account(email_raw: Any) -> Optional[Dict[str, Any]]:
    """取该邮箱关联的 B 站账号；没有或校验失败返回 None。"""
    email = normalize_email(email_raw)
    if not email:
        return None
    with _lock:
        store = _load_store()
        rec = (store.get("linked") or {}).get(email)
    if not isinstance(rec, dict):
        return None
    data = _unseal(rec.get("blob") or "")
    if not isinstance(data, dict):
        return None
    cookies = data.get("cookies")
    if not isinstance(cookies, dict) or not cookies.get("SESSDATA"):
        return None
    return {
        "cookies": {str(k): str(v) for k, v in cookies.items() if v},
        "uname": str(data.get("uname") or ""),
        "mid": str(data.get("mid") or ""),
        "at": float(rec.get("at") or 0),
    }


def unlink_bili_account(email_raw: Any) -> None:
    """删除邮箱与 B 站账号的关联。"""
    email = normalize_email(email_raw)
    if not email:
        return
    with _lock:
        store = _load_store()
        linked = store.setdefault("linked", {})
        if linked.pop(email, None) is not None:
            _save_store(store)


def list_bindings() -> List[Dict[str, Any]]:
    """
    后台用：列出所有绑定过邮箱的会话（按邮箱聚合）。
    返回 [{email, bound_at, last_at, sessions, bili_uname, bili_mid}]
    """
    with _lock:
        store = _load_store()
        sessions = store.get("sessions") or {}
        linked = store.get("linked") or {}
    agg: Dict[str, Dict[str, Any]] = {}
    for sid, rec in sessions.items():
        if not isinstance(rec, dict):
            continue
        email = normalize_email(rec.get("email"))
        if not email:
            continue
        at = float(rec.get("at") or 0)
        item = agg.get(email)
        if not item:
            item = agg[email] = {"email": email, "masked": mask_email(email), "bound_at": at, "last_at": at,
                                 "sessions": 0, "bili_uname": "", "bili_mid": ""}
        item["sessions"] += 1
        item["bound_at"] = min(item["bound_at"], at) if item["bound_at"] else at
        item["last_at"] = max(item["last_at"], at)
    for email in list(agg.keys()):
        if email in linked:
            data = load_bili_account(email)
            if data:
                agg[email]["bili_uname"] = data.get("uname") or ""
                agg[email]["bili_mid"] = data.get("mid") or ""
    for email in linked:
        email2 = normalize_email(email)
        if email2 and email2 not in agg:
            data = load_bili_account(email2)
            agg[email2] = {"email": email2, "masked": mask_email(email2), "bound_at": 0, "last_at": 0,
                           "sessions": 0, "bili_uname": (data or {}).get("uname") or "",
                           "bili_mid": (data or {}).get("mid") or ""}
    out = sorted(agg.values(), key=lambda x: -float(x.get("last_at") or 0))
    return out
