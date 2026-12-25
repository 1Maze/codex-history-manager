const { chromium, browserOptions } = require('./test_support.cjs');
const { spawn } = require('node:child_process');
const assert = require('node:assert/strict');
const path = require('node:path');

async function main() {
  const python = spawn('python3', ['-u', '-c', `
import signal,tempfile
from pathlib import Path
from test_store import fixture
from test_claude_store import claude_fixture
from store import ChatStore
from claude_store import ClaudeStore
from antigravity_store import AntigravityStore
from test_antigravity_store import CONV_ID, _create_conv_db, _create_summaries_db, _user_step, _assistant_step
from server import LocalServer
signal.signal(signal.SIGTERM,lambda *args:(_ for _ in ()).throw(KeyboardInterrupt()))
with tempfile.TemporaryDirectory(prefix="claude-browser-") as temporary:
    root=Path(temporary)
    codex=root/"codex";codex.mkdir();fixture(codex)
    claude=root/"claude";claude.mkdir();claude_fixture(claude)
    ag=AntigravityStore(root/"ag")
    ag.conversations_dir.mkdir(parents=True)
    _create_conv_db(ag.conversations_dir/(CONV_ID+".db"), [_user_step(0,"test question"),
                    _assistant_step(1,"test reply"), _user_step(2,"later question",step_id="u-2"),
                    _assistant_step(3,"later reply",step_id="a-3")], gen_groups=[], exec_ends=[])
    _create_summaries_db(ag.summaries_db)
    server=LocalServer(("127.0.0.1",0),ChatStore(codex),ClaudeStore(claude,check_processes=False),ag)
    print(server.origin,flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()
`], { cwd: __dirname, stdio: ['ignore', 'pipe', 'pipe'] });
  let stderr = '';
  python.stderr.on('data', chunk => stderr += chunk);
  const url = await new Promise((resolve, reject) => {
    let output = '';
    const timer = setTimeout(() => reject(Error('fixture timeout')), 15000);
    python.stdout.on('data', chunk => {
      output += chunk;
      const match = output.match(/http:\/\/127\.0\.0\.1:\d+/);
      if (match) { clearTimeout(timer); resolve(match[0]); }
    });
    python.on('exit', () => { clearTimeout(timer); reject(Error(stderr)); });
  });
  const browser = await chromium.launch(browserOptions);
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(url);
    await page.waitForFunction(() => local.groupsInitialized && !state.busy);
    await page.selectOption('#provider-select', 'claude');
    await page.waitForFunction(() => local.provider === 'claude' && !state.busy && local.groups.length === 1);
    assert.equal(await page.locator('#sqlite-mode').isVisible(), false);
    assert.equal(await page.locator('#recovery-mode').isVisible(), true);
    await page.click('#expand-all-projects');
    await page.locator('.chat-item').first().click();
    await page.waitForFunction(() => state.sync?.provider === 'claude' && !state.busy);
    assert.equal(await page.locator('.conversation-message').count(), 3);
    assert.equal(await page.evaluate(() => transcript.prompts.length), 1);
    assert.doesNotMatch(await page.locator('#message-log').innerText(), /opaque reasoning|file contents|old-hash/);
    await page.click('#manual-backup'); await page.click('#dialog-confirm');
    await page.waitForFunction(() => !state.busy && state.sync.backup);
    const backups = await page.evaluate(() => api('/api/backups?' + new URLSearchParams({ id: state.sync.id })));
    const manualBackup = backups.rows.find(row => row.kind === 'manual');
    assert.ok(manualBackup);

    await page.getByRole('button', { name: '编辑第 2 条消息', exact: true }).click();
    await page.fill('.message-textarea', 'Claude edited answer');
    await page.getByRole('button', { name: '保存修改', exact: true }).click();
    await page.click('#dialog-confirm');
    await page.waitForFunction(() => !state.busy && !dirty() && state.source.includes('Claude edited answer'));
    assert.match(await page.evaluate(() => state.source), /keep-signature|tool-one|file contents/);
    assert.doesNotMatch(await page.evaluate(() => state.source), /api-request-blob|requestRef/);
    await page.screenshot({ path: path.join(__dirname, 'qa', 'claude-conversation.png') });

    await page.click('#jsonl-mode');
    await page.evaluate(() => {
      state.selected = state.rows.findIndex(row => row.value?.uuid === '22222222-2222-4222-8222-222222222222');
      state.view = 'record'; state.page = 0; render();
    });
    await page.click('#delete'); await page.click('#dialog-confirm');
    await page.click('#save'); await page.click('#dialog-confirm');
    await page.waitForFunction(() => !state.busy && !dirty() &&
      !state.source.includes('33333333-3333-4333-8333-333333333333'));
    assert.equal(await page.evaluate(() => state.rows.find(row =>
      row.value?.uuid === '44444444-4444-4444-8444-444444444444').value.parentUuid),
      '11111111-1111-4111-8111-111111111111');
    await page.click('#open-backups');
    await page.waitForSelector(`button[data-backup-id="${manualBackup.backupId}"]`);
    await page.locator(`button[data-backup-id="${manualBackup.backupId}"]`).click();
    await page.click('#dialog-confirm');
    await page.waitForFunction(() => !state.busy && !dirty() && state.source.includes('answer one'));

    await page.click('#conversation-mode');
    await page.getByRole('button', { name: '编辑第 1 条消息', exact: true }).click();
    await page.fill('.message-textarea', 'unsaved provider draft');
    await page.selectOption('#provider-select', 'codex');
    await page.locator('#confirm-dialog button[value="cancel"]').click();
    await page.waitForFunction(() => document.querySelector('#provider-select').value === 'claude');
    assert.equal(await page.inputValue('#provider-select'), 'claude');
    assert.equal(await page.inputValue('.message-textarea'), 'unsaved provider draft');
    await page.selectOption('#provider-select', 'codex');
    await page.click('#dialog-confirm');
    await page.waitForFunction(() => local.provider === 'codex' && !state.busy);
    assert.equal(await page.evaluate(() => state.opened), false);
    assert.equal(await page.locator('#sqlite-mode').isVisible(), true);
    await page.click('#expand-all-projects');
    await page.locator('.chat-item').first().click();
    await page.waitForFunction(() => state.sync?.provider === 'codex' && !state.busy);
    assert.match(await page.evaluate(() => state.source), /original answer/);
    assert.doesNotMatch(await page.evaluate(() => state.source), /Claude edited answer/);

    await page.selectOption('#provider-select', 'claude');
    await page.waitForFunction(() => local.provider === 'claude' && !state.busy);
    await page.setViewportSize({ width: 320, height: 844 });
    await page.evaluate(() => document.querySelector('#chats-panel').classList.remove('collapsed'));
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.screenshot({ path: path.join(__dirname, 'qa', 'claude-provider-mobile.png') });
    for (const provider of ['claude', 'antigravity']) {
      const tab = await browser.newPage();
      tab.on('pageerror', error => errors.push(error.message));
      tab.setDefaultTimeout(8000);
      await tab.goto(url);
      await tab.waitForFunction(() => local.groupsInitialized && !state.busy);
      await tab.selectOption('#provider-select', provider);
      await tab.waitForFunction(p => local.provider === p && !state.busy && local.groups.length, provider);
      await tab.click('#expand-all-projects');
      await tab.locator('.chat-item').first().click();
      await tab.waitForFunction(p => state.sync?.provider === p && !state.busy, provider);
      for (const mode of ['conversation', 'handoff']) {
        const id = await tab.evaluate(() => state.sync.id);
        await tab.click('#recovery-mode');
        await tab.selectOption('#recovery-copy-mode', mode);
        await tab.waitForFunction(() => !state.busy && local.recoveryPlan?.selectedTurns);
        const boxes = tab.locator('.recovery-turn input');
        assert.ok(await boxes.last().isChecked());
        await tab.click('#clear-recovery');
        await tab.waitForFunction(() => !state.busy && local.recoveryPlan.selectedTurns === 0);
        assert.ok(await tab.isDisabled('#create-recovery-copy'));
        await boxes.first().click();
        await tab.waitForFunction(() => !state.busy && local.recoveryPlan.turns[0].selected);
        if (provider === 'antigravity' && mode === 'conversation') {
          assert.equal(await boxes.count(), 2);
          assert.match(await tab.innerText('#recovery-conversation'), /test reply/);
          assert.doesNotMatch(await tab.innerText('#recovery-conversation'), /later reply/);
        }
        assert.equal(await tab.locator('.recovery-message.user').count(), 1);
        assert.ok(await tab.locator('.recovery-message.assistant').count());
        if (mode === 'handoff') await tab.fill('#recovery-handoff', 'edited handoff');
        await tab.click('#create-recovery-copy');
        await tab.click('#dialog-confirm');
        await tab.waitForFunction(old => !state.busy && state.sync && state.sync.id !== old, id);
        assert.equal(await tab.evaluate(() => state.sync.provider), provider);
        if (provider === 'antigravity') assert.doesNotMatch(await tab.evaluate(() => state.source), /later reply/);
        if (mode === 'handoff') assert.match(await tab.evaluate(() => state.source), /edited handoff/);
      }
      await tab.close();
    }
    assert.deepEqual(errors, []);
    console.log('PASS: Claude provider selection, role filtering, signed/tool preservation, inline edits, graph-aware deletion, backups/restore, draft-safe switching, Codex isolation, mobile.');
  } finally {
    await browser.close();
    python.kill('SIGTERM');
    await new Promise(resolve => python.once('exit', resolve));
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
