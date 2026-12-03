import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { once } from 'node:events';
import { createServer } from 'node:net';
import { access, mkdir, mkdtemp, readFile, rm, stat } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium, firefox, webkit } from 'playwright';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const python = process.env.MYCODEX_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');

async function reservePort() {
  const server = createServer();
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const { port } = server.address();
  await new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  return port;
}

async function waitForServer(url, child, logs) {
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) throw new Error(`Fake UI server exited early.\n${logs()}`);
    try {
      const response = await fetch(`${url}/api/health`);
      if (response.ok) return;
    } catch {}
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  throw new Error(`Fake UI server did not become ready.\n${logs()}`);
}

async function startNewTask(page, { waitForProvider = true } = {}) {
  const navigation = page.waitForNavigation({ waitUntil: 'domcontentloaded' });
  await page.locator('#newTask').click();
  await navigation;
  if (waitForProvider) {
    await page.waitForFunction(() => {
      const button = document.querySelector('#runButton');
      return button && !button.disabled;
    });
  }
}

async function ensureAdvancedSettingsOpen(page) {
  const settings = page.locator('#advancedSettings');
  // This helper prepares a later test step. Mouse and keyboard interaction with
  // <details> are covered explicitly near the start of the suite; toggling here
  // can race provider initialization, which also sets the initial open state.
  await settings.evaluate((element) => { element.open = true; });
  await page.waitForFunction(() => document.querySelector('#advancedSettings')?.open === true);
}

async function holdWorkspaceLock(workspace) {
  const lockProgram = [
    'from pathlib import Path',
    'import sys',
    'from mycodex.workspace_lock import WorkspaceLease',
    'lease = WorkspaceLease(Path(sys.argv[1])).acquire()',
    'print("WORKSPACE_LOCKED", flush=True)',
    'sys.stdin.read()',
    'lease.release()',
  ].join('\n');
  const child = spawn(python, ['-c', lockProgram, workspace], {
    cwd: root,
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  let childOutput = '';
  let childError = '';
  child.stdout.setEncoding('utf8').on('data', (chunk) => { childOutput += chunk; });
  child.stderr.setEncoding('utf8').on('data', (chunk) => { childError += chunk; });
  await new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error(
      `Workspace lock helper did not acquire its lease. ${childError}`,
    )), 10_000);
    child.stdout.on('data', () => {
      if (childOutput.includes('WORKSPACE_LOCKED')) {
        clearTimeout(timeout);
        resolve();
      }
    });
    child.once('error', (error) => {
      clearTimeout(timeout);
      reject(error);
    });
    child.once('exit', (code) => {
      if (!childOutput.includes('WORKSPACE_LOCKED')) {
        clearTimeout(timeout);
        reject(new Error(`Workspace lock helper exited (${code}). ${childError}`));
      }
    });
  });
  return async () => {
    if (child.exitCode === null) {
      child.stdin.end();
      await Promise.race([
        once(child, 'exit'),
        new Promise((resolve) => setTimeout(resolve, 2_000)),
      ]);
      if (child.exitCode === null) child.kill('SIGKILL');
    }
  };
}

const temporaryRoot = await mkdtemp(path.join(os.tmpdir(), 'mycodex-browser-e2e-'));
const workspace = path.join(temporaryRoot, 'workspace');
const runsDir = path.join(temporaryRoot, 'runs');
const port = await reservePort();
const baseUrl = `http://127.0.0.1:${port}`;
let server;
let browser;
let serverOutput = '';

