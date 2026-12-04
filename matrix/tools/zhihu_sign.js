/**
 * 知乎 x-zse-96 签名器 —— 用官方 bundle 在本地 Node 里算，不开浏览器。
 *
 * 背景（2026-11-12 实证，几条都推翻了旧认知）：
 *  1. 线上 `encrypt` 是**带随机 IV 的加密**：同一实例连调三次，"hello" 得到
 *     三个不同结果。所以服务端是**解密验证**，不是重算比对 —— 这也意味着
 *     任何"确定性重实现"（含上游 Kotlin 的 ZseSigner）都与线上不等价。
 *  2. 页面里存在**两个** encrypt：`1514.ZP` 与 `93823.nT().encrypt`，
 *     version 分别为 2.x / 3.0，对同一输入结果不同。网页端用的是后者。
 *  3. 签名原文 = `[zse93, path, dc0, body(≤4096), xZst81].filter(Boolean)`
 *     用 `+` 连接（模块 88545）；哈希是**标准 md5**（模块 10261，已验证
 *     与 hashlib 完全一致）。
 *
 * 为什么不自己实现算法：随机 IV 的具体构造埋在 VM 字节码里，而官方 bundle
 * 一更新就得重跟。直接调用官方实现，改版时只要重新下载 bundle 即可。
 *
 * 用法：
 *   node tools/zhihu_sign.js '<path?query>' '<dc0>' [body]
 * 输出：单行 `2.0_xxx`（失败时非零退出并打印原因）
 */
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const BUNDLE = path.join(__dirname, '..', 'vendor', 'zhihu_bundle.js');

// ---------- 最小浏览器环境 ----------
global.self = global;
global.window = global;
global.navigator = { userAgent: 'Mozilla/5.0', language: 'zh-CN' };
global.location = {
  href: 'https://www.zhihu.com/', protocol: 'https:',
  host: 'www.zhihu.com', hostname: 'www.zhihu.com',
};
global.document = {
  cookie: '',
  getElementById: () => null,
  querySelector: () => null,
  createElement: () => ({ style: {}, setAttribute() {}, appendChild() {} }),
  head: { appendChild() {} },
  body: { appendChild() {} },
};

for (const name of ['webpackChunkheifetz', 'webpackChunkamadeus_rn']) {
  if (!global[name]) {
    global[name] = {
      push(data) {
        (global.__PUSHED__ = global.__PUSHED__ || []).push(data);
      },
    };
  }
}

eval(fs.readFileSync(BUNDLE, 'utf8'));

const modules = {};
for (const chunk of global.__PUSHED__ || []) {
  if (Array.isArray(chunk) && chunk[1] && typeof chunk[1] === 'object') {
    Object.assign(modules, chunk[1]);
  }
}

const cache = {};
function req(id) {
  if (cache[id]) return cache[id].exports;
  const mod = (cache[id] = { exports: {} });
  const fn = modules[id] || ((m, e) => { e._ = (v) => typeof v; e.default = {}; });
  fn(mod, mod.exports, req);
  return mod.exports;
}
req.r = (e) => Object.defineProperty(e, '__esModule', { value: true });
req.d = (e, d) => {
  for (const k in d) Object.defineProperty(e, k, { enumerable: true, get: d[k] });
};
req.n = (m) => {
  const g = m && m.__esModule ? () => m.default : () => m;
  req.d(g, { a: g });
  return g;
};
req.o = (o, p) => Object.prototype.hasOwnProperty.call(o, p);

// ---------- 签名 ----------
const HASH_MODULE = '10261';
const ENC_MODULE = '93823';
const ZSE93 = '101_3_3.0';
const BODY_LIMIT = 4096;

const md5 = (s) => crypto.createHash('md5').update(s, 'utf8').digest('hex');

function main() {
  const [p, dc0, body, zst81] = process.argv.slice(2);
  if (!p || !dc0) {
    console.error('用法: node zhihu_sign.js <path?query> <dc0> [body] [x-zst-81]');
    process.exit(2);
  }

  const hashMod = req(HASH_MODULE);
  const H = typeof hashMod === 'function' ? hashMod : hashMod.default;
  const encMod = req(ENC_MODULE).nT();

  // 与线上一致的原文：[zse93, path, dc0, body(≤4096), xZst81]，空值被 filter 掉
  const parts = [ZSE93, p, dc0];
  if (body && Buffer.byteLength(body, 'utf8') <= BODY_LIMIT) parts.push(body);
  if (zst81) parts.push(zst81);
  const source = parts.filter(Boolean).join('+');

  const sig = '2.0_' + encMod.encrypt(H(source));
  process.stdout.write(sig);
}

main();
