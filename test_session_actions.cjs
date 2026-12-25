const { chromium, browserOptions } = require('./test_support.cjs');
const { spawn } = require('node:child_process');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { once } = require('node:events');

async function main() {
  const python = spawn('python3', ['-u', '-c', `
import signal,tempfile
from pathlib import Path
from test_store import fixture
from test_claude_store import claude_fixture
from store import ChatStore
from claude_store import ClaudeStore
from antigravity_store import AntigravityStore
from server import LocalServer
signal.signal(signal.SIGTERM,lambda *args:(_ for _ in ()).throw(KeyboardInterrupt()))
with tempfile.TemporaryDirectory() as temporary:
    root = Path(temporary).resolve()
    fixture(root)
    claude_fixture(root)
    with LocalServer(("127.0.0.1",0), ChatStore(root), ClaudeStore(root,False), AntigravityStore(root)) as server:
        print(server.origin,flush=True)
        try: server.serve_forever()
        except KeyboardInterrupt: pass
`], { cwd: __dirname, stdio: ['ignore', 'pipe', 'inherit'] });
  let browser;
  const exited = once(python, 'exit');
  try {
    const url = await Promise.race([once(python.stdout, 'data').then(([chunk]) => chunk.toString().trim()),
      exited.then(() => { throw Error('Fixture exited'); })]);
    browser = await chromium.launch(browserOptions);
    const page = await browser.newPage({ viewport: { width: 1300, height: 800 } });
    page.setDefaultTimeout(8000);
    const errors = [], requests = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('request', request => {
      if (request.url().endsWith('/api/session/delete')) requests.push(request.postDataJSON());
    });
    await page.goto(url);
    const ready = () => page.waitForFunction(() => local.groupsInitialized && !state.busy);
    const action = async name => {
      await page.click('.session-menu-trigger');
      await page.click('#session-context-menu [data-action=' + name + ']');
    };
    await ready();
    await page.click('#expand-all-projects');
    await page.click('.chat-item');
    await page.waitForFunction(() => state.sync && !state.busy);
    const id = await page.evaluate(() => state.sync.id);
    await page.click('.chat-item', { button: 'right' });
    await page.click('[data-action=archive]');
    await page.waitForFunction(() => !state.busy && state.sync.info.metadata.archived);
    assert.equal(await page.locator('[data-project="archived"] .chat-item').count(), 1);
    await action('unarchive');
    await page.waitForFunction(() => !state.busy && !state.sync.info.metadata.archived);
    await page.evaluate(() => { state.draft = '{}'; renderStatus(); });
    await action('delete');
    assert.equal(await page.isVisible('#delete-session-dialog'), false);
    assert.equal(await page.evaluate(() => state.draft), '{}');
    await page.evaluate(() => { state.draft = null; renderStatus(); });
    await action('delete');
    const input = page.locator('#delete-session-input'), confirm = page.locator('#delete-session-confirm');
    assert.equal(await page.textContent('#delete-session-id'), id);
    for (const value of ['', '删除', '删除会话 ', ' 删除会话']) {
      await input.fill(value);
      assert.equal(await confirm.isDisabled(), true);
    }
    await page.context().grantPermissions(['clipboard-write'], { origin: url });
    const paste = async value => {
      await page.evaluate(text => navigator.clipboard.writeText(text), value);
      await input.selectText();
      await input.press('ControlOrMeta+v');
      assert.equal(await input.inputValue(), value);
    };
    await paste('删除会话 ');
    assert.ok(await confirm.isDisabled());
    await paste('删除会话');
    await input.press('Enter');
    assert.ok(await confirm.isEnabled() && await confirm.isVisible());
    fs.mkdirSync(path.join(__dirname, 'qa'), { recursive: true });
    await page.screenshot({ path: path.join(__dirname, 'qa/session-delete.png') });
    await page.keyboard.press('Escape');
    await ready();
    await action('delete');
    assert.equal(await input.inputValue(), '');
    assert.ok(await confirm.isDisabled());
    await page.click('#delete-session-cancel');
    await ready();
    assert.equal(requests.length, 0);
    await action('delete');
    await paste('删除会话');
    assert.equal(requests.length, 0);
    await confirm.click();
    await page.waitForFunction(() => !state.busy && !state.sync && !state.opened);
    assert.equal(await page.locator('.chat-item').count(), 0);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].confirmation, '删除会话');
    assert.equal(requests[0].id, id);
    const backup = await page.evaluate(async () => (await api('/api/backups')).rows[0]);
    assert.equal(backup.kind, 'delete');
    assert.equal(backup.restorable, false);
    assert.ok(backup.sessionMissing && backup.deletable);
    await page.selectOption('#provider-select', 'claude');
    await page.waitForFunction(() => local.provider === 'claude' && !state.busy);
    await page.setViewportSize({ width: 320, height: 760 });
    if (!await page.isVisible('#expand-all-projects')) await page.click('#toggle-chats');
    await page.click('#expand-all-projects');
    await action('delete');
    await input.fill('删除会话');
    await page.screenshot({ path: path.join(__dirname, 'qa/session-delete-mobile.png') });
    assert.equal(await page.evaluate(() => innerWidth >= document.documentElement.scrollWidth), true);
    await confirm.click();
    await page.waitForFunction(() => !state.busy && !local.groups.length);
    assert.equal(requests[1].provider, 'claude');
    assert.deepEqual(errors, []);
    console.log('PASS: archive, unarchive, typed confirmation, cancel, Escape, Enter, draft, selected and unopened sessions, mobile.');
  } finally {
    await browser?.close();
    python.kill('SIGTERM');
    await exited;
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
