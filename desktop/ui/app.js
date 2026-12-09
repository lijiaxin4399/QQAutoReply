/* 猫助手 4.0 界面逻辑：不依赖框架，所有数据走本机 127.0.0.1 API。 */
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const S = {
  settings: null,
  state: null,
  models: [],
  modelInfo: {},
  memory: null,
  memoryAt: 0,
  memoryBusy: false,
  recognizer: null,
  recognizerAt: 0,
  recognizerBusy: false,
  logs: new Map(),
  filter: "all",
  logQuery: "",
  draft: "",
  modalContact: "",
  lastSeq: 0,
  backend: "ollama",
  pollTimer: null,
  pollFails: 0,
  rules: [],
  editingRule: -1,
  stickers: [],
  pullTimer: null,
  devOn: false,
};

const PAGE_META = {
  run: ["AUTOPILOT", "运行"],
  send: ["COMPOSER", "发消息"],
  ai: ["BRAIN", "AI 大脑"],
  rules: ["RULES", "回复规则"],
  contacts: ["PEOPLE", "联系人"],
  log: ["TRACE", "日志"],
  dev: ["DEVELOPER", "开发者"],
};

const DEV_KEY = "catdesk.devopt.v1";

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function keyOf(name) {
  return String(name || "").replace(/\s+/g, "").toLowerCase();
}

function num(id, fallback) {
  // 0 是合法值（冷却 0、概率 0、温度 0），不能用 `|| 默认值` 吞掉。
  const value = Number($(id).value);
  return Number.isFinite(value) ? value : fallback;
}

function optionOf(name) {
  const raw = (S.settings && S.settings.contact_options || {})[keyOf(name)] || {};
  return {
    enabled: !(raw.enabled === false || raw.enabled === "false" || raw.enabled === 0 || raw.enabled === "0"),
    muted: raw.muted === true || raw.muted === "true" || raw.muted === 1 || raw.muted === "1",
    mute_until: Number(raw.mute_until || 0),
    tone: raw.tone || "",
    persona: raw.persona || "",
    note: raw.note || "",
    max_chars: raw.max_chars || 0,
    abuse_guard: raw.abuse_guard || "",
  };
}

function isMuted(opt) {
  return !!opt.muted || (Number(opt.mute_until || 0) > Date.now() / 1000);
}

let toastTimer = null;
function toast(message, bad = false) {
  const el = $("#toast");
  el.textContent = message;
  el.classList.toggle("bad", bad);
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), bad ? 4200 : 2600);
}

