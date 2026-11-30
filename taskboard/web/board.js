"use strict";

const base = "/tasks/";
const refreshInterval = 20_000;
const main = document.querySelector("#main");
const nav = document.querySelector("#nav");
const toast = document.querySelector("#toast");
const quotaBanner = document.querySelector("#quota-banner");
const page = location.pathname.slice(base.length).replace(/\/$/, "");
const siteTitle = document.title;
const taskId = page.match(/^(?:t|manage)\/([a-f0-9]{32})$/)?.[1];
const manage = page === "manage" || page.startsWith("manage/");
const publicTask = page.startsWith("t/");
const incoming = new URLSearchParams(location.hash.slice(1)).get("token");
const storage = {
  get(key) { try { return sessionStorage.getItem("tasks:" + key); } catch { return null; } },
  set(key, value) { try { sessionStorage.setItem("tasks:" + key, value); } catch { /* tab storage disabled */ } },
};
let token = publicTask ? "" : incoming || (manage ? storage.get("owner") :
  storage.get("submit") || storage.get("invite") || storage.get("agent") || storage.get("owner")) || "";
let current;
let currentQuota = null;
let bannerSignature = "";
let toastTimer;
if (incoming) history.replaceState(null, "", location.pathname + location.search);

const states = {
  waiting: ["◷", "等待启动"], working: ["◉", "进行中"], reply: ["◆", "等反馈"], completed: ["✓", "已完成"],
  submitting: ["◷", "正在提交"], pending: ["◷", "等待节点"], running: ["◉", "运行中"],
  online: ["●", "在线"], busy: ["●", "执行中"], offline: ["○", "离线"], reporting: ["●", "状态在线"],
  setup: ["●", "Relay 在线"], relay_busy: ["●", "Relay 执行中"],
  conflict: ["!", "节点重名"], unavailable: ["?", "调度器暂不可用"],
  done: ["✓", "运行结束"], error: ["!", "运行失败"], unknown: ["?", "状态待核对"],
};
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
});
const usageClock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  second: "2-digit", hour12: false,
});
const quotaFullClock = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
const compact = new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 2 });
const exact = new Intl.NumberFormat("zh-CN");
const dollars = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD"});
const escapeText = (value = "") => String(value).replace(/[&<>"']/g, char =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const date = (seconds) => clock.format(new Date(seconds * 1000));
const byteLabel = (size) => size < 1024 ? size + " B" :
  size < 1048576 ? (size / 1024).toFixed(1) + " KiB" : (size / 1048576).toFixed(1) + " MiB";
const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));
const isQuotaExhausted = (quota = currentQuota) => quota?.state === "exhausted";

function stateMeta(state) {
  if (state === "working" && isQuotaExhausted()) return ["⊘", "阻断"];
  return states[state] || states.unknown;
}

function formatExpiryFull(seconds) {
  return Number.isFinite(seconds) ? quotaFullClock.format(new Date(seconds * 1000)) + " GMT+8" : "";
}

function formatExpiryShort(seconds) {
  return Number.isFinite(seconds) ? usageClock.format(new Date(seconds * 1000)) + " (GMT+8)" : "";
}

function formatCountdown(seconds, nowMs = Date.now()) {
  if (!Number.isFinite(seconds)) return "—";
  const remaining = Math.floor(seconds - nowMs / 1000);
  if (remaining <= 0) return "已到期";
  const days = Math.floor(remaining / 86400);
  const hours = String(Math.floor((remaining % 86400) / 3600)).padStart(2, "0");
  const minutes = String(Math.floor((remaining % 3600) / 60)).padStart(2, "0");
  const secs = String(remaining % 60).padStart(2, "0");
  return (days > 0 ? days + "天 " : "") + hours + ":" + minutes + ":" + secs;
}

function defaultBannerMessage(quota) {
  const resetAt = formatExpiryFull(quota?.subscription_expires_at);
  return resetAt
    ? "[codex-cli :: ERROR 429 usage_limit_reached] You have hit the weekly usage limit, it will reset at " +
      resetAt + ". Apply a reset card or wait for subscription renewal to resume execution."
    : "[codex-cli :: ERROR 429 usage_limit_reached] You have hit the weekly usage limit, it will reset at the end of your billing window. Apply a reset card or upgrade your plan to continue.";
}

function applyQuota(quota) {
  currentQuota = quota || null;
  const exhausted = isQuotaExhausted(currentQuota);
  if (exhausted) document.documentElement.dataset.theme = "exhausted";
  else delete document.documentElement.dataset.theme;
  if (!quotaBanner) return;
  const message = exhausted ? (currentQuota.banner_message || defaultBannerMessage(currentQuota)) : "";
  const signature = exhausted ? "1|" + message : "0";
  if (signature === bannerSignature) return;
  bannerSignature = signature;
  quotaBanner.hidden = !exhausted;
  if (!exhausted) {
    quotaBanner.innerHTML = "";
    return;
  }
  const safe = escapeText(message);
  const chunk = '<span>' + safe + '</span><span class="quota-marquee-sep quota-marquee-extra" aria-hidden="true">///</span>' +
    '<span class="quota-marquee-extra" aria-hidden="true">' + safe + '</span>' +
    '<span class="quota-marquee-sep quota-marquee-extra" aria-hidden="true">///</span>';
  quotaBanner.innerHTML = '<div class="quota-banner-inner">' +
    '<span class="quota-banner-tag"><i aria-hidden="true"></i>LIMIT 429</span>' +
    '<div class="quota-marquee"><div class="quota-marquee-track">' +
    '<div class="quota-marquee-segment">' + chunk + '</div>' +
    '<div class="quota-marquee-segment" aria-hidden="true">' + chunk + '</div>' +
    '</div></div></div>';
}

function badge(state) {
  const label = stateMeta(state);
  return '<span class="badge ' + escapeText(state) + '"><span aria-hidden="true">' + label[0] + "</span>" + label[1] + "</span>";
}

function linkUrl(value) {
  try {
    const url = new URL(value);
    if (["https:", "http:"].includes(url.protocol) && !url.username && !url.password) return url.href;
  } catch { /* invalid link */ }
  return "";
}

function inline(source) {
  const tokens = /\x60([^\x60\n]+)\x60|\[([^\[\]\n]{1,2000})\]\(([^()\s]{1,2048})\)|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*/g;
  let html = "", offset = 0;
  for (const match of source.matchAll(tokens)) {
    html += escapeText(source.slice(offset, match.index));
    const [, code, label, url, strong, emphasis] = match;
    if (code) html += "<code>" + escapeText(code) + "</code>";
    else if (strong) html += "<strong>" + escapeText(strong) + "</strong>";
    else if (emphasis) html += "<em>" + escapeText(emphasis) + "</em>";
    else if (linkUrl(url)) html += '<a rel="noopener noreferrer" target="_blank" href="' + escapeText(linkUrl(url)) + '">' + escapeText(label) + "</a>";
    else html += escapeText(match[0]);
    offset = match.index + match[0].length;
  }
  return html + escapeText(source.slice(offset));
}

function markdown(source) {
  if (!source) return "";
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  let result = "", paragraph = [], list = "", code = null;
  function flushParagraph() {
    if (paragraph.length) result += "<p>" + inline(paragraph.join("\n")) + "</p>";
    paragraph = [];
  }
  function closeList() {
    if (list) result += "</" + list + ">";
    list = "";
  }
  for (const line of lines) {
    const fence = /^\s*\x60{3}/.test(line);
    if (code) {
      if (fence) { result += "<pre><code>" + escapeText(code.join("\n")) + "</code></pre>"; code = null; }
      else code.push(line);
      continue;
    }
    const heading = /^#{1,6}\s+(.+)$/.exec(line);
    const item = /^\s*([-*+]|\d+\.)\s+(.*)$/.exec(line);
    if (item) {
      flushParagraph();
      const tag = /\d/.test(item[1]) ? "ol" : "ul";
      if (list !== tag) { closeList(); list = tag; result += "<" + list + ">"; }
      result += "<li>" + inline(item[2]) + "</li>";
    } else {
      closeList();
      if (heading || fence || !line.trim()) flushParagraph();
      if (heading) result += "<h3>" + inline(heading[1]) + "</h3>";
      else if (fence) code = [];
      else if (line.trim()) paragraph.push(line);
    }
  }
  if (code) result += "<pre><code>" + escapeText(code.join("\n")) + "</code></pre>";
  flushParagraph();
  closeList();
  return '<div class="md">' + result + "</div>";
}

