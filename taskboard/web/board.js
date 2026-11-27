"use strict";

const base = "/tasks/";
const main = document.querySelector("#main");
const nav = document.querySelector("#nav");
const toast = document.querySelector("#toast");
const taskId = location.pathname.match(/^\/tasks\/t\/([a-f0-9]{32})\/?$/)?.[1];
const incoming = new URLSearchParams(location.hash.slice(1)).get("token");
const storage = {
  get(key) { try { return sessionStorage.getItem("tasks:" + key); } catch { return null; } },
  set(key, value) { try { sessionStorage.setItem("tasks:" + key, value); } catch { /* tab storage disabled */ } },
};
let token = incoming || storage.get("owner") || storage.get(taskId || "invite") || "";
let current;
let toastTimer;
if (incoming) history.replaceState(null, "", location.pathname + location.search);

const states = {
  waiting: ["◷", "待接手"], working: ["◉", "进行中"], reply: ["◆", "等反馈"], delivered: ["✓", "已交付"],
  submitting: ["◷", "正在提交"], pending: ["◷", "等待节点"], running: ["◉", "运行中"],
  done: ["✓", "运行结束"], error: ["!", "运行失败"], unknown: ["?", "状态待核对"],
};
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
});
const escapeText = (value = "") => String(value).replace(/[&<>"']/g, char =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const date = (seconds) => clock.format(new Date(seconds * 1000));
const byteLabel = (size) => size < 1024 ? size + " B" :
  size < 1048576 ? (size / 1024).toFixed(1) + " KiB" : (size / 1048576).toFixed(1) + " MiB";
const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms));

function badge(state) {
  const label = states[state] || states.unknown;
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
  headers.set("Authorization", "Bearer " + token);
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
  main.innerHTML = '<section class="narrow"><div class="heading"><div><h1>提交任务</h1>' +
    '<p class="muted">写一段说明、贴 GitHub 链接或上传任务包，任选一种就能提交。</p></div></div>' +
    '<form id="create" class="card"><label>标题 <span class="hint">可选</span>' +
    '<input name="title" maxlength="180" placeholder="给任务起个名字"></label>' +
    '<label>说明 <span class="hint">支持 Markdown</span><textarea class="long" name="body" maxlength="100000" placeholder="说说你想做什么"></textarea></label>' +
    '<label>GitHub PR 或 Issue<input type="url" name="github" maxlength="2048" placeholder="https://github.com/…"></label>' +
    '<label class="file-field">任务包或附件<input name="files" type="file" multiple><span class="hint">每个文件最多 64 MiB</span></label>' +
    '<p class="fail" role="alert" hidden></p><div class="buttons"><button type="submit" class="button primary">提交任务</button>' +
    (owner ? '<a class="button" href="/tasks/">返回列表</a>' : "") + "</div></form></section>";
  action(document.querySelector("#create"), async form => {
    const data = new FormData(form);
    const created = await json("tasks", {
      title: data.get("title"), body: data.get("body"), github: data.get("github"), files: await upload(form.elements.files),
    });
    location.assign(created.share_url);
  });
}

async function showBoard() {
  main.innerHTML = '<section><div class="heading"><div><h1>任务</h1><p id="compute-state" class="muted"></p></div></div>' +
    '<div class="task-list"><div class="list-head"><span>最近更新</span><span id="count"></span></div>' +
    '<div id="rows"><p class="empty">正在加载…</p></div></div></section>';
  const rows = document.querySelector("#rows");
  let signature = "";
  async function load() {
    const { tasks } = await json("tasks");
    const next = JSON.stringify(tasks);
    if (next === signature) return;
    signature = next;
    document.querySelector("#count").textContent = tasks.length + " 项";
    rows.innerHTML = tasks.length ? tasks.map(task =>
      '<a class="task-row" href="' + base + "t/" + task.id + '"><span><span class="task-title">' + escapeText(task.title) +
      '</span><span class="task-note">' + escapeText(task.note || "等待进展") + '</span></span><span class="row-meta">' +
      badge(task.state) + '<span class="time">' + date(task.updated) + "</span></span></a>"
    ).join("") : '<p class="empty">还没有任务。可以提交一项，或复制邀请链接发给朋友。</p>';
  }
  async function compute() {
    const status = await json("compute").catch(() => ({}));
    document.querySelector("#compute-state").textContent = status.online ?
      "LA 执行节点" + (status.busy ? " · 运行中" : " · 在线") : "LA · 等待执行节点";
  }
  await Promise.all([load(), compute()]);
  setInterval(() => load().catch(() => {}), 3000);
  setInterval(compute, 10000);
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
    const response = await api("tasks/" + taskId + "/files/" + button.dataset.file);
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = button.dataset.name;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  } catch (error) { notice(error.message); }
  finally { button.disabled = false; }
}

