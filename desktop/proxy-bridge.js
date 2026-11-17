// 本地 SOCKS5 桥接 —— 让 Chromium 能用上「需要用户名/密码认证」的 SOCKS5 代理。
//
// ## 为什么需要
//
// Chromium/Electron **不支持 SOCKS5 的用户名密码认证**：它向代理只提供「无认证」
// 这一种方法（实测握手是 `05 01 00`），代理回 `05 ff` 拒绝，于是直接报
// ERR_SOCKS_CONNECTION_FAILED，app.on("login") 也不会触发（那个事件只对 HTTP 代理认证生效）。
//
// 号续导入的代理清一色是 `socks5h://user:pass@host:port`，所以「进后台发帖」一片空白。
//
// ## 做法
//
// 在 127.0.0.1 起一个**免认证**的 SOCKS5 服务端，Chromium 连它；
// 它再以带认证的方式连上游 SOCKS5，把字节双向转发。
// 同一个上游代理只起一个桥（按 host:port:user:pass 缓存），进程退出时统一关闭。

const net = require("net");

/** 上游 -> 本地端口 */
const BRIDGES = new Map();
/** 本地端口 -> 上游配置（便于排障与关闭） */
const BRIDGE_INFO = new Map();

const SOCKS_VER = 0x05;
const CMD_CONNECT = 0x01;
const ATYP_IPV4 = 0x01;
const ATYP_DOMAIN = 0x03;
const ATYP_IPV6 = 0x04;

function _key(up) {
  return `${up.host}:${up.port}:${up.username || ""}:${up.password || ""}`;
}

/**
 * 带残余缓冲的顺序读取器。
 *
 * 🔴 不能用「临时挂一个 data 监听器读满 n 字节再摘掉」的写法：
 *    SOCKS 服务端常把「方法选择 + 后续响应」放在同一个 TCP 段里，
 *    多出来的字节会被那次监听器吞掉，下一次 readExact 永远等不到数据（实测卡死）。
 *    这里在 socket 上常驻一个监听器，按块消费，残余留在内部缓冲里。
 */
function makeReader(sock) {
  let buf = Buffer.alloc(0);
  let waiter = null;          // { n, resolve, reject }
  let dead = null;

  const pump = () => {
    if (!waiter) return;
    if (dead) {
      const w = waiter; waiter = null;
      return w.reject(dead);
    }
    if (buf.length < waiter.n) return;
    const w = waiter; waiter = null;
    resolveWith(w, buf.subarray(0, w.n));
    buf = buf.subarray(w.n);
  };
  function resolveWith(w, v) { w.resolve(v); }

  const onData = (chunk) => {
    _dbg("reader +", chunk.length, "buf", buf.length + chunk.length);
    buf = Buffer.concat([buf, chunk]);
    pump();
  };
  const onError = (e) => { dead = e; pump(); };
  const onEnd = () => { dead = dead || new Error("连接提前关闭"); pump(); };
  sock.on("data", onData);
  sock.on("error", onError);
  sock.on("end", onEnd);

  function readExact(n) {
    return new Promise((resolve, reject) => {
      if (dead) return reject(dead);
      if (buf.length >= n) {
        const out = buf.subarray(0, n);
        buf = buf.subarray(n);
        return resolve(out);
      }
      waiter = { n, resolve, reject };
    });
  }

  /** 握手结束后调用：卸掉内部监听器，把已缓冲的残余字节还给 socket。 */
  readExact.takeLeftover = () => {
    sock.removeListener("data", onData);
    sock.removeListener("error", onError);
    sock.removeListener("end", onEnd);
    const rest = buf;
    buf = Buffer.alloc(0);
    if (rest.length) sock.unshift(rest);
    return rest.length;
  };
  return readExact;
}

function encodeAddr(atyp, addr, port) {
  const p = Buffer.alloc(2);
  p.writeUInt16BE(port, 0);
  if (atyp === ATYP_DOMAIN) {
    const raw = Buffer.from(addr, "utf8");
    return Buffer.concat([Buffer.from([ATYP_DOMAIN, raw.length]), raw, p]);
  }
  if (atyp === ATYP_IPV6) {
    const parts = addr.split(":");
    const b = Buffer.alloc(16);
    parts.forEach((seg, i) => b.writeUInt16BE(parseInt(seg, 16) || 0, i * 2));
    return Buffer.concat([Buffer.from([ATYP_IPV6]), b, p]);
  }
  return Buffer.concat([
    Buffer.from([ATYP_IPV4]),
    Buffer.from(addr.split(".").map((x) => parseInt(x, 10) & 0xff)),
    p,
  ]);
}