async function api(path, options = {}) {
  const headers = new Headers(options.headers);
  if (token) headers.set("Authorization", "Bearer " + token);
  const response = await fetch(base + "api/" + path, { ...options, headers });
  if (!response.ok) {
    const problem = await response.json().catch(() => ({ error: "请求失败，请重试" }));
    const error = new Error(problem.error);
    error.status = response.status;
    throw error;
  }
  return response;
}

async function json(path, data) {
  const options = data === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
  };
  return (await api(path, options)).json();
}

async function upload(input) {
  const ids = [];
  for (const file of input.files) {
    const response = await api("uploads?name=" + encodeURIComponent(file.name), { method: "POST", body: file });
    ids.push((await response.json()).id);
  }
  return ids;
}

function notice(message) {
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 2600);
}

async function copy(url) {
  try {
    await navigator.clipboard.writeText(url);
    notice("链接已复制");
  } catch {
    window.prompt("复制链接", url);
  }
}

function action(form, onSubmit) {
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    const error = form.querySelector(".fail");
    button.disabled = true;
    error.hidden = true;
    try { await onSubmit(form); }
    catch (problem) { error.textContent = problem.message; error.hidden = false; }
    finally { button.disabled = false; }
  });
}

function showNew(owner) {
  json("quota").then(applyQuota).catch(() => {});
  main.innerHTML = '<section class="narrow"><div class="heading"><div><h1>提交任务</h1>' +
    '<p class="muted">写一段说明、贴 GitHub 链接或上传任务包，任选一种就能提交。</p></div></div>' +
    '<form id="create" class="card"><label>标题 <span class="hint">可选，显示在公开进度页</span>' +
    '<input name="title" maxlength="180" placeholder="给任务起个名字"></label>' +
    '<label>说明 <span class="hint">支持 Markdown</span><textarea class="long" name="body" maxlength="100000" placeholder="说说你想做什么"></textarea></label>' +
    '<label>GitHub PR 或 Issue<input type="url" name="github" maxlength="2048" placeholder="https://github.com/…"></label>' +
    '<label class="file-field">任务包或附件<input name="files" type="file" multiple></label>' +
    '<p class="fail" role="alert" hidden></p><div class="buttons"><button type="submit" class="button primary">提交任务</button>' +
    (owner ? '<a class="button" href="/tasks/manage">返回列表</a>' : "") + "</div></form></section>";
  action(document.querySelector("#create"), async form => {
    const data = new FormData(form);
    const created = await json("tasks", {
      title: data.get("title"), body: data.get("body"), github: data.get("github"), files: await upload(form.elements.files),
    });
    location.assign(created.share_url);
  });
}

const taskStates = ["working", "reply", "waiting", "completed"];
const taskListOrder = ["reply", "waiting", "working", "completed"];
const onlineStates = new Set(["online", "busy", "reporting", "setup", "relay_busy"]);
const stepStates = {pending: "待开始", active: "进行中", done: "已完成"};
const gigabytes = bytes => Number.isFinite(bytes) ? (bytes / 1073741824).toLocaleString("zh-CN", {maximumFractionDigits: 1}) + " GiB" : "—";

function meter(label, value) {
  if (!Number.isInteger(value)) return '<div class="meter-label"><span>' + label + '</span><span>—</span></div>';
  return '<div class="meter-label"><span>' + label + '</span><strong>' + value +
    '%</strong></div><progress aria-label="' + label + '" max="100" value="' + value + '"></progress>';
}

function hardwareSummary(machine) {
  const hardware = machine.hardware || {};
  if (!hardware.vcpu && !hardware.ram_bytes && !hardware.gpus?.length) return "";
  return '<dl class="device-specs"><div><dt>vCPU</dt><dd>' + (hardware.vcpu || "—") +
    '</dd></div><div><dt>RAM</dt><dd>' + gigabytes(hardware.ram_bytes) + "</dd></div>" +
    (hardware.gpus || []).map(gpu => '<div class="gpu-spec"><dt>GPU</dt><dd>' +
      escapeText(gpu.name) + (gpu.vram_bytes == null ? "" : '<small>VRAM ' + gigabytes(gpu.vram_bytes) + '</small>') +
      '</dd></div>').join("") + '</dl>';
}

const tpsClock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
const tpsBands = [25, 50, 100, 200];

function renderPeakChart(chart, history, selection, refocus) {
  if (!history) {
    chart.innerHTML = '<header><h3>近期 TPS 峰值</h3></header><p class="hint">等待设备上报</p>';
    return;
  }
  const {end, step, values} = history;
  const start = end - (values.length - 1) * step;
  const labels = values.map((value, index) => tpsClock.format(new Date((start + index * step) * 1000)) +
    ' · ' + (value === null ? '无可信样本' : value + ' TPS'));
  const cells = values.map((value, index) => {
    const band = value === null ? 0 : 1 + tpsBands.filter(cutoff => value >= cutoff).length;
    return '<button type="button" tabindex="-1" data-band="' + band + '" data-at="' + (start + index * step) +
      '" aria-label="' + labels[index] + '" title="' + labels[index] + '"></button>';
  }).join("");
  const ranges = ['低于 25 TPS', '25 至 50 TPS', '50 至 100 TPS', '100 至 200 TPS', '200 TPS 及以上'];
  const swatches = ranges.map((label, index) => '<i data-band="' + (index + 1) + '" title="' + label + '"></i>').join("");
  chart.innerHTML = '<header><h3>近期 TPS 峰值</h3><span>最近 20 分钟</span></header>' +
    '<div class="peak-grid" role="group" aria-label="每 20 秒采样，向下再向右按时间排列">' + cells + '</div>' +
    '<div class="peak-caption"><output></output><span class="peak-legend" aria-label="颜色由浅到深表示峰值递增">低' +
    swatches + '高</span></div>' +
    '<small>每格 20 秒 · 前 60 秒峰值 · 灰格无样本</small>';
  const grid = chart.querySelector(".peak-grid");
  const buttons = Array.from(grid.children);
  let currentIndex = values.length - 1;
  if (selection >= start && selection <= end) currentIndex = (selection - start) / step;
  function select(index, pin) {
    buttons[currentIndex].tabIndex = -1;
    currentIndex = index;
    const selected = buttons[index];
    selected.tabIndex = 0;
    chart.querySelector("output").textContent = labels[index];
    if (pin) chart.dataset.selected = selected.dataset.at;
  }
  select(currentIndex, selection >= start && selection <= end);
  if (refocus) buttons[currentIndex].focus({preventScroll: true});
  function inspect(event) {
    const index = buttons.indexOf(event.target);
    if (index >= 0) select(index, true);
  }
  grid.onfocusin = inspect;
  grid.onclick = inspect;
  grid.onpointerover = inspect;
  grid.onkeydown = event => {
    const move = {ArrowLeft: -4, ArrowRight: 4, ArrowUp: -1, ArrowDown: 1};
    let index = currentIndex;
    if (event.key === "Home") index = 0;
    else if (event.key === "End") index = buttons.length - 1;
    else if (Object.hasOwn(move, event.key)) index += move[event.key];
    else return;
    event.preventDefault();
    buttons[Math.max(0, Math.min(index, buttons.length - 1))].focus();
  };
}

