/**
 * Pages Functions（Edge Functions 运行时）：/api/* 反向代理
 * ---------------------------------------------------------------------------
 * 作用：
 *   把 https://web.example.com/api/... 原样转发到后端
 *   https://api.example.com/api/...，并把后端的响应（状态码 / 响应头 /
 *   响应体，含 302 跳转与 Range 分片下载）直接交还给客户端。
 *
 * 这样两个地址都能直接调用同一个后端：
 *   - https://api.example.com/api/...（后端原始域名，跨域，CORS 由后端返回 *）
 *   - https://web.example.com/api/... （同源，走本函数转发，避开跨域/被墙/被拦）
 *
 * 约定：
 *   - 文件路径 functions/api/[[default]].js → 匹配 /api、/api/x、/api/a/b/c 任意层级
 *   - 只在 /api 下生效，静态资源（/、/unlock/、/node/…）完全不经过本函数
 *   - 请求体上限受边缘函数限制（1MB），音频下载走 302 跳转不经过函数转发
 *   - 后端地址可通过环境变量 API_UPSTREAM 覆盖（未配置时用默认值）
 */

const DEFAULT_UPSTREAM = 'https://api.example.com';

// 需要透传给后端的请求头（其余如 host / connection / content-length 由运行时自己处理）
const PASS_REQUEST_HEADERS = [
  'accept',
  'accept-language',
  'authorization',
  'cache-control',
  'content-type',
  'cookie',
  'if-modified-since',
  'if-none-match',
  'origin',
  'range',
  'referer',
  'user-agent',
  'x-requested-with',
  // 旧版解锁页（/unlock/backend/）与后端约定的自定义头
  'x-unlock-ext',
  'x-unlock-mime',
  'x-unlock-backend',
];

// 这些 Content-Type 按文本转发（其余一律按二进制 ArrayBuffer 转发，保真）
const TEXTUAL_CONTENT_TYPE = /^(?:text\/|application\/(?:json|xml|x-www-form-urlencoded|javascript|ecmascript|graphql))/i;

function jsonError(status, code, message) {
  return new Response(JSON.stringify({ detail: message, error: code, via: 'web.example.com' }), {
    status,
    headers: {
      'content-type': 'application/json; charset=utf-8',
      'access-control-allow-origin': '*',
      'cache-control': 'no-store',
    },
  });
}

function resolveUpstream(env) {
  let base = DEFAULT_UPSTREAM;
  try {
    if (env && typeof env.API_UPSTREAM === 'string' && /^https?:\/\//i.test(env.API_UPSTREAM.trim())) {
      base = env.API_UPSTREAM.trim();
    }
  } catch (_) { /* 读不到 env 时用默认值 */ }
  return base.replace(/\/+$/, '');
}

export default async function onRequest(context) {
  const request = context.request;
  const url = new URL(request.url);
  const method = (request.method || 'GET').toUpperCase();

  // 只代理 /api 前缀（理论上路由已保证，这里再兜一层，避免误伤静态资源）
  if (url.pathname !== '/api' && !url.pathname.startsWith('/api/')) {
    return jsonError(404, 'not_found', '仅代理 /api/* 请求');
  }

  const target = resolveUpstream(context.env) + url.pathname + url.search;

  // CORS 预检：同源页面不需要预检；跨域页面（如 pages.example.com）直接在这里应答，
  // 不再转发给后端（后端的 OPTIONS 返回 405，浏览器要求预检必须 2xx）。
  if (method === 'OPTIONS') {
    const origin = request.headers.get('origin') || '*';
    const allowHeaders =
      request.headers.get('access-control-request-headers') ||
      'Content-Type, Authorization, Range, X-Requested-With, X-Unlock-Ext, X-Unlock-Mime, X-Unlock-Backend';
    return new Response(null, {
      status: 204,
      headers: {
        'access-control-allow-origin': origin,
        'access-control-allow-methods': 'GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS',
        'access-control-allow-headers': allowHeaders,
        'access-control-expose-headers': 'Content-Disposition, X-Unlock-Ext, X-Unlock-Mime, X-Unlock-Backend',
        'access-control-max-age': '86400',
        vary: 'Origin',
      },
    });
  }

  const headers = {};
  for (const name of PASS_REQUEST_HEADERS) {
    const value = request.headers.get(name);
    if (value) headers[name] = value;
  }
  // 让后端返回未压缩内容：函数只做透传，不参与 gzip 解压，避免压缩头与体不一致
  headers['accept-encoding'] = 'identity';
  // 告诉后端真实访问域名，方便后端日志 / 拼接回调地址
  headers['x-forwarded-host'] = url.host;
  headers['x-forwarded-proto'] = url.protocol.replace(':', '');
  headers['x-billinode-via'] = 'web.example.com';

  const init = { method, headers, redirect: 'manual' };

  if (method !== 'GET' && method !== 'HEAD') {
    try {
      const contentType = request.headers.get('content-type') || '';
      init.body = TEXTUAL_CONTENT_TYPE.test(contentType)
        ? await request.text()
        : await request.arrayBuffer();
    } catch (err) {
      return jsonError(400, 'read_body_failed', '读取请求体失败：' + String((err && err.message) || err));
    }
  }

  // 给后端留足读取时间（下载接口/批量任务查询可能稍慢）；不支持 eo 扩展的运行时会自动退回基础参数
  const initWithTimeout = Object.assign({}, init, {
    eo: {
      timeoutSetting: {
        connectTimeout: 8000,
        readTimeout: 120000,
        writeTimeout: 30000,
      },
    },
  });

  let upstream;
  try {
    upstream = await fetch(target, initWithTimeout);
  } catch (err1) {
    const message1 = String((err1 && err1.message) || err1);
    // 仅当运行时不认 eo 扩展参数（本地参数校验失败，请求尚未发出）时，退回基础 init 重试一次；
    // 网络类错误（net_exception_*）不重试，避免 POST 类请求被重复执行。
    if (/invalid|illegal|typeerror|unexpected|unknown.*(option|field|param)/i.test(message1)) {
      try {
        upstream = await fetch(target, init);
      } catch (err2) {
        return jsonError(502, 'upstream_unreachable', '后端暂时不可达：' + String((err2 && err2.message) || err2));
      }
    } else {
      return jsonError(502, 'upstream_unreachable', '后端暂时不可达：' + message1);
    }
  }

  // 直接返回后端响应：状态码、响应头（含 CORS / Content-Disposition / X-Unlock-*）、响应体都原样透传
  return upstream;
}
