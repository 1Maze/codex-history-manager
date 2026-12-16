const { chromium, browserOptions } = require('./test_support.cjs');
const { spawn, spawnSync } = require('node:child_process');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

async function main() {
  const python = spawn('python3', ['-u', '-c', `
import signal,tempfile
from pathlib import Path
from test_store import fixture
from test_claude_store import claude_fixture
from store import ChatStore
from claude_store import ClaudeStore
from server import LocalServer
signal.signal(signal.SIGTERM,lambda *args:(_ for _ in ()).throw(KeyboardInterrupt()))
with tempfile.TemporaryDirectory() as temporary:
    root=Path(temporary)
    codex=root/'codex';codex.mkdir();fixture(codex)
    claude=root/'claude';claude.mkdir();claude_fixture(claude)
    server=LocalServer(('127.0.0.1',0),ChatStore(codex),ClaudeStore(claude,check_processes=False))
    print(server.origin,flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()
`], { cwd: __dirname, stdio: ['ignore', 'pipe', 'pipe'] });
  const exited = new Promise(resolve => python.once('exit', resolve));
  let browser, stderr = '';
  python.stderr.on('data', chunk => stderr += chunk);
  try {
    const url = await new Promise((resolve, reject) => {
      let output = '';
      const timer = setTimeout(() => reject(Error('fixture timeout')), 15000);
      python.stdout.on('data', chunk => {
        output += chunk;
        const match = output.match(/http:\/\/127\.0\.0\.1:\d+/);
        if (match) { clearTimeout(timer); resolve(match[0]); }
      });
      python.once('exit', () => { clearTimeout(timer); reject(Error(stderr)); });
    });
    browser = await chromium.launch(browserOptions);
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => {
      window.copiedCommands = [];
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
        writeText: async text => {
          if (window.rejectClipboard) throw Error('denied');
          window.copiedCommands.push(text);
        },
      } });
    });
    await page.goto(url);
    await page.waitForFunction(() => local.groupsInitialized && !state.busy);
    const button = page.locator('#copy-resume');
    assert.equal(await button.isVisible(), false);
    for (const provider of ['codex', 'claude']) {
      if (provider === 'claude') {
        await page.selectOption('#provider-select', provider);
        await page.waitForFunction(() => local.provider === 'claude' && !state.busy);
      }
      await page.evaluate(async () => {
        const sidebar = await api('/api/sidebar');
        await openChat(sidebar.groups[0].threads[0].id);
      });
      const metadata = await page.evaluate(() => state.sync.info.metadata);
      const id = provider === 'claude' ? metadata.sessionId : metadata.id;
      const suffix = provider === 'claude' ? `claude --resume ${id}` : `codex resume ${id}`;
      assert.equal(await button.isVisible(), true);
      assert.ok((await button.getAttribute('title')).endsWith(suffix));
      await page.evaluate(() => { state.draft = '{"unsaved":true}'; render(); });
      await button.click();
      assert.ok((await page.evaluate(() => copiedCommands.at(-1))).endsWith(suffix));
      assert.equal(await page.evaluate(() => state.draft), '{"unsaved":true}');
      await page.evaluate(() => { state.busy = true; renderStatus(); });
      assert.equal(await button.isDisabled(), true);
      await page.evaluate(() => { state.busy = false; state.draft = null; renderStatus(); });
    }
    const cwd = "/tmp/project's $(touch SHOULD_NOT_RUN); folder";
    await page.evaluate(cwd => { state.sync.info.metadata.cwd = cwd; renderStatus(); }, cwd);
    const command = await page.evaluate(() => resumeCommand());
    const parsed = spawnSync('python3', ['-c', 'import json,shlex,sys; print(json.dumps(shlex.split(sys.argv[1])))', command], { encoding: 'utf8' });
    assert.equal(parsed.status, 0);
    assert.deepEqual(JSON.parse(parsed.stdout).slice(0, 4), ['cd', '--', cwd, '&&']);
    await button.click();
    assert.equal(await page.evaluate(() => copiedCommands.at(-1)), command);
    await page.evaluate(() => { rejectClipboard = true; });
    await button.click();
    assert.match(await page.textContent('#toast'), /无法访问剪贴板/);
    await page.evaluate(() => { rejectClipboard = false; });
    fs.mkdirSync(path.join(__dirname, 'qa'), { recursive: true });
    await page.evaluate(() => { state.name = 'rollout-' + 'long-file-name-'.repeat(15) + '.jsonl'; render(); });
    for (const width of [1440, 390, 320]) {
      await page.setViewportSize({ width, height: 900 });
      const bounds = await page.evaluate(() => {
        const button = $('copy-resume').getBoundingClientRect();
        const filename = $('filename').getBoundingClientRect();
        return { left: button.left, right: button.right, filenameRight: filename.right, viewport: innerWidth,
          overflow: document.documentElement.scrollWidth > innerWidth };
      });
      assert.ok(bounds.left >= bounds.filenameRight - 1 && bounds.right <= bounds.viewport);
      assert.equal(bounds.overflow, false);
      await page.screenshot({ path: path.join(__dirname, 'qa', `resume-command-${width}.png`) });
    }
    await page.evaluate(() => { state.sync.provider = 'antigravity'; renderStatus(); });
    assert.equal(await button.isVisible(), false);
    await page.evaluate(() => { state.sync.provider = 'codex'; state.sync.info.metadata.id = '--bad'; renderStatus(); });
    assert.equal(await button.isVisible(), false);
    await page.evaluate(() => { state.sync = null; renderStatus(); });
    assert.equal(await button.isVisible(), false);
    assert.deepEqual(errors, []);
    console.log('PASS: resume command copy, provider IDs, path quoting, drafts, busy/error states, unsupported sources, desktop/mobile layout.');
  } finally {
    if (browser) await browser.close();
    python.kill('SIGTERM');
    await exited;
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