function renderUsage(usage) {
  const oldChart = document.querySelector(".peak-chart");
  const selection = Number(oldChart?.dataset.selected);
  const refocus = oldChart?.contains(document.activeElement);
  const number = value => Number.isFinite(value) ? compact.format(value) : "—";
  const time = value => usageClock.format(new Date(value * 1000));
  const status = document.querySelector("#usage-status");
  status.hidden = Boolean(usage?.live);
  status.textContent = usage ? "上报暂缓" : "等待上报";
  document.querySelector("#usage-context").innerHTML = usage ?
    '<span>' + (usage.reporters > 1 ? '合计 ' + usage.reporters + ' 台设备' : escapeText(usage.label)) +
    ' · ' + time(usage.since) + ' 起累计</span>' +
    (usage.reporters > 1 ? '<span>累计平均 TPS · ' + escapeText(usage.label) + '</span>' : '') +
    '<span>更新于 ' + time(usage.sampled) + '（北京时间）</span>' : "";
  const speedNames = {standard: "Standard", fast: "Fast", ultrafast: "Ultrafast", unknown: "未知"};
  const expanded = new Set(Array.from(document.querySelectorAll(".usage-models details[open]"), el => el.dataset.model));
  const models = (usage?.top_models || []).map(({model, percent, speeds}) => {
    const label = percent < 0.1 ? "&lt;0.1%" : percent.toFixed(1) + "%";
    const counts = speeds || {unknown: 1};
    const total = Object.values(counts).reduce((a, b) => a + b, 0);
    const tiers = Object.keys(speedNames).filter(tier => counts[tier] > 0);
    const parts = tiers.map(tier => '<i data-speed="' + tier + '" data-calls="' + counts[tier] + '"></i>').join("");
    const breakdown = tiers.map(tier => speedNames[tier] + ' ' + (100 * counts[tier] / total).toFixed(1) + '%').join(' · ');
    return '<li><details data-model="' + escapeText(model) + '"' + (expanded.has(model) ? ' open' : '') +
      '><summary><span>' + escapeText(model) + '</span><strong>' + label + '</strong></summary>' +
      '<p>该模型内：' + breakdown + '</p></details><div class="model-track" role="img" aria-label="' +
      escapeText(model) + ' 占总调用 ' + label + '，' + breakdown + '"><div data-share="' + percent + '">' +
      parts + '</div></div></li>';
  }).join("");
  const money = Number.isFinite(usage?.api_value_usd) ? dollars.format(usage.api_value_usd) : "—";
  const coverage = Number.isFinite(usage?.api_priced_tokens) && usage.tokens > 0 ?
    '覆盖 ' + (100 * usage.api_priced_tokens / usage.tokens).toFixed(1) + '% Token' : '暂无计价样本';
  const hasPeak = Number.isFinite(usage?.peak_tps);
  document.querySelector("#usage-values").innerHTML =
    '<dl class="usage-stat"><div class="usage-lead"><dt>总 Token</dt><dd>' + number(usage?.tokens) + '</dd></div>' +
    '<div class="usage-secondary"><dt>总调用</dt><dd>' + number(usage?.calls) + '</dd></div>' +
    '<div class="usage-detail"><dt title="按模型、上下文和速度档计价；缺少档位按 Standard，缓存写入按 30 分钟">API 等价值</dt><dd>' +
    money + '<small>' + coverage + (Number.isFinite(usage?.api_speed_usd) ?
      '<br>含加速 ' + dollars.format(usage.api_speed_usd) : '') + '</small></dd></div></dl>' +
    '<dl class="usage-stat"><div class="usage-lead"><dt>累计平均 TPS</dt><dd>' + number(usage?.tps) + '</dd></div>' +
    '<div class="usage-secondary"><dt>实时最高 TPS</dt><dd' + (hasPeak ? '' : ' class="no-sample"') + '>' +
    (hasPeak ? number(usage.peak_tps) : '暂无样本') + '</dd></div>' +
    '<div class="usage-detail"><dt>峰值窗口</dt><dd>最近 ' + (usage?.peak_window_seconds || 60) +
    ' 秒<small title="按可信输出区间计算，排除工具等待">所有设备 · 输出 Token/秒</small></dd></div></dl>' +
    '<section class="peak-chart" aria-label="近期 TPS 峰值"></section>' +
    '<section class="usage-models" aria-labelledby="usage-models-heading"><header><h3 id="usage-models-heading">模型调用占比</h3>' +
    '<span>前 3 名</span></header>' +
    (models ? '<ol>' + models + '</ol><div class="speed-legend">' +
      Object.entries(speedNames).map(([tier, name]) => '<span><i data-speed="' + tier + '"></i>' + name + '</span>').join("") +
      '</div>' : '<p class="hint">等待模型分布上报</p>') + '</section>';
  for (const bar of document.querySelectorAll(".model-track > div")) {
    bar.style.width = bar.dataset.share + "%";
    for (const segment of bar.children) segment.style.flexGrow = segment.dataset.calls;
  }
  renderPeakChart(document.querySelector(".peak-chart"), usage?.peak_history, selection, refocus);
}

function renderQuotaUsage(sample) {
  const now = Date.now() / 1000;
  const stale = sample && now - sample.sampled >= 300;
  const heading = '<header><h2>Codex 剩余额度</h2><small>' + (sample ?
    (stale ? '上报延迟' : '每 2 分钟采样') + ' · ' + usageClock.format(new Date(sample.sampled * 1000)) + '（北京时间）' :
    '等待采样') + '</small></header>';
  const rows = (sample?.windows || []).map(({minutes, used, reset, forecast, exhausts_at, trend_seconds}) => {
    const label = minutes === 10080 ? '周额度' : minutes % 60 === 0 ? minutes / 60 + ' 小时额度' : minutes + ' 分钟额度';
    const expired = Number.isFinite(reset) && reset <= now;
    const remaining = Math.max(0, Math.min(100, 100 - used));
    let estimate = '等待更多采样';
    if (stale || expired) estimate = '等待最新采样';
    else if (remaining === 0) estimate = '额度已耗尽';
    else if (forecast === 'before_reset') estimate = exhausts_at > now ? clock.format(new Date(exhausts_at * 1000)) : '接近耗尽，待采样';
    else if (forecast === 'after_reset') estimate = '预计重置前仍有余量';
    else if (forecast === 'idle') estimate = '近期无可测消耗';
    return '<div class="quota-window"><div class="quota-balance"><span>' + label + '</span><b>' +
      (expired ? '等待新周期采样' : remaining + '%') + '</b></div><div class="quota-gauge">' +
      (expired ? '' : '<progress max="100" value="' + remaining + '" data-low="' + (remaining <= 20) +
      '" aria-label="' + label + '剩余"></progress>') + '</div><dl class="quota-timing"><div><dt>预计耗尽</dt><dd>' +
      estimate + '</dd></div>' + (Number.isFinite(reset) ? '<div><dt>额度重置</dt><dd>' +
      clock.format(new Date(reset * 1000)) + '</dd></div>' : '') + '</dl>' +
      (trend_seconds && !stale && !expired ? '<small>按最近 ' + Math.round(trend_seconds / 60) +
      ' 分钟平均消耗估算 · 北京时间</small>' : '') + '</div>';
  });
  document.querySelector("#quota-usage").innerHTML = heading + rows.join("");
}

