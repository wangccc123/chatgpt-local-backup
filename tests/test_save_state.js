// Run with node --test tests/test_save_state.js. No browser, real archive or network.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const script = readFileSync(join(__dirname, '..', 'chatgpt_backup.user.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

function harness({ result = 'unchanged', pending = 0, renderError = '' } = {}) {
  const timers = new Map(), intervals = new Map(), saves = [], notices = [], alerts = [], downloads = [];
  const reply = { result, pending, renderError };
  const location = { pathname: '/c/A' };
  const document = {
    title: 'Fixture', body: { innerText: 'hello' },
    querySelectorAll: () => [], querySelector: () => null,
  };
  let serial = 0;
  const context = {
    document, location, navigator: {}, GM_listValues: () => [],
    window: { fetch: () => assert.fail('unexpected network request') },
    console: { warn: (...args) => assert.fail(args.join(' ')) },
    alert: text => alerts.push(text),
    setTimeout(fn, delay) {
      timers.set(++serial, { fn, delay });
      return serial;
    },
    clearTimeout: id => timers.delete(id),
    setInterval(fn) {
      intervals.set(++serial, fn);
      return serial;
    },
    clearInterval: id => intervals.delete(id),
    mockHud: (mode, tag) => notices.push([mode, tag]),
    async mockSave({ id }) {
      saves.push(id);
      if (reply.error) throw reply.error;
      return reply.result;
    },
    async mockAssets(ids, headers, status, signal, attempted = new Set()) {
      // Match finishAssets' suppression of duplicate attempts within a sync.
      if (reply.pending && !attempted.has('fixture-file')) {
        attempted.add('fixture-file');
        downloads.push('fixture-file');
      }
      return { pending: reply.pending, renderError: reply.renderError };
    },
    async mockServer(method, path) {
      if (path === '/status') return { rawArchive: true, conversations: { A: {}, B: {} } };
      if (path === '/health') return { conversations: 2 };
      throw new Error('unexpected request ' + path);
    },
  };
  // Exercise the actual save function, route detection and DOM signature.
  vm.runInNewContext(script.replace('  initWatcher();', `
    globalThis.switchSpace = key => {
      activeScopeKey = key;
      activeScope = { scopeKey: key, workspaceLabel: key, shortLabel: key };
    };
    buildApiHeaders = async () => ({});
    resolveCurrentScope = async () => activeScope;
    serverRequest = mockServer;
    showHudCapsule = mockHud;
    saveDetail = mockSave;
    finishAssets = mockAssets;
    globalThis.save = saveCurrentConversationToDisk;
    globalThis.watch = watchGenerationFinish;
    return;
  `), context);
  context.switchSpace('one');

  function timer() {
    assert.equal(timers.size, 1, 'expected one outstanding recheck');
    const [[id, { fn, delay }]] = timers;
    assert.equal(delay, 4000);
    return async () => {
      timers.delete(id);
      await fn();
      await tick(); // also flush callbacks that start a save without returning its Promise
    };
  }
  return {
    save: context.save, switchSpace: context.switchSpace, document, location, watch: context.watch, intervals,
    reply, saves, notices, alerts, timers, timer, downloads,
    recheck: () => timer()(),
    expectHud: (mode, tag) => assert.deepEqual(notices.at(-1), [mode, 'VAULT // ' + tag]),
  };
}

test('the fallback body signature ignores the userscript HUD and progress panel', async () => {
  const h = harness({ pending: 1 });
  const nodes = h.document.body.childNodes = [
    { innerText: 'original' }, { id: 'cgpt-hud-capsule', innerText: 'SYNCING' },
  ];
  await h.save();
  nodes[1].innerText = 'VERIFYING';
  nodes.push({ id: 'cgpt-sync-toast', innerText: 'progress' });
  await h.recheck();
  assert.deepEqual(h.saves, ['A', 'A']);
  nodes[0].innerText = 'edited';
  await h.recheck();
  assert.deepEqual(h.saves, ['A', 'A']);
  assert.equal(h.timers.size, 0);
});

test('leaving a generating conversation cannot schedule a save for the destination', () => {
  const h = harness();
  h.watch();
  h.location.pathname = '/c/B';
  [...h.intervals.values()][0]();
  assert.equal(h.intervals.size, 0);
  assert.equal(h.timers.size, 0);
});

test('a new conversation may receive its ID after generation starts', () => {
  const h = harness();
  h.location.pathname = '/';
  h.watch();
  h.location.pathname = '/c/A';
  [...h.intervals.values()][0]();
  assert.equal(h.intervals.size, 0);
  assert.ok([...h.timers.values()].some(t => t.delay === 1200));
});

