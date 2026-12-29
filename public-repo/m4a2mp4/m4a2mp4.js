/*!
 * m4a2mp4.js —— 浏览器本地把 M4A 音频封装成 MP4（纯 JS，不重新编码）
 *
 * 原理
 * ----
 * .m4a 本身就是 ISO Base Media（MP4）容器里只放音轨，只是 ftyp 主品牌写的是
 * "M4A "（iTunes 风格）或 "iso5"/"dash"/"msdh"（B 站这类 DASH 分片）。
 * 不少设备 / 播放器 / 上传入口只认 .mp4 扩展名和通用 MP4 品牌，所以只要把
 * ftyp 改成通用的 [isom / iso2 / mp41 / mp42] 就能直接当 .mp4 播，音轨字节原样不动：
 *
 *   * 不重新编码 => 音质零损失、速度等于一次内存拷贝（几 MB 的文件几十毫秒）
 *   * ftyp 长度保持不变 => 不改动任何 block 偏移（stco/co64 全部继续有效）
 *   * 支持渐进式 M4A（ftyp+moov+mdat）与分片式 fMP4（ftyp+moov+sidx+moof+mdat，B 站 DASH）
 *   * 没有 ftyp 但带 styp 的纯分片流：补一个 24 字节标准 ftyp 头
 *
 * 用法
 * ----
 *   浏览器:  <script src="m4a2mp4.js"></script>  ->  window.M4a2Mp4.remux(uint8)
 *   Node:    const M4a2Mp4 = require('./m4a2mp4.js')
 *   返回:    { ok:true, data:Uint8Array, changed:boolean, info:{...} }
 *            { ok:false, error:'中文原因' }
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.M4a2Mp4 = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  // MP4 通用兼容品牌：isom 是 ISO 基规范，mp41/mp42 是 MP4 第 1/2 版，iso2 是 2005 版
  var MP4_BRANDS = ['isom', 'iso2', 'mp41', 'mp42'];
  var AUDIO_CODECS = ['mp4a', 'alac', 'fLaC', 'Opus', 'ac-3', 'ec-3', 'mp3 ', 'sowt', 'twos', 'lpcm', 'ulaw', 'alaw'];

  function fourcc(u8, off) {
    return String.fromCharCode(u8[off], u8[off + 1], u8[off + 2], u8[off + 3]);
  }

  function writeFourcc(u8, off, text) {
    for (var i = 0; i < 4; i++) u8[off + i] = text.charCodeAt(i) & 0xff;
  }

  function isPrintableFourcc(text) {
    return /^[\x20-\x7e]{4}$/.test(text);
  }

  function fail(error, info) {
    return { ok: false, error: error, info: info || null };
  }

  /**
   * 扫描一段范围内的 box 列表。
   * 遇到非法/截断的 box 就停下（末尾残留的 0 字节不报错，交给调用方判断完整性）。
   */
  function scanBoxes(u8, dv, start, end, maxCount) {
    var list = [];
    var off = start;
    var guard = 0;
    var limit = maxCount || 200000;
    while (off + 8 <= end && guard++ < limit) {
      var size = dv.getUint32(off);
      var type = fourcc(u8, off + 4);
      var hdr = 8;
      if (size === 1) {
        if (off + 16 > end) break;
        // 64 位 largesize：高位一般 0，直接读成 Number（安全范围足够装下任何本地文件）
        size = dv.getUint32(off + 8) * 4294967296 + dv.getUint32(off + 12);
        hdr = 16;
      } else if (size === 0) {
        size = end - off;
      }
      if (!isPrintableFourcc(type) || size < hdr || off + size > end) break;
      list.push({ type: type, start: off, size: size, hdr: hdr });
      off += size;
    }
    return { boxes: list, end: off };
  }

  function children(u8, dv, box, skip, maxCount) {
    return scanBoxes(u8, dv, box.start + box.hdr + (skip || 0), box.start + box.size, maxCount || 512).boxes;
  }

  // 解析时长 / 声道 / 采样率 / 编码，给界面显示用（解析不到就留 0，不影响转换）
  function parseInfo(u8, dv, boxes) {
    var info = {
      duration: 0, channels: 0, sampleRate: 0, codec: '', brand: '',
      fragmented: false, alreadyMp4: false,
    };
    var ftyp = null;
    for (var i = 0; i < boxes.length; i++) if (boxes[i].type === 'ftyp') { ftyp = boxes[i]; break; }
    if (ftyp && ftyp.size >= ftyp.hdr + 8) {
      info.brand = fourcc(u8, ftyp.start + ftyp.hdr);
      info.alreadyMp4 = info.brand === 'isom' || info.brand === 'iso2' || info.brand === 'mp41' || info.brand === 'mp42';
    }
    info.fragmented = boxes.some(function (b) { return b.type === 'moof'; });

    var moov = null;
    for (var j = 0; j < boxes.length; j++) if (boxes[j].type === 'moov') { moov = boxes[j]; break; }
    if (!moov) return info;

    var mk = children(u8, dv, moov, 0, 256);
    var timescale = 0;
    var duration = 0;
    var mvhd = mk.filter(function (b) { return b.type === 'mvhd'; })[0];
    if (mvhd && mvhd.size >= mvhd.hdr + 20) {
      var p = mvhd.start + mvhd.hdr;
      if (u8[p] === 1 && mvhd.size >= mvhd.hdr + 32) {
        timescale = dv.getUint32(p + 20);
        duration = dv.getUint32(p + 24) * 4294967296 + dv.getUint32(p + 28);
      } else {
        timescale = dv.getUint32(p + 12);
        duration = dv.getUint32(p + 16);
      }
    }
    // 分片 MP4 的 mvhd.duration 常为 0，真实总时长在 mvex/mehd.fragment_duration
    if (!duration) {
      var mvex = mk.filter(function (b) { return b.type === 'mvex'; })[0];
      if (mvex) {
        var mehd = children(u8, dv, mvex, 0, 64).filter(function (b) { return b.type === 'mehd'; })[0];
        if (mehd && mehd.size >= mehd.hdr + 8) {
          var mp = mehd.start + mehd.hdr;
          duration = u8[mp] === 1
            ? dv.getUint32(mp + 4) * 4294967296 + dv.getUint32(mp + 8)
            : dv.getUint32(mp + 4);
        }
      }
    }
    if (timescale > 0 && duration > 0) info.duration = duration / timescale;

    // 找到音轨的 stsd 采样项，读声道数 / 采样率 / 编码类型
    var traks = mk.filter(function (b) { return b.type === 'trak'; });
    for (var t = 0; t < traks.length; t++) {
      var mdia = children(u8, dv, traks[t], 0, 64).filter(function (b) { return b.type === 'mdia'; })[0];
      if (!mdia) continue;
      var mdk = children(u8, dv, mdia, 0, 64);
      var minf = mdk.filter(function (b) { return b.type === 'minf'; })[0];
      if (!minf) continue;
      var stbl = children(u8, dv, minf, 0, 64).filter(function (b) { return b.type === 'stbl'; })[0];
      if (!stbl) continue;
      var stsd = children(u8, dv, stbl, 0, 64).filter(function (b) { return b.type === 'stsd'; })[0];
      if (!stsd || stsd.size < stsd.hdr + 16) continue;
      // stsd 负载：4 字节 version/flags + 4 字节 entry_count，后面才是采样项 box
      var entries = scanBoxes(u8, dv, stsd.start + stsd.hdr + 8, stsd.start + stsd.size, 8).boxes;
      var ent = entries[0];
      if (!ent) continue;
      var codec = ent.type;
      var seenIdx = AUDIO_CODECS.indexOf(codec);
      if (seenIdx === -1) continue;      // 跳过视频轨（avc1/hvc1 等）
      info.codec = codec;
      // 通用 AudioSampleEntry：8 字节头 + 6 保留 + 2 data_ref + 8 version/rev/vendor
      // + 2 channels + 2 samplesize + 2 pre_defined + 2 reserved + 4 samplerate(16.16)
      if (ent.size >= ent.hdr + 28 && codec !== 'fLaC' && codec !== 'Opus') {
        var ep = ent.start + ent.hdr;
        info.channels = dv.getUint16(ep + 16);
        var sr = dv.getUint32(ep + 24) >>> 16;
        if (sr > 0 && sr < 400000) info.sampleRate = sr;
      }
      break;
    }
    return info;
  }

  /**
   * 主函数：M4A/MP4 字节 -> 品牌规范化为通用 MP4 的字节（音轨数据完全不动）。
   * @param {Uint8Array|ArrayBuffer} input
   * @returns {{ok:boolean, data?:Uint8Array, changed?:boolean, info?:object, error?:string}}
   */
  function remux(input) {
    var u8 = input instanceof Uint8Array ? input : new Uint8Array(input);
    if (!u8 || !u8.byteLength) return fail('文件是空的');
    if (u8.byteLength < 16) return fail('文件太小，不是有效的 M4A / MP4 文件');
    var dv = new DataView(u8.buffer, u8.byteOffset, u8.byteLength);

    var scanned = scanBoxes(u8, dv, 0, u8.byteLength, 200000);
    var boxes = scanned.boxes;
    if (!boxes.length) return fail('不是有效的 M4A / MP4 文件（无法识别文件头）');

    var firstType = boxes[0].type;
    if (firstType !== 'ftyp' && firstType !== 'styp' && firstType !== 'moov') {
      return fail('不是有效的 M4A / MP4 文件（文件头不是 ftyp）');
    }
    var hasIndex = boxes.some(function (b) { return b.type === 'moov' || b.type === 'moof'; });
    if (!hasIndex) return fail('文件不完整（缺少 moov 索引），可能没有下载完整');
    var hasMoov = boxes.some(function (b) { return b.type === 'moov'; });
    if (!hasMoov && !boxes.some(function (b) { return b.type === 'moof'; })) {
      return fail('文件不完整（缺少 moov 索引）');
    }

    var info = parseInfo(u8, dv, boxes);
    if (hasMoov && !info.codec) {
      return fail('没有找到音频轨道（这个文件可能只有视频，或音轨结构异常）');
    }

    var out = u8.slice();
    var odv = new DataView(out.buffer, out.byteOffset, out.byteLength);
    var changed = false;
    var ftyp = null;
    var styp = null;
    for (var i = 0; i < boxes.length; i++) {
      if (boxes[i].type === 'ftyp' && !ftyp) ftyp = boxes[i];
      if (boxes[i].type === 'styp' && !styp) styp = boxes[i];
    }

    function patchBrandBox(box, brandForCompat) {
      var payload = box.start + box.hdr;
      var payloadBytes = box.size - box.hdr;
      if (payloadBytes < 8) return;
      writeFourcc(out, payload, 'isom');
      odv.setUint32(payload + 4, 512);            // minor_version：ISO 基规范通用取值
      var slots = Math.floor((payloadBytes - 8) / 4);
      for (var s = 0; s < slots; s++) {
        writeFourcc(out, payload + 8 + s * 4, MP4_BRANDS[s] || brandForCompat);
      }
    }

    if (ftyp) {
      var before = out.slice(ftyp.start + ftyp.hdr, ftyp.start + ftyp.size);
      patchBrandBox(ftyp, 'mp42');
      var after = out.subarray(ftyp.start + ftyp.hdr, ftyp.start + ftyp.size);
      changed = false;
      for (var k = 0; k < before.length; k++) if (before[k] !== after[k]) { changed = true; break; }
      // 文件里也可能带 styp（分片起点标记），一并改成通用品牌
      if (styp) patchBrandBox(styp, 'mp42');
    } else if (styp) {
      // 没有 ftyp 的纯分片流：补一个 24 字节标准 ftyp 头。
      // 只对分片 MP4（moof）这样做：它的偏移相对 moof 计算，整体前移不会破坏索引。
      if (!info.fragmented) return fail('缺少 ftyp 文件头，无法安全转换');
      var head = new Uint8Array(24);
      var hdv = new DataView(head.buffer);
      hdv.setUint32(0, 24);
      writeFourcc(head, 4, 'ftyp');
      writeFourcc(head, 8, 'isom');
      hdv.setUint32(12, 512);
      writeFourcc(head, 16, 'isom');
      writeFourcc(head, 20, 'mp42');
      var merged = new Uint8Array(head.length + out.length);
      merged.set(head, 0);
      merged.set(out, head.length);
      out = merged;
      patchBrandBox(styp, 'mp42');
      changed = true;
    } else {
      return fail('缺少 ftyp 文件头，无法安全转换');
    }

    return {
      ok: true,
      data: out,
      changed: changed,
      info: info,
    };
  }

  return {
    remux: remux,
    convert: remux,
    version: '1.0.0',
    _internal: { scanBoxes: scanBoxes, parseInfo: parseInfo },
  };
});