function renderOverview(data, owner) {
  const title = document.querySelector("#dashboard-title");
  const quota = data.quota;
  const exhausted = isQuotaExhausted(quota);
  const cards = Number.isInteger(quota?.reset_cards) ? quota.reset_cards + " 张" : "—";
  const expiresAt = quota?.subscription_expires_at;
  const tier = quota?.plan_tier ? escapeText(quota.plan_tier) : "—";
  const expiryHint = escapeText(formatExpiryFull(expiresAt) || "尚未登记");
  const subscription = document.querySelector("#subscription-summary");
  subscription.hidden = exhausted;
  subscription.innerHTML = exhausted ? "" :
    '<div><dt>当前订阅</dt><dd>' + tier + '</dd></div><div><dt>剩余重置卡</dt><dd>' + cards + '</dd></div>' +
    '<div title="看板登记到期时间 · ' + expiryHint + '"><dt>订阅剩余时间</dt>' +
    '<dd id="quota-countdown" class="quota-countdown">' + escapeText(formatCountdown(expiresAt)) + '</dd></div>';
  if (title) title.textContent = exhausted ? "额度暂时耗尽" : (owner ? "调度看板" : "任务看板");
  if (exhausted) {
    document.querySelector("#metrics").innerHTML =
      '<div class="metric quota-metric"><span>剩余重置卡</span><strong>' + escapeText(cards) +
      '</strong><small>可重置限额</small></div>' +
      '<div class="metric quota-metric" title="看板登记到期时间 · ' + expiryHint + '"><span>订阅剩余时间</span><strong id="quota-countdown" class="quota-countdown">' +
      escapeText(formatCountdown(expiresAt)) + '</strong></div>' +
      '<div class="metric quota-metric"><span>当前订阅档位</span><strong>' + tier +
      '</strong><small>周额度暂已触顶</small></div>';
    return;
  }
  const online = data.machines.filter(machine => onlineStates.has(machine.state)).length;
  const working = data.tasks.filter(task => task.state === "working").length;
  const busy = data.machines.filter(machine => machine.job_active).length;
  const codexCount = data.codex_active_agents;
  document.querySelector("#metrics").innerHTML = [
    ["进行中任务", working, "共 " + data.tasks.length + " 项"],
    ["活跃 Agent", codexCount ?? data.working_agents,
      Number.isInteger(codexCount) ?
        "<span>主代理 " + data.codex_active_main + "</span><span>子代理 " +
        data.codex_active_subagents + "</span>" : "近两分钟有心跳"],
    ["设备在线", online + "/" + data.machines.length, busy + " 台正在执行"],
  ].map(([label, count, hint]) => '<div class="metric"><span>' + label + '</span><strong>' +
    count + '</strong><small>' + hint + '</small></div>').join("");
}

function taskHref(task, owner) {
  return base + (owner ? "manage/" : "t/") + task.id;
}

function taskStep(task) {
  if (!task.step) return "";
  return (task.step.state === "active" ? "当前步骤 · " : "下一步 · ") + task.step.label;
}

function usageLine(usage, format = compact) {
  return format.format(usage.tokens) + " Token · " + format.format(usage.calls) + " 次调用";
}

function taskUsageLine(usage) {
  return usageLine(usage) + " · " + usage.sessions + " 个会话";
}