function drawTask(task) {
  const open = new Set(Array.from(document.querySelectorAll("details[data-run][open]"), el => el.dataset.run));
  const checked = new Set(Array.from(document.querySelectorAll('#delivery input[name="staged"]:checked'), input => input.value));
  current = task;
  document.title = task.title + " · 交给你了";
  document.querySelector("h1").textContent = task.title;
  document.querySelector("#task-meta").innerHTML = badge(task.state) +
    ' <span class="time">' + date(task.updated) + "</span>";
  document.querySelector("#latest-note").textContent = task.note;
  document.querySelector("#source").innerHTML = '<h2>任务内容</h2>' + markdown(task.body) +
    (task.github ? '<a class="link-block" href="' + escapeText(task.github) + '" target="_blank" rel="noopener noreferrer">' +
      escapeText(task.github) + "</a>" : "") + files(task.files);
  document.querySelector("#history").innerHTML = task.updates.length ? task.updates.map(event =>
    '<article class="event"><div class="event-head"><strong>' +
    (event.kind === "delivery" ? "交付" : "进度更新") + '</strong><span class="time">' + date(event.created) + "</span></div>" +
    markdown(event.body) + files(event.files) + "</article>"
  ).join("") : '<p class="muted">有进展时会出现在这里。</p>';
  const compute = document.querySelector("#runs");
  compute.closest("section").hidden = !task.can_edit && !task.runs.length;
  compute.innerHTML = task.runs.length ? task.runs.map(run =>
    '<div class="run"><div class="buttons">' + badge(run.state) + ' <span class="time">' +
    date(run.created) + (run.exit_code !== null ? " · 退出 " + escapeText(run.exit_code) : "") + "</span></div>" +
    (run.output ? '<details data-run="' + run.id + '"' + (open.has(run.id) ? " open" : "") +
      '><summary>输出</summary><pre>' + escapeText(run.output) + "</pre></details>" : "") + files(run.files) + "</div>"
  ).join("") : '<p class="hint">可把任务包交给 LA 节点运行。</p>';
  if (task.can_edit) {
    const staged = task.runs.flatMap(run => run.files);
    const output = document.querySelector("#staged");
    output.hidden = !staged.length;
    output.innerHTML = staged.length ? '<span class="hint">选取要发布的运行产物</span>' + staged.map(file =>
      '<label><input type="checkbox" name="staged" value="' + file.id + '"' +
      (checked.has(file.id) ? " checked" : "") + "> " + escapeText(file.name) + "</label>"
    ).join("") : "";
  }
}

