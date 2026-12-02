const TOKEN = "__CSRF_TOKEN__";
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmt = n => (n === null || n === undefined || n === "") ? "—" : Number(n).toLocaleString("zh-CN");

function toast(msg, kind="") {
  const d = document.createElement("div");
  d.className = kind; d.textContent = msg;
  $("#toast").appendChild(d);
  setTimeout(() => d.remove(), 3600);
}

async function api(path, opts={}) {
  const o = Object.assign({headers:{}}, opts);
  o.headers["X-QQ-Token"] = TOKEN;
  if (o.body) { o.headers["Content-Type"] = "application/json"; o.body = JSON.stringify(o.body); }
  const r = await fetch(path, o);
  const j = await r.json().catch(() => ({ok:false, error:"响应不是 JSON"}));
  if (!r.ok || j.ok === false) throw new Error(j.error || j.message || ("HTTP " + r.status));
  return j.data !== undefined ? j.data : j;
}

/* ---------- 概览 ---------- */
function card(k, v, m, color) {
  return `<div class="card"><div class="k">${k}</div>
    <div class="v" ${color?`style="color:${color}"`:""}>${v}</div>
    <div class="m">${m||""}</div></div>`;
}

async function loadOverview() {
  const d = await api("/api/overview");
  $("#root").textContent = "数据目录：" + (window.__ROOT__ || "");
  const rateColor = d.today.rate >= 60 ? "var(--ok)" : d.today.rate >= 30 ? "var(--warn)" : "var(--bad)";
  $("#cards").innerHTML = [
    card("今日发帖", fmt(d.today.ok), "已入库 · 截至 " + (d.generated_at||"").slice(11), "var(--acc)"),
    card("今日存活率", d.today.total ? d.today.rate + "%" : "—", `${d.today.alive} / ${d.today.total} 还在`, rateColor),
    card("投放池", fmt(d.pool.publishable), `已加入 ${d.pool.joined} · 排除 ${d.pool.sync_excluded}`, ""),
    card("黑名单", fmt(d.blocklist.total), `今日新增 ${d.blocklist.today}`, d.blocklist.today > 0 ? "var(--warn)" : ""),
    card("可发版块", fmt(d.targets.ok), `已退役 ${d.targets.retired}`, ""),
    card("语料", fmt(d.corpus.feeds), `资源线索 ${fmt(d.corpus.links)}`, ""),
  ].join("");
}

async function loadRounds() {
  const rs = await api("/api/rounds?n=8");
  const today = new Date().toLocaleDateString("sv-SE");   // YYYY-MM-DD（本地时区）
  const n = rs.filter(r => r.date === today).length;
  $("#roundsTip").textContent = n ? `今日已跑 ${n} 轮` : "";
  if (!rs.length) { $("#rounds").innerHTML = '<div class="empty">还没有运行记录</div>'; return; }
  const rows = rs.map(r => {
    const acc = Object.entries(r.by_account||{}).map(([k,v]) => `<span class="badge b-dim">${esc(k)} ${v}</span>`).join(" ");
    return `<tr>
      <td class="mono">${esc((r.started_at||"").slice(5))}</td>
      <td class="num" style="color:${r.ok>0?'var(--ok)':'var(--dim2)'};font-weight:600">${r.ok}</td>
      <td class="num" style="color:${r.rate_limited?'var(--warn)':'var(--dim2)'}">${r.rate_limited}</td>
      <td class="num" style="color:${r.blocked?'var(--bad)':'var(--dim2)'}">${r.blocked}</td>
      <td class="num" style="color:${r.not_joined?'var(--warn)':'var(--dim2)'}">${r.not_joined}</td>
      <td class="num" style="color:var(--dim2)">${r.retired||0}</td>
      <td>${acc||'<span style="color:var(--dim2)">—</span>'}</td>
    </tr>`;
  }).join("");
  $("#rounds").innerHTML = `<table><thead><tr>
      <th>时间</th><th class="num">成功</th><th class="num">限流</th>
      <th class="num">拉黑</th><th class="num">未入群</th><th class="num">退役</th><th>按号</th>
    </tr></thead><tbody>${rows}</tbody></table>`;
}

async function loadAccounts() {
  const d = await api("/api/accounts");
  if (!d.accounts.length) {
    $("#accts").innerHTML = '<div class="empty">还没有发帖号。<br>'
      + '点右上角的「+ 扫码登录新号」，用要发帖的 QQ 扫码即可（约 30 秒）。</div>';
    return;
  }
  $("#accts").innerHTML = d.accounts.map(a => {
    let badge = '<span class="badge b-ok">可用</span>';
    if (!a.enabled) badge = '<span class="badge b-dim">已停用</span>';
    else if (!a.token_ok) badge = '<span class="badge b-bad">token 取不到</span>';
    else if (a.cooling) badge = `<span class="badge b-warn">冷却 ${Math.ceil(a.cooldown_left/60)} 分钟</span>`;
    const cur = a.label === d.current ? '<span class="badge b-acc">当前</span>' : "";
    const fix = (a.enabled && a.token_ok)
      ? `<button class="sm" data-join="${esc(a.label)}">补入群</button>` : "";
    return `<div class="acct">
      <span class="nm">${esc(a.label)}</span>
      <span class="fp mono">${a.fingerprint ? esc(a.fingerprint) : "—"}</span>
      <span class="rt">${cur}${badge}</span>${fix}
    </div>`;
  }).join("") + `<div style="margin-top:10px;color:var(--dim2);font-size:11.5px">
      ${d.usable} 个可用 / 共 ${d.total} 个${d.phantom.length?` · 幽灵号：${esc(d.phantom.join("、"))}`:""}
    </div>`;
}

