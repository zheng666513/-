#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
admin_store.py —— 后台数据与站点配置（无数据库，全部落在 data/ 目录的小 JSON 文件里）

内容一览
--------
* 站点配置 data/site.json
    - 管理员账号（admin@example.com + PBKDF2 密码哈希）、令牌签名密钥
    - 前台公开配置：默认主题编号、背景、玻璃透明度默认值、Turnstile 密钥、服务器列表
    - 节点参数：最大并发任务数、心跳间隔
* 运行数据 data/nodes.json      节点心跳（CPU / 内存 / 运行时长 / 每小时在线时长 bucket / 指令队列）
* 运行日志 data/events.jsonl    提取 / 下载 / 邮件 等事件（时间、IP、标题、类型），超过 2MB 自动压缩
* data/backgrounds/             管理员上传的自定义背景图
* 人机验证：算术挑战（内存）+ HMAC 签名的一次性验证令牌 + Turnstile 校验

所有写操作都在进程内锁保护下做"写临时文件再原子替换"，避免半截 JSON。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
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
DATA_DIR = BASE_DIR / "data"
SITE_FILE = DATA_DIR / "site.json"
NODES_FILE = DATA_DIR / "nodes.json"
EVENTS_FILE = DATA_DIR / "events.jsonl"
BG_DIR = DATA_DIR / "backgrounds"
ASSETS_BG_DIR = BASE_DIR / "assets" / "bg"
INIT_PW_FILE = DATA_DIR / "admin_initial_password.txt"

ADMIN_EMAIL_DEFAULT = "admin@example.com"
# 预设二次元背景（文件在 assets/bg/，Pages 构建时会一起拷进 dist/assets/bg/）
PRESET_BACKGROUNDS: List[Dict[str, str]] = [
    {"id": "none", "name": "纯色（无图）", "file": ""},
    {"id": "bg-sakura", "name": "春日樱花", "file": "bg-sakura.jpg"},
    {"id": "bg-summer-sea", "name": "夏日海边", "file": "bg-summer-sea.jpg"},
    {"id": "bg-starry-night", "name": "星夜小镇", "file": "bg-starry-night.jpg"},
    {"id": "bg-shrine-dusk", "name": "黄昏神社", "file": "bg-shrine-dusk.jpg"},
    {"id": "bg-neon-city", "name": "霓虹都市", "file": "bg-neon-city.jpg"},
]

def background_options() -> List[Dict[str, str]]:
    """前台/后台可选背景列表：内置预设 + 管理员上传的图片（最近 12 张）。"""
    opts: List[Dict[str, str]] = []
    for b in PRESET_BACKGROUNDS:
        is_none = b["id"] == "none"
        opts.append({
            "id": b["id"],
            "name": b["name"],
            "kind": "none" if is_none else "preset",
            "value": "" if is_none else b["id"],
            "url": ("/assets/bg/" + b["file"]) if b.get("file") else "",
        })
    uploads: List[Path] = []
    try:
        if BG_DIR.is_dir():
            for fp in BG_DIR.iterdir():
                try:
                    if fp.is_file() and fp.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                        uploads.append(fp)
                except OSError:
                    continue
        uploads.sort(key=lambda fp: fp.stat().st_mtime, reverse=True)
    except OSError:
        uploads = []
    for fp in uploads[:12]:
        try:
            mtime = fp.stat().st_mtime
        except OSError:
            mtime = time.time()
        label = "管理员上传 · " + time.strftime("%m-%d %H:%M", time.localtime(mtime))
        opts.append({
            "id": "upload:" + fp.name,
            "name": label,
            "kind": "upload",
            "value": fp.name,
            "url": "/api/site/background/" + fp.name,
        })
    return opts


THEME_IDS = (1, 2, 3, 4, 5, 6)          # 与前端 THEMES 一一对应
EVENTS_MAX_BYTES = 2 * 1024 * 1024
EVENTS_KEEP = 2500
NODE_ONLINE_SEC = 100                    # 超过这么久没心跳视为离线
CHALLENGE_TTL = 240
CHALLENGE_MAX_TRIES = 5
VERIFY_TOKEN_TTL = 1800                  # 验证通过后 30 分钟内可提交一批（本地批量逐首较慢）
VERIFY_TOKEN_MAX_USES = 25               # 一个令牌最多覆盖一批（20 个链接）
ADMIN_TOKEN_TTL = 12 * 3600

