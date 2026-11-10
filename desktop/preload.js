const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("desktop", {
  platform: process.platform,
  version: process.env.npm_package_version || "",
  openDataDir: () => ipcRenderer.invoke("open-data-dir"),
  openLogs: () => ipcRenderer.invoke("open-logs"),
  openMpEditor: (accountId) => ipcRenderer.invoke("open-mp-editor", accountId),
});
