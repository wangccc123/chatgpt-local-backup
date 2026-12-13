// Run with node --test tests/test_assets.js. No browser, network or real archive is used.
const assert = require('node:assert/strict');
const { webcrypto, createHash } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

function harness(blob, corrupt = false) {
  const values = new Map();
  const requests = [];
  const source = readFileSync(join(__dirname, '..', 'chatgpt_backup.user.js'), 'utf8');
  const context = {
    crypto: webcrypto,
    navigator: {},
    window: { fetch: async () => ({ ok: true, json: async () => ({ download_url: 'https://test.invalid/demo' }) }) },
    GM_setValue: (key, value) => values.set(key, value),
    GM_getValue: (key, fallback) => values.get(key) ?? fallback,
    GM_deleteValue: key => values.delete(key),
    GM_listValues: () => [...values.keys()],
    FileReader: class {
      async readAsDataURL(data) {
        this.result = 'data:;base64,' + Buffer.from(await data.arrayBuffer()).toString('base64');
        this.onloadend();
      }
    },
    GM_xmlhttpRequest: request => {
      const path = new URL(request.url).pathname;
      const data = request.data && JSON.parse(request.data);
      requests.push({ path, data });
      if (path === '/demo') return request.onload({ status: 200, response: blob });
      let reply = { ok: true };
      if (path === '/asset') {
        reply = { ...reply, filename: data.filename, sha256: corrupt ? '' : data.sha256, size: data.size };
      } else if (path === '/rerender') reply.completed = data.conversationIds;
      request.onload({ status: 200, responseText: JSON.stringify(reply) });
    },
  };
  vm.runInNewContext(source.replace('  initWatcher();',
    '  globalThis.api = { parseConversationFast, finishAssets, TASK_PREFIX, CONTENT_REVISION }; return;'), context);
  const api = context.api;
  function enqueue() {
    const queue = new Map();
    const content = { content_type: 'text', parts: ['hello'] };
    const current = { parent: null, message: { author: { role: 'user' }, content } };
    const other = {
      parent: null,
      message: { author: { role: 'user' }, content, metadata: { attachments: [{ id: 'file-123', name: 'memo.txt' }] } },
    };
    const raw = { mapping: { current, other }, current_node: 'current', title: 'hello' };
    const before = JSON.stringify(raw);
    const parsed = api.parseConversationFast('c', raw, '', queue);
    assert.equal(JSON.stringify(raw), before);
    assert.equal(parsed.branchAssets.length, 1);
    assert.equal(parsed.branchAssets[0].nodeId, 'other');
    assert.equal(parsed.messages.length, 1);
    assert.equal(parsed.messages[0].assets.length, 0);
    for (const [key, task] of queue) {
      values.set(api.TASK_PREFIX + 'c/' + key, { ...task, contentRevision: api.CONTENT_REVISION });
    }
    return api.finishAssets(new Set(['c']), {});
  }
  return { enqueue, requests };
}

test('secondary branch attachments are hashed, uploaded and acknowledged', async () => {
  const run = harness(new Blob(['hello']));
  assert.equal((await run.enqueue()).pending, 0);
  const body = run.requests.find(r => r.path === '/asset').data;
  assert.equal(body.sha256, createHash('sha256').update('hello').digest('hex'));
  assert.equal(body.size, 5);
  assert.equal(body.base64, Buffer.from('hello').toString('base64'));
  assert.equal(run.requests.at(-1).path, '/rerender');
});

test('digest mismatches stay pending with a reason', async () => {
  const run = harness(new Blob(['oops']), true);
  assert.equal((await run.enqueue()).pending, 1);
  assert.equal(run.requests.at(-1).data.failures[0].code, 'checksum');
  assert.equal(run.requests.some(r => r.path === '/rerender'), false);
});

test('the same oversized file is not downloaded on every sync', async () => {
  const run = harness({ size: 25 * 1024 * 1024 + 1 });
  assert.equal((await run.enqueue()).pending, 1);
  assert.equal((await run.enqueue()).pending, 1);
  assert.equal(run.requests.filter(r => r.path === '/demo').length, 1);
  assert.equal(run.requests.at(-1).data.failures[0].code, 'oversize');
});