_lock = threading.RLock()


# --------------------------------------------------------------------------- #
# 小工具：原子读写 JSON
# --------------------------------------------------------------------------- #
def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 文件不存在/损坏一律用默认值
        return default


def _write_json(path: Path, data: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 配置：默认结构 + 读取 + 保存
# --------------------------------------------------------------------------- #
def _default_public() -> Dict[str, Any]:
    return {
        "default_theme": 1,             # 默认主题编号（用户没自选主题时用它）
        "glass_opacity": 70,            # 按钮液态玻璃不透明度默认值（%）
        "background": {"kind": "none", "value": ""},   # preset / upload / url / none
        "turnstile": {"enabled": False, "site_key": "", "secret_key": ""},
        "servers": [
            {"id": "main", "name": "主节点 · api-bilibili", "api_base": "https://api.example.com"},
            {"id": "edgeone", "name": "备用入口（同源）", "api_base": ""},
        ],
        "default_profile": "c",
        "site_title": "B 站音频提取器",
    }


# site.json 解析缓存：前台 /api/site/config、每次验证判断、后台读取都要用，
# 之前每次调用都现读盘 + json.loads（实测偶发 60~70ms）。文件没变就复用解析结果；
# 返回给调用方的是一份深拷贝，调用方照旧随意修改、写盘，不会污染缓存。
_SITE_CACHE: Dict[str, Any] = {"stamp": None, "data": None}


def _site_stamp() -> Any:
    try:
        st = SITE_FILE.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _ensure_initial_site() -> Dict[str, Any]:
    stamp = _site_stamp()
    if stamp is not None and _SITE_CACHE.get("stamp") == stamp and _SITE_CACHE.get("data") is not None:
        return copy.deepcopy(_SITE_CACHE["data"])
    data = _read_json(SITE_FILE, None)
    if isinstance(data, dict) and data.get("admin_pw"):
        if stamp is not None:
            # 缓存存一份快照，避免调用方在写盘前修改返回对象时连带改到缓存
            _SITE_CACHE["stamp"] = stamp
            _SITE_CACHE["data"] = copy.deepcopy(data)
        return data
    # 首次运行：生成随机初始密码（写入 data/admin_initial_password.txt 并打印到日志）
    init_pw = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(12))
    salt = secrets.token_hex(16)
    data = {
        "admin_email": ADMIN_EMAIL_DEFAULT,
        "admin_pw": {"salt": salt, "hash": _hash_password(init_pw, salt), "version": 1},
        "secret": secrets.token_hex(32),
        "public": _default_public(),
        "node_params": {"max_concurrent_jobs": 0, "heartbeat_seconds": 30},   # 0 = 自动（按 CPU/内存拉满）
    }
    _write_json(SITE_FILE, data)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        INIT_PW_FILE.write_text(
            "管理员控制台初始密码（登录后请到后台「管理员」里修改，改完可删除本文件）\n"
            f"后台地址：/admin/\n管理员邮箱：{ADMIN_EMAIL_DEFAULT}\n初始密码：{init_pw}\n",
            encoding="utf-8",
        )
    except OSError:
        pass
    return data


def _load_site() -> Dict[str, Any]:
    with _lock:
        return _ensure_initial_site()


def _fill_public_defaults(public: Any) -> Dict[str, Any]:
    """老版本/缺字段的 site.json 补齐默认项，保证前端不踩空。"""
    base = _default_public()
    if not isinstance(public, dict):
        return base
    for key, val in base.items():
        if key not in public:
            public[key] = val
        elif isinstance(val, dict) and isinstance(public.get(key), dict):
            for k2, v2 in val.items():
                public[key].setdefault(k2, v2)
    return public


