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
from claude_store import ClaudeStore,serialize
from antigravity_store import AntigravityStore
from session_actions import archive_marker
from test_antigravity_store import CONV_ID, _create_conv_db, _create_summaries_db, _user_step, _assistant_step
from server import LocalServer
signal.signal(signal.SIGTERM,lambda *args:(_ for _ in ()).throw(KeyboardInterrupt()))
with tempfile.TemporaryDirectory(prefix="claude-browser-") as temporary:
    root=Path(temporary)
    codex=root/"codex";codex.mkdir();fixture(codex)
    claude=root/"claude";claude.mkdir();parent,records=claude_fixture(claude)
    agents=parent.with_suffix("")/"subagents"
    agents.mkdir(parents=True)
    (agents/"agent-a1.meta.json").write_text('{"agentType":"Explore","description":"Inspect sample"}')
    (agents/"agent-a1.jsonl").write_bytes(serialize([dict(r,isSidechain=True) for r in records[1:5]]+[
        {"type":"user","isMeta":True,"message":{"content":"safety classifier"}},
        {"type":"assistant","message":{"content":"safeguards <img src=x onerror=alert(1)>"}}]))
    ag=AntigravityStore(root/"ag")
    ag.conversations_dir.mkdir(parents=True)
    _create_conv_db(ag.conversations_dir/(CONV_ID+".db"), [_user_step(0,"test question"),
                    _assistant_step(1,"test reply"), _user_step(2,"later question",step_id="u-2"),
                    _assistant_step(3,"later reply",step_id="a-3")], gen_groups=[], exec_ends=[])
    _create_summaries_db(ag.summaries_db)
    marker=archive_marker(ag,CONV_ID)
    marker.parent.mkdir()
    marker.touch()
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
    assert.equal(await page.locator('.subagent-list[open]').count(), 0);
    await page.click('.subagent-list summary');
    await page.getByText('1. Explore · Inspect sample', { exact: true }).click();
    await page.waitForSelector('#agent-content article');
    assert.match(await page.innerText('#agent-content'), /final answer/);
    assert.equal(await page.locator('#agent-content img').count(), 0);
    assert.equal(await page.locator('#agent-content details').count(), 2);
    await page.locator('.agent-check[value="2"]').first().check();
    assert.equal(await page.locator('.agent-check[value="2"]:checked').count(), 2);
    await page.click('#agent-json');
    await page.check('.agent-check[value="5"]');
    assert.equal(await page.innerText('#agent-delete-selected'), '删除所选 (2)');
    await page.click('#agent-delete-selected');
    await page.waitForSelector('#confirm-dialog[open]');
    assert.match(await page.innerText('#dialog-message'), /关联行：3/);
    await page.click('#dialog-confirm');
    await page.waitForSelector('#agent-content [data-line="2"]', { state: 'detached' });
    assert.equal(await page.locator('#agent-content pre').count(), 3);
    await page.click('#agent-discard');
    await page.click('#dialog-confirm');
    await page.waitForSelector('#agent-content [data-line="2"]');
    await page.click('#agent-chat');
    await page.locator('#agent-content summary').last().click();
    assert.match(await page.innerText('#agent-content'), /file contents/);
    await page.click('[aria-label="编辑子代理第 2 行文本"]');
    assert.equal(await page.inputValue('#agent-edit-text'), 'answer one');
    await page.fill('#agent-edit-text', 'edited in agent');
    await page.click('#agent-edit-save');
    await page.waitForSelector('#agent-edit', { state: 'hidden', timeout: 5000 });
    assert.match(await page.innerText('#agent-content'), /edited in agent/);
    assert.doesNotMatch(await page.evaluate(() => state.source), /edited in agent/);
    await page.click('[aria-label="编辑子代理第 1 行文本"]');
    await page.fill('#agent-edit-text', 'discard this');
    await page.click('#agent-edit-cancel');
    assert.doesNotMatch(await page.innerText('#agent-content'), /discard this/);
    await page.click('#agent-next');
    assert.equal(await page.textContent('#agent-content [data-line="5"] mark'), 'safety classifier');
    await page.selectOption('#agent-hits', '1');
    assert.match(await page.textContent('#agent-next'), /2\/2/);
    await page.setViewportSize({ width: 320, height: 760 });
    await page.click('#agent-chat');
    assert.ok(await page.locator('#agent-dialog').evaluate(e => e.scrollWidth <= e.clientWidth));
    await page.screenshot({ path: path.join(__dirname, 'qa', 'claude-subagents-mobile.png') });
    await page.keyboard.press('Escape');
    await page.setViewportSize({ width: 1440, height: 900 });
    assert.equal(await page.inputValue('.message-textarea'), 'unsaved provider draft');
    assert.equal(await page.evaluate(() => agentDraftCount()), 1);
    const agentSource = id => page.evaluate(async id =>
      (await api('/api/subagents?' + new URLSearchParams({ id, agent: 'agent-a1' }))).source, id);
    const parentId = await page.evaluate(() => state.sync.id);
    assert.doesNotMatch(await agentSource(parentId), /edited in agent/);
    await page.click('.subagent-list button');
    await page.waitForSelector('#agent-content article');
    assert.match(await page.innerText('#agent-content'), /edited in agent/);
    await page.keyboard.press('Escape');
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
      const baseTitle = await tab.evaluate(() => state.sync.info.metadata.name);
      const toggleArchive = async archived => {
        await tab.locator('.chat-item').first().click({ button: 'right' });
        await tab.click(archived ? '[data-action=archive]' : '[data-action=unarchive]');
        await tab.waitForFunction(flag => !state.busy && state.sync.info.metadata.archived === flag, archived);
        assert.equal(await tab.evaluate(() => local.groups[0].key === 'archived'), archived);
      };
      if (provider === 'antigravity') {
        assert.match(await tab.innerText('.chat-item'), /待同步/);
        await toggleArchive(true);
        assert.doesNotMatch(await tab.innerText('.chat-item'), /待同步/);
        await toggleArchive(false);
      }
      await toggleArchive(true);
      await toggleArchive(false);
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
        await tab.waitForSelector('#copy-options');
        const suggested = baseTitle + (mode === 'conversation' ? ' · V2' : ' · V3');
        assert.equal(await tab.inputValue('#copy-title'), suggested);
        assert.ok(await tab.isChecked('#copy-archive'));
        assert.ok(await tab.isChecked('#copy-version'));
        await tab.click('#dialog-confirm');
        await tab.waitForFunction(old => !state.busy && state.sync && state.sync.id !== old, id);
        assert.equal(await tab.evaluate(() => state.sync.provider), provider);
        assert.equal(await tab.evaluate(() => state.sync.info.metadata.name), suggested);
        assert.ok(await tab.evaluate(old => local.groups.some(group => group.key === 'archived' &&
          group.threads.some(row => row.id === old)), id));
        if (provider === 'antigravity') assert.doesNotMatch(await tab.evaluate(() => state.source), /later reply/);
        if (mode === 'handoff') assert.match(await tab.evaluate(() => state.source), /edited handoff/);
      }
      const previous = await tab.evaluate(() => state.sync.id);
      await tab.click('#save-copy');
      await tab.waitForSelector('#copy-options');
      assert.equal(await tab.inputValue('#copy-title'), baseTitle + ' · V4');
      await tab.uncheck('#copy-version');
      await tab.uncheck('#copy-archive');
      await tab.fill('#copy-title', '  ');
      assert.ok(await tab.isDisabled('#dialog-confirm'));
      await tab.fill('#copy-title', '自定义标题');
      await tab.click('#dialog-confirm');
      await tab.waitForFunction(old => !state.busy && state.sync.id !== old, previous);
      assert.equal(await tab.evaluate(() => state.sync.info.metadata.name), '自定义标题');
      assert.ok(await tab.evaluate(old => local.groups.some(group => group.key !== 'archived' &&
        group.threads.some(row => row.id === old)), previous));
      await tab.close();
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.evaluate(id => openChat(id), parentId);
    await page.click('#expand-all-projects');
    const stageAgent = async value => {
      const list = page.locator('.session-row:has(.selected) + .subagent-list');
      await list.locator('summary').click();
      await list.locator('button').click();
      await page.click('[aria-label="编辑子代理第 2 行文本"]');
      await page.fill('#agent-edit-text', value);
      await page.click('#agent-edit-save');
      await page.keyboard.press('Escape');
    };
    await page.getByRole('button', { name: '编辑第 1 条消息', exact: true }).click();
    await page.fill('.message-textarea', 'combined parent');
    await page.locator('.message-edit-controls button', {hasText:'暂存修改'}).click();
    await stageAgent('combined agent');
    await page.click('.session-row:has(.selected) + .subagent-list button');
    await page.click('#agent-json');
    await page.click('[aria-label="删除子代理第 5 行记录"]');
    await page.waitForSelector('#confirm-dialog[open]');
    await page.keyboard.press('Escape');
    await page.click('[aria-label="删除子代理第 5 行记录"]');
    await page.click('#dialog-confirm');
    await page.waitForSelector('#agent-content [data-line="5"]', { state: 'detached' });
    await page.click('#agent-next');
    assert.match(await page.textContent('#agent-next'), /1\/1/);
    await page.keyboard.press('Escape');
    await page.click('#save-copy');
    await page.waitForSelector('#copy-options');
    await page.click('#dialog-confirm');
    await page.waitForFunction(id => !state.busy && state.sync.id !== id, parentId);
    const copiedId = await page.evaluate(() => state.sync.id);
    assert.match(await agentSource(copiedId), /combined agent/);
    assert.doesNotMatch(await agentSource(copiedId), /safety classifier/);
    assert.match(await agentSource(parentId), /safety classifier/);
    assert.doesNotMatch(await agentSource(parentId), /combined agent/);
    assert.match(await page.evaluate(() => state.source), /combined parent/);
    await page.click('#expand-all-projects');
    await stageAgent('group sync');
    await page.click('.session-row:has(.selected) + .subagent-list button');
    await page.click('[aria-label="删除子代理第 4 行记录"]');
    await page.click('#dialog-confirm');
    await page.waitForSelector('[aria-label="删除子代理第 4 行记录"]', { state: 'detached' });
    await page.click('[aria-label^="删除子代理第 3 行之后"]');
    await page.waitForSelector('#confirm-dialog[open]');
    assert.match(await page.innerText('#dialog-message'), /保留第 3 行/);
    await page.click('#dialog-confirm');
    await page.waitForSelector('.agent-check[value="5"]', { state: 'detached' });
    await page.keyboard.press('Escape');
    await page.click('#save');
    await page.click('#dialog-confirm');
    await page.waitForFunction(() => !state.busy && !dirty());
    assert.match(await agentSource(copiedId), /group sync/);
    assert.doesNotMatch(await agentSource(copiedId), /final answer/);
    assert.doesNotMatch(await agentSource(copiedId), /safeguards/);
    assert.match(await agentSource(copiedId), /file contents/);
    assert.deepEqual(errors, []);
    console.log('PASS: Claude provider selection, role filtering, signed/tool preservation, inline edits, graph-aware deletion, backups/restore, draft-safe switching, Codex isolation, mobile.');
  } finally {
    await browser.close();
    python.kill('SIGTERM');
    await new Promise(resolve => python.once('exit', resolve));
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