/* ---------- 扫码登录新号 ---------- */
let loginTimer = null;

function loginRender(d) {
  // 二维码只在「还有效」时显示：扫完/取消/过期后服务端会把 qr 清空，
  // 这里必须跟着把图撤掉 —— 否则页面上留着一张已经作废的码，人还会去扫。
  if (d.qr) {
    $("#loginBody").classList.remove("hide");
    $("#loginQr").src = d.qr;
  } else {
    $("#loginBody").classList.add("hide");
    $("#loginQr").removeAttribute("src");
  }
  if (d.uri) { $("#loginUri").href = d.uri; }
  $("#loginStep").textContent = d.step || (d.phase === "success" ? "已完成" : "");
  const st = $("#loginState");
  if (d.phase === "success") { st.className = "lstate ok"; st.textContent = "✅ " + d.message; }
  else if (d.phase === "error") { st.className = "lstate bad"; st.textContent = "✗ " + d.message; }
  else if (d.phase === "cancelled") { st.className = "lstate"; st.textContent = d.message; }
  else { st.className = "lstate"; st.textContent = d.running ? "二维码有效期约 10 分钟，扫完这里会自己跳。" : ""; }
  if (d.running) { $("#loginSetup").classList.add("hide"); }
}

function loginPoll() {
  clearInterval(loginTimer);
  loginTimer = setInterval(async () => {
    try {
      const d = await api("/api/account/login");
      loginRender(d);
      if (!d.running) {
        clearInterval(loginTimer); loginTimer = null;
        if (d.phase === "success") {
          toast("新号已加入轮换池", "good");
          loadAccounts(); loadOverview(); joinAccounts();
        }
      }
    } catch (e) {
      clearInterval(loginTimer); loginTimer = null;
      $("#loginState").className = "lstate bad";
      $("#loginState").textContent = e.message;
    }
  }, 1500);
}

/* ---------- 群引流：事件 ---------- */
$("#grpSave").onclick = grpSave;
$("#planSave").onclick = planSave;
$("#planReload").onclick = () => {
  loadPlan().then(() => planSay("已重新读取计划任务", "ok")).catch(e => planSay(e.message, "bad"));
};
$("#grpClear").onclick = grpClear;
$("#grpDrop").onclick = () => $("#grpFile").click();
$("#grpFile").onchange = e => grpUpload(e.target.files && e.target.files[0]);
["dragenter", "dragover"].forEach(ev => $("#grpDrop").addEventListener(ev, e => {
  e.preventDefault(); e.stopPropagation(); $("#grpDrop").classList.add("on");
}));
["dragleave", "drop"].forEach(ev => $("#grpDrop").addEventListener(ev, e => {
  e.preventDefault(); e.stopPropagation();
  if (ev === "dragleave" && e.relatedTarget && $("#grpDrop").contains(e.relatedTarget)) return;
  $("#grpDrop").classList.remove("on");
}));
$("#grpDrop").addEventListener("drop", e => {
  const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
  if (f) grpUpload(f);
});

/* ---------- 补入频道 ---------- */
// 发帖的第三个前提：号得在目标频道里。这里按**投放池**给它补齐。
let joinTimer = null, joinNext = 0, joinSeq = -1, joinBuf = "";

function joinSay(msg, kind) {
  const el = $("#joinMsg");
  el.textContent = msg || "";
  el.style.color = kind === "bad" ? "var(--bad)" : kind === "ok" ? "var(--ok)" : "var(--dim2)";
}

async function joinAccounts() {
  const sel = $("#joinAcct");
  const keep = sel.value;
  try {
    const d = await api("/api/accounts");
    const opts = d.accounts.map(a => {
      const usable = a.enabled && a.token_ok;
      const why = !a.enabled ? "（已停用）" : !a.token_ok ? "（token 取不到）" : "";
      return `<option value="${esc(a.label)}"${usable ? "" : " disabled"}>${esc(a.label)}${why}</option>`;
    });
    sel.innerHTML = opts.length ? opts.join("") : '<option value="">（号池是空的）</option>';
    if (keep && [...sel.options].some(o => o.value === keep)) sel.value = keep;
  } catch (e) { /* 号池读不到不影响页面其它部分 */ }
}

function joinRender(d) {
  const c = d.counters || {};
  const total = c.total || 0, done = c.done || 0;
  const pct = total ? Math.min(100, Math.round(done / total * 100)) : 0;
  const bar = $("#joinBar");
  bar.firstElementChild.style.width = pct + "%";
  bar.className = "jbar" + (c.failed ? " bad" : (!d.running && total && done >= total ? " done" : ""));
  $("#joinPct").textContent = done + "/" + (total || "—");

  const b = $("#joinBadge");
  if (d.running) { b.className = "badge b-acc"; b.textContent = d.stopping ? "停止中…" : "补入中 · " + d.label; }
  else if (c.failed) { b.className = "badge b-bad"; b.textContent = "已中断"; }
  else if (total && done >= total) { b.className = "badge b-ok"; b.textContent = "完成 · 成功 " + c.ok; }
  else if (d.finished_at) { b.className = "badge b-dim"; b.textContent = "结束 · 成功 " + c.ok; }
  else { b.className = "badge b-dim"; b.textContent = "未开始"; }

  $("#joinStartBtn").disabled = !!d.running;
  $("#joinPlanBtn").disabled = !!d.running;
  $("#joinStopBtn").disabled = !d.running;
  if (d.error) joinSay(d.error, "bad");
}