def public_config() -> Dict[str, Any]:
    """给前端的公开配置（绝不包含密码哈希、Turnstile secret 等敏感字段）。"""
    site = _load_site()
    pub = _fill_public_defaults(site.get("public"))
    bg = pub.get("background") or {}
    bg_url = ""
    kind = str(bg.get("kind") or "none")
    value = str(bg.get("value") or "")
    if kind == "preset":
        item = next((b for b in PRESET_BACKGROUNDS if b["id"] == value), None)
        if item and item.get("file"):
            bg_url = "/assets/bg/" + item["file"]
    elif kind == "upload":
        if (BG_DIR / value).is_file():
            bg_url = "/api/site/background/" + value
    elif kind == "url" and re.match(r"^https?://", value or ""):
        bg_url = value
    turnstile = pub.get("turnstile") or {}
    ts_on = bool(turnstile.get("enabled") and turnstile.get("site_key") and turnstile.get("secret_key"))
    servers = []
    for s in (pub.get("servers") or []):
        if isinstance(s, dict) and s.get("name"):
            servers.append({
                "id": str(s.get("id") or ""),
                "name": str(s.get("name")),
                "api_base": str(s.get("api_base") or "").rstrip("/"),
            })
    return {
        "default_theme": int(pub.get("default_theme") or 1),
        "glass_opacity": int(pub.get("glass_opacity") or 70),
        "background": {"kind": kind, "url": bg_url},
        "turnstile": {
            "enabled": ts_on,
            "site_key": str(turnstile.get("site_key") or ""),
        },
        "captcha_mode": "turnstile" if ts_on else "challenge",
        "servers": servers,
        "default_profile": str(pub.get("default_profile") or "c"),
        "site_title": str(pub.get("site_title") or "B 站音频提取器"),
        "backgrounds": background_options(),
    }


def admin_settings_view() -> Dict[str, Any]:
    """后台设置页用的完整配置：secret 脱敏成布尔，编辑时留空表示不改。"""
    site = _load_site()
    pub = _fill_public_defaults(site.get("public"))
    ts = dict(pub.get("turnstile") or {})
    ts["secret_key"] = "***" if ts.get("secret_key") else ""
    out = dict(pub)
    out["turnstile"] = ts
    return {
        "admin_email": site.get("admin_email") or ADMIN_EMAIL_DEFAULT,
        "public": out,
        "node_params": site.get("node_params") or {},
        "presets": PRESET_BACKGROUNDS,
        "backgrounds": background_options(),
        "themes": list(THEME_IDS),
    }


def save_settings(patch: Dict[str, Any]) -> Dict[str, Any]:
    """保存后台设置（字段级校验 + 脱敏字段保留原值）。"""
    site = _load_site()
    with _lock:
        pub = _fill_public_defaults(site.get("public"))
        new_pub = patch.get("public") if isinstance(patch.get("public"), dict) else {}

        if "default_theme" in new_pub:
            try:
                n = int(new_pub["default_theme"])
                if n in THEME_IDS:
                    pub["default_theme"] = n
            except (TypeError, ValueError):
                pass
        if "glass_opacity" in new_pub:
            try:
                v = max(10, min(100, int(new_pub["glass_opacity"])))
                pub["glass_opacity"] = v
            except (TypeError, ValueError):
                pass
        if "default_profile" in new_pub:
            prof = str(new_pub["default_profile"] or "")
            if prof in ("a", "b", "c", "auto"):
                pub["default_profile"] = prof
        if "site_title" in new_pub:
            title = str(new_pub["site_title"] or "").strip()[:40]
            if title:
                pub["site_title"] = title

        if isinstance(new_pub.get("background"), dict):
            nb = new_pub["background"]
            kind = str(nb.get("kind") or "none")
            value = str(nb.get("value") or "").strip()[:500]
            if kind == "preset":
                if any(b["id"] == value for b in PRESET_BACKGROUNDS):
                    pub["background"] = {"kind": "preset", "value": value}
            elif kind == "upload":
                name = Path(value).name
                if name and (BG_DIR / name).is_file():
                    pub["background"] = {"kind": "upload", "value": name}
            elif kind == "url":
                if re.match(r"^https?://[^\s\"'<>]+$", value):
                    pub["background"] = {"kind": "url", "value": value}
            elif kind == "none":
                pub["background"] = {"kind": "none", "value": ""}

        if isinstance(new_pub.get("turnstile"), dict):
            nt = new_pub["turnstile"]
            cur = dict(pub.get("turnstile") or {})
            cur["enabled"] = bool(nt.get("enabled"))
            if "site_key" in nt:
                cur["site_key"] = str(nt.get("site_key") or "").strip()[:120]
            if "secret_key" in nt:
                raw = str(nt.get("secret_key") or "").strip()
                if raw and raw != "***":
                    cur["secret_key"] = raw[:200]
            if not cur.get("site_key") or not cur.get("secret_key"):
                cur["enabled"] = False      # 缺任一个 key 就不算开启
            pub["turnstile"] = cur

        if isinstance(new_pub.get("servers"), list):
            servers = []
            seen = set()
            for s in new_pub["servers"][:12]:
                if not isinstance(s, dict):
                    continue
                name = str(s.get("name") or "").strip()[:40]
                base = str(s.get("api_base") or "").strip().rstrip("/")[:200]
                if not name:
                    continue
                if base and not re.match(r"^https?://[^\s\"'<>]+$", base):
                    continue
                sid = str(s.get("id") or "").strip()[:24] or ("s" + secrets.token_hex(3))
                if sid in seen:
                    sid = "s" + secrets.token_hex(3)
                seen.add(sid)
                servers.append({"id": sid, "name": name, "api_base": base})
            if servers:
                pub["servers"] = servers

        site["public"] = pub

        np = patch.get("node_params")
        if isinstance(np, dict):
            cur = dict(site.get("node_params") or {})
            if "max_concurrent_jobs" in np:
                try:
                    cur["max_concurrent_jobs"] = max(0, min(64, int(np["max_concurrent_jobs"])))   # 0 = 自动
                except (TypeError, ValueError):
                    pass
            if "heartbeat_seconds" in np:
                try:
                    cur["heartbeat_seconds"] = max(10, min(120, int(np["heartbeat_seconds"])))
                except (TypeError, ValueError):
                    pass
            site["node_params"] = cur

        if isinstance(patch.get("admin_email"), str):
            em = patch["admin_email"].strip().lower()
            if re.match(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$", em):
                site["admin_email"] = em

        _write_json(SITE_FILE, site)
        return admin_settings_view()


def node_params() -> Dict[str, int]:
    site = _load_site()
    np = site.get("node_params") or {}
    out: Dict[str, int] = {}
    try:
        out["max_concurrent_jobs"] = max(0, min(64, int(np.get("max_concurrent_jobs") or 0)))   # 0 = 自动
    except (TypeError, ValueError):
        out["max_concurrent_jobs"] = 0
    try:
        out["heartbeat_seconds"] = max(10, min(120, int(np.get("heartbeat_seconds") or 30)))
    except (TypeError, ValueError):
        out["heartbeat_seconds"] = 30
    return out


# --------------------------------------------------------------------------- #
# 管理员密码（PBKDF2-SHA256）
# --------------------------------------------------------------------------- #
def _hash_password(password: str, salt: str) -> str:
    raw = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 120000)
    return raw.hex()


