// Offline fixtures only. Exercise the list scanner, change detector and actual save payload.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '..', 'chatgpt_backup.user.js'), 'utf8');
const home = { scopeKey: 'fixture::personal' }, team = { scopeKey: 'fixture::team' };
const chat = { id: 'c', update_time: 1700000000 };
const saved = { project: '笔记', projectId: 'g-p-1', remoteUpdateTime: chat.update_time };
const list = items => ({ items, has_more: false });

function harness() {
  const values = new Map();
  let body;
  const mock = {
    regular: [chat], archived: [], projects: [], detail: {},
    window: { fetch: () => assert.fail('unexpected network request') },
    URL, location: { origin: 'https://fixture.invalid' }, navigator: {},
    GM_getValue: (k, v) => values.get(k) ?? v,
    GM_setValue: (k, v) => values.set(k, v),
    async request(path) {
      const url = new URL(path, mock.location.origin);
      if (url.pathname === '/backend-api/conversation/c') {
        const data = {
          ...chat, title: '测试', current_node: 'u',
          mapping: { u: { message: { author: { role: 'user' }, content: { parts: ['问题'] } } } },
          ...mock.detail,
        };
        return { ok: true, text: async () => JSON.stringify(data) };
      }
      if (url.pathname === '/backend-api/conversations') {
        return { ok: true, json: async () => list(url.searchParams.has('is_archived') ? mock.archived : mock.regular) };
      }
      if (url.pathname === '/backend-api/gizmos/snorlax/sidebar') {
        return { ok: true, json: async () => list(mock.projects.map(([id, name]) =>
          ({ gizmo: { gizmo: { id, display: { name } } } }))) };
      }
      const row = mock.projects.find(([id]) => url.pathname === '/backend-api/gizmos/' + id + '/conversations');
      if (!row) throw new Error('Unexpected fixture URL ' + path);
      const page = row[2];
      if (page === null) return { ok: false, status: 403 };
      return { ok: true, json: async () => Array.isArray(page) ? list(page) : page };
    },
    async write(method, path, payload) {
      assert.equal(method, 'POST');
      assert.equal(path, '/conversation');
      body = payload;
      return { written: true, writeRevision: 'revision' };
    },
  };
  vm.runInNewContext(source.replace('  initWatcher();', [
    'apiFetchWithRetry = request;',
    'serverRequest = write;',
    'pause = async () => {};',
    'globalThis.api = { collectAllConversationStubs, needsBackup, saveDetail }; return;',
  ].join('\n')), mock);
  mock.scan = async (scope = home) => {
    const signal = new AbortController().signal;
    const result = await mock.api.collectAllConversationStubs({}, () => {}, signal, scope);
    return result.items.find(x => x.id === chat.id);
  };
  mock.changed = (item, entry = saved, scope = home) => mock.api.needsBackup(item, { c: entry }, scope);
  mock.save = async (item, entry = saved, scope = home) => {
    body = undefined;
    const result = await mock.api.saveDetail(item, {}, { c: entry }, undefined, undefined, [], scope);
    assert.equal(result, 'written');
    return [body.project, body.projectId, body.projectRemoved === true];
  };
  return mock;
}

test('same-name project move and rename both trigger sync even without a time change', async () => {
  const h = harness();
  h.projects = [['g-p-1', '笔记', []], ['g-p-2', '笔记', [chat]]];
  const moved = await h.scan();
  assert.equal(h.changed(moved), true);
  assert.deepEqual(await h.save(moved), ['笔记', 'g-p-2', false]);
  h.projects = [['g-p-1', '改名', [chat]]];
  const renamed = await h.scan();
  assert.equal(h.changed(renamed), true);
  assert.deepEqual(await h.save(renamed), ['改名', 'g-p-1', false]);
  assert.equal(h.changed(renamed, { ...saved, project: '改名' }), false);
});

test('only a complete project scan plus ordinary membership confirms removal', async () => {
  const h = harness();
  h.projects = [['g-p-1', '笔记', []]];
  const row = await h.scan();
  assert.equal(h.changed(row), true);
  assert.deepEqual(await h.save(row), ['', '', true]);
  h.detail = { gizmo_id: 'g-p-1' };
  assert.deepEqual(await h.save(row), ['笔记', 'g-p-1', false]);
  h.detail = { is_archived: true };
  assert.deepEqual(await h.save(row), ['笔记', 'g-p-1', false]);
});

test('incomplete lists, invisible projects and archived chats cannot clear membership', async () => {
  const h = harness();
  for (const projects of [
    [], [['g-p-2', '笔记', []]], [['g-p-1', '笔记', null]],
    [['g-p-1', '笔记', { items: [], has_more: true }]],
    [['g-p-1', '笔记', { items: [], has_more: false, total: 2 }]],
    [['g-p-1', '笔记', []], ['g-p-2', '别的项目', null]],
  ]) {
    h.projects = projects;
    const item = await h.scan();
    assert.equal(h.changed(item), false);
    assert.deepEqual(await h.save(item), ['笔记', 'g-p-1', false]);
  }
  h.projects = [['g-p-1', '笔记', []]];
  h.archived = [chat];
  assert.equal(h.changed(await h.scan()), false);
  h.regular = [];
  assert.equal(h.changed(await h.scan()), false);
});

test('same-name projects are ambiguous for legacy entries with no project ID', async () => {
  const h = harness();
  h.projects = [['g-p-1', '笔记', []], ['g-p-2', '笔记', []]];
  const old = { project: '笔记' };
  const item = await h.scan();
  assert.equal(h.changed(item, old), false);
  assert.deepEqual(await h.save(item, old), ['笔记', '', false]);
});

test('quick saves preserve missing metadata and do not confuse a custom GPT with a project', async () => {
  const h = harness();
  assert.deepEqual(await h.save(chat), ['笔记', 'g-p-1', false]);
  h.detail = { gizmo_id: 'g-custom' };
  assert.deepEqual(await h.save(chat, {}), ['', '', false]);
  h.detail = { gizmo_id: 'g-p-2' };
  assert.deepEqual(await h.save(chat), ['', 'g-p-2', false]);
  h.detail = { project: { name: '新项目', id: 'project-3' } };
  assert.deepEqual(await h.save(chat), ['新项目', 'project-3', false]);
});

test('project name caches and removal evidence are scoped to the scanned workspace', async () => {
  const h = harness();
  h.projects = [['g-p-1', '个人', []]];
  const row = await h.scan(home);
  h.projects = [['g-p-1', '工作', [chat]]];
  await h.scan(team);
  assert.equal(h.changed(row, saved, team), false);
  assert.deepEqual(await h.save(row, saved, team), ['笔记', 'g-p-1', false]);
  h.detail = { gizmo_id: 'g-p-1' };
  assert.deepEqual(await h.save(chat, {}, home), ['个人', 'g-p-1', false]);
  assert.deepEqual(await h.save(chat, {}, team), ['工作', 'g-p-1', false]);
});

test('a legacy server checkpoint can supply the ID only for the same workspace and revision', async () => {
  const h = harness();
  h.projects = [['g-p-1', '笔记', [chat]]];
  const item = await h.scan();
  const old = { project: '笔记', writeRevision: 'revision' };
  await h.save(item, old);
  assert.equal(h.changed(item, old, home), false);
  assert.equal(h.changed(item, old, team), true);
  assert.equal(h.changed(item, { ...old, writeRevision: 'stale' }), true);
});