async function joinTick() {
  const first = joinSeq < 0;
  let d = await api("/api/join?since=" + (first ? -1 : joinNext));
  if (d.seq !== joinSeq) {
    // 换了一轮（或首次）：必须重取全量，否则会把上一轮的偏移拼到这一轮上
    joinSeq = d.seq;
    if (!first) d = await api("/api/join?since=-1");
    joinBuf = (d.lines || []).join("\n");
  } else if (d.lines && d.lines.length) {
    joinBuf += (joinBuf ? "\n" : "") + d.lines.join("\n");
  }
  joinNext = d.next;
  const box = $("#joinLog");
  box.textContent = joinBuf || "（暂无输出）";
  box.scrollTop = box.scrollHeight;
  joinRender(d);
  if (!d.running && joinTimer) { clearInterval(joinTimer); joinTimer = null; }
  return d;
}

function joinStartPoll() {
  if (joinTimer) return;
  joinTimer = setInterval(() => { joinTick().catch(e => joinSay(e.message, "bad")); }, 1000);
}

async function joinPlanRun() {
  const label = $("#joinAcct").value;
  if (!label) { joinSay("号池里还没有可用的号", "bad"); return; }
  const btn = $("#joinPlanBtn");
  btn.disabled = true;
  joinSay("正在问 QQ：这个号现在在哪些频道里…");
  try {
    const d = await api("/api/join/plan", {method: "POST", body: {label}});
    const gap = Math.max(5, Math.min(120, parseInt($("#joinGap").value || "25", 10) || 25));
    let msg = `投放池 ${d.pool} · 已覆盖 ${d.joined} · 缺口 ${d.todo}`;
    if (d.todo) msg += `　预计约 ${Math.round(d.todo * gap / 60)} 分钟`;
    if (d.extra) msg += `　（另有 ${d.extra} 个在池外，不补）`;
    joinSay(msg, d.todo ? "" : "ok");
    joinBuf = `「${d.label}」覆盖投放池 ${d.joined}/${d.pool}，缺口 ${d.todo} 个。`
      + (d.sample.length ? "\n先补这些：\n" + d.sample.map(s => "  · " + s).join("\n") : "")
      + (d.todo ? "\n点「开始补」动手（满员频道会自动跳过）。" : "\n✅ 已经全覆盖，不用补。");
    $("#joinLog").textContent = joinBuf;
  } catch (e) {
    joinSay(e.message, "bad");
  } finally {
    btn.disabled = false;
  }
}

async function joinStart() {
  const label = $("#joinAcct").value;
  if (!label) { joinSay("先选一个发帖号", "bad"); return; }
  const gap = Math.max(5, Math.min(120, parseInt($("#joinGap").value || "25", 10) || 25));
  const limit = parseInt($("#joinLimit").value || "0", 10) || 0;
  const planTxt = ($("#joinMsg").textContent || "（还没查缺口，开始后会先算一遍）");
  if (!confirm(`给「${label}」补齐频道？\n\n${planTxt}\n\n间隔 ${gap} 秒一个，中途可以点「停止」。\n`
    + `这个动作会真的把这个号加进那些频道。`)) return;
  try {
    await api("/api/join/start", {method: "POST", body: {label, gap, limit}});
    joinSeq = -1; joinBuf = ""; joinNext = 0;
    $("#joinLog").textContent = "已开始，正在问 QQ…";
    joinSay("已开始…", "ok");
    joinStartPoll();
  } catch (e) {
    joinSay(e.message, "bad"); toast(e.message, "bad");
  }
}

$("#joinPlanBtn").onclick = joinPlanRun;
$("#joinStartBtn").onclick = joinStart;
$("#joinStopBtn").onclick = async () => {
  try { await api("/api/join/cancel", {method: "POST", body: {}}); joinSay("已请求停止…"); }
  catch (e) { joinSay(e.message, "bad"); }
};

// 「发帖号」卡片里每个号后面挂一个「补入群」——点它就切到这个面板并查缺口
$("#accts").addEventListener("click", e => {
  const b = e.target.closest("[data-join]");
  if (!b) return;
  const label = b.getAttribute("data-join");
  const sel = $("#joinAcct");
  if (![...sel.options].some(o => o.value === label)) {
    joinSay("这个号补不了（token 取不到或已停用）", "bad");
    return;
  }
  sel.value = label;
  $("#joinPanel").scrollIntoView({behavior: "smooth", block: "center"});
  joinPlanRun();
});

$("#addAcct").onclick = async () => {
  $("#loginMask").classList.remove("hide");
  $("#loginSetup").classList.remove("hide");
  $("#loginBody").classList.add("hide");
  $("#loginQr").removeAttribute("src");
  $("#loginStep").textContent = "";
  $("#loginState").className = "lstate";
  $("#loginState").textContent = "";
  $("#loginGo").disabled = false;
  try {
    const d = await api("/api/account/login");
    if (!$("#loginLabel").value) $("#loginLabel").value = d.suggest || "";
    loginRender(d);                                        // 上次的结果也照实显示
    if (d.running) loginPoll();                            // 没结束就接着看
  } catch (e) { /* 打不开接口就只留空弹层 */ }
};