function detailForm() {
  return '<section class="card"><h2>更新任务</h2><form id="progress">' +
    '<label>状态<select name="state"><option value="">沿用当前状态</option>' +
    ["waiting", "working", "reply", "delivered"].map(key => '<option value="' + key + '">' + states[key][1] + "</option>").join("") +
    '</select></label><label>进度<textarea name="body" maxlength="100000" placeholder="正在做什么，或在等什么"></textarea></label>' +
    '<p class="fail" role="alert" hidden></p><div><button type="submit" class="button primary">发进度</button></div></form>' +
    '<details><summary>发布交付</summary><form id="delivery"><label>交付说明 <span class="hint">支持 Markdown</span>' +
    '<textarea name="body" maxlength="100000"></textarea></label><div id="staged" class="run-attachments" hidden></div>' +
    '<label class="file-field">补充附件<input type="file" name="files" multiple></label>' +
    '<p class="fail" role="alert" hidden></p><div><button type="submit" class="button primary">发布结果</button></div></form></details>' +
    '<details><summary>补充任务附件</summary><form id="inputs"><label class="file-field">附件<input type="file" name="files" multiple></label>' +
    '<p class="fail" role="alert" hidden></p><div><button type="submit" class="button">添加附件</button></div></form></details></section>';
}

function computeForm() {
  return '<details><summary>发起运行</summary><form id="run"><p class="hint">ZIP 解包到工作目录。要交付的文件写到 <code>/work/results</code>。</p>' +
    '<label>命令<textarea name="command" required maxlength="6000" placeholder="python build.py"></textarea></label>' +
    '<label>超时秒数<input type="number" name="timeout" value="300" min="5" max="3600" required></label>' +
    '<p class="fail" role="alert" hidden></p><div><button type="submit" class="button">运行</button></div></form></details>';
}

async function showTask(task) {
  if (task.can_edit) storage.set("owner", token);
  else storage.set(taskId, token);
  main.innerHTML = '<section><div class="heading"><div>' +
    (task.can_edit ? '<a class="page-label" href="/tasks/">任务列表</a>' : "") +
    '<h1></h1><div id="task-meta" class="buttons"></div><p id="latest-note" class="muted"></p></div>' +
    '<button id="share" class="button" type="button">复制任务链接</button></div>' +
    '<div class="grid' + (task.can_edit ? "" : " solo") + '"><div class="stack">' +
    '<section class="card" id="source"></section><section class="card"><h2>进度与交付</h2><div id="history"></div></section>' +
    (task.can_edit ? "" : '<section class="card" hidden><h2>LA 运行</h2><div id="runs"></div></section>') +
    "</div>" + (task.can_edit ? '<aside class="stack">' + detailForm() +
      '<section class="card"><h2>LA 运行</h2><div id="runs"></div>' + computeForm() + "</section></aside>" : "") +
    "</div></section>";
  document.querySelector("#share").addEventListener("click", () => copy(current.share_url));
  main.addEventListener("click", event => {
    const button = event.target.closest("button[data-file]");
    if (button) download(button);
  });
  drawTask(task);
  if (task.can_edit) {
    const prefix = "tasks/" + taskId + "/";
    action(document.querySelector("#progress"), async form => {
      const data = new FormData(form);
      await json(prefix + "updates", { body: data.get("body"), state: data.get("state") });
      form.reset();
      notice("进度已发布");
    });
    action(document.querySelector("#delivery"), async form => {
      const data = new FormData(form);
      await json(prefix + "updates", {
        kind: "delivery", body: data.get("body"), files: [...data.getAll("staged"), ...await upload(form.elements.files)],
      });
      form.reset();
      notice("结果已发布");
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
  }
  while (true) {
    try {
      const response = await api("tasks/" + taskId + "?after=" + current.version);
      if (response.status === 200) drawTask(await response.json());
    } catch (error) {
      if (error.status === 401 || error.status === 403) throw error;
      await sleep(2500);
    }
  }
}

async function begin() {
  if (taskId) {
    await showTask(await json("tasks/" + taskId));
    return;
  }
  const session = await json("session");
  storage.set(session.role, token);
  const owner = session.role === "owner";
  if (owner) {
    nav.innerHTML = '<button id="invite" type="button" class="button">邀请链接</button><a class="button primary" href="/tasks/new">提交任务</a>';
    document.querySelector("#invite").addEventListener("click", () => copy(session.invite_url));
  }
  if (!owner || location.pathname === base + "new") showNew(owner);
  else await showBoard();
}

begin().catch(error => {
  nav.innerHTML = "";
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