def verify_admin_password(email: str, password: str) -> bool:
    site = _load_site()
    want_email = str(site.get("admin_email") or ADMIN_EMAIL_DEFAULT).lower()
    if (email or "").strip().lower() != want_email:
        return False
    pw = site.get("admin_pw") or {}
    salt = str(pw.get("salt") or "")
    if not salt or not isinstance(password, str) or not password:
        return False
    return hmac.compare_digest(_hash_password(password, salt), str(pw.get("hash") or ""))


def change_admin_password(old_pw: str, new_pw: str) -> Tuple[bool, str]:
    if not verify_admin_password(_load_site().get("admin_email", ""), old_pw):
        return False, "原密码不正确"
    if not isinstance(new_pw, str) or len(new_pw) < 8:
        return False, "新密码至少 8 位"
    if len(new_pw) > 128:
        return False, "新密码太长"
    with _lock:
        site = _load_site()
        salt = secrets.token_hex(16)
        ver = int((site.get("admin_pw") or {}).get("version") or 1) + 1
        site["admin_pw"] = {"salt": salt, "hash": _hash_password(new_pw, salt), "version": ver}
        _write_json(SITE_FILE, site)
    # 改完密码把初始密码文件删掉（已失效）
    try:
        if INIT_PW_FILE.exists():
            INIT_PW_FILE.unlink()
    except OSError:
        pass
    return True, "密码已修改"


# --------------------------------------------------------------------------- #
# 签名令牌（管理员会话 / 人机验证通过凭证）
# --------------------------------------------------------------------------- #
def _secret() -> bytes:
    return str(_load_site().get("secret") or "fallback-secret").encode("utf-8")