$("#loginGo").onclick = async () => {
  const label = ($("#loginLabel").value || "").trim();
  if (!label) { toast("先给这个号起个名字，比如「四号」", "bad"); return; }
  $("#loginGo").disabled = true;
  try {
    await api("/api/account/login", {method:"POST", body:{label}});
    toast("二维码生成中…", "good");
    $("#loginSetup").classList.add("hide");
    $("#loginBody").classList.remove("hide");
    loginPoll();
  } catch (e) {
    toast(e.message, "bad");
    $("#loginGo").disabled = false;
  }
};

$("#loginCancel").onclick = async () => {
  try { await api("/api/account/login/cancel", {method:"POST", body:{}}); toast("已取消", "good"); }
  catch (e) { toast(e.message, "bad"); }
  await refresh();
};

$("#loginClose").onclick = () => {
  $("#loginMask").classList.add("hide");
  clearInterval(loginTimer); loginTimer = null;
};

async function refresh() {
  try {
    const d = await api("/api/account/login");
    loginRender(d);
    if (!d.running) { clearInterval(loginTimer); loginTimer = null; }
  } catch (e) { /* 忽略 */ }
}

/* ---------- 跑一轮 ---------- */
let dryRun = true, runSince = 0, runTimer = null;

$$("#mode button").forEach(b => b.onclick = () => {
  $$("#mode button").forEach(x => x.classList.remove("on"));
  b.classList.add("on"); dryRun = b.dataset.dry === "1";
});

$("#runBtn").onclick = async () => {
  if (!dryRun && !confirm("真跑会向外部频道真实发帖（每条约 30 秒间隔），确定？")) return;
  try {
    $("#runBtn").disabled = true;
    $("#runLog").textContent = "";
    runSince = 0;
    await api("/api/run", {method:"POST", body:{
      dry_run: dryRun,
      targets: parseInt($("#targets").value || "0", 10),
      stages: $("#stages").value,
    }});
    startRunPoll();
  } catch (e) {
    toast(e.message, "bad");
    $("#runBtn").disabled = false;
  }
};

function startRunPoll() {
  clearInterval(runTimer);
  runTimer = setInterval(async () => {
    try {
      const s = await api("/api/run/status?since=" + runSince);
      runSince = s.next;
      if (s.lines.length) appendRun(s.lines);
      const el = $("#runState");
      if (s.running) {
        el.innerHTML = `<span class="spin"></span> 运行中 ${s.elapsed}s`;
        $("#runBtn").disabled = true;
      } else {
        el.textContent = s.error ? "已结束（有异常）" : "已完成";
        $("#runBtn").disabled = false;
        clearInterval(runTimer);
        const box = $("#runLog");
        box.scrollTop = box.scrollHeight;
        if (s.error) toast(s.error, "bad");
        else if (s.seq) toast("这一轮跑完了", "good");
        loadOverview(); loadRounds(); loadPool(); loadBlocklist(); loadTargets();
      }
    } catch (e) { clearInterval(runTimer); $("#runBtn").disabled = false; }
  }, 1200);
}

function appendRun(lines) {
  const box = $("#runLog");
  const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 40;
  const frag = document.createDocumentFragment();
  for (const ln of lines) {
    const s = document.createElement("span");
    s.textContent = ln + "\n";
    if (ln.includes("✅")) s.className = "l-ok";
    else if (ln.startsWith("⛔") || ln.includes("❌") || ln.includes("⛔")) s.className = "l-bad";
    else if (ln.includes("⚠️") || ln.includes("🔁") || ln.includes("🔑")) s.className = "l-warn";
    else if (ln.startsWith("=== [")) s.className = "l-acc";
    else if (ln.includes("→") || ln.includes("云端")) s.className = "l-dim";
    frag.appendChild(s);
  }
  box.appendChild(frag);
  if (stick) box.scrollTop = box.scrollHeight;
}

async function checkRunning() {
  try {
    const s = await api("/api/run/status?since=999999999");
    if (s.running) { runSince = 0; $("#runLog").textContent = ""; startRunPoll(); }
  } catch (e) {}
}

/* ---------- 投放池 ---------- */
let poolRows = [];

async function loadPool() {
  const d = await api("/api/pool");
  poolRows = d.rows;
  $("#poolTip").textContent = `${d.publishable} 个投放中 · ${d.excluded} 个被排除`;
  renderPool();
}

