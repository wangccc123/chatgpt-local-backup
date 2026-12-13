// node --test tests/test_raw.js. All browser, network and disk endpoints are in memory.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const script = readFileSync(join(__dirname, '..', 'chatgpt_backup.user.js'), 'utf8');
const scope = { account: 'fixture', workspace: 'ws', scopeKey: 'fixture/ws', shortLabel: 'fixture' };
const raw = String.raw`{
  "id" : "c", "title" : "测试 🌿", "update_time": 1700000000.123456,
  "large": 9007199254740993123456, "escaped": "\u4e2d", "current_node": "reply",
  "mapping": {
    "q": {"parent":null,"message":{"author":{"role":"user"},"content":{"content_type":"text","parts":["问题"]}}},
    "alt": {"parent":"q","message":{"author":{"role":"assistant"},"content":{"content_type":"text","parts":["另一份回答"]}}},
    "reply": {"parent":"q","message":{"author":{"role":"assistant"},"content":{"content_type":"text","parts":["当前回答"]}}}
  }
}
`;

function harness({ detail = raw, conversations = {}, rawArchive = true, items = [] } = {}) {
  const values = new Map(), menus = new Map();
  const requests = [], downloads = [], notices = [];
  const context = {
    scope, items, notices, AbortController, URLSearchParams, navigator: {},
    setInterval: () => 1, clearInterval: () => {},
    window: {
      fetch: async url => {
        downloads.push(url);
        return { ok: true, status: 200, text: async () => detail };
      },
    },
    GM_getValue: (key, fallback) => values.get(key) ?? fallback,
    GM_setValue: (key, value) => values.set(key, value),
    GM_deleteValue: key => values.delete(key),
    GM_listValues: () => [...values.keys()],
    GM_registerMenuCommand: (name, fn) => menus.set(name, fn),
    GM_xmlhttpRequest: req => {
      const url = new URL(req.url);
      const body = req.data && JSON.parse(req.data);
      requests.push({ url, body });
      const response = {
        '/status': { conversations, rawArchive },
        '/reclaim-conversations': { moved: 0 },
        '/conversation': { written: true, writeRevision: 'new' },
      }[url.pathname];
      assert.ok(response, 'Unexpected local request ' + url.pathname);
      req.onload({ status: 200, responseText: JSON.stringify({ ok: true, ...response }) });
    },
  };
  // Keep the actual menu callbacks, sync selection, raw parsing and transport.
  vm.runInNewContext(script.replace('  initWatcher();', `
    globalThis.api = { saveDetail };
    buildApiHeaders = async () => ({});
    resolveCurrentScope = async () => globalThis.scope;
    collectAllConversationStubs = async () => ({ items: globalThis.items, issues: [] });
    createProgressToast = () => ({ update() {}, done(text) { notices.push(text); } });
  `), context);
  function runMenu(label) {
    const found = [...menus].find(([name]) => name.includes(label));
    assert.ok(found, 'Missing menu: ' + label);
    return found[1]();
  }
  return { ...context.api, requests, downloads, notices, runMenu };
}

test('saveDetail preserves the exact response text and exports only the active path as messages', async () => {
  const h = harness();
  const disk = { c: { writeRevision: 'old', project: 'existing' } };
  const result = await h.saveDetail({ id: 'c' }, {}, disk);
  assert.equal(result, 'written');
  assert.deepEqual(h.downloads, ['/backend-api/conversation/c']);
  assert.equal(h.requests.length, 1);
  const { url, body } = h.requests[0];
  assert.equal(url.pathname, '/conversation');
  assert.equal(body.rawConversation, raw);
  assert.deepEqual(body.messages.map(m => m.content), ['问题', '当前回答']);
  assert.equal(body.expectedWriteRevision, 'old');
  assert.equal(body.project, 'existing');
});

test('an entirely hidden tree is preserved without copying internal text to messages', async () => {
  const detail = JSON.stringify({
    id: 'c', current_node: 'hidden', mapping: {
      hidden: { parent: null, message: {
        author: { role: 'assistant' }, channel: 'analysis',
        content: { content_type: 'text', parts: ['hidden'] },
      } },
    },
  });
  const h = harness({ detail });
  assert.equal(await h.saveDetail({ id: 'c' }, {}, {}), 'written');
  const { body } = h.requests[0];
  assert.equal(body.rawConversation, detail);
  assert.equal(body.messageCount, 0);
  assert.deepEqual(body.messages, []);
});

test('an empty mapping cannot replace an existing backup', async () => {
  const h = harness({ detail: '{"id":"c","mapping":{}}' });
  await assert.rejects(h.saveDetail({ id: 'c' }, {}, { c: {} }), /没有可备份/);
  assert.deepEqual(h.requests, []);
});

test('a service without raw archive support stops the sync before downloading any conversation', async () => {
  const h = harness({ rawArchive: false, items: [{ id: 'c', title: '测试' }] });
  await h.runMenu('补录');
  assert.match(h.notices.join(' '), /更新并重启/);
  assert.deepEqual(h.downloads, []);
  assert.deepEqual(h.requests.map(r => r.url.pathname), ['/status']);
});

test('backfill requests a file check, then downloads only existing records missing their raw archive', async () => {
  const h = harness({
    conversations: {
      c: { hasRaw: false, remoteUpdateTime: 1700000000.123456, writeRevision: 'old' },
      complete: { hasRaw: true, remoteUpdateTime: 1 },
    },
    items: [
      { id: 'c', title: 'unchanged', update_time: 1700000000.123456 },
      { id: 'complete', title: 'already archived', update_time: 2 },
      { id: 'new', title: 'never backed up' },
    ],
  });
  await h.runMenu('补录');
  const status = h.requests[0].url;
  assert.equal(status.searchParams.get('checkRaw'), '1');
  assert.equal(status.searchParams.get('workspace'), scope.workspace);
  assert.deepEqual(h.downloads, ['/backend-api/conversation/c']);
  const writes = h.requests.filter(r => r.url.pathname === '/conversation');
  assert.equal(writes.length, 1);
  assert.equal(writes[0].body.rawConversation, raw);
  assert.equal(writes[0].body.expectedWriteRevision, 'old');
  assert.equal(writes[0].body.scope.workspace, scope.workspace);
  assert.match(h.notices.join(' '), /新增\/更新 1 条/);
});

test('backfill does not advertise a stale cloud copy as complete', async () => {
  const h = harness({
    conversations: { c: { hasRaw: false, remoteUpdateTime: 1700000999 } },
    items: [{ id: 'c', title: 'older', update_time: 1700000000 }],
  });
  await h.runMenu('补录');
  assert.ok(!h.requests.some(r => r.url.pathname === '/conversation'));
  assert.match(h.notices.join(' '), /本地版本较新/);
});

test('ordinary incremental sync leaves unchanged legacy records for explicit backfill', async () => {
  const h = harness({
    conversations: { c: { remoteUpdateTime: 123, hasRaw: false } },
    items: [{ id: 'c', title: 'unchanged', update_time: 123 }],
  });
  await h.runMenu('同步当前空间新增');
  assert.equal(h.requests[0].url.searchParams.has('checkRaw'), false);
  assert.deepEqual(h.downloads, []);
  assert.match(h.notices.join(' '), /已对齐 1 条/);
});
