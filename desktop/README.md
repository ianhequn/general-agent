# MyCodex Desktop

Electron hosts the existing local MyCodex workbench in a native application window. The Python service listens only on `127.0.0.1`; closing the app stops its child process.

The desktop window adds an operating-system folder picker for choosing a workspace. The preload bridge exposes only this action; arbitrary Node APIs are unavailable to the renderer. Navigation and IPC requests are restricted to the local service origin.

## Development

From this directory:

```powershell
npm install
```

In the repository's Python environment, install the project, then run:

```powershell
python -m pip install -e ..
npm start
```

If Python is not on `PATH`, set `MYCODEX_PYTHON` to its executable before `npm start`.

## Build an installer

Build on the target operating system. The backend is packaged as a PyInstaller sidecar, so end users do not need Python installed. Docker remains an optional external dependency for sandboxed command execution.

```powershell
python -m pip install -e ..
python -m pip install -r build-requirements.txt
npm install
npm run dist
```

Electron Builder writes platform installers under `release/`. Windows NSIS, macOS DMG, and Linux AppImage are configured. Cross-platform signing, update delivery, and CI artifact publication are not configured yet.

The Electron package's postinstall script downloads the platform runtime used by the installer. If npm blocks install scripts, approve Electron with `npm install-scripts approve electron`, then run `npm rebuild electron`.

## Local security boundary

The renderer has context isolation enabled and Node integration disabled. It loads only the Python service's loopback URL. The service checks loopback Host and same-origin requests. The desktop shell exposes only the folder picker through IPC; the main process checks its sender origin and blocks external navigation. The app still requires explicit user configuration for model credentials, and command isolation depends on Docker being installed and available.
