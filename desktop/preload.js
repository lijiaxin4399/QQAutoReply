const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("catDesktop", {
  quit: () => ipcRenderer.invoke("app:quit"),
  openExternal: (url) => ipcRenderer.invoke("open-external", url),
  pickModel: () => ipcRenderer.invoke("pick-model"),
  toggleDevTools: () => ipcRenderer.invoke("toggle-devtools"),
  reloadUi: () => ipcRenderer.invoke("reload-ui"),
});