function renderPool() {
  const q = ($("#poolQ").value || "").toLowerCase();
  const f = $("#poolFilter").value;
  let rows = poolRows.filter(r =>
    !q || (r.name||"").toLowerCase().includes(q) || r.guild_id.includes(q));
  if (f === "pool") rows = rows.filter(r => r.in_pool);
  else if (f === "out") rows = rows.filter(r => !r.in_pool);
  else if (f === "dead") rows = rows.filter(r => r.total >= 3 && r.alive === 0);

  if (!rows.length) { $("#poolTbl").innerHTML = '<div class="empty">没有匹配的频道</div>'; return; }

  const html = rows.map(r => {
    const src = r.join_source === "sync"
      ? '<span class="badge b-warn">仅同步</span>'
      : r.join_source === "self"
        ? '<span class="badge b-ok">我方加入</span>'
        : '<span class="badge b-dim">历史</span>';
    const rate = r.rate === null
      ? '<span style="color:var(--dim2)">—</span>'
      : `<span style="color:${r.rate>=60?'var(--ok)':r.rate>=30?'var(--warn)':'var(--bad)'}">${r.rate}%</span>
         <span style="color:var(--dim2)"> ${r.alive}/${r.total}</span>`;
    const act = r.in_pool
      ? `<button class="sm danger" data-act="sync" data-gid="${r.guild_id}">移出池</button>`
      : `<button class="sm" data-act="self" data-gid="${r.guild_id}">放回池</button>`;
    return `<tr>
      <td style="max-width:250px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.name) || '<span style="color:var(--dim2)">(无名)</span>'}
        ${r.walled?'<span class="badge b-acc" style="margin-left:6px">白名单</span>':""}</td>
      <td class="mono">${r.guild_id}</td>
      <td>${src}</td>
      <td class="num">${fmt(r.member_count)}</td>
      <td class="num">${rate}</td>
      <td class="num">${act}</td>
    </tr>`;
  }).join("");

  $("#poolTbl").innerHTML = `<table><thead><tr>
      <th>频道</th><th>guild_id</th><th>来源</th><th class="num">人数</th>
      <th class="num">存活</th><th class="num">操作</th></tr></thead><tbody>${html}</tbody></table>`;

  $$("#poolTbl button[data-act]").forEach(b => b.onclick = async () => {
    const to = b.dataset.act;
    const tip = to === "sync" ? "移出投放池（仍算已加入，只是不再投）？" : "放回投放池？";
    if (!confirm(tip)) return;
    try { await api("/api/pool/source", {method:"POST", body:{guild_id:b.dataset.gid, source:to}});
      toast("已更新", "good"); loadPool(); loadOverview();
    } catch (e) { toast(e.message, "bad"); }
  });
}

$("#poolQ").oninput = renderPool;
$("#poolFilter").onchange = renderPool;

/* ---------- 黑名单 ---------- */
async function loadBlocklist() {
  const rows = await api("/api/blocklist");
  if (!rows.length) { $("#blockTbl").innerHTML = '<div class="empty">黑名单是空的</div>'; return; }
  const html = rows.map(r => `<tr>
      <td class="mono">${esc(r.blocked_at)}</td>
      <td class="mono">${esc(r.guild_id)}<span style="color:var(--dim2)">/${esc(r.channel_id)}</span></td>
      <td style="color:var(--dim)">${esc(r.reason)}</td>
      <td class="num"><button class="sm" data-g="${esc(r.guild_id)}" data-c="${esc(r.channel_id)}">撤销</button></td>
    </tr>`).join("");
  $("#blockTbl").innerHTML = `<table><thead><tr>
      <th>时间</th><th>目标</th><th>原因</th><th class="num">操作</th></tr></thead>
      <tbody>${html}</tbody></table>`;
  $$("#blockTbl button").forEach(b => b.onclick = async () => {
    if (!confirm("撤销这条黑名单？下一轮会重新评估它。")) return;
    try { await api("/api/unblock", {method:"POST", body:{guild_id:b.dataset.g, channel_id:b.dataset.c}});
      toast("已撤销", "good"); loadBlocklist(); loadOverview();
    } catch (e) { toast(e.message, "bad"); }
  });
}

/* ---------- 台账 ---------- */
async function loadTargets() {
  const rows = await api("/api/targets");
  if (!rows.length) { $("#targetTbl").innerHTML = '<div class="empty">台账还没有记录 —— 发成功一个才会有</div>'; return; }
  const html = rows.map(r => `<tr>
      <td>${r.state === "ok" ? '<span class="badge b-ok">在投</span>' : '<span class="badge b-dim">已退役</span>'}</td>
      <td style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.name) || esc(r.guild_id)}</td>
      <td class="mono">${esc(r.guild_id)}<span style="color:var(--dim2)">/${esc(r.channel_id)}</span></td>
      <td class="num" style="color:var(--ok)">${r.ok_count}</td>
      <td class="num" style="color:var(--dim2)">${r.fail_count}</td>
      <td class="mono" style="color:var(--dim)">${esc(r.last_ok_at) || "—"}</td>
      <td style="color:var(--dim2);max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.note)}</td>
    </tr>`).join("");
  $("#targetTbl").innerHTML = `<table><thead><tr>
      <th>状态</th><th>版块</th><th>目标</th><th class="num">成功</th>
      <th class="num">失败</th><th>最后成功</th><th>备注</th></tr></thead><tbody>${html}</tbody></table>`;
}

/* ---------- 文件日志 ---------- */
let logOffset = -1, logPaused = false, logTimer = null;

async function loadFileLog() {
  if (logPaused) return;
  try {
    const d = await api("/api/log?offset=" + logOffset);
    logOffset = d.next;
    if (d.text) {
      const pre = $("#fileLog");
      const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 60;
      pre.appendChild(document.createTextNode(d.text));
      if (pre.textContent.length > 400000) pre.textContent = pre.textContent.slice(-300000);
      if (stick) pre.scrollTop = pre.scrollHeight;
    }
    $("#logMeta").textContent = `${(d.path||"").split(/[\\/]/).pop()} · ${(d.size/1024).toFixed(0)} KB`;
    if (logOffset < 0) logOffset = d.next;
  } catch (e) {}
}

