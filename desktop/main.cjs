const { app, BrowserWindow, dialog, ipcMain } = require('electron');
const { spawn, execFile } = require('node:child_process');
const net = require('node:net');
const path = require('node:path');

let backend;
let window;

function findFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address();
      server.close(error => error ? reject(error) : resolve(port));
    });
  });
}

async function waitForBackend(url) {
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    if (backend?.exitCode !== null && backend?.exitCode !== undefined) {
      throw new Error(`MyCodex backend stopped (exit ${backend.exitCode}).`);
    }
    try {
      const response = await fetch(`${url}/api/health`);
      if (response.ok) return;
    } catch { /* backend is still starting */ }
    await new Promise(resolve => setTimeout(resolve, 250));
  }
  throw new Error('MyCodex backend did not become ready within 30 seconds.');
}

async function startBackend() {
  const port = await findFreePort();
  const repoRoot = path.resolve(__dirname, '..');
  const packagedBackend = path.join(process.resourcesPath, 'backend', process.platform === 'win32' ? 'mycodex-backend.exe' : 'mycodex-backend');
  const python = process.env.MYCODEX_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
  backend = app.isPackaged
    ? spawn(packagedBackend, ['--port', String(port)], { stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true })
    : spawn(python, ['-m', 'mycodex.app', '--port', String(port)], {
        cwd: repoRoot,
        env: { ...process.env, PYTHONPATH: path.join(repoRoot, 'src') },
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
      });
  let stderr = '';
  backend.stderr.on('data', chunk => { stderr = (stderr + chunk.toString()).slice(-4000); });
  backend.on('error', error => console.error('Could not start MyCodex backend:', error));
  const url = `http://127.0.0.1:${port}`;
  try {
    await waitForBackend(url);
  } catch (error) {
    throw new Error(`${error.message}${stderr ? `\n${stderr}` : ''}`);
  }
  return url;
}

function stopBackend() {
  if (!backend || backend.exitCode !== null) return;
  if (process.platform === 'win32' && backend.pid) {
    execFile('taskkill', ['/pid', String(backend.pid), '/T', '/F'], { windowsHide: true }, error => {
      if (error) console.error('Could not stop the MyCodex backend process tree:', error.message);
    });
    return;
  }
  backend.kill('SIGTERM');
  const timer = setTimeout(() => backend?.kill('SIGKILL'), 3000);
  timer.unref();
}

async function createWindow() {
  try {
    const url = await startBackend();
    window = new BrowserWindow({
      width: 1440,
      height: 960,
      minWidth: 920,
      minHeight: 640,
      title: 'MyCodex',
      backgroundColor: '#f1f3ed',
      webPreferences: {
        preload: path.join(__dirname, 'preload.cjs'),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
    const trustedOrigin = new URL(url).origin;
    window.webContents.on('will-navigate', (event, destination) => {
      if (new URL(destination).origin !== trustedOrigin) event.preventDefault();
    });
    window.webContents.on('will-redirect', (event, destination) => {
      if (new URL(destination).origin !== trustedOrigin) event.preventDefault();
    });
    ipcMain.handle('mycodex:pick-workspace', async event => {
      if (event.senderFrame?.url && new URL(event.senderFrame.url).origin !== trustedOrigin) {
        throw new Error('Workspace picker is only available to the local MyCodex workbench.');
      }
      const result = await dialog.showOpenDialog(window, {
        title: '选择代码工作区',
        properties: ['openDirectory'],
      });
      return result.canceled ? null : result.filePaths[0];
    });
    await window.loadURL(url);
  } catch (error) {
    await dialog.showMessageBox({ type: 'error', title: 'MyCodex 启动失败', message: error.message });
    app.quit();
  }
}

app.whenReady().then(createWindow);
app.on('before-quit', stopBackend);
app.on('window-all-closed', () => app.quit());