/** 连上游 SOCKS5 并完成「用户名密码认证 + CONNECT」。返回已连通的 socket。 */
async function connectUpstream(up, atyp, addr, port) {
  const sock = net.connect({ host: up.host, port: Number(up.port) });
  sock.setNoDelay(true);
  await new Promise((resolve, reject) => {
    sock.once("connect", resolve);
    sock.once("error", reject);
    sock.once("timeout", () => reject(new Error("上游代理连接超时")));
    sock.setTimeout(10000);
  });
  sock.setTimeout(0);
  const readExact = makeReader(sock);

  // 1. 只提供一个方法：用户名密码（0x02）
  sock.write(Buffer.from([SOCKS_VER, 0x01, 0x02]));
  const [ver, method] = await readExact(2);
  if (ver !== SOCKS_VER) throw new Error("上游不是 SOCKS5");
  if (method !== 0x02) throw new Error(`上游拒绝认证方式 (method=0x${method.toString(16)})`);

  // 2. 用户名密码子协商（RFC 1929）
  const user = Buffer.from(up.username || "", "utf8");
  const pass = Buffer.from(up.password || "", "utf8");
  if (user.length > 255 || pass.length > 255) throw new Error("代理凭证过长");
  sock.write(Buffer.concat([
    Buffer.from([0x01, user.length]), user, Buffer.from([pass.length]), pass,
  ]));
  const authReply = await readExact(2);
  if (authReply[1] !== 0x00) throw new Error("代理认证失败（用户名或密码不对）");

  // 3. CONNECT
  sock.write(Buffer.concat([Buffer.from([SOCKS_VER, CMD_CONNECT, 0x00]),
    encodeAddr(atyp, addr, port)]));
  const head = await readExact(4);
  if (head[1] !== 0x00) throw new Error(`上游 CONNECT 失败 code=${head[1]}`);
  // 吃掉 BND.ADDR/BND.PORT
  const replyAtyp = head[3];
  if (replyAtyp === ATYP_IPV4) await readExact(6);
  else if (replyAtyp === ATYP_IPV6) await readExact(18);
  else {
    const l = await readExact(1);
    await readExact(l[0] + 2);
  }
  // 常驻的 data 监听器会把后续 TLS 字节也吞进内部缓冲，卸掉它并交出残余。
  return { sock, leftover: readExact.takeLeftover() };
}

function refuse(client, code) {
  try {
    client.write(Buffer.from([SOCKS_VER, code, 0x00, ATYP_IPV4, 0, 0, 0, 0, 0, 0]));
  } catch (_) { /* ignore */ }
  try { client.destroy(); } catch (_) { /* ignore */ }
}

function _dbg(...a) {
  if (process.env.PROXY_BRIDGE_DEBUG) console.log("[bridge]", ...a);
}

function handleClient(client, up) {
  client.setNoDelay(true);
  _dbg("client in");
  const readExact = makeReader(client);
  (async () => {
    // 客户端打招呼：只接受「无认证」，这正是 Chromium 请求的方式
    const [ver, n] = await readExact(2);
    if (ver !== SOCKS_VER) return refuse(client, 0x01);
    await readExact(n);
    client.write(Buffer.from([SOCKS_VER, 0x00]));

    const head = await readExact(4);
    if (head[1] !== CMD_CONNECT) return refuse(client, 0x07);
    const atyp = head[3];
    let addr;
    if (atyp === ATYP_IPV4) {
      addr = Array.from(await readExact(4)).join(".");
    } else if (atyp === ATYP_DOMAIN) {
      const l = await readExact(1);
      addr = (await readExact(l[0])).toString("utf8");
    } else if (atyp === ATYP_IPV6) {
      const b = await readExact(16);
      const seg = [];
      for (let i = 0; i < 16; i += 2) seg.push(b.readUInt16BE(i).toString(16));
      addr = seg.join(":");
    } else {
      return refuse(client, 0x08);
    }
    const port = (await readExact(2)).readUInt16BE(0);
    readExact.takeLeftover();   // 卸掉客户端侧的握手监听器, 残余交回 socket

    const { sock: upstream, leftover } = await connectUpstream(up, atyp, addr, port);
    client.write(Buffer.from([SOCKS_VER, 0x00, 0x00, ATYP_IPV4, 0, 0, 0, 0, 0, 0]));
    _dbg("connected", addr, port, "upstream leftover", leftover);
    upstream.pipe(client);
    client.pipe(upstream);
    upstream.resume();  // 让已 unshift 的残余字节流动起来
    const bye = () => { try { upstream.destroy(); } catch (_) {} };
    client.on("error", bye);
    upstream.on("error", bye);
    client.on("close", bye);
  })().catch((e) => {
    _dbg("handle error:", e && e.message);
    refuse(client, 0x01);
  });
}

/**
 * 确保这个上游代理有本地桥，返回本地端口。
 * @param {{host:string,port:string|number,username?:string,password?:string}} up
 * @returns {Promise<number>}
 */
function ensureBridge(up) {
  const key = _key(up);
  const hit = BRIDGES.get(key);
  if (hit) return hit.ready;

  const srv = net.createServer((c) => { handleClient(c, up); });
  const ready = new Promise((resolve, reject) => {
    srv.once("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const port = srv.address().port;
      BRIDGE_INFO.set(port, up);
      resolve(port);
    });
  });
  srv.unref(); // 不阻止 Electron 退出
  BRIDGES.set(key, { server: srv, ready });
  return ready;
}

/** 关闭所有桥（进程退出时调用）。 */
function closeAll() {
  for (const { server } of BRIDGES.values()) {
    try { server.close(); } catch (_) { /* ignore */ }
  }
  BRIDGES.clear();
  BRIDGE_INFO.clear();
}

module.exports = { ensureBridge, closeAll };