function setupTaskLanes(owner) {
  const board = document.querySelector("#task-lanes");
  const toggle = document.querySelector("#lane-motion");
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const canHover = matchMedia("(hover: hover)");
  let paused = reducedMotion.matches;
  board.innerHTML = taskStates.map(state => '<section class="lane ' + state + '" aria-labelledby="lane-' + state +
    '"><header><h3 id="lane-' + state + '"><span aria-hidden="true">' + states[state][0] + '</span>' +
    states[state][1] + '</h3><span class="lane-count">0</span><div class="lane-controls" hidden>' +
    '<button type="button" data-direction="-1" aria-label="' + states[state][1] + '向左滚动">‹</button>' +
    '<button type="button" data-direction="1" aria-label="' + states[state][1] + '向右滚动">›</button></div></header>' +
    '<div class="lane-track" role="group" aria-labelledby="lane-' + state + '"></div></section>').join("");
  const view = new IntersectionObserver(entries => {
    for (const entry of entries) entry.target.dataset.visible = String(entry.isIntersecting);
  });
  const lanes = Array.from(board.querySelectorAll(".lane"), (element, index) => {
    const track = element.querySelector(".lane-track");
    const controls = element.querySelector(".lane-controls");
    const buttons = [...controls.querySelectorAll("button")];
    const lane = {element, track, count:element.querySelector(".lane-count"), state:taskStates[index],
      markup:"", until:performance.now() + 1600, rollOverAt:0, limit:0, touching:false};
    function updateControls() {
      lane.limit = Math.max(0, track.scrollWidth - track.clientWidth);
      controls.hidden = lane.limit <= 1;
      track.tabIndex = lane.limit > 1 ? 0 : -1;
      buttons[0].setAttribute("aria-disabled", String(track.scrollLeft <= 1));
      buttons[1].setAttribute("aria-disabled", String(track.scrollLeft >= lane.limit - 1));
    }
    function manual() {
      lane.until = performance.now() + 4500;
      lane.rollOverAt = 0;
    }
    function move(direction) {
      manual();
      track.scrollBy({left: direction * track.clientWidth * 0.82,
        behavior: reducedMotion.matches ? "instant" : "smooth"});
    }
    controls.addEventListener("click", event => {
      const button = event.target.closest("button");
      if (!button || button.getAttribute("aria-disabled") === "true") return;
      move(Number(button.dataset.direction));
    });
    track.addEventListener("scroll", updateControls, {passive:true});
    track.addEventListener("wheel", manual, {passive:true});
    track.addEventListener("keydown", event => {
      if (event.target !== track || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      move(event.key === "ArrowLeft" ? -1 : 1);
    });
    track.addEventListener("pointerdown", event => {
      if (event.pointerType === "touch") lane.touching = true;
      manual();
    }, {passive:true});
    for (const name of ["pointerup", "pointercancel"]) {
      track.addEventListener(name, () => { lane.touching = false; manual(); }, {passive:true});
    }
    view.observe(element);
    new ResizeObserver(updateControls).observe(track);
    lane.updateControls = updateControls;
    return lane;
  });
  function updateToggle() {
    toggle.textContent = paused ? "开启自动滚动" : "暂停自动滚动";
  }
  toggle.addEventListener("click", () => { paused = !paused; updateToggle(); });
  reducedMotion.addEventListener("change", event => {
    if (event.matches) { paused = true; updateToggle(); }
  });
  updateToggle();
  setInterval(() => {
    if (paused || document.hidden) return;
    const now = performance.now();
    for (const lane of lanes) {
      const {element, track} = lane;
      if (lane.limit <= 1 || element.dataset.visible !== "true" || lane.touching || now < lane.until ||
          element.matches(":focus-within") || (canHover.matches && element.matches(":hover"))) continue;
      if (track.scrollLeft < lane.limit - 1) {
        track.scrollLeft += 1;
        lane.rollOverAt = 0;
      } else if (!lane.rollOverAt) {
        lane.rollOverAt = now + 1800;
      } else if (now >= lane.rollOverAt) {
        track.scrollLeft = 0;
        lane.until = now + 1200;
        lane.rollOverAt = 0;
      }
    }
  }, 50);

  let workingBlocked = null;
  return (tasks, machines, exhausted = false) => {
    if (workingBlocked !== exhausted) {
      workingBlocked = exhausted;
      const workingLane = lanes.find(lane => lane.state === "working");
      if (workingLane) {
        const [icon, label] = exhausted ? ["⊘", "阻断"] : states.working;
        workingLane.element.querySelector("#lane-working").innerHTML = '<span aria-hidden="true">' + icon + '</span>' + label;
        const buttons = workingLane.element.querySelectorAll(".lane-controls button");
        if (buttons[0]) buttons[0].setAttribute("aria-label", label + "向左滚动");
        if (buttons[1]) buttons[1].setAttribute("aria-label", label + "向右滚动");
      }
    }
    const byId = new Map(machines.map(machine => [machine.id, machine.label]));
    const active = board.contains(document.activeElement) ? document.activeElement : null;
    const taskLink = active?.closest(".work-card")?.getAttribute("href");
    for (const lane of lanes) {
      const {state, track, count, updateControls, element} = lane;
      const matches = tasks.filter(task => task.state === state);
      const markup = matches.map(task => {
        const detail = taskStep(task);
        const machine = owner ? byId.get(task.machine_id) || "按默认节点调度" : "";
        const title = escapeText(task.title);
        return '<a class="work-card" href="' + taskHref(task, owner) + '"><h4 title="' + title + '">' + title +
          '</h4>' + (detail ? '<span class="rail-detail" title="' + escapeText(detail) + '">' +
          escapeText(detail) + '</span>' : "") +
          (machine ? '<span class="rail-detail" title="' + escapeText(machine) + '">' + escapeText(machine) + '</span>' : "") +
          (task.codex_usage ? '<span class="task-usage-line">' + taskUsageLine(task.codex_usage) + '</span>' : "") +
          '<div class="rail-progress">' + (task.steps_total ?
            '<small>' + task.steps_done + '/' + task.steps_total + ' 步</small>' : "") +
          '<div class="meter">' + meter("估算进度", task.estimate) + '</div></div></a>';
      }).join("") || '<p class="lane-empty">暂无任务</p>';
      if (lane.markup === markup) continue;
      const offset = track.scrollLeft;
      track.innerHTML = markup;
      track.scrollLeft = offset;
      element.classList.toggle("lane-empty-state", !matches.length);
      count.textContent = matches.length;
      lane.markup = markup;
      updateControls();
    }
    if (taskLink && !active.isConnected) {
      [...board.querySelectorAll(".work-card")].find(link => link.getAttribute("href") === taskLink)?.focus({preventScroll:true});
    }
  };
}

function renderMachineCards(machines, tasks, owner) {
  const area = document.querySelector("#machines");
  const focusedId = area.contains(document.activeElement) ? document.activeElement.dataset.telemetry : "";
  const sorted = [...machines].sort((left, right) =>
    Number(Boolean(right.sampled)) - Number(Boolean(left.sampled)) ||
    Number(onlineStates.has(right.state)) - Number(onlineStates.has(left.state)));
  area.innerHTML = sorted.length ? sorted.map(machine => {
    const assigned = owner ? tasks.filter(task => task.machine_id === machine.id) : [];
    const hasAgents = Number.isInteger(machine.codex_active_main) && Number.isInteger(machine.codex_active_subagents);
    return '<article class="device card"><div class="device-title"><h3>' + escapeText(machine.label) + '</h3>' +
      badge(machine.state) + '</div>' +
      (owner ? '<p class="hint">' + escapeText(machine.worker_name) + (machine.default ? " · 默认节点" : "") + '</p>' : '') +
      hardwareSummary(machine) +
      '<div class="device-load">' + [["CPU", machine.cpu], ["内存", machine.memory], ["磁盘", machine.disk]]
        .map(([label, value]) => '<div>' + meter(label, value) + '</div>').join("") + '</div><div class="device-meta">' +
      (hasAgents ? '<span>主代理 ' + machine.codex_active_main + ' · 子代理 ' + machine.codex_active_subagents + '</span>' : '') +
      (typeof machine.in_use === "boolean" ? '<span title="近 5 分钟的键鼠活动">' +
        (machine.in_use ? "键鼠活跃" : "键鼠空闲") + '</span>' : '') +
      (machine.state === "reporting" && machine.relay_online === false ? '<span>Relay 离线</span>' : '') +
      (owner && ["setup", "relay_busy"].includes(machine.state) ? '<p class="hint">看板隔离执行环境待接入</p>' : '') +
      '<span>' + (machine.sampled ? "采样 " + date(machine.sampled) : "等待负载上报") + '</span></div>' +
      (owner ? '<div class="assigned">' + (assigned.length ? assigned.map(task =>
        '<a href="' + base + 'manage/' + task.id + '">' + escapeText(task.title) + '</a>').join("") :
        '<span class="hint">暂无显式绑定</span>') + '</div><button class="button" type="button" data-telemetry="' +
        machine.id + '">复制上报令牌</button>' : '') + '</article>';
  }).join("") : '<p class="muted">暂无已录入设备。</p>';
  if (focusedId) {
    Array.from(area.querySelectorAll("button[data-telemetry]")).find(button => button.dataset.telemetry === focusedId)
      ?.focus({preventScroll: true});
  }
}

function dashboardStatus(text, state, detail = "") {
  const status = document.querySelector("#dashboard-status");
  if (status.textContent !== text) status.textContent = text;
  status.dataset.state = state;
  status.title = detail;
}

async function showDashboard(owner) {
  main.classList.add("dashboard-page");
  main.innerHTML = '<div class="dashboard"><header class="dash-hero"><div class="dash-heading"><h1 id="dashboard-title">' +
    (owner ? "调度看板" : "任务看板") + '</h1><p id="dashboard-status" class="sync-status">' +
    '正在同步…</p></div><div id="metrics" class="overview-metrics"></div>' +
    '<dl id="subscription-summary" aria-label="订阅信息" hidden></dl>' +
    '<section id="quota-usage" aria-label="Codex 剩余额度"></section></header>' +
    '<nav class="dash-links" aria-label="看板区块"><a href="#task-board">任务进度</a><a href="#usage">Codex 用量</a>' +
    '<a href="#devices">算力设备</a>' + (owner ? '<a href="#machine-entry">录入设备</a>' : '') + '</nav>' +
    '<div class="dash-layout"><section class="dash-section" id="task-board" aria-labelledby="tasks-heading">' +
    '<div class="section-title"><h2 id="tasks-heading">任务进度</h2><div class="buttons task-board-actions">' +
    '<button class="button" id="lane-motion" type="button" aria-controls="task-lanes">暂停自动滚动</button>' +
    '<a class="button primary" href="' + base + (owner ? "manage/all" : "all") + '">全部任务</a></div></div>' +
    '<div id="task-lanes" class="task-lanes"></div></section>' +
    '<section class="dash-section usage-panel" id="usage" aria-labelledby="usage-heading">' +
    '<div class="section-title"><h2 id="usage-heading">Codex 用量</h2><span id="usage-status" class="sync-status">等待上报</span></div>' +
    '<div id="usage-values" class="usage-metrics"></div><p id="usage-context" class="hint"></p></section>' +
    '<section class="dash-section" id="devices" aria-labelledby="devices-heading">' +
    '<div class="section-title"><h2 id="devices-heading">算力设备</h2></div>' +
    '<div id="machines" class="devices"></div></section></div>' + (owner ?
      '<section class="card" id="machine-entry"><h2>录入设备</h2><form id="machine-form" class="machine-form">' +
      '<label>公开显示名称<input name="label" maxlength="80" required placeholder="例如 LA 构建节点"></label>' +
      '<label>Relay 节点名<input name="worker_name" list="node-names" maxlength="64" required placeholder="例如 build-linux">' +
      '<datalist id="node-names"></datalist></label><label>用途<select name="mode">' +
      '<option value="relay">执行作业</option><option value="reporter">上报状态</option></select></label>' +
      '<div><button type="submit" class="button primary">录入设备</button></div>' +
      '<p class="fail" role="alert" hidden></p></form></section>' : '') + '</div>';
  const renderTaskLanes = setupTaskLanes(owner);
  const signatures = new Map();
  function changed(key, value) {
    const next = JSON.stringify(value);
    if (signatures.get(key) === next) return false;
    signatures.set(key, next);
    return true;
  }
  let refreshing = false;
  let nextUpdateAt = 0;
  let refreshTimer;
  let lastError = "";
  function updateCountdown() {
    const countdown = document.querySelector("#quota-countdown");
    if (countdown) {
      const next = formatCountdown(currentQuota?.subscription_expires_at);
      if (countdown.textContent !== next) countdown.textContent = next;
    }
    if (refreshing) return;
    const seconds = Math.max(0, Math.ceil((nextUpdateAt - Date.now()) / 1000));
    const label = lastError ? "更新失败 · " + seconds + " 秒后重试" : "下次更新 " + seconds + " 秒";
    dashboardStatus(label, lastError ? "waiting" : "live", lastError);
  }
  async function refresh() {
    if (refreshing) return;
    clearTimeout(refreshTimer);
    refreshing = true;
    dashboardStatus("正在更新…", "loading");
    try {
      const data = await json(owner ? "scheduler" : "dashboard");
      applyQuota(data.quota);
      renderQuotaUsage(data.quota_usage);
      const exhausted = isQuotaExhausted(data.quota);
      if (changed("overview", [data.quota ?? null, data.tasks.map(task => task.state),
        data.machines.map(machine => [machine.state, machine.job_active]), data.working_agents,
        data.codex_active_agents, data.codex_active_main, data.codex_active_subagents])) renderOverview(data, owner);
      if (changed("usage", data.codex_usage ?? null)) renderUsage(data.codex_usage);
      const labels = owner ? data.machines.map(machine => [machine.id, machine.label]) : [];
      if (changed("tasks", [exhausted, data.tasks, labels])) renderTaskLanes(data.tasks, data.machines, exhausted);
      const assigned = owner ? data.tasks.map(task => [task.id, task.machine_id, task.title]) : [];
      if (changed("machines", [data.machines, assigned])) renderMachineCards(data.machines, data.tasks, owner);
      if (owner && changed("candidates", data.candidates)) {
        document.querySelector("#node-names").innerHTML = data.candidates.map(name =>
          '<option value="' + escapeText(name) + '"></option>').join("");
      }
      lastError = "";
    } catch (error) {
      lastError = error.message;
    } finally {
      refreshing = false;
      nextUpdateAt = Date.now() + refreshInterval;
      updateCountdown();
      refreshTimer = setTimeout(refresh, refreshInterval);
    }
  }
  if (owner) {
    action(document.querySelector("#machine-form"), async form => {
      const data = new FormData(form);
      await json("machines", {label: data.get("label"), worker_name: data.get("worker_name"), mode: data.get("mode")});
      form.reset();
      notice("设备已录入");
      await refresh();
    });
    document.querySelector("#machines").addEventListener("click", async event => {
      const button = event.target.closest("button[data-telemetry]");
      if (!button) return;
      try { await copy((await json("machines/" + button.dataset.telemetry + "/telemetry")).token); }
      catch (error) { notice(error.message); }
    });
  }
  await refresh();
  const anchor = ["#task-board", "#usage", "#devices", "#machine-entry"].includes(location.hash);
  if (anchor) document.getElementById(location.hash.slice(1))?.scrollIntoView();
  setInterval(updateCountdown, 250);
}

function files(items) {
  if (!items.length) return "";
  return '<ul class="file-list">' + items.map(item =>
    '<li><span>' + escapeText(item.name) + '<small class="hint">' + byteLabel(item.size) + '</small></span>' +
    '<button class="button" type="button" data-file="' + item.id + '" data-name="' + escapeText(item.name) + '">下载</button></li>'
  ).join("") + "</ul>";
}

async function download(button) {
  button.disabled = true;
  try {
    const { url } = await json("tasks/" + taskId + "/files/" + button.dataset.file + "/link");
    const link = document.createElement("a");
    link.href = url;
    link.download = button.dataset.name;
    document.body.append(link);
    link.click();
    link.remove();
  } catch (error) { notice(error.message); }
  finally { button.disabled = false; }
}

function drawProgress(task) {
  current = task;
  if ("quota" in task) applyQuota(task.quota);
  document.title = task.title + " · " + siteTitle;
  document.querySelector("h1").textContent = task.title;
  document.querySelector("#task-meta").innerHTML = badge(task.state) +
    ' <span class="time">' + date(task.updated) + "</span>" +
    (Number.isInteger(task.estimate) ? '<span class="badge">估算 ' + task.estimate + '%</span>' : '');
  document.querySelector("#steps").innerHTML = task.steps?.length ?
    '<ol class="step-list">' + task.steps.map(step => '<li class="step-' + escapeText(step.state) +
      '"><span>' + escapeText(step.label) + '</span><small>' + stepStates[step.state] + '</small></li>').join("") +
      '</ol>' : '<p class="muted">等待步骤更新。</p>';
  const usage = document.querySelector("#task-usage");
  usage.hidden = !task.codex_usage;
  if (task.codex_usage) {
    const open = usage.querySelector("details")?.open;
    usage.innerHTML = '<h2>Codex 用量</h2><p class="task-usage-line">' + taskUsageLine(task.codex_usage) +
      '</p><details' + (open ? ' open' : '') + '><summary>按领取会话查看</summary><ol class="task-usage-sessions">' +
      task.codex_usage.by_session.map((row, index) => '<li><span>会话 ' + (index + 1) +
        '</span><strong>' + usageLine(row, exact) + '</strong></li>').join("") + '</ol></details>';
  }
  document.querySelector("#history").innerHTML = task.updates.length ? task.updates.map(event =>
    '<article class="event"><div class="event-head">' + badge(event.state) +
    '<span class="time">' + date(event.created) + "</span></div>" + markdown(event.body) + "</article>"
  ).join("") : '<p class="muted">有进展时会出现在这里。</p>';
}

function drawTask(task) {
  const open = new Set(Array.from(document.querySelectorAll("details[data-run][open]"), el => el.dataset.run));
  drawProgress(task);
  const editor = document.querySelector("#plan-form");
  if (editor.dataset.dirty !== "true" && editor.dataset.revision !== String(task.plan_revision)) {
    fillPlan(editor, task);
  }
  document.querySelector("#source").innerHTML = '<h2>任务内容</h2>' + markdown(task.body) +
    (task.github ? '<a class="link-block" href="' + escapeText(task.github) + '" target="_blank" rel="noopener noreferrer">' +
      escapeText(task.github) + "</a>" : "") + files(task.files);
  const compute = document.querySelector("#runs");
  document.querySelector("#assigned-machine").textContent = task.machine_label || "按默认节点调度";
  compute.innerHTML = task.runs.length ? task.runs.map(run =>
    '<div class="run"><div class="buttons">' + badge(run.state) + ' <span class="time">' +
    date(run.created) + (run.exit_code !== null ? " · 退出 " + escapeText(run.exit_code) : "") + "</span></div>" +
    (run.output ? '<details data-run="' + run.id + '"' + (open.has(run.id) ? " open" : "") +
      '><summary>运行日志</summary><pre>' + escapeText(run.output) + "</pre></details>" : "") + "</div>"
  ).join("") : '<p class="hint">可把任务包交给 LA 节点运行。</p>';
}

function stepRow(step = {label: "", state: "pending"}) {
  return '<div class="step-editor-row"><label>步骤<input data-step-label maxlength="180" required value="' +
    escapeText(step.label) + '"></label><label>状态<select data-step-state>' +
    Object.entries(stepStates).map(([value, name]) => '<option value="' + value + '"' +
      (value === step.state ? " selected" : "") + '>' + name + '</option>').join("") +
    '</select></label><button class="button" type="button" data-remove-step>移除</button></div>';
}

function fillPlan(form, task) {
  form.querySelector("#step-editor").innerHTML = task.steps.map(stepRow).join("");
  form.dataset.revision = String(task.plan_revision);
  form.dataset.dirty = "false";
}

function planForm() {
  return '<section class="card"><h2>公开步骤</h2><div id="steps"></div>' +
    '<details><summary>编辑公开步骤</summary><form id="plan-form">' +
    '<div id="step-editor" class="step-editor"></div><p class="fail" role="alert" hidden></p>' +
    '<div class="buttons"><button type="button" class="button" data-add-step>添加步骤</button>' +
    '<button type="button" class="button" data-reset-plan>读取最新步骤</button>' +
    '<button type="submit" class="button primary">保存公开步骤</button></div></form></details></section>';
}

function taskEditForm() {
  return '<form id="task-edit" class="card task-edit" aria-labelledby="task-edit-heading" hidden>' +
    '<h2 id="task-edit-heading">编辑任务</h2><fieldset><div class="task-edit-names">' +
    '<label>管理名称<input name="title" maxlength="180" required></label>' +
    '<label>公开名称<input name="public_title" maxlength="180" placeholder="留空时显示「任务进度」"></label></div>' +
    '<label>任务说明 <span class="hint">仅管理端可见，支持 Markdown</span>' +
    '<textarea class="long" name="body" maxlength="100000"></textarea></label>' +
    '<label>GitHub PR 或 Issue<input name="github" type="url" maxlength="2048" placeholder="https://github.com/…"></label>' +
    '<p class="hint">请保留说明、链接或已有附件中的至少一项。</p>' +
    '<div class="buttons"><button type="submit" class="button primary">保存任务</button>' +
    '<button type="button" class="button" id="cancel-task-edit">取消</button>' +
    '<button type="button" class="button" id="reload-task-edit" hidden>放弃草稿并载入最新内容</button></div>' +
    '</fieldset><p class="fail" role="alert" hidden></p></form>';
}

function setupTaskEditor(prefix) {
  const form = document.querySelector("#task-edit");
  const fields = ["title", "public_title", "body", "github"];
  const trigger = document.querySelector("#edit-task");
  const reload = form.querySelector("#reload-task-edit");
  const fieldset = form.querySelector("fieldset");
  let draftBase;
  let initialValues;
  function fill(task) {
    draftBase = task;
    for (const name of fields) form.elements[name].value = task[name];
    initialValues = fields.map(name => form.elements[name].value);
    form.dataset.revision = task.content_revision;
    reload.hidden = true;
    form.querySelector(".fail").hidden = true;
    form.elements.title.focus();
  }
  function close() {
    form.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    trigger.focus();
  }
  trigger.addEventListener("click", () => {
    if (!form.hidden) return close();
    form.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    fill(current);
  });
  form.querySelector("#cancel-task-edit").addEventListener("click", close);
  reload.addEventListener("click", async () => {
    fieldset.disabled = trigger.disabled = true;
    try {
      const latest = await json("tasks/" + taskId);
      if (latest.version >= current.version) drawTask(latest);
      fieldset.disabled = false;
      fill(current);
    } catch (error) { notice(error.message); }
    finally { fieldset.disabled = trigger.disabled = false; }
  });
  action(form, async () => {
    const values = Object.fromEntries(fields.map((name, index) => {
      const value = form.elements[name].value;
      return [name, value === initialValues[index] ? draftBase[name] : value];
    }));
    fieldset.disabled = trigger.disabled = true;
    try {
      const saved = await json(prefix + "edit", {...values, revision: form.dataset.revision});
      if (saved.version >= current.version) drawTask(saved);
    } catch (error) {
      if (error.status === 409) reload.hidden = false;
      throw error;
    } finally {
      fieldset.disabled = trigger.disabled = false;
    }
    close();
    notice("任务已保存");
  });
}

function detailForm() {
  return '<section class="card"><h2>更新任务</h2><form id="progress">' +
    '<label>状态<select name="state"><option value="">沿用当前状态</option>' +
    ["waiting", "working", "reply", "completed"].map(key => '<option value="' + key + '">' + states[key][1] + "</option>").join("") +
    '</select></label><label>估算进度（%）<input type="number" name="estimate" min="0" max="100" placeholder="选填"></label>' +
    '<label>公开进度<textarea name="body" maxlength="100000" placeholder="正在做什么，或在等什么"></textarea></label>' +
    '<p class="fail" role="alert" hidden></p><div><button type="submit" class="button primary">发进度</button></div></form>' +
    '<details><summary>补充任务附件</summary><form id="inputs"><label class="file-field">附件<input type="file" name="files" multiple></label>' +
    '<p class="fail" role="alert" hidden></p><div><button type="submit" class="button">添加附件</button></div></form></details></section>';
}

function computeForm() {
  return '<details><summary>发起运行</summary><form id="run"><p class="hint">ZIP 解包到工作目录，日志在管理页查看。</p>' +
    '<label>命令<textarea name="command" required maxlength="6000" placeholder="python build.py"></textarea></label>' +
    '<label>超时秒数<input type="number" name="timeout" value="300" min="5" max="3600" required></label>' +
    '<p class="fail" role="alert" hidden></p><div><button type="submit" class="button">运行</button></div></form></details>';
}

async function showTask(task) {
  main.innerHTML = '<section><div class="heading"><div>' +
    '<h1></h1><div id="task-meta" class="buttons"></div></div>' +
    '<div class="buttons"><a class="button" href="/tasks/manage/all">任务列表</a>' +
    '<a class="button" href="/tasks/t/' + taskId + '">查看公开进度</a>' +
    '<button id="share" class="button" type="button">复制进度链接</button>' +
    '<button id="edit-task" type="button" class="button primary" aria-controls="task-edit" aria-expanded="false">编辑任务</button>' +
    '</div></div>' + taskEditForm() + '<div class="grid"><div class="stack">' +
    '<section class="card" id="source"></section>' + planForm() +
    '<section class="card" id="task-usage" hidden></section>' +
    '<section class="card"><h2>进度记录</h2><div id="history"></div></section>' +
    '</div><aside class="stack">' + detailForm() +
    '<section class="card"><h2>算力运行</h2><p id="assigned-machine" class="hint"></p><div id="runs"></div>' + computeForm() + "</section></aside>" +
    "</div></section>";
  document.querySelector("#share").addEventListener("click", () => copy(current.share_url));
  main.addEventListener("click", event => {
    const button = event.target.closest("button[data-file]");
    if (button) download(button);
  });
  drawTask(task);
  const prefix = "tasks/" + taskId + "/";
  setupTaskEditor(prefix);
  const editor = document.querySelector("#plan-form");
  editor.addEventListener("input", () => { editor.dataset.dirty = "true"; });
  editor.addEventListener("click", async event => {
    if (event.target.closest("[data-add-step]")) {
      const rows = editor.querySelector("#step-editor");
      rows.insertAdjacentHTML("beforeend", stepRow());
      rows.lastElementChild.querySelector("input").focus();
      editor.dataset.dirty = "true";
    } else if (event.target.closest("[data-remove-step]")) {
      event.target.closest(".step-editor-row").remove();
      editor.dataset.dirty = "true";
    } else if (event.target.closest("[data-reset-plan]")) {
      try {
        fillPlan(editor, await json("tasks/" + taskId));
        editor.querySelector(".fail").hidden = true;
      } catch (error) { notice(error.message); }
    }
  });
  action(editor, async form => {
    const steps = Array.from(form.querySelectorAll(".step-editor-row"), row => ({
      label: row.querySelector("[data-step-label]").value, state: row.querySelector("[data-step-state]").value
    }));
    const plan = await json(prefix + "plan", {revision: Number(form.dataset.revision), steps});
    form.dataset.revision = String(plan.revision);
    form.dataset.dirty = "false";
    notice("公开步骤已更新");
  });
  action(document.querySelector("#progress"), async form => {
    const data = new FormData(form);
    const estimate = data.get("estimate");
    await json(prefix + "updates", { body: data.get("body"), state: data.get("state"),
      ...(estimate !== "" ? {estimate: Number(estimate)} : {}) });
    form.reset();
    notice("进度已发布");
  });
  action(document.querySelector("#inputs"), async form => {
    await json(prefix + "inputs", { files: await upload(form.elements.files) });
    form.reset();
    notice("附件已添加");
  });
  action(document.querySelector("#run"), async form => {
    const data = new FormData(form);
    const run = await json(prefix + "runs", { command: data.get("command"), timeout: Number(data.get("timeout")) });
    notice(run.state === "unknown" ? "运行状态待核对" : "作业已提交");
  });
  while (true) {
    try {
      const response = await api("tasks/" + taskId + "?after=" + current.version);
      if (response.status === 200) {
        const latest = await response.json();
        if (latest.version > current.version) drawTask(latest);
      }
    } catch (error) {
      if (error.status === 401 || error.status === 403) throw error;
      await sleep(2500);
    }
  }
}

function navigation(session) {
  const currentPage = match => match ? ' aria-current="page"' : "";
  nav.innerHTML = '<a class="button" href="/tasks/"' + currentPage(!page && !incoming) + '>公开看板</a>' +
    '<a class="button primary" href="/tasks/new"' + currentPage(page === "new") + '>提交任务</a>' +
    '<a class="button" href="/tasks/manage"' + currentPage(page === "manage") + '>管理</a>' +
    (session?.role === "owner" && manage ? '<button id="invite" type="button" class="button">复制邀请链接</button>' : "");
  document.querySelector("#invite")?.addEventListener("click", () => copy(session.invite_url));
}

async function showAllTasks(owner) {
  document.title = "全部任务 · " + siteTitle;
  const boardHref = base + (owner ? "manage" : "");
  main.innerHTML = '<section class="all-tasks"><div class="heading"><h1>全部任务</h1>' +
    '<a class="button" href="' + boardHref + '">返回看板</a></div>' +
    '<div class="task-filters card"><label>搜索任务<input id="task-search" type="search" maxlength="120" ' +
    'placeholder="名称、步骤或进度说明"></label><label>任务状态<select id="task-status"><option value="">全部状态</option>' +
    taskListOrder.map(state => '<option value="' + state + '">' + states[state][1] + '</option>').join("") +
    '</select></label><button class="button" id="clear-task-filters" type="button" disabled>清除筛选</button></div>' +
    '<p class="hint" id="task-list-status" role="status">正在加载任务…</p><div id="all-task-results" class="task-results"></div></section>';
  const search = document.querySelector("#task-search");
  const status = document.querySelector("#task-status");
  const reset = document.querySelector("#clear-task-filters");
  const result = document.querySelector("#all-task-results");
  const message = document.querySelector("#task-list-status");
  let tasks;
  let loadError = false;
  const normal = text => text.normalize("NFKC").toLowerCase();
  function render() {
    const query = normal(search.value.trim());
    reset.disabled = !search.value && !status.value;
    if (!tasks) return;
    const matches = tasks.filter(task => (!status.value || task.state === status.value) &&
      (!query || [task.title, task.step?.label, task.note].some(value => value && normal(value).includes(query))));
    message.textContent = (matches.length === tasks.length ? "共 " + tasks.length + " 项任务" :
      "显示 " + matches.length + " / " + tasks.length + " 项任务") + (loadError ? " · 更新暂缓" : "");
    const active = result.contains(document.activeElement) ? document.activeElement : null;
    result.innerHTML = taskListOrder.map(state => {
      const group = matches.filter(task => task.state === state);
      if (!group.length) return "";
      return '<section class="task-list" aria-labelledby="list-' + state + '"><div class="list-head"><h2 id="list-' +
        state + '">' + badge(state) + '</h2><span>' + group.length + ' 项</span></div>' +
        group.map(task => '<a class="task-row all-task-row" href="' + taskHref(task, owner) + '">' +
          '<div><strong class="task-title">' + escapeText(task.title) + '</strong>' +
          (task.step ? '<span class="task-row-step">' + escapeText(taskStep(task)) + '</span>' : "") +
          (task.codex_usage ? '<span class="task-usage-line">' + taskUsageLine(task.codex_usage) + '</span>' : "") +
          (task.note ? '<span class="task-note">' + escapeText(task.note) + '</span>' : "") + '</div>' +
          '<div class="task-row-progress"><div class="meter">' + meter("估算进度", task.estimate) + '</div>' +
          (task.steps_total ? '<small class="hint">已完成 ' + task.steps_done + '/' + task.steps_total + ' 步</small>' : "") +
          '</div></a>').join("") + '</section>';
    }).join("") || '<p class="empty card">' + (tasks.length ? "没有符合条件的任务" : "暂无任务") + '</p>';
    if (active) [...result.querySelectorAll("a")].find(link => link.href === active.href)?.focus({preventScroll:true});
  }
  search.addEventListener("input", event => { if (!event.isComposing) render(); });
  search.addEventListener("compositionend", render);
  status.addEventListener("change", render);
  reset.addEventListener("click", () => { search.value = ""; status.value = ""; render(); search.focus(); });
  let last = "";
  async function refresh() {
    try {
      const data = await json(owner ? "scheduler" : "dashboard");
      const wasExhausted = isQuotaExhausted();
      applyQuota(data.quota);
      const exhausted = isQuotaExhausted(data.quota);
      const workingOption = status.querySelector('option[value="working"]');
      if (workingOption) workingOption.textContent = exhausted ? "阻断" : states.working[1];
      const signature = JSON.stringify([exhausted, data.tasks]);
      if (signature !== last || loadError || wasExhausted !== exhausted) {
        tasks = data.tasks;
        loadError = false;
        last = signature;
        render();
      }
    } catch {
      if (tasks && !loadError) message.textContent += " · 更新暂缓";
      if (!tasks) message.textContent = "任务暂未加载，20 秒后重试。";
      loadError = true;
    } finally {
      setTimeout(refresh, refreshInterval);
    }
  }
  await refresh();
}

async function showPublic(task) {
  main.innerHTML = '<section class="narrow"><div class="heading"><div><h1></h1><div id="task-meta" class="buttons"></div></div>' +
    '<div class="buttons"><button id="share" class="button" type="button">复制进度链接</button>' +
    '<a class="button" href="/tasks/manage/' + taskId + '">管理此任务</a></div></div>' +
    '<div class="stack"><section class="card"><h2>公开步骤</h2><div id="steps"></div></section>' +
    '<section class="card" id="task-usage" hidden></section>' +
    '<section class="card"><h2>进度记录</h2><div id="history"></div></section></div></section>';
  document.querySelector("#share").addEventListener("click", () => copy(current.share_url));
  drawProgress(task);
  while (true) {
    await sleep(refreshInterval);
    try {
      const updated = await json("progress/" + taskId);
      if (JSON.stringify(updated) !== JSON.stringify(current)) drawProgress(updated);
    } catch (error) {
      if (error.status === 404) throw error;
    }
  }
}

async function begin() {
  navigation();
  if (publicTask) return showPublic(await json("progress/" + taskId));
  if (page === "all") {
    token = "";
    return showAllTasks(false);
  }
  if (!page && !incoming) {
    token = "";
    return showDashboard(false);
  }
  const session = await json("session");
  const owner = session.role === "owner";
  storage.set(owner ? "owner" : "submit", token);
  if (!page) {
    location.replace(base + (owner ? "manage" : "new"));
  } else if (manage) {
    if (!owner) throw new Error("请输入管理令牌");
    navigation(session);
    if (page === "manage/all") return showAllTasks(true);
    if (taskId) return showTask(await json("tasks/" + taskId));
    return showDashboard(true);
  } else {
    showNew(owner);
  }
}

begin().catch(error => {
  if (publicTask) {
    main.innerHTML = '<section class="narrow card"><h1>进度暂不可用</h1><p class="muted">' +
      escapeText(error.message) + '</p><a class="button" href="/tasks/">返回看板</a></section>';
    return;
  }
  main.innerHTML = '<section class="narrow card"><h1>打开任务板</h1><p class="muted">' + escapeText(error.message) + '</p>' +
    '<form id="login"><label>访问令牌<input name="token" type="password" required autocomplete="off"></label>' +
    '<p class="fail" role="alert" hidden></p><div><button type="submit" class="button primary">打开</button></div></form></section>';
  action(document.querySelector("#login"), async form => {
    const value = form.elements.token.value.trim();
    if (!/^[a-f0-9]{64}$/.test(value)) throw new Error("令牌格式不正确");
    location.hash = "token=" + value;
    location.reload();
  });
});