$("#logPause").onclick = e => {
  logPaused = !logPaused;
  e.target.textContent = logPaused ? "继续" : "暂停";
  e.target.className = "sm" + (logPaused ? " danger" : "");
};
$("#logBottom").onclick = () => { const p = $("#fileLog"); p.scrollTop = p.scrollHeight; };

/* ---------- 日报 ---------- */
async function loadReport(name) {
  const sel = $("#repPick");
  // 切回本 Tab 时（不传参）要停在下拉当前选中的那份，
  // 否则每次切 Tab 都会被重置回最新一份，用户刚翻的旧日报就白翻了。
  if (!name) name = sel.value;
  const d = await api("/api/report" + (name ? "?name=" + encodeURIComponent(name) : ""));
  if (!d.files || !d.files.length) { $("#reportMd").textContent = "还没有日报"; sel.innerHTML = ""; return; }
  sel.innerHTML = d.files.map(f =>
    `<option value="${esc(f.name)}">${f.kind === "manual" ? "🖐 手动" : "⏱ 自动"} · ${esc(f.label)}</option>`).join("");
  sel.value = d.name;
  $("#reportMd").textContent = d.markdown || "（空）";
}
$("#repPick").onchange = () => loadReport($("#repPick").value);
$("#repCopy").onclick = async () => {
  try { await navigator.clipboard.writeText($("#reportMd").textContent); toast("已复制", "good"); }
  catch (e) { toast("复制失败", "bad"); }
};

/* ---------- Tabs ---------- */
$$("#tabs button").forEach(b => b.onclick = () => {
  $$("#tabs button").forEach(x => x.classList.remove("on"));
  b.classList.add("on");
  $$(".tabpane").forEach(p => p.classList.add("hide"));
  $("#pane-" + b.dataset.tab).classList.remove("hide");
  if (b.dataset.tab === "pool") loadPool();
  if (b.dataset.tab === "block") loadBlocklist();
  if (b.dataset.tab === "targets") loadTargets();
  if (b.dataset.tab === "log") loadFileLog();
  if (b.dataset.tab === "report") loadReport();
});

/* ---------- 群引流 ---------- */
const GRP_SRC = {url:"链接", qr:"二维码", text:"文案", none:""};

function grpThumb(src) {
  const drop = $("#grpDrop");
  let img = drop.querySelector("img");
  if (!src) { if (img) img.remove(); return; }
  if (!img) { img = document.createElement("img"); drop.prepend(img); }
  img.src = src;
}

function grpRender(d) {
  if (!d) return;
  const on = !!d.enabled;
  const b = $("#grpBadge");
  b.className = "badge " + (on ? "b-ok" : "b-dim");
  b.textContent = on ? ("已开启 · " + (GRP_SRC[d.source] || d.source)) : "未开启";

  const tag = $("#grpUrlTag");
  if (!d.url) { tag.className = "badge b-dim"; tag.textContent = "未填"; }
  else if (d.url_ok) { tag.className = "badge b-ok"; tag.textContent = "群链接"; }
  else { tag.className = "badge b-warn"; tag.textContent = "不像群链接"; }

  const pv = $("#grpPrev");
  if (on && d.line) { pv.className = "grpprev"; pv.textContent = "👥 " + d.line; }
  else { pv.className = "grpprev off"; pv.textContent = "（未配置 —— 帖子里不会出现这一行）"; }

  $("#grpDropTxt").textContent = d.qr_exists
    ? "已上传群二维码（点这里换一张）"
    : "群二维码图片：点这里选，或直接把图拖进来 —— 会自动认出链接";

  const msg = $("#grpMsg");
  if (d.warning) { msg.style.color = "var(--warn)"; msg.textContent = "⚠️ " + d.warning; }
  else { msg.style.color = "var(--dim2)"; msg.textContent = ""; }
}

function grpSay(text, color) {
  const m = $("#grpMsg");
  m.style.color = color || "var(--dim2)";
  m.textContent = text;
}

async function loadGroup() {
  try {
    const d = await api("/api/group");
    $("#grpUrl").value = d.url || "";
    $("#grpCap").value = d.caption || "";
    grpRender(d);
  } catch (e) {
    $("#grpBadge").className = "badge b-bad";
    $("#grpBadge").textContent = "读取失败";
  }
}