for (const issue of [{ pending: 2 }, { renderError: '回填失败' }]) {
  const kind = Object.keys(issue)[0];
  test('unchanged + ' + kind + ' stays non-green through both rechecks, then reports partial', async () => {
    const h = harness(issue);
    await h.save();
    h.expectHud('info', 'VERIFYING');
    await h.recheck();
    h.expectHud('info', 'VERIFYING');
    await h.recheck();
    h.expectHud('warn', 'PARTIAL');
    assert.ok(h.notices.every(([mode]) => mode !== 'saved'));
    assert.deepEqual(h.alerts, []);
    await h.save(); // a routine poll on the same page must not restart the budget
    assert.deepEqual(h.saves, ['A', 'A', 'A']);
    if (issue.pending) assert.deepEqual(h.downloads, ['fixture-file']);
    assert.equal(h.timers.size, 0);
  });

  test('manual save immediately reports ' + kind + ' even on an unchanged conversation', async () => {
    const h = harness(issue);
    await h.save(true);
    h.expectHud('warn', 'PARTIAL');
    assert.equal(h.alerts.length, 1);
    assert.match(h.alerts[0], issue.pending ? /2.*附件/ : /回填失败/);
    assert.equal(h.timers.size, 0);
  });
}

test('an unchanged transcript with no asset errors settles after two rechecks', async () => {
  const h = harness();
  await h.save();
  await h.recheck();
  await h.recheck();
  h.expectHud('saved', 'IN SYNC');
  await h.save();
  assert.equal(h.saves.length, 3);
  assert.equal(h.timers.size, 0);
});

test('ordinary polls cannot consume a queued four-second recheck early', async () => {
  const h = harness();
  await h.save();
  for (let expected = 1; expected <= 2; expected++) {
    const before = [...h.timers.keys()];
    await h.save();
    await h.save();
    assert.equal(h.saves.length, expected);
    assert.deepEqual([...h.timers.keys()], before, 'polling must not postpone verification');
    await h.recheck();
  }
  assert.equal(h.saves.length, 3);
  h.expectHud('saved', 'IN SYNC');
  assert.equal(h.timers.size, 0);
});

test('manual save supersedes a queued verification and can retry its failed asset', async () => {
  const h = harness({ pending: 1 });
  await h.save();
  const late = h.timer();
  await h.save(true);
  assert.equal(h.saves.length, 2);
  assert.equal(h.downloads.length, 2);
  h.expectHud('warn', 'PARTIAL');
  assert.equal(h.alerts.length, 1);
  assert.equal(h.timers.size, 0);
  await late();
  assert.equal(h.saves.length, 2);
  assert.equal(h.timers.size, 0);
});

test('a new version arriving during verification completes the save immediately', async () => {
  const h = harness({ pending: 1 });
  await h.save();
  Object.assign(h.reply, { result: 'written', pending: 0 });
  await h.recheck();
  h.expectHud('saved', 'SAVED');
  await h.save();
  assert.equal(h.saves.length, 2);
  assert.equal(h.timers.size, 0);
});

test('written with missing attachments is partial and does not schedule a transcript recheck', async () => {
  const h = harness({ result: 'written', pending: 1 });
  await h.save();
  h.expectHud('warn', 'PARTIAL');
  assert.equal(h.timers.size, 0);
});

test('a failed manual write remains retryable and never reports success', async () => {
  const h = harness({ result: 'written' });
  h.reply.error = new Error('service unavailable');
  await h.save(true);
  assert.match(h.alerts[0], /service unavailable/);
  assert.ok(h.notices.every(([mode]) => mode !== 'saved'));
  delete h.reply.error;
  await h.save();
  h.expectHud('saved', 'SAVED');
  assert.equal(h.saves.length, 2);
  assert.equal(h.timers.size, 0);
});

const changes = {
  conversation: h => { h.location.pathname = '/c/B'; },
  transcript: h => { h.document.body.innerText = 'edited'; },
  workspace: h => h.switchSpace('two'),
};
for (const [label, change] of Object.entries(changes)) {
  test(label + ' change invalidates an old callback even before the next save', async () => {
    const h = harness();
    await h.save();
    change(h);
    await h.recheck();
    assert.deepEqual(h.saves, ['A']);
    assert.equal(h.timers.size, 0);
  });

  test(label + ' change gets its own recheck budget and ignores a late callback', async () => {
    const h = harness({ pending: 1 });
    await h.save();
    await h.recheck();
    const late = h.timer();
    change(h);
    await h.save();
    h.expectHud('info', 'VERIFYING');
    assert.equal(h.timers.size, 1, 'previous timer should have been cancelled');
    await late(); // simulate a callback already dispatched before cancellation
    assert.equal(h.saves.length, 3);
    await h.recheck();
    h.expectHud('info', 'VERIFYING');
    await h.recheck();
    h.expectHud('warn', 'PARTIAL');
    const id = label === 'conversation' ? 'B' : 'A';
    assert.deepEqual(h.saves, ['A', 'A', id, id, id]);
    assert.equal(h.timers.size, 0);
  });
}

test('a late result for conversation A does not schedule verification on B', async () => {
  const h = harness();
  let complete;
  h.reply.result = new Promise(resolve => { complete = resolve; });
  const saving = h.save();
  await tick();
  assert.deepEqual(h.saves, ['A']);
  h.location.pathname = '/c/B';
  complete('unchanged');
  await saving;
  assert.equal(h.timers.size, 0);
  assert.ok(h.notices.every(([mode, tag]) => mode !== 'saved' && !tag.includes('VERIFYING')));
  h.reply.result = 'written';
  await h.save();
  assert.deepEqual(h.saves, ['A', 'B']);
  h.expectHud('saved', 'SAVED');
});
