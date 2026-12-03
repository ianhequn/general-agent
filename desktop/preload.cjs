const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('mycodexDesktop', Object.freeze({
  pickWorkspace: () => ipcRenderer.invoke('mycodex:pick-workspace'),
}));