async function api(path, data = null, timeout = 20000) {
  // 自定义头让后端只认本应用的请求，挡住跨域网页伪造写操作。
  const options = { headers: { "Content-Type": "application/json", "X-Cat-Client": "1" } };
  if (data !== null) {
    options.method = "POST";
    options.body = JSON.stringify(data);
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  options.signal = controller.signal;
  try {
    const resp = await fetch(path, options);
    const json = await resp.json().catch(() => ({}));
    if (!resp.ok || json.ok === false) throw new Error(json.error || `HTTP ${resp.status}`);
    return json;
  } catch (err) {
    if (err.name === "AbortError") throw new Error("请求超时，模型或后端没有响应");
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

function showPage(page) {
  $$(".nav-item").forEach((btn) => btn.classList.toggle("active", btn.dataset.page === page));
  $$(".page").forEach((sec) => sec.classList.toggle("active", sec.id === `page-${page}`));
  const meta = PAGE_META[page] || ["", ""];
  $("#pageEyebrow").textContent = meta[0];
  $("#pageTitle").textContent = meta[1];
  if (page === "run") renderRunLogs();
  if (page === "log") renderFullLogs();
  if (page === "dev" && S.devOn) refreshDev();
  if (page === "ai") {
    refreshModels(true).catch(() => {});
    refreshMemory(true);
  }
}

/* ---------------- 开发者选项 ---------------- */
function syncDevUi() {
  $("#devToggle").checked = S.devOn;
  $("#devBody").classList.toggle("hidden", !S.devOn);
  $("#devPill").textContent = S.devOn ? "已开启" : "关闭";
  $("#devPill").classList.toggle("ok", S.devOn);
  $("#devEntry").classList.toggle("on", S.devOn);
}

function devFlat(value, prefix = "", out = {}, depth = 0) {
  if (depth > 1) {
    out[prefix] = typeof value === "object" ? JSON.stringify(value) : value;
    return out;
  }
  if (value && typeof value === "object" && !Array.isArray(value)) {
    const keys = Object.keys(value);
    if (!keys.length) { out[prefix] = "{}"; return out; }
    keys.forEach((k) => devFlat(value[k], prefix ? `${prefix}.${k}` : k, out, depth + 1));
    return out;
  }
  if (Array.isArray(value)) {
    out[prefix] = value.length
      ? value.map((v) => (v && typeof v === "object" ? JSON.stringify(v) : String(v))).join("，")
      : "空";
    return out;
  }
  out[prefix] = value;
  return out;
}

function clockText(date) {
  return [date.getHours(), date.getMinutes(), date.getSeconds()]
    .map((n) => String(n).padStart(2, "0")).join(":");
}

async function refreshDev() {
  if (!S.devOn) return;
  const at = new Date();
  try {
    const env = await api("/api/dev/env", null, 15000);
    const flat = devFlat(env);
    delete flat.ok;
    $("#devEnv").innerHTML = Object.entries(flat).map(([key, value]) => {
      const text = value === null || value === undefined || value === "" ? "—" : value;
      return `<div class="kv"><span>${escapeHtml(key)}</span><strong>${escapeHtml(text)}</strong></div>`;
    }).join("");
    $("#devEnvAt").textContent = `更新于 ${clockText(at)}`;
    const level = String(env.log_level || "").toUpperCase();
    if (level && [...$("#devLogLevel").options].some((o) => o.value === level)) {
      $("#devLogLevel").value = level;
    }
  } catch (err) {
    toast(`诊断读取失败：${err.message}`, true);
  }
}

async function runDevProbe() {
  const btn = $("#devProbeBtn");
  if (btn.disabled) return;
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "正在读窗口…";
  try {
    const data = await api("/api/dev/probe", { history: true }, 60000);
    $("#devProbe").textContent = JSON.stringify(data.probe ?? {}, null, 2);
    const found = data.probe && data.probe.found;
    toast(found ? "探针完成，结果见下方" : "没找到 QQ 窗口，先打开 QQ", !found);
    refreshDev();
  } catch (err) {
    toast(`探针失败：${err.message}`, true);
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

async function clearDevLedger() {
  if (!window.confirm("清空回复台账？引擎会忘记「已回复过」，下次启动可能补回旧消息。")) return;
  try {
    await api("/api/dev/clear-ledger", {}, 15000);
    toast("回复台账已清空");
    refreshDev();
  } catch (err) {
    toast(err.message, true);
  }
}

function bindDev() {
  S.devOn = localStorage.getItem(DEV_KEY) === "1";
  syncDevUi();
  $("#devToggle").onchange = () => {
    S.devOn = $("#devToggle").checked;
    try { localStorage.setItem(DEV_KEY, S.devOn ? "1" : "0"); } catch (_) {}
    syncDevUi();
    if (S.devOn) refreshDev();
  };
  $("#devRefreshBtn").onclick = refreshDev;
  $("#devProbeBtn").onclick = runDevProbe;
  $("#devClearLedger").onclick = clearDevLedger;
  $("#devLogLevelBtn").onclick = async () => {
    try {
      const r = await api("/api/dev/log-level", { level: $("#devLogLevel").value }, 10000);
      toast(`日志级别已切换为 ${r.level}`);
      refreshDev();
    } catch (err) {
      toast(err.message, true);
    }
  };
  $("#devToolsBtn").onclick = async () => {
    if (!window.catDesktop || !window.catDesktop.toggleDevTools) {
      toast("请按 F12 打开 DevTools", true);
      return;
    }
    const open = await window.catDesktop.toggleDevTools();
    toast(open ? "DevTools 已打开" : "DevTools 已关闭");
  };
  $("#devReloadBtn").onclick = () => {
    if (window.catDesktop && window.catDesktop.reloadUi) window.catDesktop.reloadUi();
    else window.location.reload();
  };
  $("#devCaptureBtn").onclick = async () => {
    try {
      const r = await api("/api/dev/capture", {}, 30000);
      toast(`已截图并打开：${String(r.path || "").split("\\").pop()}`);
    } catch (err) {
      toast(err.message, true);
    }
  };
}

function mergeLogs(items) {  (items || []).forEach((item) => {
    if (!item || !item.id) return;
    S.logs.set(item.id, item);
    S.lastSeq = Math.max(S.lastSeq, Number(item.id));
  });
  const sorted = [...S.logs.values()].sort((a, b) => a.id - b.id);
  if (sorted.length > 500) S.logs = new Map(sorted.slice(-500).map((item) => [item.id, item]));
}

function timeNow() {
  const d = new Date();
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

function renderStatus() {
  const st = S.state || {};
  const running = !!st.running;
  const dry = !!st.dry_run;
  const windowOk = st.window && st.window.found;
  $("#statusOrb").classList.toggle("live", running);
  $("#navRunDot").classList.toggle("on", running);
  $("#footDot").className = `dot ${running ? "on" : windowOk ? "" : "warn"}`;
  $("#footStatus").textContent = running ? (dry ? "演练中" : "自动回复中") : "未启动";
  $("#footWindow").textContent = windowOk ? `${st.window.label || "QQ"} 窗口已连接` : "未找到聊天窗口";
  $("#liveLabel").textContent = running ? (dry ? "演练中" : "实时") : "待命";
  $("#liveLabel").classList.toggle("on", running);
  const winTitle = st.window && st.window.title && st.window.title !== (st.window.label || "QQ")
    ? `${st.window.label || "QQ"} · ${st.window.title}` : (st.window?.label || "QQ");
  const src = st.session_source === "uia" ? "UIA" : st.session_source === "ocr" ? "OCR" : "";
  $("#windowMeta").textContent = `窗口：${windowOk ? winTitle : "未连接"}${src ? ` · 识别：${src}` : ""}`;
  $("#pendingMeta").textContent = `队列：${st.pending || 0}`;
  if (running) {
    $("#statusKicker").textContent = dry ? "DRY RUN" : "ON AIR";
    $("#statusTitle").textContent = dry ? "正在演练，不会真的发出去" : "正在替你看着消息";
    $("#statusDesc").textContent = dry
      ? "它会把识别到的内容和准备回复的话写进实时动态，确认没问题再切正式。"
      : "只处理白名单里的未回复消息；已经回过的不重复。";
  } else {
    $("#statusKicker").textContent = windowOk ? "STANDBY" : "WAITING FOR WINDOW";
    $("#statusTitle").textContent = windowOk ? "猫猫在待命 ฅ^•ﻌ•^ฅ" : "还没找到聊天窗口";
    $("#statusDesc").textContent = windowOk
      ? "点「正式启动」开始自动回复；想先看效果就点「演练启动」，演练不会真的发送。"
      : `请先登录 QQ 并打开主界面，再回来启动。`;
  }
  $("#startDry").classList.toggle("hidden", running);
  $("#startLive").classList.toggle("hidden", running);
  $("#stopBtn").classList.toggle("hidden", !running);
  const canStart = !!windowOk && (((st.contacts || []).length + (st.groups || []).length) > 0);
  for (const id of ["startDry", "startLive"]) {
    const btn = $(`#${id}`);
    btn.disabled = !running && !canStart;
    btn.title = canStart || running ? "" : (!windowOk ? "先打开 QQ 主界面" : "先在「联系人」页添加对象");
  }
}

function renderStats() {
  const st = S.state || {};
  const stats = st.stats || {};
  $("#statToday").textContent = stats.today || 0;
  $("#statTotal").textContent = stats.total || 0;
  const totalPeople = Object.keys(stats.total_by || {}).length;
  $("#statTotalNote").textContent = totalPeople ? `覆盖 ${totalPeople} 位对象` : "自安装以来";
  const windowOk = !!(st.window && st.window.found);
  $("#statPlatform").textContent = windowOk ? "已连接" : "未连接";
  $("#statPlatform").classList.toggle("ok", windowOk);
  $("#statPlatform").classList.toggle("bad", !windowOk);
  $("#statContacts").textContent = `${(st.contacts || []).length} 位联系人 · QQ 专用`;
  $("#statModel").textContent = (st.brain && st.brain.model) || "未设置";
  $("#statBrain").textContent = st.brain ? String(st.brain.label || "").split("·")[0].trim() || "未连接" : "未连接";
  const top = Object.entries(stats.today_by || {}).sort((a, b) => b[1] - a[1])[0];
  $("#statTodayNote").textContent = top ? `最多：${top[0]} ${top[1]} 条` : "还没开始";
}

function renderRunContacts() {
  const st = S.state || {};
  const names = st.contacts || [];
  const sig = JSON.stringify(names.map((n) => { const o = optionOf(n); return [n, o.enabled, isMuted(o)]; }));
  if (sig === S._runSig) return;
  S._runSig = sig;
  const box = $("#runContacts");
  if (!names.length) {
    box.innerHTML = `<span class="empty mini">还没有联系人。添加后只回复名单里的人。</span>`;
    renderSendContacts();
    return;
  }
  box.innerHTML = names.map((name) => {
    const opt = optionOf(name);
    const mutedNow = isMuted(opt);
    return `<span class="chip ${opt.enabled && !mutedNow ? "" : "off"}" title="${mutedNow ? "已静音" : "点击移除"}">
      ${escapeHtml(name)}<button class="x" data-remove="${escapeHtml(name)}" title="移除">×</button>
    </span>`;
  }).join("");
  box.querySelectorAll("[data-remove]").forEach((btn) => {
    btn.onclick = () => removeContact(btn.dataset.remove);
  });
  renderSendContacts();
}

function renderSendContacts() {
  const st = S.state || {};
  const names = st.contacts || [];
  const sig = JSON.stringify(names);
  if (sig === S._sendSig) return;
  S._sendSig = sig;
  const select = $("#sendContact");
  const current = select.value;
  select.innerHTML = names.length
    ? names.map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join("")
    : `<option value="">还没有联系人</option>`;
  if (names.includes(current)) select.value = current;
  $("#sendBtn").disabled = !names.length;
  $("#draftBtn").disabled = !names.length;
}

function renderContactCards() {
  const st = S.state || {};
  const names = st.contacts || [];
  const sig = JSON.stringify(names.map((n) => [n, optionOf(n), isMuted(optionOf(n))]));
  if (sig === S._contactSig) return;
  S._contactSig = sig;
  const box = $("#contactCards");
  if (!names.length) {
    box.innerHTML = `<div class="contact-empty">名单是空的。添加联系人后，猫助手只回复这些人。</div>`;
    return;
  }
  box.innerHTML = names.map((name) => {
    const opt = optionOf(name);
    const mutedNow = isMuted(opt);
    const sub = [];
    if (!opt.enabled) sub.push("自动回复已关闭");
    if (mutedNow) sub.push(opt.mute_until ? "静音到 " + new Date(opt.mute_until * 1000).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" }) : "已静音");
    if (opt.tone) sub.push(`语气：${opt.tone}`);
    if (opt.persona) sub.push("有专属角色");
    if (opt.note) sub.push(opt.note);
    return `<div class="contact-row ${opt.enabled ? "" : "off"} ${mutedNow ? "muted" : ""}">
      <div class="avatar">${escapeHtml(name.slice(0, 1))}</div>
      <div class="contact-main">
        <div class="contact-name">${escapeHtml(name)}</div>
        <div class="contact-sub">${escapeHtml(sub.join(" · ") || "默认人设 · 自动回复开")}</div>
      </div>
      <div class="contact-actions">
        <label class="mini-switch" title="自动回复">
          <input type="checkbox" data-toggle="${escapeHtml(name)}" ${opt.enabled ? "checked" : ""}><span></span>
        </label>
        <button class="btn small quiet" data-edit="${escapeHtml(name)}">设置</button>
        <button class="btn small quiet" data-del="${escapeHtml(name)}" title="移除">×</button>
      </div>
    </div>`;
  }).join("");

  box.querySelectorAll("[data-toggle]").forEach((el) => {
    el.onchange = () => updateContactOption(el.dataset.toggle, { enabled: el.checked });
  });
  box.querySelectorAll("[data-edit]").forEach((el) => {
    el.onclick = () => openContactModal(el.dataset.edit);
  });
  box.querySelectorAll("[data-del]").forEach((el) => {
    el.onclick = () => removeContact(el.dataset.del);
  });
}

function renderRunLogs() {
  const sig = `${S.lastSeq}|${S.logs.size}`;
  if (sig === S._runLogSig) return;
  S._runLogSig = sig;
  const logs = [...S.logs.values()].sort((a, b) => b.id - a.id).slice(0, 7);
  const box = $("#runLogs");
  if (!logs.length) {
    box.innerHTML = `<div class="live-empty">
      <div class="live-empty-mark"><img src="assets/mascot.png" alt=""></div>
      <strong>猫猫在等第一条消息</strong>
      <span>启动后，识别、拟回复和发送结果会按时间出现在这里。</span>
    </div>`;
    return;
  }
  box.innerHTML = logs.map((item) => `<div class="live-item ${escapeHtml(item.level || "info")}">
    <span class="live-time">${escapeHtml(item.ts || "")}</span>
    <div class="live-body">${item.contact ? `<strong>${escapeHtml(item.contact)}</strong> · ` : ""}${escapeHtml(item.message)}</div>
  </div>`).join("");
}

function visibleLogs() {
  const logs = [...S.logs.values()].sort((a, b) => b.id - a.id).slice(0, 400);
  const byLevel = S.filter === "all" ? logs : logs.filter((item) => (item.level || "info") === S.filter);
  const q = (S.logQuery || "").trim().toLowerCase();
  if (!q) return byLevel;
  return byLevel.filter((item) => `${item.contact || ""} ${item.message || ""}`.toLowerCase().includes(q));
}

function renderFullLogs() {
  const sig = `${S.lastSeq}|${S.logs.size}|${S.filter}|${S.logQuery}`;
  if (sig === S._fullLogSig) return;
  S._fullLogSig = sig;
  const filtered = visibleLogs();
  const box = $("#logList");
  if (!filtered.length) {
    const hasLogs = S.logs.size > 0;
    box.classList.add("is-empty");
    box.innerHTML = `<div class="empty-state compact">
      <div class="empty-state-mark">${hasLogs ? "⌕" : "⌁"}</div>
      <h4>${hasLogs ? "当前筛选下没有日志" : "还没有运行日志"}</h4>
      <p>${hasLogs ? "换个筛选条件或清空搜索词试试。" : "启动后，识别、拟回复和发送结果会实时出现在这里。"}</p>
    </div>`;
    return;
  }
  box.classList.remove("is-empty");
  box.innerHTML = filtered.map((item) => `<div class="log-row ${escapeHtml(item.level || "info")}">
    <time>${escapeHtml(item.ts || "")}</time>
    <span class="who">${escapeHtml(item.contact || "系统")}</span>
    <span class="what">${escapeHtml(item.message)}</span>
  </div>`).join("");
}

function exportLogs() {
  const rows = visibleLogs().slice().reverse();
  if (!rows.length) return toast("当前筛选下没有可导出的日志", true);
  const lines = ["时间\t对象\t级别\t内容", ...rows.map((item) => [
    item.ts || "", item.contact || "系统", item.level || "info", (item.message || "").replace(/\s+/g, " "),
  ].join("\t"))];
  const blob = new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/plain;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `猫助手日志_${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.txt`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
  toast(`已导出 ${rows.length} 条日志`);
}

async function poll() {
  if (S.polling) return;
  S.polling = true;
  try {
    const q = S.lastSeq ? `?since=${S.lastSeq}` : "";
    const data = await api(`/api/state${q}`, null, 9000);
    S.pollFails = 0;
    // 后端重启后日志序号会从 0 重新计；发现序号倒退就清空旧日志，
    // 否则 ?since=旧序号 会把新进程的所有日志都滤掉，界面再也看不到新动态。
    if (Number(data.seq || 0) < S.lastSeq) {
      S.logs.clear();
      S.lastSeq = 0;
      S._runLogSig = "";
      S._fullLogSig = "";
    }
    S.state = data;
    mergeLogs(data.logs || []);
    renderStatus();
    renderStats();
    renderRunContacts();
    renderContactCards();
    renderRunLogs();
    if ($("#page-log").classList.contains("active")) renderFullLogs();
    if ($("#page-ai").classList.contains("active")) {
      refreshMemory();
      refreshRecognizer();
    }
    if (!S.settings) await loadSettings();
  } catch (err) {
    S.pollFails += 1;
    if (S.pollFails === 1) toast(`后端未连接：${err.message}`, true);
    $("#footDot").className = "dot warn";
    $("#footStatus").textContent = "后端未连接";
    $("#footWindow").textContent = "请确认 Python 服务已启动";
  } finally {
    S.polling = false;
  }
}

function syncDependentSettings() {
  $("#repStickerBody").classList.toggle("hidden", !$("#repStickerEnabled").checked);
  $("#replyStickerBody").classList.toggle("hidden", !$("#replyStickerEnabled").checked);
  $("#cuteTailBody").classList.toggle("hidden", !$("#cuteTailEnabled").checked);
}

async function loadSettings() {
  try {
    const data = await api("/api/settings", null, 10000);
    S.settings = data.settings;
    S.settingsErrorAt = 0;
    applySettingsToUI();
  } catch (err) {
    const now = Date.now();
    if (!S.settingsErrorAt || now - S.settingsErrorAt > 15000) {
      S.settingsErrorAt = now;
      toast(`读取设置失败：${err.message}`, true);
    }
  }
}

function renderGroupChips() {
  const names = (S.settings && (S.settings.group_names || [])) || [];
  const box = $("#groupChips");
  if (!box) return;
  box.innerHTML = names.length
    ? names.map((name) => `<span class="chip">${escapeHtml(name)}<button class="x" data-group-remove="${escapeHtml(name)}">×</button></span>`).join("")
    : `<span class="empty mini">还没有群。要回群消息先在这里加。</span>`;
  box.querySelectorAll("[data-group-remove]").forEach((btn) => {
    btn.onclick = () => saveList("group_names", btn.dataset.groupRemove, "remove");
  });
}

function renderIgnoreChips() {
  const names = (S.settings && (S.settings.ignore_contacts || [])) || [];
  const box = $("#ignoreChips");
  if (!box) return;
  box.innerHTML = names.length
    ? names.map((name) => `<span class="chip off">${escapeHtml(name)}<button class="x" data-ignore-remove="${escapeHtml(name)}">×</button></span>`).join("")
    : `<span class="empty mini">黑名单是空的。拉黑后名字里包含关键词的会话会被跳过。</span>`;
  box.querySelectorAll("[data-ignore-remove]").forEach((btn) => {
    btn.onclick = () => saveList("ignore_contacts", btn.dataset.ignoreRemove, "remove");
  });
}

async function saveList(field, value, action) {
  value = String(value || "").trim();
  if (!value) return;
  try {
    const data = await api("/api/list", { field, value, action }, 15000);
    S.settings = data.settings;
    applySettingsToUI();
    toast(action === "add" ? (field === "ignore_contacts" ? `已拉黑「${value}」` : `已添加群「${value}」`) : "已移除");
  } catch (err) {
    toast(err.message, true);
  }
}

function applySettingsToUI() {
  if (!S.settings) return;
  const ai = S.settings.ai || {};
  const reply = S.settings.reply || {};
  const recognizerCfg = S.settings.recognizer || {};
  $("#recognizerEnabled").checked = recognizerCfg.enabled !== false;
  fillRecognizerModels(recognizerCfg.model || "qwen2.5:1.5b");
  $$("#backendSeg button").forEach((btn) => btn.classList.toggle("active", btn.dataset.backend === (ai.backend || "ollama")));
  S.backend = ai.backend || "ollama";
  $("#aiBase").value = ai.base_url || "";
  $("#aiModel").value = ai.model || "";
  const modelSelect = $("#aiModelSelect");
  if (modelSelect && ai.model && Array.from(modelSelect.options).some((o) => o.value === ai.model)) {
    modelSelect.value = ai.model;
  }
  updateModelHint();
  $("#aiKey").value = ai.api_key || "";
  $("#aiPersona").value = ai.persona || "";
  $("#aiStyle").value = ai.style || "";
  $("#aiTemp").value = ai.temperature ?? 0.9;
  $("#tempVal").textContent = Number(ai.temperature ?? 0.9).toFixed(2).replace(/0$/, "");
  $("#aiMax").value = ai.max_chars ?? 140;
  $("#aiCtx").value = ai.num_ctx ?? 4096;
  $("#aiMode").value = ai.mode || "always";
  $("#abuseGuard").value = ai.abuse_guard || "strict";
  $("#kittenMode").checked = !!ai.kitten_mode;
  $("#openaiKeyWrap").classList.toggle("hidden", S.backend !== "openai");
  const web = ai.web_search || {};
  $("#webEnabled").checked = !!web.enabled;
  $("#webProvider").value = web.provider || "bing";
  $("#webCity").value = web.weather_city || "";
  $("#webProviderWrap").classList.toggle("hidden", !web.enabled);
  $("#groupReply").checked = !!S.settings.group_reply;
  renderGroupChips();
  renderIgnoreChips();
  $("#repCooldown").value = reply.cooldown ?? 1;
  $("#repBatch").value = reply.batch_wait ?? 1;
  $("#repHistory").value = reply.history_limit ?? 12;
  $("#repStickerChance").value = (reply.sticker || {}).chance ?? 0.25;
  $("#repStickerEnabled").checked = !!(reply.sticker || {}).enabled;
  $("#stickerRecognize").checked = (reply.sticker || {}).recognize !== false;
  $("#stickerSearchFallback").value = (reply.sticker || {}).search_fallback === false ? "false" : "true";
  $("#replyStickerEnabled").checked = !!(reply.reply_sticker || {}).enabled;
  $("#replyStickerChance").value = (reply.reply_sticker || {}).chance ?? 0.22;
  $("#preferQQSticker").value = reply.prefer_qq_sticker === false ? "false" : "true";
  $("#cuteTailEnabled").checked = !!(reply.cute_tail || {}).enabled;
  $("#cuteTailChance").value = (reply.cute_tail || {}).chance ?? 0.3;
  syncDependentSettings();
  $("#repBacklog").checked = !!reply.reply_backlog;
  $("#voiceToText").checked = !!reply.voice_to_text;
  const quiet = reply.quiet_hours || {};
  $("#quietEnabled").checked = !!quiet.enabled;
  $("#quietStart").value = quiet.start || "23:30";
  $("#quietEnd").value = quiet.end || "07:30";
  $("#quietHoursWrap").classList.toggle("hidden", !quiet.enabled);
  const typing = reply.typing_delay || {};
  $("#typingEnabled").checked = !!typing.enabled;
  $("#typingMin").value = typing.min ?? 0.6;
  $("#typingMax").value = typing.max ?? 2.0;
  $("#typingWrap").classList.toggle("hidden", !typing.enabled);
  renderContactCards();
  renderRunContacts();
  refreshModels(true).catch(() => {});
  refreshRecognizer(true).catch(() => {});
}

function collectSettings() {
  const base = JSON.parse(JSON.stringify(S.settings || {}));
  base.group_reply = $("#groupReply").checked;
  base.reply = {
    ...(base.reply || {}),
    cooldown: num("#repCooldown", 1),
    batch_wait: num("#repBatch", 1),
    history_limit: num("#repHistory", 12),
    reply_backlog: $("#repBacklog").checked,
    voice_to_text: $("#voiceToText").checked,
    sticker: {
      ...(base.reply?.sticker || {}),
      enabled: $("#repStickerEnabled").checked,
      chance: num("#repStickerChance", 0.25),
      recognize: $("#stickerRecognize").checked,
      search_fallback: $("#stickerSearchFallback").value !== "false",
    },
    reply_sticker: { enabled: $("#replyStickerEnabled").checked, chance: num("#replyStickerChance", 0.22) },
    prefer_qq_sticker: $("#preferQQSticker").value !== "false",
    cute_tail: { enabled: $("#cuteTailEnabled").checked, chance: num("#cuteTailChance", 0.3) },
    quiet_hours: {
      enabled: $("#quietEnabled").checked,
      start: $("#quietStart").value || "23:30",
      end: $("#quietEnd").value || "07:30",
      reply: (base.reply?.quiet_hours?.reply) || "我先睡啦，明早再找你～",
    },
    typing_delay: {
      enabled: $("#typingEnabled").checked,
      min: num("#typingMin", 0.6),
      max: num("#typingMax", 2.0),
    },
  };
  base.ai = {
    ...(base.ai || {}),
    backend: $(".seg button.active[data-backend]")?.dataset.backend || S.backend || "ollama",
    mode: $("#aiMode").value || "always",
    kitten_mode: $("#kittenMode").checked,
    abuse_guard: $("#abuseGuard").value || "strict",
    base_url: $("#aiBase").value.trim(),
    model: $("#aiModel").value.trim(),
    api_key: $("#aiKey").value.trim(),
    persona: $("#aiPersona").value,
    style: $("#aiStyle").value,
    temperature: num("#aiTemp", 0.9),
    max_chars: num("#aiMax", 140),
    num_ctx: num("#aiCtx", 4096),
    timeout: 120,
    web_search: {
      ...(base.ai?.web_search || {}),
      enabled: $("#webEnabled").checked,
      provider: $("#webProvider").value || "bing",
      weather_city: $("#webCity").value.trim() || "荆州",
    },
  };
  const oldRecognizer = base.recognizer || {};
  base.recognizer = {
    ...oldRecognizer,
    enabled: $("#recognizerEnabled").checked,
    model: $("#recognizerModel").value.trim() || oldRecognizer.model || "qwen2.5:1.5b",
    fallback_model: oldRecognizer.fallback_model || "qwen2.5:0.5b",
    timeout: Number(oldRecognizer.timeout || 8),
    keep_alive: oldRecognizer.keep_alive || "10m",
    min_chars: Number(oldRecognizer.min_chars || 2),
  };
  return base;
}

async function saveSettings(extraToast = "设置已保存") {
  try {
    const data = await api("/api/settings", { settings: collectSettings() }, 20000);
    S.settings = data.settings;
    toast(extraToast);
    await poll();
    return true;
  } catch (err) {
    toast(`保存失败：${err.message}`, true);
    return false;
  }
}

async function loadRules() {
  try {
    const data = await api("/api/rules", null, 8000);
    S.rules = data.rules || [];
    if (S.settings) S.settings.rules = S.rules;
    renderRules();
  } catch (err) {
    $("#ruleList").innerHTML = `<div class="empty-state compact">
      <div class="empty-state-mark">!</div>
      <h4>规则读取失败</h4>
      <p>${escapeHtml(err.message)}</p>
    </div>`;
  }
}

function matchLabel(match) {
  return ({ keyword: "包含", exact: "完全相等", prefix: "开头", regex: "正则", always: "全命中" })[match] || match;
}
function scopeLabel(scope) {
  return ({ both: "私聊+群", private: "仅私聊", group: "仅群" })[scope] || scope;
}

function renderRules() {
  const box = $("#ruleList");
  if (!box) return;
  if (!S.rules.length) {
    box.innerHTML = `<div class="empty-state">
      <div class="empty-state-mark">✦</div>
      <h4>还没有规则</h4>
      <p>先写几条关键词回复，命中规则时不必经过模型，速度更快，也更像你平时的说法。</p>
      <button class="btn small ghost" id="ruleEmptyAdd">新增第一条规则</button>
    </div>`;
    $("#ruleEmptyAdd").onclick = () => openRuleModal();
    return;
  }
  box.innerHTML = S.rules.map((rule, index) => `
    <div class="rule-row">
      <div class="rule-row-head">
        <strong>${escapeHtml(rule.name)}</strong>
        <span class="rule-tag">${escapeHtml(matchLabel(rule.match))}</span>
        <span class="rule-tag pink">${escapeHtml(scopeLabel(rule.scope))}</span>
        ${rule.enabled === false ? `<span class="rule-tag pink">已停用</span>` : ""}
        <div class="rule-actions">
          <button class="btn small quiet" data-rule-up="${index}" ${index === 0 ? "disabled" : ""}>↑</button>
          <button class="btn small quiet" data-rule-down="${index}" ${index === S.rules.length - 1 ? "disabled" : ""}>↓</button>
          <button class="btn small quiet" data-rule-edit="${index}">编辑</button>
          <button class="btn small quiet" data-rule-del="${index}">×</button>
        </div>
      </div>
      <div class="rule-patterns">${rule.match === "always" ? "匹配所有消息" : "关键词：" + escapeHtml((rule.patterns || []).join(" / "))}</div>
      <div class="rule-replies">回复：${escapeHtml((rule.replies || []).join(" ｜ "))}</div>
    </div>`).join("");
  box.querySelectorAll("[data-rule-edit]").forEach((btn) => { btn.onclick = () => openRuleModal(Number(btn.dataset.ruleEdit)); });
  box.querySelectorAll("[data-rule-del]").forEach((btn) => { btn.onclick = () => deleteRule(Number(btn.dataset.ruleDel)); });
  box.querySelectorAll("[data-rule-up]").forEach((btn) => { btn.onclick = () => moveRule(Number(btn.dataset.ruleUp), -1); });
  box.querySelectorAll("[data-rule-down]").forEach((btn) => { btn.onclick = () => moveRule(Number(btn.dataset.ruleDown), 1); });
}

function openRuleModal(index = -1) {
  S.editingRule = index;
  const rule = index >= 0 ? S.rules[index] : null;
  $("#ruleModalTitle").textContent = rule ? "编辑规则" : "新增规则";
  $("#ruleName").value = rule ? rule.name : "";
  $("#ruleMatch").value = rule ? rule.match : "keyword";
  $("#ruleScope").value = rule ? rule.scope : "both";
  $("#rulePatterns").value = rule ? (rule.patterns || []).join("\n") : "";
  $("#ruleReplies").value = rule ? (rule.replies || []).join("\n") : "";
  $("#ruleCase").checked = !!(rule && rule.case_sensitive);
  $("#ruleEnabled").checked = rule ? rule.enabled !== false : true;
  $("#ruleModal").classList.remove("hidden");
  setTimeout(() => $("#ruleName").focus(), 60);
}

function closeRuleModal() {
  $("#ruleModal").classList.add("hidden");
  S.editingRule = -1;
}

async function persistRules(next, message) {
  try {
    const data = await api("/api/rules", { rules: next }, 15000);
    S.rules = data.rules || [];
    if (S.settings) S.settings.rules = S.rules;
    renderRules();
    toast(message || "规则已保存");
    return true;
  } catch (err) {
    toast(`规则保存失败：${err.message}`, true);
    return false;
  }
}

async function saveRuleModal() {
  const rule = {
    name: $("#ruleName").value.trim() || `规则 ${S.rules.length + 1}`,
    match: $("#ruleMatch").value,
    scope: $("#ruleScope").value,
    patterns: $("#rulePatterns").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
    replies: $("#ruleReplies").value.split(/\r?\n/).map((s) => s.trim()).filter(Boolean),
    case_sensitive: $("#ruleCase").checked,
    enabled: $("#ruleEnabled").checked,
    at_sender: $("#ruleScope").value !== "private",
  };
  const next = S.rules.slice();
  if (S.editingRule >= 0) next[S.editingRule] = rule; else next.push(rule);
  if (await persistRules(next, S.editingRule >= 0 ? "规则已更新" : "规则已添加")) closeRuleModal();
}

async function deleteRule(index) {
  if (!confirm(`删除规则「${S.rules[index]?.name || index + 1}」？`)) return;
  const next = S.rules.filter((_, i) => i !== index);
  await persistRules(next, "规则已删除");
}

async function moveRule(index, delta) {
  const next = S.rules.slice();
  const target = index + delta;
  if (target < 0 || target >= next.length) return;
  [next[index], next[target]] = [next[target], next[index]];
  await persistRules(next, "规则顺序已调整");
}

function renderStickers(items) {
  S.stickers = items || [];
  const box = $("#stickerGrid");
  if (!box) return;
  $("#stickerCount").textContent = `${S.stickers.length} 张收藏`;
  if (!S.stickers.length) {
    box.innerHTML = `<div class="sticker-empty">还没有 QQ 收藏表情。点「同步 QQ 收藏」或上传本地图片。</div>`;
    return;
  }
  box.innerHTML = S.stickers.map((item) => `
    <div class="sticker-item">
      <img src="${escapeHtml(item.url)}" alt="${escapeHtml(item.name)}" loading="lazy">
      <button class="del" data-sticker-del="${escapeHtml(item.name)}" title="删除">×</button>
    </div>`).join("");
  box.querySelectorAll("[data-sticker-del]").forEach((btn) => {
    btn.onclick = () => deleteSticker(btn.dataset.stickerDel);
  });
}

async function loadStickers() {
  try {
    const data = await api("/api/stickers", null, 10000);
    renderStickers(data.items || []);
  } catch (err) {
    $("#stickerCount").textContent = "读取失败";
  }
}

async function syncStickers() {
  $("#syncStickersBtn").disabled = true;
  try {
    const data = await api("/api/stickers/sync", {}, 30000);
    renderStickers(data.items || []);
    toast(`同步完成：${(data.items || []).length} 张收藏表情`);
  } catch (err) {
    toast(`同步失败：${err.message}`, true);
  } finally {
    $("#syncStickersBtn").disabled = false;
  }
}

async function deleteSticker(name) {
  if (!confirm(`删除表情「${name}」？`)) return;
  try {
    const data = await api("/api/stickers/delete", { name }, 10000);
    renderStickers(data.items || []);
    toast("表情已删除");
  } catch (err) {
    toast(err.message, true);
  }
}

async function uploadSticker(file) {
  if (!file) return;
  if (file.size > 8 * 1024 * 1024) return toast("图片超过 8MB", true);
  let dataUrl;
  try {
    dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = reject;
      reader.readAsDataURL(file);
    });
  } catch (_) {
    return toast("读取图片文件失败", true);
  }
  try {
    const data = await api("/api/stickers/add", { filename: file.name, data: dataUrl }, 30000);
    renderStickers(data.items || []);
    toast("表情已加入仓库");
  } catch (err) {
    toast(err.message, true);
  } finally {
    $("#stickerFile").value = "";
  }
}

async function importModel() {
  const path = $("#importPath").value.trim();
  const name = $("#importName").value.trim();
  if (!path) return toast("先选一个 .gguf 文件", true);
  $("#importModelBtn").disabled = true;
  $("#importModelBtn").textContent = "导入中…";
  try {
    const data = await api("/api/models/import", { path, name }, 900000);
    toast(`已导入模型「${data.model}」`);
    await refreshModels(true);
  } catch (err) {
    toast(`导入失败：${err.message}`, true);
  } finally {
    $("#importModelBtn").disabled = false;
    $("#importModelBtn").textContent = "导入";
  }
}

function watchPull() {
  if (S.pullTimer) clearInterval(S.pullTimer);
  S.pullTimer = setInterval(async () => {
    try {
      const st = await api("/api/models/pull/status", null, 8000);
      $("#pullStatus").textContent = st.running ? (st.message || "下载中…") : (st.ok ? "下载完成" : (st.error || "没有下载任务"));
      if (!st.running) {
        clearInterval(S.pullTimer); S.pullTimer = null;
        $("#pullModelBtn").disabled = false;
        if (st.ok) { toast(`模型 ${st.name} 下载完成`); await refreshModels(true); }
        else if (st.error) toast(st.error, true);
      }
    } catch (_) {}
  }, 2000);
}

async function resumePullIfRunning() {
  try {
    const st = await api("/api/models/pull/status", null, 8000);
    if (st.running) {
      $("#pullModelBtn").disabled = true;
      $("#pullStatus").textContent = st.message || "下载中…";
      watchPull();
    }
  } catch (_) {}
}

async function pullModel() {
  const name = $("#pullName").value.trim();
  if (!name) return toast("先写模型名，比如 qwen3.5:9b", true);
  try {
    const data = await api("/api/models/pull", { name }, 15000);
    toast(`开始下载 ${data.name}`);
    $("#pullModelBtn").disabled = true;
    $("#pullStatus").textContent = "下载准备中…";
    watchPull();
  } catch (err) {
    toast(`下载失败：${err.message}`, true);
  }
}

async function pickModelFile() {
  if (!window.catDesktop || !window.catDesktop.pickModel) return toast("这个窗口不支持文件选择，请手动粘贴路径", true);
  const path = await window.catDesktop.pickModel();
  if (path) $("#importPath").value = path;
}

async function warmModel() {
  $("#warmModelBtn").disabled = true;
  $("#warmModelBtn").textContent = "预热中…";
  try {
    const data = await api("/api/models/warm", {}, 180000);
    toast(data.ok ? "模型已预热，随时能回" : (data.error || "预热失败"), !data.ok);
  } catch (err) {
    toast(`预热失败：${err.message}`, true);
  } finally {
    $("#warmModelBtn").disabled = false;
    $("#warmModelBtn").textContent = "预热当前模型";
    refreshMemory(true);
  }
}

async function unloadModel() {
  if (!confirm("释放显存后，下一条回复会重新加载模型，可能慢十几秒。继续？")) return;
  try {
    const data = await api("/api/models/unload", {}, 30000);
    toast(data.ok ? "显存已释放" : (data.error || "释放失败"), !data.ok);
  } catch (err) {
    toast(`释放失败：${err.message}`, true);
  } finally {
    refreshMemory(true);
  }
}

async function addContact(name, input) {
  name = String(name || "").trim();
  if (!name) return;
  try {
    const data = await api("/api/contact", { action: "add", name });
    S.settings = data.settings;
    if (input) input.value = "";
    toast(`已添加「${name}」`);
    await poll();
    renderContactCards();
    renderRunContacts();
  } catch (err) {
    toast(err.message, true);
  }
}

async function removeContact(name) {
  try {
    const data = await api("/api/contact", { action: "remove", name });
    S.settings = data.settings;
    toast(`已移除「${name}」`);
    await poll();
    renderContactCards();
    renderRunContacts();
  } catch (err) {
    toast(err.message, true);
  }
}

async function updateContactOption(name, options) {
  try {
    const data = await api("/api/contact", { action: "update", name, options });
    S.settings = data.settings;
    S._contactSig = "";
    S._runSig = "";
    renderContactCards();
    renderRunContacts();
    return true;
  } catch (err) {
    toast(err.message, true);
    return false;
  }
}

function openContactModal(name) {
  S.modalContact = name;
  const opt = optionOf(name);
  $("#modalName").textContent = name;
  $("#modalEnabled").checked = opt.enabled;
  $("#modalMuted").checked = opt.muted;
  $("#modalTone").value = opt.tone;
  $("#modalPersona").value = opt.persona;
  $("#modalNote").value = opt.note;
  $("#modalMax").value = opt.max_chars || 0;
  $("#modalAbuse").value = opt.abuse_guard || "";
  $("#contactModal").classList.remove("hidden");
}

function closeContactModal() {
  $("#contactModal").classList.add("hidden");
  S.modalContact = "";
}

async function saveContactModal() {
  const name = S.modalContact;
  if (!name) return;
  const ok = await updateContactOption(name, {
    enabled: $("#modalEnabled").checked,
    muted: $("#modalMuted").checked,
    tone: $("#modalTone").value.trim(),
    persona: $("#modalPersona").value.trim(),
    note: $("#modalNote").value.trim(),
    max_chars: Number($("#modalMax").value || 0),
    abuse_guard: $("#modalAbuse").value,
  });
  // 保存失败时保留弹窗和已填内容，别谎报成功。
  if (ok) {
    closeContactModal();
    toast("联系人设置已保存");
  }
}

async function muteContact30() {
  const name = S.modalContact;
  if (!name) return;
  const ok = await updateContactOption(name, { muted: false, mute_until: Date.now() / 1000 + 1800 });
  if (ok) {
    $("#modalMuted").checked = false;
    toast(`「${name}」静音 30 分钟`);
  }
}

async function scanContacts(targetInput) {
  try {
    const data = await api("/api/contacts/scan", null, 30000);
    const names = (data.names || []).filter((n) => !(S.state?.contacts || []).includes(n));
    showScanSuggestions(names, targetInput);
    if (!names.length) toast("没有读到新的联系人");
  } catch (err) {
    toast(`读取失败：${err.message}`, true);
  }
}

function showScanSuggestions(names, input) {
  const old = document.querySelector(".scan-suggest");
  if (old) old.remove();
  if (!names.length) return;
  const box = document.createElement("div");
  box.className = "scan-suggest";
  box.innerHTML = names.slice(0, 12).map((name) => `<button class="suggest-chip">${escapeHtml(name)}</button>`).join("");
  input.closest(".inline-add").after(box);
  box.querySelectorAll("button").forEach((btn) => {
    btn.onclick = async () => {
      await addContact(btn.textContent, null);
      box.remove();
    };
  });
}

function fmtMB(value) {
  const mb = Number(value || 0);
  if (!mb) return "0 MB";
  return mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.round(mb)} MB`;
}

function fmtBytes(value) {
  const n = Number(value || 0);
  if (!n) return "0 MB";
  return n >= 1024 * 1024 * 1024 ? `${(n / 1024 / 1024 / 1024).toFixed(1)} GB` : fmtMB(n / 1024 / 1024);
}

function setMeter(id, percent) {
  const el = $(`#${id}`);
  if (!el) return;
  const pct = Math.max(0, Math.min(100, Number(percent || 0)));
  el.style.width = `${pct}%`;
  el.className = pct >= 88 ? "danger" : pct >= 70 ? "warn" : "";
}

function updateModelHint() {
  const hint = $("#modelHint");
  if (!hint) return;
  const current = ($("#aiModel").value || "").trim();
  if (!current) {
    hint.textContent = "选模型后点「切换并预热」：会先释放旧模型显存，再加载新模型。";
    return;
  }
  const info = S.modelInfo[current] || {};
  const loaded = ((S.memory && S.memory.ollama && S.memory.ollama.models) || []).find((m) => m.name === current);
  const bits = [];
  if (info.size) bits.push(`文件 ${fmtBytes(info.size)}`);
  if (info.parameter_size) bits.push(info.parameter_size);
  if (info.quantization) bits.push(info.quantization);
  if (loaded) bits.push(`已加载 ${fmtBytes(loaded.size_vram || loaded.size)} 显存`);
  else bits.push("当前未加载");
  hint.textContent = `${current} · ${bits.join(" · ")}`;
}

function renderMemory(mem) {
  if (!mem) return;
  const gpu = mem.gpu || {};
  const ram = mem.ram || {};
  if (gpu.available) {
    $("#vramText").textContent = `${fmtMB(gpu.used_mb)} / ${fmtMB(gpu.total_mb)}`;
    $("#vramNote").textContent = `${gpu.name || "NVIDIA GPU"} · 空闲 ${fmtMB(gpu.free_mb)} · GPU ${gpu.util_percent || 0}%${gpu.temperature_c != null ? ` · ${gpu.temperature_c}°C` : ""}`;
    setMeter("vramFill", gpu.percent || 0);
  } else {
    $("#vramText").textContent = "未检测到";
    $("#vramNote").textContent = gpu.error || "没有读取到 NVIDIA 显存";
    setMeter("vramFill", 0);
  }
  if (ram.total_mb) {
    $("#ramText").textContent = `${fmtMB(ram.used_mb)} / ${fmtMB(ram.total_mb)}`;
    $("#ramNote").textContent = `可用 ${fmtMB(ram.free_mb)} · ${Number(ram.percent || 0).toFixed(1)}%`;
    setMeter("ramFill", ram.percent || 0);
  } else {
    $("#ramText").textContent = "未读取到";
    $("#ramNote").textContent = "系统内存信息不可用";
    setMeter("ramFill", 0);
  }
  const ollama = mem.ollama || {};
  const models = ollama.models || [];
  if (ollama.available && models.length) {
    $("#loadedText").textContent = models.length === 1 ? models[0].name : `${models.length} 个模型`;
    $("#loadedNote").innerHTML = models.map((m) => {
      const size = fmtBytes(m.size_vram || m.size);
      const meta = [m.parameter_size, m.quantization].filter(Boolean).join(" · ");
      const where = Number(m.size_vram || 0) ? "显存" : "内存";
      return `${escapeHtml(m.name)} · ${size} ${where}${meta ? ` · ${escapeHtml(meta)}` : ""}`;
    }).join("<br>");
  } else {
    $("#loadedText").textContent = ollama.available ? "未加载" : "未连接";
    $("#loadedNote").textContent = ollama.error || (ollama.available ? "下一条回复会按需加载模型" : "");
  }
  updateModelHint();
}

async function refreshMemory(force = false) {
  const now = Date.now();
  if (S.memoryBusy) return;
  if (!force && now - S.memoryAt < 2800) return;
  S.memoryBusy = true;
  S.memoryAt = now;
  try {
    const data = await api(`/api/memory${force ? "?force=1" : ""}`, null, 8000);
    S.memory = data.memory || null;
    renderMemory(S.memory);
  } catch (err) {
    if (force) toast(`读取内存失败：${err.message}`, true);
  } finally {
    S.memoryBusy = false;
  }
}

function fillRecognizerModels(current) {
  const select = $("#recognizerModel");
  if (!select) return;
  const models = (S.recognizer && S.recognizer.semantic && S.recognizer.semantic.models) || S.models || [];
  const wanted = String(current || "").trim();
  const list = models.slice();
  if (wanted && !list.includes(wanted)) list.unshift(wanted);
  select.innerHTML = list.length
    ? list.map((m) => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`).join("")
    : `<option value="">没有读到模型</option>`;
  if (wanted && list.includes(wanted)) select.value = wanted;
}

function renderRecognizer(data) {
  if (!data) return;
  const ocr = data.ocr || {};
  const sem = data.semantic || {};
  const ocrReady = !!ocr.available;
  $("#ocrModelText").textContent = ocrReady ? (ocr.name || "高精度 OCR") : "v4 内置";
  const ocrBits = [];
  if (ocr.engine) ocrBits.push(ocr.engine);
  if (ocr.size) ocrBits.push(fmtBytes(ocr.size));
  if (ocr.note) ocrBits.push(ocr.note);
  $("#ocrModelNote").textContent = ocrBits.join(" · ") || "使用内置 OCR";
  const semReady = !!sem.available;
  const semOn = !!sem.enabled;
  const hasOllama = Array.isArray(sem.models) && sem.models.length > 0;
  $("#recogStateText").textContent = semOn
    ? (!hasOllama ? "Ollama 未连接" : (semReady ? (sem.loaded ? "CPU 已加载" : "CPU 就绪") : "模型未安装"))
    : "已关闭";
  const semBits = [];
  if (sem.model) semBits.push(sem.model);
  if (semOn) semBits.push("CPU-only");
  if (sem.size) semBits.push(fmtBytes(sem.size));
  if (data.stats && data.stats.last_ms) semBits.push(`上次 ${data.stats.last_ms}ms`);
  if (!semOn) semBits.push("不改写原文，只做理解");
  $("#recogStateNote").textContent = semBits.join(" · ") || "只做理解，不改写聊天原文";
  const badge = $("#recognizerBadge");
  if (badge) {
    badge.textContent = semOn && semReady ? "CPU 小模型" : (semOn ? "等待模型" : "已关闭");
    badge.className = `soft-badge ${semOn && semReady ? "" : "muted"}`.trim();
  }
  fillRecognizerModels((S.settings && S.settings.recognizer && S.settings.recognizer.model) || sem.configured_model || sem.model);
}

async function refreshRecognizer(force = false) {
  const now = Date.now();
  if (S.recognizerBusy) return;
  if (!force && now - S.recognizerAt < 3000) return;
  S.recognizerBusy = true;
  S.recognizerAt = now;
  try {
    const data = await api("/api/recognizer", null, 7000);
    S.recognizer = data;
    renderRecognizer(data);
  } catch (err) {
    if (force) toast(`读取识别状态失败：${err.message}`, true);
  } finally {
    S.recognizerBusy = false;
  }
}

async function testRecognizer() {
  const text = ($("#recognizerInput").value || "").trim();
  if (!text) return toast("先写一句聊天内容", true);
  const btn = $("#recognizerTestBtn");
  btn.disabled = true;
  btn.textContent = "识别中…";
  $("#recognizerResult").textContent = "正在用 CPU 小模型理解…";
  try {
    const data = await api("/api/recognizer/test", { text }, 30000);
    if (!data.ok) {
      $("#recognizerResult").textContent = `没识别出来：${data.error || "未知原因"}`;
    } else {
      $("#recognizerResult").innerHTML = `意图：<strong>${escapeHtml(data.intent)}</strong> · 语气：<strong>${escapeHtml(data.tone)}</strong> · ${data.need_reply ? "需要回复" : "可静默"} · ${data.latency_ms}ms<br>${escapeHtml(data.summary)}`;
    }
  } catch (err) {
    $("#recognizerResult").textContent = `识别失败：${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = "试识别";
  }
}

async function refreshModels(silent = false) {
  try {
    const data = await api("/api/models", null, 12000);
    S.models = data.models || [];
    S.modelInfo = data.model_info || {};
    const select = $("#aiModelSelect");
    select.innerHTML = S.models.length
      ? `<option value="">选择本机模型…</option>` + S.models.map((m) => {
        const size = S.modelInfo[m] && S.modelInfo[m].size ? ` · ${fmtBytes(S.modelInfo[m].size)}` : "";
        return `<option value="${escapeHtml(m)}">${escapeHtml(m)}${size}</option>`;
      }).join("")
      : `<option value="">没有读到模型</option>`;
    const current = (($("#aiModel") && $("#aiModel").value) || "").trim();
    if (current && S.models.includes(current)) select.value = current;
    const pill = $("#modelPill");
    pill.textContent = data.ready ? "就绪" : "未就绪";
    pill.className = `status-pill ${data.ready ? "ok" : "bad"}`;
    if (!silent && data.error) toast(data.error, true);
    if (data.ready && S.settings && !$("#aiModel").value) $("#aiModel").value = data.model;
    updateModelHint();
  } catch (err) {
    $("#modelPill").textContent = "后端未连接";
    $("#modelPill").className = "status-pill bad";
    if (!silent) toast(err.message, true);
  }
}

async function switchModel() {
  const target = ($("#aiModel").value || $("#aiModelSelect").value || "").trim();
  if (!target) {
    toast("先选择要切换的模型", true);
    return;
  }
  const btn = $("#switchModelBtn");
  const oldText = btn.textContent;
  btn.disabled = true;
  btn.textContent = "切换中…";
  const pill = $("#modelPill");
  pill.textContent = "切换中";
  pill.className = "status-pill";
  try {
    const data = await api("/api/models/switch", { model: target }, 180000);
    S.settings = data.settings || S.settings;
    if (data.memory) {
      S.memory = data.memory;
      renderMemory(S.memory);
    }
    await loadSettings();
    await refreshModels(true);
    await refreshMemory(true);
    await poll();
    if (data.warm && data.warm.ok === false) {
      toast(`已切换到 ${target}，但预热失败：${data.warm.error || "未知原因"}`, true);
    } else {
      toast(`已切换到 ${target}，显存已更新`);
    }
  } catch (err) {
    toast(`切换失败：${err.message}`, true);
  } finally {
    btn.disabled = false;
    btn.textContent = oldText;
    refreshModels(true).catch(() => {});
  }
}

async function startEngine(dry) {
  try {
    const data = await api("/api/start", { dry_run: !!dry }, 30000);
    S.state = data.state;
    mergeLogs(S.state.logs || []);
    renderStatus(); renderStats(); renderRunContacts();
    toast(dry ? "已开始演练，不会真的发送" : "已开始自动回复");
    await poll();
  } catch (err) {
    toast(err.message, true);
  }
}

async function stopEngine() {
  try {
    const data = await api("/api/stop", {}, 30000);
    S.state = data.state;
    mergeLogs(S.state.logs || []);
    renderStatus(); renderStats();
    toast("已停止");
    await poll();
  } catch (err) {
    toast(err.message, true);
  }
}

function bind() {
  bindDev();
  $$(".nav-item").forEach((btn) => {
    btn.onclick = () => showPage(btn.dataset.page);
  });

  $("#startDry").onclick = () => startEngine(true);
  $("#startLive").onclick = () => startEngine(false);
  $("#stopBtn").onclick = stopEngine;

  $("#runAddBtn").onclick = () => addContact($("#runAddInput").value, $("#runAddInput"));
  $("#runAddInput").onkeydown = (e) => { if (e.key === "Enter") $("#runAddBtn").click(); };
  $("#contactAddBtn").onclick = () => addContact($("#contactAddInput").value, $("#contactAddInput"));
  $("#contactAddInput").onkeydown = (e) => { if (e.key === "Enter") $("#contactAddBtn").click(); };
  $("#scanBtn").onclick = () => scanContacts($("#runAddInput"));
  $("#scanBtn2").onclick = () => scanContacts($("#contactAddInput"));

  $("#groupAddBtn").onclick = () => saveList("group_names", $("#groupAddInput").value, "add").then(() => { $("#groupAddInput").value = ""; });
  $("#groupAddInput").onkeydown = (e) => { if (e.key === "Enter") $("#groupAddBtn").click(); };
  $("#ignoreAddBtn").onclick = () => saveList("ignore_contacts", $("#ignoreAddInput").value, "add").then(() => { $("#ignoreAddInput").value = ""; });
  $("#ignoreAddInput").onkeydown = (e) => { if (e.key === "Enter") $("#ignoreAddBtn").click(); };
  $("#groupReply").onchange = () => saveSettings($("#groupReply").checked ? "已开启群回复" : "已关闭群回复");

  $("#ruleAddBtn").onclick = () => openRuleModal(-1);
  $("#ruleModalClose").onclick = closeRuleModal;
  $("#ruleModalCancel").onclick = closeRuleModal;
  $("#ruleModalSave").onclick = saveRuleModal;
  $("#ruleModal").onclick = (e) => { if (e.target.id === "ruleModal") closeRuleModal(); };

  $("#syncStickersBtn").onclick = syncStickers;
  $("#uploadStickerBtn").onclick = () => $("#stickerFile").click();
  $("#stickerFile").onchange = (e) => uploadSticker(e.target.files[0]);
  $("#saveStickerBtn").onclick = () => saveSettings("表情设置已保存");

  $("#pickModelBtn").onclick = pickModelFile;
  $("#importModelBtn").onclick = importModel;
  $("#pullModelBtn").onclick = pullModel;
  $("#warmModelBtn").onclick = warmModel;
  $("#unloadModelBtn").onclick = unloadModel;
  $("#modalMute30").onclick = muteContact30;

  $("#sendText").oninput = () => { $("#sendCount").textContent = `${$("#sendText").value.length} / 1000`; };
  $("#sendBtn").onclick = async () => {
    const name = $("#sendContact").value;
    const text = $("#sendText").value.trim();
    if (!name) return toast("还没有联系人", true);
    if (!text) return toast("先写点内容", true);
    $("#sendBtn").disabled = true;
    try {
      await api("/api/send", { name, text }, 30000);
      $("#sendText").value = "";
      $("#sendCount").textContent = "0 / 1000";
      toast(`已发送给「${name}」`);
    } catch (err) {
      toast(err.message, true);
    } finally {
      $("#sendBtn").disabled = false;
    }
  };

  $("#draftBtn").onclick = async () => {
    const name = $("#sendContact").value;
    const intent = $("#draftIntent").value.trim();
    if (!name) return toast("还没有联系人", true);
    if (!intent) return toast("先写想表达的意思", true);
    $("#draftBtn").disabled = true;
    $("#draftBtn").textContent = "正在写…";
    try {
      const data = await api("/api/draft", { name, intent }, 180000);
      S.draft = data.text;
      $("#draftBox").textContent = data.text;
      $("#draftBox").classList.add("filled");
      $("#draftFoot").classList.remove("hidden");
    } catch (err) {
      toast(err.message, true);
    } finally {
      $("#draftBtn").disabled = false;
      $("#draftBtn").textContent = "写一句";
    }
  };
  $("#draftAgain").onclick = () => $("#draftBtn").click();
  $("#draftUse").onclick = () => {
    if (!S.draft) return;
    showPage("send");
    $("#sendText").value = S.draft;
    $("#sendText").dispatchEvent(new Event("input"));
    $("#sendText").focus();
  };
  $("#draftSend").onclick = async () => {
    if (!S.draft || S._draftSending) return;
    S._draftSending = true;
    const name = $("#sendContact").value;
    try {
      await api("/api/send", { name, text: S.draft }, 30000);
      toast(`已发送给「${name}」`);
      S.draft = "";
      $("#draftFoot").classList.add("hidden");
      $("#draftBox").textContent = "已发送。";
      $("#draftBox").classList.remove("filled");
    } catch (err) {
      toast(err.message, true);
    } finally {
      S._draftSending = false;
    }
  };

  $$("#backendSeg button").forEach((btn) => {
    btn.onclick = () => {
      $$("#backendSeg button").forEach((b) => b.classList.toggle("active", b === btn));
      S.backend = btn.dataset.backend;
      $("#openaiKeyWrap").classList.toggle("hidden", S.backend !== "openai");
    };
  });
  $("#aiModelSelect").onchange = () => {
    if ($("#aiModelSelect").value) $("#aiModel").value = $("#aiModelSelect").value;
    updateModelHint();
  };
  $("#aiModel").oninput = () => updateModelHint();
  $("#switchModelBtn").onclick = switchModel;
  $("#refreshMemoryBtn").onclick = () => refreshMemory(true);
  $("#saveRecognizerBtn").onclick = async () => {
    if (await saveSettings("识别设置已保存")) await refreshRecognizer(true);
  };
  $("#recognizerTestBtn").onclick = testRecognizer;
  $("#recognizerInput").onkeydown = (e) => { if (e.key === "Enter") $("#recognizerTestBtn").click(); };
  $("#aiTemp").oninput = () => {
    $("#tempVal").textContent = Number($("#aiTemp").value).toFixed(2).replace(/0$/, "");
  };
  $("#webEnabled").onchange = () => $("#webProviderWrap").classList.toggle("hidden", !$("#webEnabled").checked);
  $("#quietEnabled").onchange = () => $("#quietHoursWrap").classList.toggle("hidden", !$("#quietEnabled").checked);
  $("#typingEnabled").onchange = () => $("#typingWrap").classList.toggle("hidden", !$("#typingEnabled").checked);
  $("#repStickerEnabled").onchange = syncDependentSettings;
  $("#replyStickerEnabled").onchange = syncDependentSettings;
  $("#cuteTailEnabled").onchange = syncDependentSettings;
  $("#repBacklog").onchange = () => saveSettings($("#repBacklog").checked ? "已开启启动补回" : "已关闭启动补回");
  $("#saveAiBtn").onclick = () => saveSettings("AI 设置已保存");
  $("#saveReplyBtn").onclick = () => saveSettings("回复设置已保存");
  $("#warmBtn").onclick = async () => {
    $("#warmBtn").disabled = true;
    try {
      const data = await api("/api/models/warm", {}, 120000);
      if (data.ok) toast(`已预热 ${data.model}`);
      else toast(data.error || "预热失败", true);
      refreshMemory(true);
    } catch (err) { toast(err.message, true); }
    finally { $("#warmBtn").disabled = false; }
  };
  $("#unloadBtn").onclick = async () => {
    try {
      const data = await api("/api/models/unload", {}, 60000);
      toast(data.ok ? "已请求卸载显存" : (data.error || "卸载失败"), !data.ok);
      refreshMemory(true);
    } catch (err) { toast(err.message, true); }
  };
  $("#refreshModels").onclick = () => refreshModels(false);

  $("#testBtn").onclick = async () => {
    const text = $("#testInput").value.trim() || "在吗？今天忙不忙";
    $("#testBtn").disabled = true;
    $("#testResult").textContent = "正在想…";
    try {
      const data = await api("/api/test", { text }, 180000);
      $("#testResult").textContent = data.text;
    } catch (err) {
      $("#testResult").textContent = `没回出来：${err.message}`;
    } finally {
      $("#testBtn").disabled = false;
    }
  };
  $("#testInput").onkeydown = (e) => { if (e.key === "Enter") $("#testBtn").click(); };

  $$("#logFilter button").forEach((btn) => {
    btn.onclick = () => {
      $$("#logFilter button").forEach((b) => b.classList.toggle("active", b === btn));
      S.filter = btn.dataset.level;
      renderFullLogs();
    };
  });
  $("#clearLogsBtn").onclick = () => { S.logs.clear(); renderRunLogs(); renderFullLogs(); };
  $("#openLogsBtn").onclick = async () => {
    try { await api("/api/logs/open", {}); } catch (err) { toast(err.message, true); }
  };
  $("#logSearch").oninput = (e) => { S.logQuery = e.target.value; renderFullLogs(); };
  $("#exportLogsBtn").onclick = exportLogs;

  $("#modalClose").onclick = closeContactModal;
  $("#modalCancel").onclick = closeContactModal;
  $("#modalSave").onclick = saveContactModal;
  $("#contactModal").onclick = (e) => { if (e.target.id === "contactModal") closeContactModal(); };

  $("#quitBtn").onclick = async () => {
    if (S.state?.running && !confirm("引擎还在运行，退出会停止自动回复。确定退出？")) return;
    try { await api("/api/quit", {}); } catch (err) { /* 退出时后端可能已断开 */ }
    setTimeout(() => window.close(), 300);
  };

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closeContactModal(); closeRuleModal(); }
  });
}

function tickClock() {
  const d = new Date();
  $("#topClock").textContent = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

(async function init() {
  bind();
  tickClock();
  setInterval(tickClock, 30000);
  // 先起轮询，界面立刻可用；初始加载并行跑，后端慢时不再卡住首屏。
  S.pollTimer = setInterval(poll, 1800);
  poll();
  await Promise.allSettled([loadSettings(), loadRules(), loadStickers()]);
  refreshModels(true).catch(() => {});
  refreshMemory(true);
  refreshRecognizer(true).catch(() => {});
  resumePullIfRunning();
  // 带 #dev 启动（或 electron desktop --dev）时直接进开发者页，方便排查。
  if (location.hash === "#dev") {
    // 只是本次启动临时打开，不写 localStorage，正常启动仍是关闭状态。
    S.devOn = true;
    syncDevUi();
    showPage("dev");
    refreshDev();
  }
})();