async function grpUpload(file) {
  if (!file) return;
  if (!/^image\//.test(file.type || "")) { toast("请选一张图片", "bad"); return; }
  if (file.size > 8 * 1024 * 1024) { toast("图片超过 8MB，请裁到只留二维码", "bad"); return; }
  $("#grpDrop").classList.add("on");
  $("#grpDropTxt").textContent = "识别中…";
  try {
    // 走原始字节（PUT），不走 JSON+base64：图本来就在本地，没必要再膨胀 33%
    const r = await fetch("/api/group/qr", {
      method: "PUT",
      headers: {"X-QQ-Token": TOKEN, "X-File-Name": file.name},
      body: file
    });
    const j = await r.json().catch(() => ({ok:false, error:"HTTP " + r.status}));
    if (!r.ok || j.ok === false) throw new Error(j.error || j.message || "识别失败");
    const d = j.data || {};
    $("#grpUrl").value = d.url || "";
    $("#grpCap").value = d.caption || "";
    try { grpThumb(URL.createObjectURL(file)); } catch (_) {}
    grpRender(d);
    if (!d.warning) grpSay("已识别并保存：下一轮发帖生效", "var(--ok)");
    toast("已认出群链接");
  } catch (e) {
    $("#grpMsg").style.color = "var(--bad)";
    grpSay("⚠️ " + e.message, "var(--bad)");
    toast("没识别出来：" + e.message, "bad");
  } finally {
    $("#grpDrop").classList.remove("on");
    $("#grpFile").value = "";
    if (!$("#grpDropTxt").textContent || $("#grpDropTxt").textContent === "识别中…")
      $("#grpDropTxt").textContent = "群二维码图片：点这里选，或直接把图拖进来 —— 会自动认出链接";
  }
}

async function grpSave() {
  const btn = $("#grpSave");
  if (btn.disabled) return;
  btn.disabled = true;
  try {
    const d = await api("/api/group", {method:"POST", body:{
      caption: $("#grpCap").value, url: $("#grpUrl").value }});
    grpRender(d);
    grpSay("已保存 · 下一轮发帖生效", "var(--ok)");
    toast("已保存");
  } catch (e) {
    grpSay("⚠️ " + e.message, "var(--bad)");
    toast(e.message, "bad");
  } finally { btn.disabled = false; }
}

async function grpClear() {
  if (!confirm("关掉群引流？帖子里将不再出现「加群」这一行，二维码图片也会被删除。")) return;
  const btn = $("#grpClear");
  btn.disabled = true;
  try {
    const d = await api("/api/group", {method:"POST", body:{caption:"", url:"", drop_qr:true}});
    $("#grpUrl").value = ""; $("#grpCap").value = "";
    grpThumb(null); grpRender(d);
    grpSay("已关掉 · 下一轮发帖生效", "var(--ok)");
    toast("已关掉群引流");
  } catch (e) {
    grpSay("⚠️ " + e.message, "var(--bad)");
  } finally { btn.disabled = false; }
}

/* ---------- 运行计划 ---------- */
let PLAN_DATA = null;
const PLAN_UNIT = {targets:"个频道/轮", per:"条/频道/轮", limit:"条/频道/天", join_limit:"个频道/天"};

function planSay(text, cls) {
  const el = $("#planMsg");
  el.className = "msg" + (cls ? " " + cls : "");
  el.textContent = text;
}

/* 触发器之间的间隔：均匀才显示（"3 小时一轮"），不均匀就不猜 */
function planGap(times) {
  if (!times || times.length < 2) return "";
  const mins = times.map(t => parseInt(t.slice(0,2),10)*60 + parseInt(t.slice(3),10));
  const gaps = mins.slice(1).map((m,i) => m - mins[i]);
  if (!gaps.every(g => g === gaps[0])) return "";
  return gaps[0] % 60 === 0 ? (gaps[0]/60) + " 小时一轮" : gaps[0] + " 分钟一轮";
}

function planRender(d) {
  const s = d.schedule, p = d.progress, ps = d.params;

  /* 「最近轮次」标题旁那句以前是写死的「每 3 小时一轮 · 8 轮/天」——
     改成从计划任务读，改了任务这里跟着变 */
  const gap = planGap(s.times);
  $("#schedTip").textContent = s.installed ? ("每天 " + s.rounds + " 轮" + (gap ? " · " + gap : "")) : "";
  const cut = (p.planned || []).filter(x => x.state === "cut").length;
  $("#planTip").textContent = s.installed
    ? ("每天 " + s.rounds + " 轮 · 今日已跑 " + p.ran + "/" + p.planned_count
       + (cut ? "（其中 " + cut + " 轮中断）" : ""))
    : "没有计划任务";

  const n = s.next || {};
  if (s.installed && n.at) {
    $("#planNext").innerHTML = n.today
      ? `下次 <b style="color:var(--acc)">${n.at}</b>（${n.in_min} 分钟后）`
      : `今天跑完了 · 明天 <b style="color:var(--acc)">${n.at}</b>`;
  } else {
    $("#planNext").textContent = "";
  }

  if (!s.installed) {
    $("#planChips").innerHTML = `<span class="chip missed">${esc(s.note || "没有计划任务")}</span>`;
  } else {
    const chips = p.planned.map(x => {
      const cls = x.state === "done" ? "done" : x.state === "cut" ? "cut"
                : x.state === "missed" ? "missed" : "later";
      const next = (n.today && n.at === x.time) ? " next" : "";
      const tail = x.state === "done" ? ` ✓${x.ok}` : x.state === "cut" ? " 中断"
                 : x.state === "missed" ? " 没跑" : "";
      const title = x.state === "done"
        ? `成功 ${x.ok} · 限流 ${x.rate_limited} · 拉黑 ${x.blocked} · 未入群 ${x.not_joined}`
        : x.state === "cut" ? "跑到一半被中断（关窗口 / 被杀）"
        : x.state === "missed" ? "计划里有，但没跑起来" : "还没到时间";
      return `<span class="chip ${cls}${next}" title="${esc(title)}">${x.time}${tail}</span>`;
    }).join("");
    const extra = (p.extra || []).map(t =>
      `<span class="chip done" title="不在计划表里（手动补跑）">${t} 补</span>`).join("");
    $("#planChips").innerHTML = chips + extra;
  }

  /* 输入框：用户正在改（值和服务端不一样）就别重刷，免得把人家的输入冲掉 */
  const boxes = [...document.querySelectorAll("#planParams input")];
  const dirty = boxes.some(b => b.value !== String(ps.values[b.dataset.k]));
  if (!dirty) {
    $("#planParams").innerHTML = Object.keys(ps.values).map(k => `
      <div class="plitem">
        <div class="k">${esc(ps.labels[k] || k)}</div>
        <div class="row"><input data-k="${k}" type="number" value="${ps.values[k]}"
             min="${ps.bounds[k][0]}" max="${ps.bounds[k][1]}">
          <span class="u">${PLAN_UNIT[k] || ""}</span></div>
      </div>`).join("");
  }
}

async function loadPlan() {
  PLAN_DATA = await api("/api/plan");
  planRender(PLAN_DATA);
}

async function planSave() {
  const body = {};
  document.querySelectorAll("#planParams input").forEach(i => { body[i.dataset.k] = i.value; });
  const btn = $("#planSave");
  btn.disabled = true; planSay("保存中…");
  try {
    const ps = await api("/api/plan/params", {method: "POST", body});
    if (PLAN_DATA) { PLAN_DATA.params = ps; planRender(PLAN_DATA); }
    planSay("已保存，下一轮开始按新数字跑", "ok");
  } catch (e) {
    planSay(e.message, "bad");
  } finally { btn.disabled = false; }
}

/* ---------- 软件授权 ---------- */
const _LIC_BADGE = {active:["b-ok","使用中"], grace:["b-warn","宽限期"], expired:["b-bad","已过期"],
                    unactivated:["b-dim","未激活"], clock_tamper:["b-bad","时钟异常"]};
async function loadLicense() {
  try {
    const r = await api("/api/license");
    const d = r.data || {};
    $("#licMc").textContent = d.machine || "-";
    const [cls, txt] = _LIC_BADGE[d.state] || ["b-dim", d.state || "未知"];
    const b = $("#licBadge"); b.className = "badge " + cls; b.textContent = txt;
    if (d.state === "unactivated") {
      $("#licUnact").style.display = ""; $("#licActive").style.display = "none";
    } else {
      $("#licUnact").style.display = "none"; $("#licActive").style.display = "";
      const left = d.grace_left_days != null ? ` · 宽限剩 ${d.grace_left_days} 天` : "";
      $("#licInfo").textContent = `卡密 ${d.card || "-"} · 到期 ${d.expires_at || "-"}${left}`;
    }
  } catch (e) { $("#licBadge").textContent = "读取失败"; }
}
$("#licAct").onclick = async () => {
  const card = $("#licCard").value.trim();
  if (!card) { $("#licMsg").textContent = "请输入卡密"; return; }
  $("#licAct").disabled = true; $("#licMsg").textContent = "激活中…";
  try {
    const r = await api("/api/license/activate", {method:"POST", body: JSON.stringify({card})});
    $("#licMsg").textContent = r.ok ? (r.message || "激活成功") : (r.error || "激活失败");
    if (r.ok) $("#licCard").value = "";
    await loadLicense();
  } catch (e) { $("#licMsg").textContent = e.message || "激活失败"; }
  $("#licAct").disabled = false;
};
$("#licHb").onclick = async () => {
  $("#licHb").disabled = true;
  try { await api("/api/license/heartbeat", {method:"POST", body:"{}"}); await loadLicense(); }
  catch (e) {}
  $("#licHb").disabled = false;
};

/* ---------- 启停 ---------- */
async function boot() {
  try {
    const h = await api("/api/health");
    window.__ROOT__ = h.root;
    $("#live").className = "dot"; $("#liveTxt").textContent = "已连接";
    if (h.notes && h.notes.length) {
      const n = $("#notes");
      n.innerHTML = h.notes.map(esc).join("<br>");
      n.classList.remove("hide");
    }
  } catch (e) {
    $("#live").className = "dot off"; $("#liveTxt").textContent = "未连接";
    return;
  }
  await Promise.all([loadOverview(), loadRounds(), loadAccounts(), loadPool(), loadGroup(),
                     joinAccounts(), loadPlan(), loadLicense()]);
  checkRunning();
  // 刷新页面时可能正有一个补入频道在跑（后台线程不受页面影响）—— 接上它的进度
  joinTick().then(d => { if (d && d.running) joinStartPoll(); }).catch(() => {});
}

setInterval(() => { $("#clock").textContent = new Date().toLocaleTimeString("zh-CN"); }, 1000);
setInterval(() => { loadOverview().catch(()=>{}); loadAccounts().catch(()=>{}); }, 8000);
setInterval(() => loadRounds().catch(()=>{}), 15000);
// 计划与「下次几点」会随时间变（60 秒刷一次就够，别每秒动）
setInterval(() => loadPlan().catch(()=>{}), 60000);
logTimer = setInterval(() => { if (!$("#pane-log").classList.contains("hide")) loadFileLog(); }, 4000);
boot();

/* ---------- 外链 ----------
   窗口模式（pywebview + WebView2）里 `target="_blank"` **不会自己弹东西**：
   打赏码、"扫不动？点这里用授权链接" 点下去毫无反应。所以统一接住，
   交给系统默认浏览器打开；在真浏览器里则保持原样（浏览器自己会开新标签）。 */
document.addEventListener("click", (e) => {
  const a = e.target.closest ? e.target.closest('a[target="_blank"]') : null;
  if (!a || !/^https?:/i.test(a.href || "")) return;
  const api = window.pywebview && window.pywebview.api;
  if (!api || !api.open_external) return;   // 浏览器里：不拦
  e.preventDefault();
  api.open_external(a.href);
});
