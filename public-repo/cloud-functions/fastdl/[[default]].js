import { getStore } from '@edgeone/pages-blob';

const AUTH = 'change-me-fastdl-auth';
const STORE_NAME = 'bili-audio-cache';
// 允许读写的前缀：audio/ 为音频缓存，desktop/ 为电脑版安装包 / 版本清单 / 节点工具
const ALLOWED_PREFIXES = ['audio/', 'desktop/'];

function store() {
  return getStore({ name: STORE_NAME, consistency: 'strong' });
}

function allowedKey(key) {
  return typeof key === 'string' && key.length > 0 && !key.includes('..')
    && ALLOWED_PREFIXES.some((p) => key.startsWith(p));
}

function guessContentType(key, requested) {
  const ct = String(requested || '').trim();
  if (ct) return ct;
  if (key.startsWith('desktop/')) {
    if (/\.json$/i.test(key)) return 'application/json; charset=utf-8';
    if (/\.zip$/i.test(key)) return 'application/zip';
    return 'application/octet-stream';
  }
  return 'audio/mpeg';
}

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: {
      'content-type': 'application/json; charset=utf-8',
      'access-control-allow-origin': '*',
      'cache-control': 'no-store',
    },
  });
}

async function handler(context) {
  const req = context.request;
  const url = new URL(req.url);
  if (req.method === 'OPTIONS') {
    return new Response(null, {
      status: 204,
      headers: {
        'access-control-allow-origin': '*',
        'access-control-allow-methods': 'GET,HEAD,POST,OPTIONS',
        'access-control-allow-headers': '*',
      },
    });
  }

  const pathNoSlash = url.pathname.replace(/\/+$/, '');
  const action = pathNoSlash.split('/').pop();
  if (action === 'ping') return json({ ok: true, blob: true });

  // 公开：电脑版最新版本清单（desktop/latest.json），页面与桌面端共用
  if (pathNoSlash.endsWith('/desktop/latest') && (req.method === 'GET' || req.method === 'HEAD')) {
    try {
      const raw = await store().get('desktop/latest.json', { consistency: 'strong' });
      if (!raw) return json({ error: 'not_found' }, 404);
      const obj = JSON.parse(raw);
      return new Response(JSON.stringify(obj), {
        status: 200,
        headers: {
          'content-type': 'application/json; charset=utf-8',
          'access-control-allow-origin': '*',
          // 允许边缘缓存 15 秒：发布新版本后半分钟内生效，又不至于每次回源
          'cache-control': 'public, max-age=15',
        },
      });
    } catch (e) {
      return json({ error: 'read_err', detail: String((e && e.message) || e) }, 502);
    }
  }

  if (action === 'file') {
    const key = url.searchParams.get('k') || '';
    if (!allowedKey(key)) return json({ error: 'bad_key' }, 400);
    const isDesktop = key.startsWith('desktop/');
    const nameParam = url.searchParams.get('n')
      || (key.split('/').pop() || (isDesktop ? 'download.bin' : 'audio.mp3'));
    try {
      // 生成预签名 GET 直链并 302 跳转：浏览器直接从 Blob CDN 下载，文件不经过函数响应体（避开 413 限制）
      const s = store();
      const cos = s.cosClient;
      const meta = await s.getMetadata(key, { consistency: 'strong' });
      if (!meta) return json({ error: 'not_found' }, 404);

      const credRaw = await cos.credentialManager.getCredential();
      const secretId = credRaw.tmpSecretId || credRaw.secretId;
      const secretKey = credRaw.tmpSecretKey || credRaw.secretKey;
      const sessionToken = credRaw.sessionToken;
      const domains = await cos.getDomains();
      await cos.getDomains(); // 确保 initFromCredential 已执行，cos.bucket / cos.region 就绪
      const src = url.searchParams.get('src') || 'cdn';
      const domain = src === 'cdn'
        ? (domains.cached || domains.uncached)
        : (src === 'nocache'
            ? domains.uncached
            : `https://${cos.bucket}.cos.${cos.region}.myqcloud.com`);

      const nowSec = Math.floor(Date.now() / 1000);
      const keyTime = `${nowSec};${nowSec + 1800}`;
      const enc = (t) => encodeURIComponent(t).replace(/[!'()*]/g, (c) => '%' + c.charCodeAt(0).toString(16).toUpperCase());
      const ascii = nameParam.replace(/[^\x20-\x7E]/g, '_').replace(/["\\]/g, '_') || 'download.bin';
      const disp = `attachment; filename="${ascii}"; filename*=UTF-8''${encodeURIComponent(nameParam)}`;
      const contentType = guessContentType(key, url.searchParams.get('ct'));
      const query = {
        'response-content-disposition': disp,
        'response-content-type': contentType,
      };
      const qSorted = Object.keys(query).sort().map((k) => `${enc(k)}=${enc(query[k])}`).join('&');
      const qKeys = Object.keys(query).sort().map((k) => enc(k)).join(';');
      const cosKey = cos.buildCosKey(STORE_NAME, key);
      const uriPath = '/' + cosKey.split('/').map((p) => decodeURIComponent(p)).join('/');
      const encPath = '/' + cosKey.split('/').map((p) => enc(decodeURIComponent(p))).join('/');
      const httpString = `get\n${uriPath}\n${qSorted}\n\n`;
      const te = new TextEncoder();
      const k1 = await crypto.subtle.importKey('raw', te.encode(secretKey), { name: 'HMAC', hash: 'SHA-1' }, false, ['sign']);
      const skBuf = await crypto.subtle.sign('HMAC', k1, te.encode(keyTime));
      const skHex = Array.from(new Uint8Array(skBuf)).map((b) => b.toString(16).padStart(2, '0')).join('');
      const k2 = await crypto.subtle.importKey('raw', te.encode(skHex), { name: 'HMAC', hash: 'SHA-1' }, false, ['sign']);
      const sha1Http = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-1', te.encode(httpString)))).map((b) => b.toString(16).padStart(2, '0')).join('');
      const stringToSign = `sha1\n${keyTime}\n${sha1Http}\n`;
      const sigBuf = await crypto.subtle.sign('HMAC', k2, te.encode(stringToSign));
      const sig = Array.from(new Uint8Array(sigBuf)).map((b) => b.toString(16).padStart(2, '0')).join('');
      const auth = `q-sign-algorithm=sha1&q-ak=${secretId}&q-sign-time=${keyTime}&q-key-time=${keyTime}&q-header-list=&q-url-param-list=${qKeys}&q-signature=${sig}`;

      const u = new URL(domain);
      u.pathname = encPath;
      for (const k of Object.keys(query)) u.searchParams.set(k, query[k]);
      for (const part of auth.split('&')) {
        const i = part.indexOf('=');
        u.searchParams.set(part.slice(0, i), part.slice(i + 1));
      }
      if (sessionToken) u.searchParams.set('x-cos-security-token', sessionToken);

      return new Response(null, {
        status: 302,
        headers: { location: u.toString(), 'cache-control': 'no-store', 'access-control-allow-origin': '*' },
      });
    } catch (e) {
      return json({ error: 'read_err', detail: String((e && e.message) || e) }, 502);
    }
  }

  if (req.headers.get('x-fd-auth') !== AUTH) return json({ error: 'unauthorized' }, 401);

  if (action === 'sign' && req.method === 'POST') {
    const body = await req.json().catch(() => ({}));
    const key = String(body.key || '').replace(/^\/+/, '');
    if (!allowedKey(key)) return json({ error: 'bad_key' }, 400);
    const out = await store().createUploadUrl(key, {
      expireSeconds: 3600,
      contentType: body.contentType || guessContentType(key, ''),
    });
    return json(out);
  }

  if (action === 'del' && req.method === 'POST') {
    const body = await req.json().catch(() => ({}));
    const keys = Array.isArray(body.keys) ? body.keys : [];
    const s = store();
    let n = 0;
    for (const k of keys.slice(0, 100)) {
      if (allowedKey(k)) {
        try { await s.delete(k); n++; } catch (_) { /* ignore */ }
      }
    }
    return json({ deleted: n });
  }

  return json({ error: 'not_found' }, 404);
}

export const onRequest = handler;
export const onRequestGet = handler;
export const onRequestPost = handler;
export const onRequestHead = handler;
export const onRequestOptions = handler;
export default handler;
