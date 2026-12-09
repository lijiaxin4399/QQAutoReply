const { app, BrowserWindow, dialog, ipcMain, screen, shell } = require("electron");
const path = require("path");
const fs = require("fs");
const http = require("http");
const { spawn, execFile } = require("child_process");

app.setName("猫助手 4.0");
if (process.platform === "win32") app.setAppUserModelId("com.catdesk.app");

const ROOT = path.resolve(__dirname, "..");
const PY = path.join(ROOT, ".venv", "Scripts", "python.exe");
const PORT = 47830;
const BASE = `http://127.0.0.1:${PORT}`;
const LOG_DIR = path.join(ROOT, "logs");

let win = null;
let child = null;
let quitting = false;
let restarting = false;
let serverLog = null;
let watchdog = null;

function log(message) {
  try {
    fs.mkdirSync(LOG_DIR, { recursive: true });
    fs.appendFileSync(path.join(LOG_DIR, "desktop.log"),
      `[${new Date().toISOString()}] ${message}\n`);
  } catch (_) {}
}

function ping(timeout = 900) {
  return new Promise((resolve) => {
    const req = http.get(BASE + "/api/ping", { timeout }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.on("error", () => resolve(false));
    req.on("timeout", () => { req.destroy(); resolve(false); });
  });
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function stopBackend() {
  const proc = child;
  child = null;
  if (!proc) return;
  if (!proc.killed && proc.pid) {
    await new Promise((resolve) => {
      execFile("taskkill", ["/PID", String(proc.pid), "/T", "/F"], { windowsHide: true }, () => resolve());
    });
  }
  try { proc.kill(); } catch (_) {}
}

async function ensureBackend() {
  if (await ping()) return true;
  if (!fs.existsSync(PY)) {
    dialog.showErrorBox("找不到 Python 环境", `没有找到：${PY}\n请确认 D 盘的 .venv 还在。`);
    return false;
  }
  fs.mkdirSync(LOG_DIR, { recursive: true });
  try { if (serverLog) serverLog.end(); } catch (_) {}
  serverLog = fs.createWriteStream(path.join(LOG_DIR, "server_electron.log"), { flags: "a" });
  child = spawn(PY, ["-m", "catdesk.server", "--port", String(PORT)], {
    cwd: ROOT,
    windowsHide: true,
    env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" },
  });
  const proc = child;
  proc.stdout.on("data", (d) => serverLog && serverLog.write(d));
  proc.stderr.on("data", (d) => serverLog && serverLog.write(d));
  proc.on("error", (err) => log(`后端启动失败：${err.message}`));
  proc.on("exit", (code, signal) => {
    if (child === proc) child = null;
    log(`后端退出：code=${code} signal=${signal || ""}`);
    if (!quitting && !restarting) setTimeout(() => restartBackend("后端进程退出"), 1200);
  });
  for (let i = 0; i < 120; i++) {
    if (await ping()) return true;
    await sleep(160);
  }
  return false;
}

async function restartBackend(reason) {
  if (quitting || restarting) return;
  restarting = true;
  log(`准备重启后端：${reason}`);
  await stopBackend();
  let ok = false;
  for (let attempt = 0; attempt < 3 && !quitting; attempt++) {
    await sleep(attempt ? 1200 : 500);
    ok = await ensureBackend();
    if (ok) break;
  }
  if (ok) {
    log("后端已恢复");
    if (win && !win.isDestroyed()) {
      try { win.reload(); } catch (_) {}
    }
  } else {
    log("后端自动重启失败");
  }
  restarting = false;
}

function startWatchdog() {
  if (watchdog) clearInterval(watchdog);
  watchdog = setInterval(async () => {
    if (quitting || restarting || !child) return;
    if (await ping(2500)) return;
    await restartBackend("健康检查超时");
  }, 15000);
}

function toggleDevTools() {
  if (!win || win.isDestroyed()) return false;
  const wc = win.webContents;
  if (wc.isDevToolsOpened()) wc.closeDevTools();
  else wc.openDevTools({ mode: "bottom" });
  return wc.isDevToolsOpened();
}

function createWindow() {
  const area = screen.getPrimaryDisplay().workArea;
  const width = Math.max(1000, Math.min(1320, area.width - 40));
  const height = Math.max(700, Math.min(880, area.height - 40));
  win = new BrowserWindow({
    width,
    height,
    x: area.x + Math.round((area.width - width) / 2),
    y: area.y + Math.round((area.height - height) / 2),
    minWidth: 960,
    minHeight: 620,
    show: false,
    backgroundColor: "#fff6f2",
    title: "猫助手 4.0",
    icon: path.join(__dirname, "ui", "assets", "icon.ico"),
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
      spellcheck: false,
      backgroundThrottling: false,
    },
  });
  win.setMenuBarVisibility(false);
  // `electron desktop --dev` 直接打开开发者页，省得每次手点。
  const devStart = process.argv.includes("--dev");
  win.loadURL(BASE + (devStart ? "/#dev" : "/"));
  win.webContents.on("before-input-event", (event, input) => {
    if (input.type !== "keyDown" || input.isAutoRepeat) return;
    const key = String(input.key || "").toLowerCase();
    if (key === "f12" || (input.control && input.shift && ["d", "i", "j"].includes(key))) {
      event.preventDefault();
      toggleDevTools();
    }
  });
  win.once("ready-to-show", () => { win.show(); win.focus(); });
  // 后端短暂重启或渲染进程崩溃时自动恢复，不留白屏。
  win.webContents.on("did-fail-load", (_e, code, _desc, _url, isMainFrame) => {
    if (!isMainFrame || code === -3) return; // -3 = 主动取消
    log(`页面加载失败 code=${code}，1.2s 后重试`);
    setTimeout(() => { if (win && !win.isDestroyed()) win.loadURL(BASE + "/"); }, 1200);
  });
  win.webContents.on("render-process-gone", (_e, details) => {
    log(`渲染进程退出：${details.reason}`);
    if (win && !win.isDestroyed()) win.reload();
  });
  win.on("closed", () => { win = null; });
}

async function shutdown() {
  if (quitting) return;
  quitting = true;
  try {
    await fetch(BASE + "/api/quit", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Cat-Client": "1" },
      signal: AbortSignal.timeout(6000),
    }).catch(() => {});
  } catch (_) {}
  await sleep(250);
  await stopBackend();
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (!win || win.isDestroyed()) { createWindow(); return; }
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
  });

  app.whenReady().then(async () => {
    ipcMain.handle("app:quit", () => app.quit());
    ipcMain.handle("toggle-devtools", () => toggleDevTools());
    ipcMain.handle("reload-ui", () => {
      if (win && !win.isDestroyed()) win.reload();
      return true;
    });
    ipcMain.handle("open-external", async (_event, url) => {
      const target = String(url || "");
      if (!/^https?:\/\//i.test(target)) return false;
      await shell.openExternal(target);
      return true;
    });
    ipcMain.handle("pick-model", async () => {
      const result = await dialog.showOpenDialog(win, {
        title: "选择 GGUF 模型文件",
        properties: ["openFile"],
        filters: [{ name: "GGUF 模型", extensions: ["gguf"] }],
      });
      return result.canceled ? "" : (result.filePaths[0] || "");
    });
    const ok = await ensureBackend();
    if (!ok) {
      dialog.showErrorBox("后端没起来", "Python 服务没有在规定时间内响应，请查看 logs/server_electron.log。");
      app.quit();
      return;
    }
    // 不自动恢复上次的自动回复：每次打开都先由用户确认。
    createWindow();
    startWatchdog();
  });

  app.on("before-quit", async (event) => {
    if (quitting) return;
    event.preventDefault();
    if (watchdog) clearInterval(watchdog);
    await shutdown();
    app.exit(0);
  });

  app.on("window-all-closed", () => app.quit());
}
