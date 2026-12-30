#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
unlock_music.py —— 服务端音乐解锁（浏览器本地解锁失败时的兜底）

纯内存处理，不落盘任何文件：
    unlock(data: bytes, filename: str) -> dict

移植自 unlock-music (MIT, https://github.com/ix64/unlock-music) 的
src/decrypt/{ncm,qmc,qmcMask,tm,raw,common}.js，
算法与浏览器端 worker 完全一致，支持：
    ncm                   网易云音乐（AES-128-ECB + RC4 变体 + 元数据）
    qmc0/qmc3/qmcflac/qmcogg/bkcmp3/bkcflac/tkm   QQ 音乐静态掩码
    mflac / mgg           QQ 音乐（头部特征检测，实验性）
    tm0/tm2/tm3/tm6       前 8 字节替换为 ftyp 后按 m4a 处理
    mp3/flac/ogg/m4a      未加密文件：识别真实格式后原样返回
"""
from __future__ import annotations

import base64
import json
import struct
from typing import Any, Dict, Optional, Tuple

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

AUDIO_MIME = {
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "m4a": "audio/mp4",
}

# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #
def _aes_ecb_decrypt(data: bytes, key: bytes) -> bytes:
    """AES-ECB 解密 + 去 PKCS7 填充（与 crypto-js 默认 Pkcs7 一致）。"""
    if not data or len(data) % 16:
        raise ValueError("密文长度不是 16 的倍数")
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    dec = cipher.decryptor()
    out = dec.update(data) + dec.finalize()
    pad = out[-1] if out else 0
    if 1 <= pad <= 16 and out[-pad:] == bytes([pad]) * pad:
        out = out[:-pad]
    return out


def _detect_ext(data: bytes, fallback: str) -> str:
    """按文件头魔数识别真实音频格式（对应 util.js 的 DetectAudioExt）。"""
    if data[:3] == b"ID3":
        return "mp3"
    if data[:4] == b"fLaC":
        return "flac"
    if data[:4] == b"OggS":
        return "ogg"
    if data[4:8] == b"ftyp":
        return "m4a"
    return fallback


def _split_stem(filename: str) -> Tuple[str, str]:
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if "." in name:
        stem, ext = name.rsplit(".", 1)
    else:
        stem, ext = name, ""
    return stem, ext.lower()


def _name_info(stem: str) -> Tuple[str, str]:
    """没有内嵌标签时从 '歌手-歌名' 文件名推断（对应 util.js GetFileInfo）。"""
    parts = (stem or "").split("-")
    if len(parts) > 1:
        return parts[0].strip(), parts[1].strip()
    return "", (stem or "").strip()


def _synchsafe(b: bytes) -> int:
    return ((b[0] & 0x7F) << 21) | ((b[1] & 0x7F) << 14) | ((b[2] & 0x7F) << 7) | (b[3] & 0x7F)


def _decode_id3_text(raw: bytes) -> str:
    if not raw:
        return ""
    enc = raw[0]
    body = raw[1:]
    try:
        if enc == 0:
            text = body.decode("latin-1", "replace")
        elif enc == 1:
            text = body.decode("utf-16", "replace")
        elif enc == 2:
            text = body.decode("utf-16-be", "replace")
        else:
            text = body.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""
    return text.replace("\x00", "").strip()


def _read_id3_tags(data: bytes) -> Tuple[str, str]:
    """从 MP3 的 ID3v2 里读 TIT2(标题) / TPE1(歌手)，读不到返回空串。"""
    if len(data) < 10 or data[:3] != b"ID3":
        return "", ""
    ver = data[3]
    flags = data[5]
    size = _synchsafe(data[6:10])
    body = data[10:10 + size]
    pos = 0
    if flags & 0x40 and len(body) >= 4:          # 扩展头
        pos = _synchsafe(body[:4]) + 4
    title = artist = ""
    while pos + 10 <= len(body):
        fid = body[pos:pos + 4]
        if fid == b"\x00\x00\x00\x00" or not fid.strip(b"\x00"):
            break
        fsize = int.from_bytes(body[pos + 4:pos + 8], "big")
        if ver == 4:
            fsize = _synchsafe(body[pos + 4:pos + 8])
        if fsize <= 0 or pos + 10 + fsize > len(body):
            break
        chunk = body[pos + 10:pos + 10 + fsize]
        if fid == b"TIT2":
            title = _decode_id3_text(chunk)
        elif fid == b"TPE1":
            artist = _decode_id3_text(chunk)
        pos += 10 + fsize
        if title and artist:
            break
    return title, artist


def _result(data: bytes, ext: str, title: str, artist: str,
            album: str = "") -> Dict[str, Any]:
    return {
        "status": True,
        "data": data,
        "ext": ext,
        "mime": AUDIO_MIME.get(ext, "application/octet-stream"),
        "title": title,
        "artist": artist,
        "album": album,
    }


def _fail(message: str) -> Dict[str, Any]:
    return {"status": False, "message": message}


# --------------------------------------------------------------------------- #
# NCM（网易云音乐）
# --------------------------------------------------------------------------- #
_CORE_KEY = bytes.fromhex("687a4852416d736f356b496e62617857")
_META_KEY = bytes.fromhex("2331346C6A6B5F215C5D2630553C2728")


def _ncm_key_box(key_data: bytes) -> bytes:
    """与 ncm.js getKeyBox 相同：KSA 打乱 + 一次 PRGA 输出 256 字节。"""
    if not key_data:
        raise ValueError("空的 ncm 密钥")
    box = list(range(256))
    j = 0
    klen = len(key_data)
    for i in range(256):
        j = (box[i] + j + key_data[i % klen]) & 0xFF
        box[i], box[j] = box[j], box[i]
    out = bytearray(256)
    for i in range(256):
        i2 = (i + 1) & 0xFF
        si = box[i2]
        sj = box[(i2 + si) & 0xFF]
        out[i] = box[(si + sj) & 0xFF]
    return bytes(out)


def _decrypt_ncm(raw: bytes, stem: str) -> Dict[str, Any]:
    if len(raw) < 20 or raw[:8] != b"CTENFDAM":
        return _fail("此 ncm 文件已损坏（文件头不是 CTENFDAM）")

    # ① 密钥：XOR 0x64 → AES-ECB 解密 → 去掉前 17 字节 "neteasecloudmusic"
    key_len = struct.unpack_from("<I", raw, 10)[0]
    off = 14
    if key_len <= 0 or key_len > 0x10000 or off + key_len > len(raw):
        return _fail("此 ncm 文件已损坏（密钥区异常）")
    key_cipher = bytes(b ^ 0x64 for b in raw[off:off + key_len])
    key_plain = _aes_ecb_decrypt(key_cipher, _CORE_KEY)
    key_data = key_plain[17:]
    key_box = _ncm_key_box(key_data)
    off += key_len

    # ② 元数据：XOR 0x63 → 去掉 22 字节前缀 base64 → AES-ECB 解密 → 去掉 6 字节 → JSON
    meta: Dict[str, Any] = {}
    if off + 4 <= len(raw):
        meta_len = struct.unpack_from("<I", raw, off)[0]
        off += 4
        if meta_len > 0:
            if meta_len > 1_000_000 or off + meta_len > len(raw):
                return _fail("此 ncm 文件已损坏（元数据区异常）")
            meta_cipher = bytes(b ^ 0x63 for b in raw[off:off + meta_len])
            off += meta_len
            try:
                b64_text = meta_cipher[22:].decode("utf-8")
                meta_plain = _aes_ecb_decrypt(base64.b64decode(b64_text), _META_KEY)
                meta = json.loads(meta_plain.decode("utf-8")[6:])
            except Exception:  # noqa: BLE001 —— 元数据坏了不影响音频解密
                meta = {}

    # ③ 音频偏移：meta 结束 + (4 字节 CRC + 1 字节 + 4 字节封面长度) + 封面 + 4 字节填充
    if off + 9 > len(raw):
        return _fail("此 ncm 文件已损坏（缺少封面区）")
    image_size = struct.unpack_from("<I", raw, off + 5)[0]
    audio_off = off + image_size + 13
    if audio_off > len(raw):
        return _fail("此 ncm 文件已损坏（音频偏移越界）")

    audio = bytearray(raw[audio_off:])
    for i in range(len(audio)):
        audio[i] ^= key_box[i & 0xFF]
    audio_b = bytes(audio)

    fmt = str(meta.get("format") or "").lower()
    if fmt not in AUDIO_MIME:
        fmt = _detect_ext(audio_b, "mp3")

    title = str(meta.get("musicName") or "").strip()
    artist = " & ".join(
        str(a[0]) for a in (meta.get("artist") or [])
        if isinstance(a, (list, tuple)) and a and a[0]
    )
    album = str(meta.get("album") or "").strip()
    if not title and not artist:
        f_artist, f_title = _name_info(stem)
        title = title or f_title
        artist = artist or f_artist
    return _result(audio_b, fmt, title, artist, album)


# --------------------------------------------------------------------------- #
# QMC（QQ 音乐）
# --------------------------------------------------------------------------- #
_QMCDefaultMask58 = [
    0x4A, 0xD6, 0xCA, 0x90, 0x67, 0xF7, 0x52, 0x5E,
    0x95, 0x23, 0x9F, 0x13, 0x11, 0x7E, 0x47, 0x74,
    0x3D, 0x90, 0xAA, 0x3F, 0x51, 0xC6, 0x09, 0xD5,
    0x9F, 0xFA, 0x66, 0xF9, 0xF3, 0xD6, 0xA1, 0x90,
    0xA0, 0xF7, 0xF0, 0x1D, 0x95, 0xDE, 0x9F, 0x84,
    0x11, 0xF4, 0x0E, 0x74, 0xBB, 0x90, 0xBC, 0x3F,
    0x92, 0x00, 0x09, 0x5B, 0x9F, 0x62, 0x66, 0xA1,
]
_QMCDefaultSuperA = 0xC3
_QMCDefaultSuperB = 0xD8

_QMOggConstHeader = [
    0x4F, 0x67, 0x67, 0x53, 0x00, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x1E, 0x01, 0x76, 0x6F, 0x72,
    0x62, 0x69, 0x73, 0x00, 0x00, 0x00, 0x00, 0x02, 0x44, 0xAC, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0xEE, 0x02, 0x00, 0x00, 0x00, 0x00, 0x00, 0xB8, 0x01, 0x4F, 0x67, 0x67, 0x53, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x10, 0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF,
    0xFF, 0xFF, 0xFF, 0xFF, 0x00, 0x03, 0x76, 0x6F, 0x72, 0x62, 0x69, 0x73, 0x2C, 0x00, 0x00, 0x00,
    0x58, 0x69, 0x70, 0x68, 0x2E, 0x4F, 0x72, 0x67, 0x20, 0x6C, 0x69, 0x62, 0x56, 0x6F, 0x72, 0x62,
    0x69, 0x73, 0x20, 0x49, 0x20, 0x32, 0x30, 0x31, 0x35, 0x30, 0x31, 0x30, 0x35, 0x20, 0x28, 0xE2,
    0x9B, 0x84, 0xE2, 0x9B, 0x84, 0xE2, 0x9B, 0x84, 0xE2, 0x9B, 0x84, 0x29, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x54, 0x49, 0x54, 0x4C, 0x45, 0x3D,
]
_QMOggConstHeaderConfidence = [
    9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 0, 0,
    0, 0, 9, 9, 9, 9, 0, 0, 0, 0, 9, 9, 9, 9, 9, 9,
    9, 9, 9, 9, 9, 9, 9, 6, 3, 3, 3, 3, 6, 6, 6, 6,
    3, 3, 3, 3, 6, 6, 6, 6, 6, 9, 9, 9, 9, 9, 9, 9,
    9, 9, 9, 9, 9, 9, 9, 9, 0, 0, 0, 0, 9, 9, 9, 9,
    0, 0, 0, 0, 6, 0, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3,
    3, 3, 3, 3, 0, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9,
    9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9,
    9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9,
    9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 0, 1, 9, 9,
    0, 1, 9, 9, 9, 9, 9, 9, 9, 9,
]

_QMC_MAP = {
    "qmc0": ("mp3", False),
    "qmc3": ("mp3", False),
    "qmcogg": ("ogg", False),
    "qmcflac": ("flac", False),
    "bkcmp3": ("mp3", False),
    "bkcflac": ("flac", False),
    "tkm": ("m4a", False),
    "mflac": ("flac", True),
    "mgg": ("ogg", True),
}


def _qmc_mask128_from_58(matrix58, super_a: int, super_b: int) -> bytes:
    if len(matrix58) != 56:
        raise ValueError("incorrect mask58 matrix length")
    out = bytearray()
    for row in range(8):
        out.append(super_a)
        out += bytes(matrix58[7 * row:7 * row + 7])
        out.append(super_b)
        out += bytes(matrix58[56 - 7 - 7 * row:56 - 7 * row][::-1])
    return bytes(out)


_QMC_MASK_DEFAULT = _qmc_mask128_from_58(_QMCDefaultMask58, _QMCDefaultSuperA, _QMCDefaultSuperB)


def _qmc_xor(data: bytes, mask128: bytes) -> bytes:
    """对应 QmcMask.Decrypt（XOR 周期 0x8000 的边界会多跳一字节，照抄原实现）。"""
    n = len(data)
    dst = bytearray(data)
    index = -1
    mask_idx = -1
    for cur in range(n):
        index += 1
        mask_idx += 1
        if index == 0x8000 or (index > 0x8000 and (index + 1) % 0x8000 == 0):
            index += 1
            mask_idx += 1
        if mask_idx >= 128:
            mask_idx -= 128
        dst[cur] ^= mask128[mask_idx]
    return bytes(dst)


def _qmc_detect_mflac(audio: bytes) -> Optional[bytes]:
    """对应 QmcMaskDetectMflac：在开头 0x8000 内按 128 对齐找掩码，用 FLAC 头验证。"""
    search = min(0x8000, len(audio))
    for block_idx in range(0, search, 128):
        block = audio[block_idx:block_idx + 128]
        if len(block) < 128:
            break
        # 等价于 new QmcMask(block128) -> generateMask58from128() 的对称校验
        super_a, super_b = block[0], block[8]
        m58 = []
        ok = True
        for row in range(8):
            ls = 16 * row
            lr = 120 - ls
            if block[ls] != super_a or block[ls + 8] != super_b:
                ok = False
                break
            left = block[ls + 1:ls + 8]
            right = block[lr + 1:lr + 8][::-1]
            if left != right:
                ok = False
                break
            m58 += list(left)
        if not ok:
            continue
        mask128 = _qmc_mask128_from_58(m58, super_a, super_b)
        probe = _qmc_xor(audio[:4], mask128)
        if probe[:4] == b"fLaC":
            return mask128
    return None


def _mask58_index(idx128: int) -> int:
    if idx128 > 127:
        idx128 %= 128
    col = idx128 % 16
    row = (idx128 - col) // 16
    if col == 0:
        row, col = 8, 0
    elif col == 8:
        row, col = 8, 1
    else:
        if col > 7:
            row = 7 - row
            col = 15 - col
        else:
            col -= 1
    return row * 7 + col


def _qmc_detect_mgg(audio: bytes) -> Optional[bytes]:
    """对应 QmcMaskDetectMgg：用 OggS 头部的已知字节置信度投票恢复掩码。"""
    if len(audio) < len(_QMOggConstHeader):
        return None
    confidence = [dict() for _ in range(58)]
    for idx128 in range(len(_QMOggConstHeader)):
        conf = _QMOggConstHeaderConfidence[idx128]
        if conf == 0:
            continue
        idx58 = _mask58_index(idx128)
        mask = audio[idx128] ^ _QMOggConstHeader[idx128]
        slot = confidence[idx58]
        slot[mask] = slot.get(mask, 0) + conf

    def best(slot: dict) -> int:
        if not slot:
            raise ValueError("can not match at least one key")
        return max(slot.items(), key=lambda kv: kv[1])[0]

    try:
        matrix58 = [best(confidence[i]) for i in range(56)]
        super_a = best(confidence[56])
        super_b = best(confidence[57])
    except ValueError:
        return None
    return _qmc_mask128_from_58(matrix58, super_a, super_b)


def _decrypt_qmc(raw: bytes, raw_ext: str, stem: str) -> Dict[str, Any]:
    fallback_ext, detect = _QMC_MAP[raw_ext]
    if detect:
        if len(raw) <= 0x170:
            return _fail(f"{raw_ext} 格式仅提供实验性支持（文件过小）")
        audio = raw[:-0x170]
        seed = _qmc_detect_mflac(audio) if raw_ext == "mflac" else _qmc_detect_mgg(audio)
        if seed is None:
            return _fail(f"{raw_ext} 格式仅提供实验性支持（未识别到掩码）")
    else:
        audio = raw
        seed = _QMC_MASK_DEFAULT

    dec = _qmc_xor(audio, seed)
    ext = _detect_ext(dec, fallback_ext)
    title, artist = _read_id3_tags(dec)
    if not title and not artist:
        artist, title = _name_info(stem)
    return _result(dec, ext, title, artist)


# --------------------------------------------------------------------------- #
# TM / 原始文件
# --------------------------------------------------------------------------- #
_TM_HEADER = bytes([0x00, 0x00, 0x00, 0x20, 0x66, 0x74, 0x79, 0x70])   # ... ftyp


def _decrypt_tm(raw: bytes, stem: str) -> Dict[str, Any]:
    if len(raw) < 8:
        return _fail("文件过小，不是有效的 tm 文件")
    audio = bytearray(raw)
    audio[:8] = _TM_HEADER
    data = bytes(audio)
    artist, title = _name_info(stem)
    return _result(data, "m4a", title, artist)


def _decrypt_raw(raw: bytes, raw_ext: str, stem: str) -> Dict[str, Any]:
    ext = _detect_ext(raw, raw_ext)
    title, artist = _read_id3_tags(raw)
    if not title and not artist:
        artist, title = _name_info(stem)
    return _result(raw, ext, title, artist)


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #
def unlock(data: bytes, filename: str = "") -> Dict[str, Any]:
    """
    解锁一个加密音乐文件（纯内存）。返回：
        {"status": True, "data": bytes, "ext": "mp3", "mime": "...",
         "title": "...", "artist": "...", "album": "..."}
        或 {"status": False, "message": "中文原因"}
    """
    if not data:
        return _fail("文件内容为空")
    stem, raw_ext = _split_stem(filename)
    try:
        if raw_ext == "ncm":
            res = _decrypt_ncm(data, stem)
        elif raw_ext in ("mp3", "flac", "m4a", "ogg"):
            res = _decrypt_raw(data, raw_ext, stem)
        elif raw_ext in ("tm0", "tm2", "tm3", "tm6"):
            res = _decrypt_tm(data, stem)
        elif raw_ext in _QMC_MAP:
            res = _decrypt_qmc(data, raw_ext, stem)
        else:
            return _fail("不支持此文件格式（支持 ncm / qmc0 / qmc3 / qmcflac / qmcogg / mflac / mgg / tkm / tm0 / tm2 / tm3 / tm6）")
    except Exception as exc:  # noqa: BLE001 —— 解密失败统一转中文提示
        return _fail(f"解锁失败：{type(exc).__name__}: {exc}")
    res["rawExt"] = raw_ext
    res["rawFilename"] = stem
    return res