def sign_token(kind: str, payload: Dict[str, Any], ttl: int) -> str:
    body = dict(payload)
    body["k"] = kind
    body["exp"] = int(time.time()) + ttl
    raw = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(_secret(), raw.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return raw + "." + sig


def _read_token(kind: str, token: str) -> Optional[Dict[str, Any]]:
    try:
        raw, sig = (token or "").split(".", 1)
    except ValueError:
        return None
    want = hmac.new(_secret(), raw.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, want):
        return None
    try:
        padded = raw + "=" * (-len(raw) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if payload.get("k") != kind or int(payload.get("exp") or 0) < time.time():
            return None
        return payload
    except Exception:  # noqa: BLE001
        return None


def make_admin_token() -> str:
    site = _load_site()
    ver = int((site.get("admin_pw") or {}).get("version") or 1)
    return sign_token("adm", {"u": site.get("admin_email") or ADMIN_EMAIL_DEFAULT, "v": ver, "n": secrets.token_hex(6)}, ADMIN_TOKEN_TTL)


def check_admin_token(token: str) -> Optional[Dict[str, Any]]:
    payload = _read_token("adm", token)
    if not payload:
        return None
    site = _load_site()
    ver = int((site.get("admin_pw") or {}).get("version") or 1)
    if int(payload.get("v") or 0) != ver:      # 改密码后旧令牌全部失效
        return None
    return payload


# --------------------------------------------------------------------------- #
# 人机验证：算术挑战 + 验证令牌 + Turnstile 校验
# --------------------------------------------------------------------------- #
_challenges: Dict[str, Dict[str, Any]] = {}
_challenge_tries: Dict[str, List[float]] = {}
_verify_uses: Dict[str, int] = {}


def new_challenge(ip: str = "") -> Dict[str, Any]:
    """生成一道算术题（4~6 个字符的答案），60 秒内有效，同 IP 每分钟最多 20 次。"""
    now = time.time()
    with _lock:
        # 过期清理
        for k in [k for k, v in _challenges.items() if v["exp"] < now]:
            _challenges.pop(k, None)
        if ip:
            arr = [t for t in _challenge_tries.get(ip, []) if now - t < 60]
            if len(arr) >= 20:
                return {"error": "获取验证题太频繁，请稍后再试"}
            arr.append(now)
            _challenge_tries[ip] = arr
        a = secrets.randbelow(40) + 11
        b = secrets.randbelow(40) + 11
        op = secrets.choice("+-+×")
        if op == "+":
            ans = a + b
            q = f"{a} + {b}"
        elif op == "-":
            if b > a:
                a, b = b, a
            ans = a - b
            q = f"{a} - {b}"
        else:
            a = secrets.randbelow(9) + 2
            b = secrets.randbelow(9) + 2
            ans = a * b
            q = f"{a} × {b}"
        cid = secrets.token_hex(8)
        _challenges[cid] = {"answer": str(ans), "exp": now + CHALLENGE_TTL, "tries": 0, "ip": ip}
        return {"method": "challenge", "id": cid, "question": q + " = ?", "ttl": CHALLENGE_TTL}


def check_challenge(cid: str, answer: str, sid: str, ip: str = "") -> Dict[str, Any]:
    now = time.time()
    with _lock:
        rec = _challenges.get(cid or "")
        if not rec:
            return {"ok": False, "error": "验证已过期，请刷新"}
        if rec["exp"] < now:
            _challenges.pop(cid, None)
            return {"ok": False, "error": "验证已过期，请刷新"}
        if rec["tries"] >= CHALLENGE_MAX_TRIES:
            _challenges.pop(cid, None)
            return {"ok": False, "error": "错误次数过多，请刷新"}
        got = re.sub(r"\s+", "", str(answer or ""))
        if not hmac.compare_digest(got, rec["answer"]):
            rec["tries"] += 1
            return {"ok": False, "error": "答案不对，再试一次"}
        _challenges.pop(cid, None)
    return {"ok": True, "token": _issue_verify_token(sid, "challenge")}


def verify_turnstile(token: str, ip: str, sid: str) -> Dict[str, Any]:
    """向 Cloudflare siteverify 校验 Turnstile token，通过后签发本站验证令牌。"""
    pub = _fill_public_defaults(_load_site().get("public"))
    ts = pub.get("turnstile") or {}
    secret = str(ts.get("secret_key") or "")
    if not secret:
        return {"ok": False, "error": "未配置 Turnstile 密钥"}
    if not token:
        return {"ok": False, "error": "缺少 Turnstile 校验结果，请刷新重试"}
    try:
        resp = requests.post(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data={"secret": secret, "response": token, "remoteip": ip or ""},
            timeout=(4, 10),
        )
        data = resp.json() or {}
    except requests.RequestException:
        return {"ok": False, "error": "无法连接 Cloudflare 校验服务，请改用其它验证方式"}
    except ValueError:
        return {"ok": False, "error": "Cloudflare 校验返回异常，请改用其它验证方式"}
    if not data.get("success"):
        codes = ",".join(str(c) for c in (data.get("error-codes") or []))[:80]
        return {"ok": False, "error": f"人机验证未通过（{codes or 'invalid'}），请重试"}
    return {"ok": True, "token": _issue_verify_token(sid, "turnstile")}


def _issue_verify_token(sid: str, method: str) -> str:
    nonce = secrets.token_hex(8)
    token = sign_token("vfy", {"s": sid or "", "n": nonce, "m": method}, VERIFY_TOKEN_TTL)
    with _lock:
        _verify_uses[nonce] = 0
        if len(_verify_uses) > 4000:
            for k in list(_verify_uses.keys())[:2000]:
                _verify_uses.pop(k, None)
    return token


def consume_verify_token(token: str, sid: str) -> Dict[str, Any]:
    """校验并记一次使用（同一令牌允许覆盖一批请求，共 25 次）。"""
    payload = _read_token("vfy", token or "")
    if not payload:
        return {"ok": False, "error": "请先完成人机验证"}
    if (payload.get("s") or "") != (sid or ""):
        return {"ok": False, "error": "人机验证与当前会话不匹配，请重新验证"}
    nonce = str(payload.get("n") or "")
    with _lock:
        used = int(_verify_uses.get(nonce, 0))
        if used >= VERIFY_TOKEN_MAX_USES:
            return {"ok": False, "error": "本次验证已用完，请重新人机验证"}
        _verify_uses[nonce] = used + 1
    return {"ok": True}


def turnstile_enabled() -> bool:
    pub = _fill_public_defaults(_load_site().get("public"))
    ts = pub.get("turnstile") or {}
    return bool(ts.get("enabled") and ts.get("site_key") and ts.get("secret_key"))


# --------------------------------------------------------------------------- #
# 背景图上传
# --------------------------------------------------------------------------- #
_BG_MAGIC = [
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"RIFF", "webp"),
    (b"GIF8", "gif"),
]


def save_background(data_url: str) -> Tuple[bool, str]:
    """接收 data:image/...;base64,... 的上传，校验魔数后落盘并设为当前背景。"""
    raw = str(data_url or "")
    m = re.match(r"^data:image/(png|jpeg|jpg|webp|gif);base64,(.+)$", raw, flags=re.I | re.S)
    if not m:
        return False, "只支持 PNG / JPG / WEBP / GIF 的图片数据"
    try:
        blob = base64.b64decode(m.group(2), validate=True)
    except Exception:  # noqa: BLE001
        return False, "图片数据损坏"
    if len(blob) < 64:
        return False, "图片太小"
    if len(blob) > 5 * 1024 * 1024:
        return False, "图片不能超过 5MB"
    ext = ""
    for magic, kind in _BG_MAGIC:
        if blob.startswith(magic):
            ext = kind
            break
    if not ext:
        return False, "文件内容不是有效的图片"
    if ext == "webp" and blob[8:12] != b"WEBP":
        return False, "文件内容不是有效的图片"
    name = f"bg_{int(time.time())}_{secrets.token_hex(3)}.{ext}"
    try:
        BG_DIR.mkdir(parents=True, exist_ok=True)
        (BG_DIR / name).write_bytes(blob)
    except OSError:
        return False, "保存图片失败"
    with _lock:
        site = _load_site()
        pub = _fill_public_defaults(site.get("public"))
        pub["background"] = {"kind": "upload", "value": name}
        site["public"] = pub
        _write_json(SITE_FILE, site)
    # 清掉太旧的、没在被使用的上传图（每张 1~5MB，别无限堆）
    try:
        files = sorted(BG_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[12:]:
            if old.name != name:
                old.unlink(missing_ok=True)
    except OSError:
        pass
    return True, name


# --------------------------------------------------------------------------- #
# 事件日志（提取 / 下载 / 邮件）—— JSONL 追加 + 超限压缩
# --------------------------------------------------------------------------- #
def log_event(kind: str, ip: str = "", **extra: Any) -> None:
    rec: Dict[str, Any] = {"t": int(time.time()), "kind": str(kind)[:16], "ip": str(ip or "")[:64]}
    for k, v in extra.items():
        if v is None or v == "":
            continue
        if isinstance(v, (str, int, float)):
            rec[str(k)[:20]] = str(v)[:180] if isinstance(v, str) else v
    line = json.dumps(rec, ensure_ascii=False)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with _lock:
            with open(EVENTS_FILE, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            try:
                if EVENTS_FILE.stat().st_size > EVENTS_MAX_BYTES:
                    lines = EVENTS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
                    keep = lines[-EVENTS_KEEP:]
                    tmp = EVENTS_FILE.with_name(EVENTS_FILE.name + ".tmp")
                    tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
                    tmp.replace(EVENTS_FILE)
            except OSError:
                pass
    except OSError:
        pass


def read_events(limit: int = 200, kind: str = "") -> List[Dict[str, Any]]:
    limit = max(1, min(2000, int(limit or 200)))
    out: List[Dict[str, Any]] = []
    try:
        if not EVENTS_FILE.is_file():
            return []
        with _lock:
            lines = EVENTS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if kind and rec.get("kind") != kind:
                continue
            out.append(rec)
            if len(out) >= limit:
                break
    except OSError:
        return []
    return out


def event_stats(events: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    evs = events if events is not None else read_events(3000)
    today = time.strftime("%Y-%m-%d")
    counts = {"extract": 0, "local": 0, "download": 0, "email": 0}
    today_counts = {"extract": 0, "local": 0, "download": 0, "email": 0}
    ips = set()
    per_day: Dict[str, int] = {}
    for e in evs:
        k = str(e.get("kind") or "")
        if k in counts:
            counts[k] += 1
        day = time.strftime("%Y-%m-%d", time.localtime(int(e.get("t") or 0)))
        if day == today and k in today_counts:
            today_counts[k] += 1
        per_day[day] = per_day.get(day, 0) + 1
        if e.get("ip"):
            ips.add(e["ip"])
    return {
        "total": len(evs),
        "counts": counts,
        "today": today_counts,
        "unique_ips": len(ips),
        "days": sorted(per_day.items())[-14:],
    }


def ip_summary(limit: int = 80) -> List[Dict[str, Any]]:
    """按 IP 聚合：出现次数、最近时间、最近动作。"""
    evs = read_events(2000)
    agg: Dict[str, Dict[str, Any]] = {}
    for e in evs:
        ip = str(e.get("ip") or "")
        if not ip:
            continue
        item = agg.setdefault(ip, {"ip": ip, "count": 0, "first": e.get("t"), "last": e.get("t"), "last_kind": e.get("kind"), "last_title": e.get("title") or e.get("url") or ""})
        item["count"] += 1
        if int(e.get("t") or 0) > int(item["last"] or 0):
            item["last"] = e.get("t")
            item["last_kind"] = e.get("kind")
            item["last_title"] = e.get("title") or e.get("url") or ""
        if int(e.get("t") or 0) < int(item["first"] or 0):
            item["first"] = e.get("t")
    out = sorted(agg.values(), key=lambda x: -int(x["count"]))
    return out[:limit]


# --------------------------------------------------------------------------- #
# 节点心跳与指令队列
# --------------------------------------------------------------------------- #
def _load_nodes() -> Dict[str, Any]:
    data = _read_json(NODES_FILE, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("nodes", {})
    return data


def _hour_key(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H", time.localtime(ts))


def record_report(rep: Dict[str, Any], ip: str = "") -> Dict[str, Any]:
    """
    记录一次节点心跳，返回 {ok, commands, params}。
    rep 字段：node_id / name / hostname / role / cpu / mem_used / mem_total / uptime / version / cmd_result
    """
    now = time.time()
    nid = str(rep.get("node_id") or "").strip()[:40] or ("node-" + secrets.token_hex(3))
    with _lock:
        store = _load_nodes()
        nodes = store["nodes"]
        node = nodes.get(nid) or {}
        prev_seen = float(node.get("last_seen") or 0)
        work = node.get("work") if isinstance(node.get("work"), dict) else {}
        # 把"距上次心跳的时间"计入当前小时的工作时长（上限 3 倍心跳间隔，防止离线后补一大段）
        if prev_seen:
            gap = now - prev_seen
            hb = float(node.get("heartbeat") or 30)
            add = max(0.0, min(gap, hb * 3))
            if add > 0:
                hk = _hour_key(now)
                work[hk] = round(float(work.get(hk) or 0) + add, 1)
        # 只保留最近 72 小时的 bucket
        cut = _hour_key(now - 72 * 3600)
        work = {k: v for k, v in work.items() if k >= cut}

        def num(val: Any, default: float = 0.0) -> float:
            try:
                return float(val)
            except (TypeError, ValueError):
                return default

        node.update({
            "node_id": nid,
            "name": str(rep.get("name") or node.get("name") or nid)[:40],
            "hostname": str(rep.get("hostname") or node.get("hostname") or "")[:60],
            "role": str(rep.get("role") or node.get("role") or "worker")[:20],
            "cpu": round(max(0.0, min(100.0, num(rep.get("cpu")))), 1),
            "mem_used": int(num(rep.get("mem_used"))),
            "mem_total": int(num(rep.get("mem_total"))),
            "uptime": int(num(rep.get("uptime"))),
            "process_uptime": int(num(rep.get("process_uptime"))),
            "version": str(rep.get("version") or node.get("version") or "")[:40],
            "ip": str(ip or rep.get("ip") or node.get("ip") or "")[:64],
            "heartbeat": num(rep.get("heartbeat"), 30),
            "last_seen": now,
            "first_seen": node.get("first_seen") or now,
            "work": work,
        })
        if isinstance(rep.get("cmd_result"), dict):
            cr = rep["cmd_result"]
            node["last_cmd_result"] = {
                "id": str(cr.get("id") or "")[:30],
                "type": str(cr.get("type") or "")[:20],
                "ok": bool(cr.get("ok")),
                "message": str(cr.get("message") or "")[:200],
                "t": now,
            }
        cmds = node.get("commands") if isinstance(node.get("commands"), list) else []
        node["commands"] = []
        nodes[nid] = node
        _write_json(NODES_FILE, store)
    return {"ok": True, "primary": True, "commands": cmds, "params": node_params()}


def list_nodes() -> List[Dict[str, Any]]:
    now = time.time()
    store = _load_nodes()
    out: List[Dict[str, Any]] = []
    for nid, node in (store.get("nodes") or {}).items():
        if not isinstance(node, dict):
            continue
        last = float(node.get("last_seen") or 0)
        work = node.get("work") or {}
        today = time.strftime("%Y-%m-%d")
        today_sec = sum(float(v) for k, v in work.items() if str(k).startswith(today))
        # 最近 24 个整点的分钟数：下标 0 = 23 小时前 ... 23 = 当前小时
        cur_hour = int(now // 3600)
        series = []
        for i in range(23, -1, -1):
            hk = time.strftime("%Y-%m-%dT%H", time.localtime((cur_hour - i) * 3600))
            series.append(round(min(60.0, float(work.get(hk) or 0) / 60.0), 1))
        out.append({
            "node_id": nid,
            "name": node.get("name") or nid,
            "hostname": node.get("hostname") or "",
            "role": node.get("role") or "worker",
            "online": (now - last) < NODE_ONLINE_SEC,
            "last_seen": int(last),
            "cpu": node.get("cpu") or 0,
            "mem_used": node.get("mem_used") or 0,
            "mem_total": node.get("mem_total") or 0,
            "uptime": node.get("uptime") or 0,
            "process_uptime": node.get("process_uptime") or 0,
            "version": node.get("version") or "",
            "ip": node.get("ip") or "",
            "today_minutes": round(today_sec / 60.0, 1),
            "series24": series,
            "last_cmd_result": node.get("last_cmd_result"),
            "pending_commands": len(node.get("commands") or []),
        })
    out.sort(key=lambda x: (not x["online"], x["node_id"]))
    return out


def queue_command(node_id: str, cmd_type: str, payload: Optional[Dict[str, Any]] = None) -> bool:
    store = _load_nodes()
    nodes = store.get("nodes") or {}
    node = nodes.get(str(node_id))
    if not isinstance(node, dict):
        return False
    cmds = node.get("commands") if isinstance(node.get("commands"), list) else []
    cmds.append({"id": secrets.token_hex(4), "type": str(cmd_type)[:20], "ts": time.time(), **(payload or {})})
    node["commands"] = cmds[-10:]
    with _lock:
        _write_json(NODES_FILE, store)
    return True