try {
  await mkdir(workspace);
  server = spawn(python, [
    'tests/manual_ui_server.py', '--port', String(port), '--runs-dir', runsDir,
  ], { cwd: root, stdio: ['ignore', 'pipe', 'pipe'] });
  server.stdout.setEncoding('utf8').on('data', (chunk) => { serverOutput += chunk; });
  server.stderr.setEncoding('utf8').on('data', (chunk) => { serverOutput += chunk; });
  await waitForServer(baseUrl, server, () => serverOutput);

  const browserEngine = process.env.MYCODEX_BROWSER_ENGINE || 'chromium';
  const browserTypes = { chromium, firefox, webkit };
  const browserType = browserTypes[browserEngine];
  if (!browserType) {
    throw new Error(`Unsupported browser engine: ${browserEngine}. Choose chromium, firefox, or webkit.`);
  }
  const launchOptions = { headless: true };
  const executablePath = process.env.MYCODEX_BROWSER_EXECUTABLE
    || (browserEngine === 'chromium' ? process.env.MYCODEX_CHROMIUM_EXECUTABLE : undefined);
  if (executablePath) launchOptions.executablePath = executablePath;
  browser = await browserType.launch(launchOptions);
  const page = await browser.newPage();
  const pageErrors = [];
  let failFirstHealthCheck = true;
  page.on('pageerror', (error) => pageErrors.push(error.message));
  await page.route('**/api/health?image=*', async (route) => {
    if (failFirstHealthCheck) {
      failFirstHealthCheck = false;
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({detail: 'temporary health check failure'}),
      });
      return;
    }
    await route.continue();
  });
  const homeResponse = await page.goto(baseUrl, { waitUntil: 'domcontentloaded' });
  const csp = homeResponse.headers()['content-security-policy'];
  assert.match(csp, /script-src 'self'/);
  assert.doesNotMatch(csp.split('script-src ')[1].split(';')[0], /unsafe-inline/);
  const securityNotice = await page.locator('.right .panel').nth(2).textContent();
  assert.match(securityNotice, /文件查看和编辑由本机 Web 进程直接在所选工作区内执行/);
  assert.match(securityNotice, /文件工具的路径与敏感文件规则不构成操作系统隔离/);
  assert.match(securityNotice, /命令输出会发送给所选模型服务/);
  assert.match(securityNotice, /获批命令可读取或修改工作区内的任意文件，包括 \.env、SSH 私钥或云凭据/);
  await page.locator('#provider option[value="custom"]').waitFor({ state: 'attached' });
  assert.equal(await page.locator('#advancedSettings').evaluate((settings) => settings.open), false);
  const taskBox = await page.locator('#task').boundingBox();
  assert.ok(taskBox.y + taskBox.height <= 720, 'task composer should remain visible on the initial desktop viewport');
  for (const width of [1440, 1024, 900, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    await page.locator('#advancedSettings summary').click();
    const dimensions = await page.evaluate(() => ({
      viewport: document.documentElement.clientWidth,
      content: document.documentElement.scrollWidth,
    }));
    assert.ok(
      dimensions.content <= dimensions.viewport,
      `expanded settings overflow at ${width}px: ${JSON.stringify(dimensions)}`,
    );
    await page.locator('#advancedSettings summary').click();
  }
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.getByText('Sandbox 状态未知：Sandbox 状态请求失败 (503)').waitFor();
  assert.equal(await page.locator('#dockerStatus').textContent(), '无法检查');
  assert.equal(await page.locator('#pullImage').textContent(), '不可用');
  assert.deepEqual(await page.locator('#provider option').evaluateAll((options) =>
    options.map((option) => [option.value, option.textContent])), [
    ['openai', 'OpenAI'],
    ['deepseek', 'DeepSeek'],
    ['openrouter', 'OpenRouter'],
    ['siliconflow', 'SiliconFlow'],
    ['ollama', 'Ollama'],
    ['anthropic', 'Anthropic'],
    ['gemini', 'Gemini'],
    ['custom', '自定义兼容 API'],
  ]);
  await ensureAdvancedSettingsOpen(page);
  const apiKeyEnv = page.locator('#apiKeyEnv');
  assert.equal(await apiKeyEnv.isVisible(), true,
    'built-in Providers should allow overriding the API key environment variable');
  assert.equal(await apiKeyEnv.getAttribute('placeholder'), 'OPENAI_API_KEY');
  await page.locator('#provider').selectOption('deepseek');
  await apiKeyEnv.fill('deepseeekapi');
  assert.match(await page.locator('#providerReadiness').textContent(),
    /将从 deepseeekapi 读取 API Key/);
  await apiKeyEnv.fill('');
  await apiKeyEnv.dispatchEvent('change');
  await page.locator('#provider').selectOption('openai');
  await page.locator('#advancedSettings').evaluate((settings) => { settings.open = false; });
  await page.locator('#advancedSettings summary').focus();
  await page.keyboard.press('Tab');
  assert.equal(await page.evaluate(() => document.activeElement.id), 'task');
  assert.equal(await page.evaluate(() => document.activeElement.matches(':focus-visible')), true,
    'keyboard navigation should have a visible focus indicator');
  await page.keyboard.press('Shift+Tab');
  assert.equal(await page.evaluate(() => document.activeElement.tagName), 'SUMMARY');
  await page.keyboard.press('Space');
  assert.equal(await page.locator('#advancedSettings').evaluate((settings) => settings.open), true,
    'advanced settings should be keyboard operable');
  await page.keyboard.press('Space');
  assert.equal(await page.locator('#advancedSettings').evaluate((settings) => settings.open), false);
  await page.locator('#provider').selectOption('custom');
  assert.equal(await page.locator('#advancedSettings').evaluate((settings) => settings.open), true);
  assert.match(await page.locator('#providerReadiness').textContent(), /自定义 Provider/);
  await page.locator('#apiKeyEnv').fill('MY_PROVIDER_API_KEY');
  assert.match(await page.locator('#providerReadiness').textContent(), /MY_PROVIDER_API_KEY/);
  await page.locator('#baseUrl').fill('https://provider.example/v1?api-version=2026-01-01');
  await page.locator('#baseUrl').dispatchEvent('change');
  let preferences = await page.evaluate(() =>
    JSON.parse(localStorage.getItem('mycodex.preferences.v1') || '{}'));
  assert.equal(preferences.baseUrl, 'https://provider.example/v1?api-version=2026-01-01');

  const browserUrlSecret = 'browser-url-secret';
  await page.locator('#baseUrl').fill(`https://provider.example/v1?x-api-key=${browserUrlSecret}`);
  await page.locator('#baseUrl').dispatchEvent('change');
  const storedUnsafePreferences = await page.evaluate(() =>
    localStorage.getItem('mycodex.preferences.v1') || '{}');
  assert.equal(JSON.parse(storedUnsafePreferences).baseUrl, undefined);
  assert.equal(storedUnsafePreferences.includes(browserUrlSecret), false);

  await page.evaluate((secret) => localStorage.setItem(
    'mycodex.preferences.v1',
    JSON.stringify({baseUrl: `https://provider.example/v1?api_key=${secret}`}),
  ), browserUrlSecret);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.locator('#provider option[value="custom"]').waitFor({ state: 'attached' });
  await page.waitForFunction(() => {
    const button = document.querySelector('#runButton');
    return button && !button.disabled;
  });
  preferences = await page.evaluate(() =>
    JSON.parse(localStorage.getItem('mycodex.preferences.v1') || '{}'));
  assert.equal(preferences.baseUrl, undefined, 'legacy credential-bearing URL must be scrubbed');
  assert.equal(await page.locator('#baseUrl').inputValue(), '');
  await ensureAdvancedSettingsOpen(page);
  await page.locator('#maxCalls').fill('7');
  await page.locator('#maxCalls').dispatchEvent('change');
  await page.locator('#commandTimeout').fill('45');
  await page.locator('#commandTimeout').dispatchEvent('change');
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.locator('#provider option[value="custom"]').waitFor({ state: 'attached' });
  await page.waitForFunction(() => {
    const button = document.querySelector('#runButton');
    return button && !button.disabled;
  });
  assert.equal(await page.locator('#maxCalls').inputValue(), '7');
  assert.equal(await page.locator('#commandTimeout').inputValue(), '45');

  await startNewTask(page);
  const releaseWorkspaceLock = await holdWorkspaceLock(workspace);
  try {
    const lockedTask = 'Keep this task when another process owns the workspace.';
    await page.locator('#workspace').fill(workspace);
    await page.locator('#task').fill(lockedTask);
    await page.locator('#runButton').click();
    await page.getByText(/Agent run is already active for this workspace/).waitFor();
    assert.equal(await page.locator('#task').inputValue(), lockedTask);
    assert.equal(await page.locator('#workspace').inputValue(), workspace);
    assert.equal(await page.locator('#runButton').isDisabled(), false,
      'the user should be able to retry after the competing run ends');
    assert.equal(await page.locator('#stateBadge').getAttribute('data-status'), 'error');
    assert.equal(await page.locator('#healthText').textContent(), '启动失败',
      'the live status region should announce a rejected start');
  } finally {
    await releaseWorkspaceLock();
  }

  const pullImage = page.locator('#pullImage');
  await page.waitForFunction(() => document.querySelector('#pullImage')?.textContent === '已缓存');
  assert.equal(await pullImage.isDisabled(), true,
    'an image already cached locally should not trigger a registry pull');
  await ensureAdvancedSettingsOpen(page);
  await page.locator('#sandboxImage').fill('python:fake-progress');
  await page.locator('#sandboxImage').dispatchEvent('change');
  await page.waitForFunction(() => document.querySelector('#pullImage')?.textContent === '准备'
    && !document.querySelector('#pullImage')?.disabled);
  await pullImage.click();
  await page.waitForFunction(() => document.querySelector('.tool-output')?.textContent
    .includes('Pulling image manifest'));
  assert.equal(await pullImage.isDisabled(), true,
    `image preparation should stay pending during output; button=${await pullImage.textContent()}, output=${await page.locator('.tool-output').innerText()}`);
  await page.waitForFunction(() => document.querySelector('.tool-output')?.textContent
    .includes('Downloading layer 1/1'));
  await page.waitForFunction(() => document.querySelector('#pullImage')?.textContent === '已缓存');

  await page.locator('#workspace').fill(workspace);
  await page.locator('#model').fill('fake-approve');
  await page.locator('#task').fill('Create a small file after approval.');
  const firstRunRequest = page.waitForRequest((request) =>
    request.method() === 'POST' && new URL(request.url()).pathname === '/api/runs');
  await page.locator('#runButton').click();
  const firstRunPayload = JSON.parse((await firstRunRequest).postData());
  assert.equal(firstRunPayload.max_calls, 7);
  assert.equal(firstRunPayload.command_timeout_seconds, 45);
  const streamedReply = page.locator('.event').filter({has: page.locator('.event-top', {hasText: '模型正在回复'})});
  await streamedReply.waitFor({state: 'visible'});
  await page.waitForFunction(() => {
    const card = [...document.querySelectorAll('.event')].find((item) =>
      item.querySelector('.event-top')?.textContent === '模型正在回复');
    return card?.querySelector('.event-body')?.textContent === 'I checked the task';
  });
  assert.equal(await page.locator('#stateBadge').getAttribute('data-status'), 'running',
    'the UI should expose partial model text before the response completes');
  await page.waitForFunction(() => [...document.querySelectorAll('.event')].some((item) =>
    item.querySelector('.event-top')?.textContent === '模型回复'
      && item.querySelector('.event-body')?.textContent === 'I checked the task and will now propose a plan.'));
  try {
    await page.getByRole('button', { name: '批准计划并继续' }).waitFor({ state: 'visible' });
  } catch (error) {
    throw new Error(`Plan review did not appear. Timeline: ${await page.locator('#timeline').innerText()}; server: ${serverOutput}`, { cause: error });
  }
  const prefaceTimeline = await page.locator('#timeline').innerText();
  assert.match(prefaceTimeline, /I checked the task and will now propose a plan\./);
  assert.ok(
    prefaceTimeline.indexOf('I checked the task and will now propose a plan.')
      < prefaceTimeline.indexOf('工具调用 · submit_plan'),
    'assistant text should appear before the associated tool activity',
  );
  assert.match(prefaceTimeline, /等待计划审阅/);
  assert.equal(await page.locator('#stateBadge').getAttribute('data-status'), 'waiting_approval');
  assert.equal(await page.locator('#stateBadge').textContent(), '等待审批');
  await page.getByRole('button', { name: '批准计划并继续' }).click();
  await page.getByRole('button', { name: '批准并执行' }).waitFor({ state: 'visible' });
  assert.match(await page.locator('#timeline').innerText(), /进行中/);
  let fileExistsBeforeApproval = true;
  try {
    await access(path.join(workspace, 'approved.txt'));
  } catch {
    fileExistsBeforeApproval = false;
  }
  assert.equal(fileExistsBeforeApproval, false, 'the requested file must remain absent until approval');
  const createFileApproval = page.locator('.approval').last();
  assert.match(await createFileApproval.innerText(), /新建文件 · approved\.txt/);
  assert.match(await createFileApproval.innerText(), /文件内容[\s\S]*approval worked/);
  await page.getByRole('button', { name: '批准并执行' }).click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'project_done');
  assert.equal(await page.locator('#stateBadge').textContent(), '已完成');
  assert.equal(await page.locator('#healthText').textContent(), '已完成');
  assert.equal(await readFile(path.join(workspace, 'approved.txt'), 'utf8'), 'approval worked\n');
  assert.match(await page.locator('#timeline').innerText(), /Fake UI task finished after approval\./);
  assert.match(await page.locator('#timeline').innerText(), /已完成/);

  await startNewTask(page);
  await page.locator('#model').fill('fake-stream-error');
  await page.locator('#task').fill('Keep partial model text visible if the provider stream fails.');
  await page.locator('#runButton').click();
  const errorReply = page.locator('.event').filter({
    has: page.locator('.event-body', {hasText: 'Partial model text before the provider stream fails.'}),
  });
  await errorReply.waitFor({state: 'visible'});
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'api_error');
  assert.equal(await errorReply.locator('.event-top').textContent(), '模型回复（未完成）');
  assert.match(await errorReply.locator('.event-body').textContent(),
    /^Partial model text before the provider stream fails\.$/);
  assert.match(await page.locator('#timeline').innerText(), /Simulated Provider stream interruption\./);
  assert.equal(await page.locator('.event-top').filter({hasText: '工具调用 ·'}).count(), 0,
    'a failed model stream must not dispatch a tool call');

  await startNewTask(page);
  await page.locator('#model').fill('fake-stream-cancel');
  await page.locator('#task').fill('Cancel while the model is streaming.');
  await page.locator('#runButton').click();
  const cancelledReply = page.locator('.event').filter({
    has: page.locator('.event-body', {hasText: 'Partial model text before cancellation.'}),
  });
  await cancelledReply.waitFor({state: 'visible'});
  await page.locator('#cancelButton').click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'cancelled');
  await page.waitForTimeout(5_200);
  assert.equal(await cancelledReply.locator('.event-top').textContent(), '模型回复（未完成）');
  assert.equal(await cancelledReply.locator('.event-body').textContent(),
    'Partial model text before cancellation.');
  assert.equal(await page.locator('.event-top').filter({hasText: '工具调用 ·'}).count(), 0,
    'late tools from a cancelled model request must be ignored');

  await startNewTask(page);
  await page.evaluate(() => { window.__mycodexXss = 0; });
  await page.locator('#model').fill('fake-xss');
  await page.locator('#task').fill('Render model text safely.');
  await page.locator('#runButton').click();
  await page.getByRole('button', { name: '批准计划并继续' }).waitFor({ state: 'visible' });
  const maliciousMarkup = '<img src=x onerror="window.__mycodexXss=1">';
  assert.match(await page.locator('#timeline').innerText(), /<img src=x onerror=/);
  assert.equal(await page.locator('#timeline img, #timeline svg').count(), 0);
  await page.getByRole('button', { name: '批准计划并继续' }).click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'project_done');
  assert.match(await page.locator('#timeline').innerText(), /<svg onload=/);
  assert.equal(await page.locator('#timeline img, #timeline svg').count(), 0);
  assert.equal(await page.evaluate(() => window.__mycodexXss), 0);

  await startNewTask(page);
  await page.locator('#model').fill('fake-stream');
  await page.locator('#task').fill('Show command output while the command is running.');
  await page.locator('#runButton').click();
  await page.getByRole('button', { name: '批准计划并继续' }).waitFor({ state: 'visible' });
  await page.getByRole('button', { name: '批准计划并继续' }).click();
  await page.getByRole('button', { name: '批准并执行' }).waitFor({ state: 'visible' });
  await page.getByRole('button', { name: '批准并执行' }).click();
  try {
    await page.waitForFunction(() => document.querySelector('.tool-output')?.textContent
      .includes('first live chunk'), { timeout: 8_000 });
  } catch (error) {
    throw new Error(`Streaming output did not arrive. Status: ${await page.locator('#stateBadge').getAttribute('data-status')}; timeline: ${await page.locator('#timeline').innerText()}; server: ${serverOutput}`, { cause: error });
  }
  assert.notEqual(await page.locator('#stateBadge').getAttribute('data-status'), 'project_done',
    'the first output chunk should be visible before the command finishes');
  await page.waitForFunction(() => document.querySelector('.tool-output')?.textContent
    .includes('second live chunk'));
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'project_done');
  assert.match(await page.locator('.tool-output').innerText(), /first live chunk\nsecond live chunk/);
  assert.match(await page.locator('#timeline').innerText(), /命令输出已在上方实时显示/);

  execFileSync('git', ['-C', workspace, 'init', '--quiet'], { stdio: 'ignore' });
  for (const [key, value] of Object.entries({
    'user.name': 'MyCodex Browser Acceptance',
    'user.email': 'mycodex-browser@example.invalid',
  })) {
    execFileSync('git', ['-C', workspace, 'config', key, value], { stdio: 'ignore' });
  }
  execFileSync('git', ['-C', workspace, 'add', 'approved.txt'], { stdio: 'ignore' });
  execFileSync('git', ['-C', workspace, 'commit', '--quiet', '-m', 'Initial workspace'], { stdio: 'ignore' });

  await startNewTask(page);
  await page.locator('#model').fill('fake-diff');
  await page.locator('#task').fill('Edit the approved file and inspect the diff.');
  await page.locator('#runButton').click();
  await page.getByRole('button', { name: '批准计划并继续' }).waitFor({ state: 'visible' });
  await page.getByRole('button', { name: '批准计划并继续' }).click();
  await page.getByRole('button', { name: '批准并执行' }).waitFor({ state: 'visible' });
  const patchApproval = page.locator('.approval').last();
  assert.match(await patchApproval.innerText(), /文件 · approved\.txt/);
  assert.match(await patchApproval.innerText(), /删除[\s\S]*approval worked[\s\S]*新增[\s\S]*approval changed[\s\S]*verified/);
  await page.getByRole('button', { name: '批准并执行' }).click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'project_done');
  assert.equal(await readFile(path.join(workspace, 'approved.txt'), 'utf8'), 'approval changed\nverified\n');
  await page.locator('#changesButton').click();
  await page.locator('.diff-view').waitFor({ state: 'visible' });
  assert.match(await page.locator('.diff-view').innerText(), /\+approval changed/);

  await startNewTask(page);
  await page.evaluate(() => { window.__mycodexXss = 0; });
  await page.locator('#model').fill('fake-replace');
  await page.locator('#task').fill('Review one exact replacement safely.');
  await page.locator('#runButton').click();
  await page.getByRole('button', { name: '批准计划并继续' }).waitFor({ state: 'visible' });
  await page.getByRole('button', { name: '批准计划并继续' }).click();
  const replaceApproval = page.locator('.approval').last();
  await page.getByRole('button', { name: '批准并执行' }).waitFor({ state: 'visible' });
  assert.match(await replaceApproval.innerText(), /修改文件 · approved\.txt/);
  assert.match(await replaceApproval.innerText(), /删除[\s\S]*approval changed[\s\S]*新增[\s\S]*<img src=x/);
  assert.equal(await page.locator('#timeline img, #timeline svg').count(), 0);
  await replaceApproval.getByRole('button', { name: '批准并执行' }).click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'project_done');
  assert.equal(await page.locator('#timeline img, #timeline svg').count(), 0);
  assert.equal(await page.evaluate(() => window.__mycodexXss), 0);
  assert.equal(
    await readFile(path.join(workspace, 'approved.txt'), 'utf8'),
    '<img src=x onerror="window.__mycodexXss=3"> replacement\nverified\n',
  );

  await startNewTask(page);
  await page.locator('#model').fill('fake-large-write');
  await page.locator('#task').fill('Review a large new file before creating it.');
  await page.locator('#runButton').click();
  await page.getByRole('button', { name: '批准计划并继续' }).waitFor({ state: 'visible' });
  await page.getByRole('button', { name: '批准计划并继续' }).click();
  const largeWriteApproval = page.locator('.approval').last();
  await page.getByRole('button', { name: '批准并执行' }).waitFor({ state: 'visible' });
  await largeWriteApproval.locator('.patch-added').waitFor({ state: 'visible' });
  assert.equal((await largeWriteApproval.locator('.patch-added').textContent()).length, 600_000);
  let largeFileExistsBeforeApproval = true;
  try {
    await access(path.join(workspace, 'large.txt'));
  } catch {
    largeFileExistsBeforeApproval = false;
  }
  assert.equal(largeFileExistsBeforeApproval, false);
  await largeWriteApproval.getByRole('button', { name: '批准并执行' }).click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'project_done');
  assert.equal((await stat(path.join(workspace, 'large.txt'))).size, 600_000);

  await page.route('**/api/runs/*/approvals/large-write-unavailable', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({detail: 'simulated approval detail outage'}),
      });
    } else {
      await route.continue();
    }
  });
  let finishProviderLoad;
  const providerLoadGate = new Promise((resolve) => { finishProviderLoad = resolve; });
  await page.route('**/api/providers', async (route) => {
    await providerLoadGate;
    await route.continue();
  }, { times: 1 });
  await startNewTask(page, { waitForProvider: false });
  await page.locator('#model').fill('fake-large-write-unavailable');
  await page.locator('#task').fill('Reject a large file when its preview cannot load.');
  await page.locator('#workspace').fill(workspace);
  finishProviderLoad();
  await page.locator('#provider option[value="custom"]').waitFor({ state: 'attached' });
  await page.waitForFunction(() => !document.querySelector('#runButton')?.disabled);
  const unavailableRunRequest = page.waitForRequest((request) =>
    request.method() === 'POST' && new URL(request.url()).pathname === '/api/runs');
  await page.locator('#runButton').click();
  assert.equal(JSON.parse((await unavailableRunRequest).postData()).model, 'fake-large-write-unavailable');
  await page.getByRole('button', { name: '批准计划并继续' }).waitFor({ state: 'visible' });
  await page.getByRole('button', { name: '批准计划并继续' }).click();
  const unavailableApproval = page.locator('[data-tool-call-id="large-write-unavailable"]');
  await unavailableApproval.waitFor({ state: 'visible' });
  await unavailableApproval.getByText(/完整操作内容无法加载/).waitFor({ state: 'visible' });
  const unavailableAllow = unavailableApproval.getByRole('button', { name: '批准并执行' });
  const unavailableDeny = unavailableApproval.getByRole('button', { name: '拒绝' });
  assert.equal(await unavailableAllow.isDisabled(), true);
  assert.equal(await unavailableDeny.isDisabled(), false);
  await unavailableDeny.click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'project_done');
  let deniedFileExists = true;
  try {
    await access(path.join(workspace, 'large-denied.txt'));
  } catch {
    deniedFileExists = false;
  }
  assert.equal(deniedFileExists, false);
  await page.unroute('**/api/runs/*/approvals/large-write-unavailable');

  await startNewTask(page);
  await page.locator('#model').fill('fake-invalid-patch');
  await page.locator('#task').fill('Show invalid patch arguments safely.');
  const invalidPatchRunRequest = page.waitForRequest((request) =>
    request.method() === 'POST' && new URL(request.url()).pathname === '/api/runs');
  await page.locator('#runButton').click();
  assert.equal(JSON.parse((await invalidPatchRunRequest).postData()).model, 'fake-invalid-patch');
  await page.getByRole('button', { name: '批准计划并继续' }).waitFor({ state: 'visible' });
  await page.getByRole('button', { name: '批准计划并继续' }).click();
  const invalidPatchApproval = page.locator('.approval').last();
  await page.getByRole('button', { name: '批准并执行' }).waitFor({ state: 'visible' });
  assert.match(await invalidPatchApproval.innerText(), /apply_patch[\s\S]*null/);
  assert.equal(await pageErrors.length, 0);
  await invalidPatchApproval.getByRole('button', { name: '拒绝' }).click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'project_done');
  assert.equal(
    await readFile(path.join(workspace, 'approved.txt'), 'utf8'),
    '<img src=x onerror="window.__mycodexXss=3"> replacement\nverified\n',
  );

  await startNewTask(page);
  await page.locator('#model').fill('fake-resume');
  await page.locator('#task').fill('Inspect files and resume this saved run.');
  await page.locator('#runButton').click();
  try {
    await page.waitForFunction(() => ['api_error', 'internal_error']
      .includes(document.querySelector('#stateBadge')?.dataset.status), {timeout: 10_000});
  } catch (error) {
    console.error('Resume setup did not reach an error checkpoint:', {
      state: await page.locator('#stateBadge').textContent(),
      timeline: await page.locator('#timeline').innerText(),
      runId: await page.locator('#runId').textContent(),
    });
    throw error;
  }
  const interruptedRun = page.locator('.history-item').filter({
    hasText: 'Inspect files and resume this saved run.',
  });
  await interruptedRun.waitFor({ state: 'visible' });
  await interruptedRun.click();
  const resumeButton = page.getByRole('button', { name: '从此检查点继续' });
  await resumeButton.waitFor({ state: 'visible' });
  await resumeButton.click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'project_done');
  assert.match(await page.locator('#timeline').innerText(), /Fake UI session resumed and finished\./);
  const savedRunsResponse = await page.request.get(`${baseUrl}/api/runs`);
  const savedRuns = await savedRunsResponse.json();
  const interruptedRecord = savedRuns.find((run) =>
    run.task === 'Inspect files and resume this saved run.' && !run.parent_run_id);
  assert.ok(interruptedRecord, 'the interrupted parent trajectory should remain in history');
  const resumedRecord = savedRuns.find((run) => run.parent_run_id === interruptedRecord.run_id);
  assert.ok(resumedRecord, 'the resumed child trajectory should link to its parent');
  await page.locator(`.history-item[data-run-id="${interruptedRecord.run_id}"]`).click();
  await page.getByRole('button', { name: '打开后续运行' }).click();
  await page.waitForFunction((runPrefix) =>
    document.querySelector('#runId')?.textContent === runPrefix,
  resumedRecord.run_id.slice(0, 8));
  assert.equal(await page.locator('#stateBadge').getAttribute('data-status'), 'project_done');

  await startNewTask(page);
  await page.locator('#model').fill('fake-cancel');
  await page.locator('#task').fill('Cancel before executing the command.');
  await page.locator('#runButton').click();
  await page.getByRole('button', { name: '批准计划并继续' }).waitFor({ state: 'visible' });
  await page.getByRole('button', { name: '批准计划并继续' }).click();
  await page.getByRole('button', { name: '批准并执行' }).waitFor({ state: 'visible' });
  const activeRunId = await page.locator('#runId').textContent();
  page.once('dialog', async (dialog) => {
    assert.match(dialog.message(), /离开工作台不会停止任务/);
    await dialog.dismiss();
  });
  await page.locator('#newTask').click();
  assert.equal(await page.locator('#runId').textContent(), activeRunId,
    'dismissing the leave warning should keep the active run attached');
  assert.equal(await page.locator('#stateBadge').getAttribute('data-status'), 'waiting_approval');
  await page.locator('#cancelButton').click();
  await page.waitForFunction(() => document.querySelector('#stateBadge')?.dataset.status === 'cancelled');
  await assert.rejects(access(path.join(workspace, 'cancel-executed')),
    'the command side effect must not occur after cancellation');
  assert.match(await page.locator('#timeline').innerText(), /Operation denied by user/);

  const deleteHistory = page.locator(`.history-delete[data-run-id="${interruptedRecord.run_id}"]`);
  await deleteHistory.waitFor({state: 'visible'});
  await page.locator(`.history-item[data-run-id="${resumedRecord.run_id}"]`).click();
  await page.waitForFunction((runId) =>
    document.querySelector('#runId')?.textContent === runId.slice(0, 8), resumedRecord.run_id);
  page.once('dialog', async (dialog) => {
    assert.match(dialog.message(), /删除这条会话及其所有恢复记录/);
    await dialog.accept();
  });
  await deleteHistory.click();
  await page.waitForFunction((runId) =>
    !document.querySelector(`.history-delete[data-run-id="${runId}"]`), interruptedRecord.run_id);
  assert.equal((await page.request.get(`${baseUrl}/api/runs/${interruptedRecord.run_id}`)).status(), 404);
  assert.equal((await page.request.get(`${baseUrl}/api/runs/${resumedRecord.run_id}`)).status(), 404);
  assert.equal(await page.locator('#runId').innerText(), '');
  assert.equal(await page.locator('#task').inputValue(), '');
  assert.equal(await page.locator('#changesPanel').innerText(), '选中或运行一个任务后查看 Git 差异。');

  assert.deepEqual(pageErrors, [], `browser page errors: ${pageErrors.join('; ')}`);
  console.log(`Browser acceptance passed on ${browserEngine}: 320px responsive layout, keyboard navigation and focus visibility, cross-process workspace-lock conflict feedback, input preservation, image pull progress, incremental model text with interruption and cancellation, plan review, live command output, safe hostile-text rendering, operation approval, file edit, Git diff, session resume, local history deletion, and no page errors.`);
} catch (error) {
  if (serverOutput) console.error(`Fake UI server output:\n${serverOutput}`);
  throw error;
} finally {
  await browser?.close();
  if (server && server.exitCode === null) {
    server.kill('SIGTERM');
    await Promise.race([once(server, 'exit'), new Promise((resolve) => setTimeout(resolve, 3_000))]);
    if (server.exitCode === null) server.kill('SIGKILL');
  }
  await rm(temporaryRoot, { recursive: true, force: true });
}
