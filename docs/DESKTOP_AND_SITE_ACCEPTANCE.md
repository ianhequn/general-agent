# Desktop App and Product Site Acceptance

## Product distinction

MyCodex focuses on local-first work, interchangeable model providers, visible approval and sandbox boundaries, and replayable learning traces. It is an open implementation intended to be inspected and modified. It does not claim model-quality or performance advantages over Codex.

## Windows desktop app

- Electron 45.6.0 opens the local MyCodex workbench in a standalone window.
- The Python backend is bundled as a PyInstaller sidecar. A release run starts the sidecar without requiring Python to be present on the end user's machine.
- The desktop renderer has context isolation, Node integration disabled, and only one narrow IPC action: opening the native workspace folder picker. External navigation is blocked, and IPC checks the sender origin.
- The app starts the backend on a loopback port, waits for `/api/health`, and stops the backend process tree when the window closes.
- Windows NSIS installer is produced by `cd desktop && npm run dist`. Current artifact: `desktop/release/MyCodex Setup 0.2.0.exe`.
- Live acceptance: release build opened the bundled backend, reported Docker health, displayed the native folder picker, returned to the workbench on cancel, and exited with its backend listener stopped.
- Build validation: PyInstaller sidecar `--help` and live `/api/health` both passed. Electron renderer and preload use Node syntax checks. `npm audit --audit-level=moderate` reports zero vulnerabilities.

## Product site

- Standalone responsive static site lives under `site/` and can be served from any static host.
- Chromium visual review covered a desktop viewport and 390 px mobile viewport. Reload completed with zero console errors.
- `npm run test:site` checks the live static page at 1440 px, 390 px, and 320 px and rejects horizontal overflow, local asset failures, and browser page errors.
- `.github/workflows/desktop.yml` builds Windows NSIS, macOS DMG, and Linux AppImage installers on each push/PR, audits npm dependencies, and retains each installer artifact for 14 days. The successful hosted run is [47117845126](https://github.com/ianhequn/general-agent/actions/runs/47117845126); all three platform artifacts were uploaded.
- CI explicitly runs `node node_modules/electron/install.js` after `npm ci`. The npm package can be present while its Electron runtime directory is absent, which otherwise makes `electronDist` packaging fail on clean runners.
- The product site is live at <https://ianhequn.github.io/general-agent/> through GitHub Pages. The deployment steps and optional custom-domain path are documented in `docs/PUBLISHING_WITH_GITHUB_PAGES.md`. A custom domain, release signing, and auto-updates remain future release tasks.
- First publish succeeded in [Pages workflow run 47121563029](https://github.com/ianhequn/general-agent/actions/runs/47121563029). Public browser verification: title correct, page/CSS/JS HTTP 200, zero browser console errors, and no horizontal overflow at 390 px or 1440 px.

## Repository regression

- `npm run test:browser`: passed for Chromium, including the existing workbench flows.
- `npm run test:site`: passed at desktop, mobile, and narrow mobile widths.
- GitHub hosted desktop installer matrix: Windows, macOS, and Ubuntu all passed; installer artifacts are available from run 47117845126 for 14 days.
- GitHub hosted Chromium, Firefox, and WebKit UI acceptance: passed. Python CI run 47117844199 has passed its Linux/Windows, security, packaging, and browser jobs; macOS wheel jobs are still queued.
- `python -m pytest -q`: 276 passed, 8 skipped, 22 subtests passed; one upstream pytest deprecation warning.
- `git diff --check`: passed; Git reports only the repository's configured LF-to-CRLF normalization notices for the edited workbench assets.
