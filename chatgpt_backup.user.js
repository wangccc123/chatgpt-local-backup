// ==UserScript==
// @name         ChatGPT 实时落盘本地备份 v6 (融合 pionxzh 5大特性 + 自适应稳速同步)
// @namespace    local.chatgpt.disk.backup.v4
// @version      6.4.3
// @downloadURL  http://127.0.0.1:18765/chatgpt_backup.user.js
// @updateURL    http://127.0.0.1:18765/chatgpt_backup.user.js
// @description  本地备份用户消息、最终答复和附件，过滤思考过程、工具参数和搜索引用标记，支持增量同步与附件续传。
// @match        https://chatgpt.com/*
// @match        https://chat.openai.com/*
// @grant        GM_registerMenuCommand
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_listValues
// @grant        GM_deleteValue
// @grant        unsafeWindow
// @connect      127.0.0.1
// @connect      localhost
// @connect      chatgpt.com
// @connect      chat.openai.com
// @connect      oaiusercontent.com
// @connect      blob.core.windows.net
// @connect      *
// @run-at       document-start
// ==/UserScript==

(function () {
  'use strict';

  const pageWin = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
  const pageFetch = pageWin.fetch.bind(pageWin);

  const SERVER = 'http://127.0.0.1:18765';
  const MAX_ASSET_BYTES = 25 * 1024 * 1024;
  const MIN_PACE = 2000;
  const MAX_PACE = 20000;
  const AUTO_SYNC_INTERVAL_MS = 45 * 60 * 1000; // 每 45 分钟打开网页自动静默核对一次跨设备增量

  let capturedToken = null;
  let capturedWorkspaceId = null;

  let saveTimer = null;
  let recentRadarTimer = null;
  let genWatchTimer = null;
  let lastSavedSig = '';
  let lastObservedHref = '';
  let lastActivityTs = Date.now();
  let consecutiveGenSkips = 0;
  let unchangedRetries = 0;
  let saveAfterSync = false;
  let isSyncing = false;
  let savingCurrent = false;
  let radarRunning = false;
  let cachedTotalConvs = null;

  const knownAssets = new Map(); // keyId -> filename
  const pendingAssets = new Set();

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function pause(ms, signal) {
    if (!signal) return sleep(ms);
    signal.throwIfAborted();
    return new Promise((resolve, reject) => {
      const cancel = () => {
        clearTimeout(timer);
        reject(signal.reason);
      };
      const timer = setTimeout(() => {
        signal.removeEventListener('abort', cancel);
        resolve();
      }, ms);
      signal.addEventListener('abort', cancel, { once: true });
    });
  }

  // ==================== 自适应限速状态（跨刷新、跨标签页持久化） ====================
  const PACE_KEY = 'cgpt_bak_pace_state';
  function loadPaceState() {
    try { return JSON.parse(localStorage.getItem(PACE_KEY) || '{}'); } catch { return {}; }
  }
  function savePaceState(patch) {
    try { localStorage.setItem(PACE_KEY, JSON.stringify({ ...loadPaceState(), ...patch })); } catch {}
  }
  let pace = Math.min(MAX_PACE, Math.max(2500, Number(loadPaceState().pace) || 3200));
  let okStreak = 0;
  const jitter = () => pace + Math.floor(Math.random() * pace * 0.28);

  function isGeneratingReply() {
    const btn = document.querySelector('[data-testid="stop-button"], [data-testid="composer-stop-button"]');
    return Boolean(btn && btn.offsetParent !== null);
  }

  function watchGenerationFinish() {
    clearInterval(genWatchTimer);
    let ticks = 0;
    genWatchTimer = setInterval(() => {
      ticks++;
      if (ticks > 240) {
        clearInterval(genWatchTimer);
        genWatchTimer = null;
        return;
      }
      if (!isGeneratingReply()) {
        clearInterval(genWatchTimer);
        genWatchTimer = null;
        lastSavedSig = ''; // 强制重新核对远端最新消息
        scheduleSave(1200);
        scheduleRecentRadar(3500);
        setTimeout(() => {
          lastSavedSig = '';
          scheduleSave(500);
          scheduleRecentRadar(2000);
        }, 7500);
      }
    }, 1200);
  }

  // ==================== 零侵入拦截页面真实鉴权头 & 捕获对话发送事件 ====================
  (function interceptAuth() {
    try {
      const origFetch = pageWin.fetch;
      pageWin.fetch = async function (resource, options) {
        try {
          const urlStr = typeof resource === 'string' ? resource : (resource?.url || '');
          const method = (options?.method || resource?.method || 'GET').toUpperCase();
          if (method === 'POST' && /\/backend-api\/(?:f\/)?conversation(?:\?|$)/.test(urlStr)) {
            watchGenerationFinish();
          }
          const h = options?.headers;
          if (h) {
            const auth = h instanceof Headers ? h.get('Authorization') : (h.Authorization || h.authorization);
            if (typeof auth === 'string' && auth.startsWith('Bearer ')) {
              const tk = auth.slice(7).trim();
              if (tk && tk.toLowerCase() !== 'dummy') capturedToken = tk;
            }
            const ws = h instanceof Headers ? h.get('ChatGPT-Account-Id') : (h['ChatGPT-Account-Id'] || h['chatgpt-account-id']);
            if (ws && ws !== 'personal') capturedWorkspaceId = ws;
          }
        } catch (_) {}
        return origFetch.apply(this, arguments);
      };
    } catch (_) {}
  })();

  function hashStr(str) {
    let h = 5381;
    for (let i = 0; i < str.length; i++) {
      h = ((h << 5) + h) ^ str.charCodeAt(i);
    }
    return (h >>> 0).toString(36);
  }

  function sanitizeFilename(name, maxLen = 60) {
    return (name || 'Untitled')
      .replace(/[\\/:*?"<>|\r\n]+/g, '_')
      .trim()
      .slice(0, maxLen);
  }

  function getConversationId() {
    const m = location.pathname.match(/\/c\/([a-zA-Z0-9-]+)/);
    return m ? m[1] : null;
  }

  function getCookie(name) {
    const m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
    return m ? decodeURIComponent(m[1]) : '';
  }

  function getOaiDeviceId() {
    const fromCookie = getCookie('oai-did');
    if (fromCookie) return fromCookie;
    try { return localStorage.getItem('oai-did') || ''; } catch { return ''; }
  }

  // ==================== 精华特性 3a：二进制文件头魔数嗅探真实图片格式 ====================
  const IMAGE_SIGNATURES = [
    ['image/png', [0x89, 0x50, 0x4E, 0x47]],
    ['image/jpeg', [0xFF, 0xD8, 0xFF]],
    ['image/gif', [0x47, 0x49, 0x46, 0x38]],
    ['image/webp', [0x52, 0x49, 0x46, 0x46, null, null, null, null, 0x57, 0x45, 0x42, 0x50]],
  ];

  async function sniffImageMime(blob) {
    try {
      const bytes = new Uint8Array(await blob.slice(0, 12).arrayBuffer());
      const hit = IMAGE_SIGNATURES.find(([, sig]) =>
        sig.every((b, idx) => b === null || bytes[idx] === b)
      );
      return hit ? hit[0] : null;
    } catch {
      return null;
    }
  }

  function guessExtFromMime(mime, fallback = 'bin') {
    const map = {
      'image/png': 'png',
      'image/jpeg': 'jpg',
      'image/webp': 'webp',
      'image/gif': 'gif',
      'image/svg+xml': 'svg',
      'application/pdf': 'pdf',
      'text/plain': 'txt',
      'text/csv': 'csv',
      'text/markdown': 'md',
      'text/html': 'html',
      'application/json': 'json',
      'application/zip': 'zip',
      'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
      'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'xlsx',
      'application/vnd.openxmlformats-officedocument.presentationml.presentation': 'pptx',
    };
    const clean = (mime || '').split(';')[0].trim().toLowerCase();
    return map[clean] || fallback;
  }

  function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onloadend = () => {
        const res = String(reader.result || '');
        const idx = res.indexOf(',');
        resolve(idx >= 0 ? res.slice(idx + 1) : res);
      };
      reader.onerror = reject;
      reader.readAsDataURL(blob);
    });
  }

  // ==================== 与本机 Python 服务通信 ====================

  function serverRequest(method, path, jsonBody = null) {
    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method,
        url: SERVER + path,
        headers: jsonBody ? { 'Content-Type': 'application/json' } : {},
        data: jsonBody ? JSON.stringify(jsonBody) : undefined,
        timeout: path === '/rerender' ? 300000 : 20000,
        onload: (r) => {
          if (r.status >= 200 && r.status < 300) {
            try {
              const reply = JSON.parse(r.responseText || '{}');
              if (reply?.ok === false || reply?.error) reject(new Error(reply.error || '本机服务未完成请求'));
              else resolve(reply);
            } catch { reject(new Error('本机备份服务返回了无效的 JSON')); }
          } else {
            reject(new Error(`本机服务返回 HTTP ${r.status}`));
          }
        },
        onerror: () => reject(new Error('无法连接本机备份服务 (127.0.0.1:18765)，请确认后台服务已运行')),
        ontimeout: () => reject(new Error('连接本机备份服务超时')),
      });
    });
  }

  async function fetchAndSaveAssetToDisk(url, suggestedName = '', isImage = false, customKey = '', signal) {
    signal?.throwIfAborted();
    if (!url || url.startsWith('javascript:')) return null;

    const keyId = hashStr(customKey || url);
    if (knownAssets.has(keyId)) {
      return { keyId, filename: knownAssets.get(keyId), isImage };
    }
    if (pendingAssets.has(keyId)) return null;
    pendingAssets.add(keyId);

    try {
      let blob = null;
      if (url.startsWith('data:') || url.startsWith('blob:')) {
        const res = await pageFetch(url, { signal });
        blob = await res.blob();
      } else if (/^https?:\/\//i.test(url)) {
        let request;
        const cancel = () => request?.abort();
        blob = await new Promise((resolve, reject) => {
          request = GM_xmlhttpRequest({
            method: 'GET',
            url,
            responseType: 'blob',
            timeout: 25000,
            onload: (r) => {
              if (r.status >= 200 && r.status < 300 && r.response) resolve(r.response);
              else reject(new Error(`HTTP ${r.status}`));
            },
            onerror: reject,
            onabort: () => reject(new Error('附件下载已中止')),
            ontimeout: () => reject(new Error('timeout')),
          });
          signal?.addEventListener('abort', cancel, { once: true });
        }).finally(() => signal?.removeEventListener('abort', cancel));
      }

      if (!blob || blob.size === 0 || blob.size > MAX_ASSET_BYTES) return null;

      const sniffed = await sniffImageMime(blob);
      const mime = sniffed || blob.type || (isImage ? 'image/png' : 'application/octet-stream');
      const finalIsImg = Boolean(sniffed) || isImage || /^image\//i.test(mime);

      const hasKnownExt = /\.[a-zA-Z0-9]{2,5}$/.test(suggestedName) && !sniffed;
      const ext = hasKnownExt
        ? suggestedName.split('.').pop().toLowerCase()
        : guessExtFromMime(mime, finalIsImg ? 'png' : 'bin');
      const cleanBase = sanitizeFilename(suggestedName.replace(/\.[^.]+$/, ''), 40) || (finalIsImg ? 'image' : 'file');
      const filename = `${cleanBase}_${keyId}.${ext}`;
      const base64 = await blobToBase64(blob);

      signal?.throwIfAborted();
      await serverRequest('POST', '/asset', { keyId, filename, base64 });
      knownAssets.set(keyId, filename);
      return { keyId, filename, isImage: finalIsImg };
    } catch (e) {
      signal?.throwIfAborted();
      console.debug('[ChatGPT落盘备份] 资源跳过:', suggestedName || url, e);
      return null;
    } finally {
      pendingAssets.delete(keyId);
    }
  }

  // ==================== 构造完整原生请求头 & 自适应限速控制 ====================

  async function buildApiHeaders() {
    let token = capturedToken;
    if (!token) {
      const res = await pageFetch('/api/auth/session?unstable_client=true', { credentials: 'include' });
      if (!res.ok) throw new Error('无法获取登录状态，请确认已登录 ChatGPT');
      const session = await res.json();
      token = session?.accessToken;
      if (token) capturedToken = token;
    }
    if (!token) throw new Error('未获取到有效 Token，请刷新页面后重试');

    const headers = {
      Authorization: `Bearer ${token}`,
      'X-Authorization': `Bearer ${token}`,
      'oai-language': navigator.language || 'zh-CN',
    };

    const deviceId = getOaiDeviceId();
    if (deviceId) headers['oai-device-id'] = deviceId;

    const accountId = getCookie('_account') || capturedWorkspaceId;
    if (accountId && accountId !== 'personal') {
      headers['ChatGPT-Account-Id'] = accountId;
    }
    return headers;
  }

  // 跨标签页同步锁
  const LOCK_KEY = 'cgpt_bak_sync_lock';
  const TAB_ID = Math.random().toString(36).slice(2);
  let lockTimer = null;
  function writeLock() {
    try { localStorage.setItem(LOCK_KEY, JSON.stringify({ owner: TAB_ID, ts: Date.now() })); } catch {}
  }
  function tryAcquireLock() {
    try {
      const cur = JSON.parse(localStorage.getItem(LOCK_KEY) || 'null');
      if (cur && cur.owner !== TAB_ID && Date.now() - cur.ts < 90000) return false;
    } catch {}
    writeLock();
    lockTimer = setInterval(writeLock, 5000);
    return true;
  }
  function releaseLock() {
    clearInterval(lockTimer);
    lockTimer = null;
    try {
      const cur = JSON.parse(localStorage.getItem(LOCK_KEY) || 'null');
      if (cur && cur.owner === TAB_ID) localStorage.removeItem(LOCK_KEY);
    } catch {}
  }

  async function waitForCooldown(onWaitMsg, signal) {
    while (true) {
      signal?.throwIfAborted();
      const until = Number(loadPaceState().cooldownUntil) || 0;
      const left = Math.ceil((until - Date.now()) / 1000);
      if (left <= 0) return;
      if (onWaitMsg) onWaitMsg(left);
      await pause(1000, signal);
    }
  }

  async function apiFetchWithRetry(url, headers, onWaitMsg, signal) {
    for (let attempt = 0; attempt < 6; attempt++) {
      await waitForCooldown(onWaitMsg, signal);
      signal?.throwIfAborted();
      const r = await pageFetch(url, { credentials: 'include', cache: 'no-store', headers, signal });
      if (r.status !== 429) {
        okStreak = r.ok ? okStreak + 1 : 0;
        if (okStreak >= 8 && pace > MIN_PACE) {
          pace = Math.max(MIN_PACE, Math.floor(pace * 0.85));
          okStreak = 0;
          savePaceState({ pace });
        }
        return r;
      }
      okStreak = 0;
      const hdr = r.headers.get('Retry-After') || r.headers.get('x-oai-history-initial-retry-after') || '';
      let waitSec = parseInt(hdr, 10);
      if (!Number.isFinite(waitSec) || waitSec <= 0) waitSec = 30 * (attempt + 1);
      waitSec = Math.min(waitSec + 3, 300);
      pace = Math.min(MAX_PACE, Math.floor(pace * 1.6));
      savePaceState({ pace, cooldownUntil: Date.now() + waitSec * 1000 });
    }
    return { ok: false, status: 429, json: async () => ({}) };
  }

  // ==================== 精华特性 4：联网引用 & 私有标记还原 (保护代码段与链接) ====================

  const citationId = 'turn\\d+(?:search|view|image|youtube|news|product|file|fetch|open|find|calculator|forecast|finance|sports)\\d+';
  const bracketCitation = new RegExp('【' + citationId + '(?:†L\\d+(?:[-–]L?\\d+)?)?】', 'g');
  const citationDebris = new RegExp(
    '(?<![A-Za-z0-9_/#?=&%.-])(?:image_group|cite)*' + citationId +
    '(?:' + citationId + '|cite|image_group)*(?![A-Za-z0-9_/#?=&%-]|\\.[A-Za-z0-9_])', 'g'
  );
  const carouselObject = /(?:\bimage_group[ \t]*)?\{(?=\s*"(?:query|aspect_ratio|layout|num_per_query)"\s*:)(?:"(?:\\[\s\S]|[^"\\])*"|[^{}"])*\}(?:(?:image_group|cite)\b)?/g;

  function stripCarousel(match, offset, text) {
    const start = match.indexOf('{');
    const end = match.lastIndexOf('}');
    const after = text.slice(offset + match.length);
    const tagged = start > 0 || end < match.length - 1 || /^(?:cite|image_group|turn\d)/.test(after);
    const lineStart = text.lastIndexOf('\n', offset - 1) + 1;
    const standalone = !text.slice(lineStart, offset).trim() && /^[^\S\n]*(?:\n|$)/.test(after);
    if (!tagged && !standalone) return match;
    try {
      const card = JSON.parse(match.slice(start, end + 1));
      if (card.layout === 'carousel' && Array.isArray(card.query) &&
          card.query.every((q) => typeof q === 'string') &&
          (typeof card.aspect_ratio === 'string' || Number.isInteger(card.num_per_query))) return '';
    } catch {}
    return match;
  }

  function cleanAnswerProse(text, sorted) {
    if (!text) return '';
    let out = text
      .replace(/[\u00A0\u202F\u2007\u2060]/g, ' ')
      .replace(/[\uE203\uE204]/g, '');

    for (const ref of sorted) {
      if (ref.type === 'client_defined_widget' && ref.data?.widget_type === 'code_block') continue;
      if (ref.type === 'url') continue;
      const matched = ref.matched_text;
      if (!matched) continue;

      let rep = '';
      if (ref.type === 'hidden' || ref.type === 'image_group') {
        rep = '';
      } else if (Array.isArray(ref.items) && ref.items.length > 0) {
        const links = ref.items
          .filter((it) => it?.url)
          .slice(0, 3)
          .map((it) => `[${it.attribution || it.title || '来源'}](${it.url})`);
        rep = links.length ? ` (${links.join(', ')})` : '';
      } else if (ref.url) {
        rep = ` ([${ref.attribution || ref.title || '来源'}](${ref.url}))`;
      } else if (typeof ref.alt === 'string' && ref.alt.includes('http')) {
        rep = ` ${ref.alt}`;
      }
      if (rep || ref.type === 'hidden' || ref.type === 'image_group') out = out.split(matched).join(rep);
    }

    out = out.replace(/\uE200url\uE202([^\uE200\uE201\uE202]*)\uE202([^\uE200\uE201\uE202]+)\uE201/g, (_, label, u) =>
      `[${label || u}](${u})`
    );
    out = out.replace(/\uE200entity\uE202([^\uE200\uE201]*)\uE201/g, (_, raw) => {
      try {
        const arr = JSON.parse(raw);
        return Array.isArray(arr) && arr[1] ? String(arr[1]) : '';
      } catch {
        return '';
      }
    });
    out = out.replace(/\uE200[^\uE200\uE201]*\uE201/g, '');
    return out.replace(/[\uE200-\uE2FF]/g, '').replace(carouselObject, stripCarousel)
      .replace(bracketCitation, '').replace(citationDebris, '');
  }

  function cleanAssistantText(text, metadata) {
    const refs = Array.isArray(metadata?.content_references) ? metadata.content_references : [];
    const sorted = refs.filter((r) => typeof r?.matched_text === 'string' && r.matched_text && r.type !== 'sources_footnote')
      .sort((a, b) => b.matched_text.length - a.matched_text.length);

    const code = /^ {0,3}(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^ {0,3}\1[`~]*[ \t]*\r?$|(?![\s\S]))|(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\2(?!`)/;
    const links = /!?\[(?:\\.|[^\]\\\n])*\]\((?:\\.|[^()\\\n]|\((?:\\.|[^()\\\n])*\))*\)|https?:\/\/[^\s<>()[\]"\uE200-\uE2FF]+/;
    const markup = /\uE200[^\uE200\uE201]*\uE201/;
    const indentedCode = /^(?:(?: {4}|\t)[^\n]*(?:\n|$))+/;
    const thinking = /^ {0,3}<(?<thoughtTag>think|thinking|analysis|reasoning)>(?:[\s\S]*?<\/\k<thoughtTag>\s*>|[\s\S]*$)/;
    const spans = new RegExp([code.source, indentedCode.source, thinking.source, markup.source, carouselObject.source, links.source].join('|'), 'gm');
    const parts = [];
    let offset = 0;
    for (const match of text.matchAll(spans)) {
      if (match[0].startsWith('\uE200') || match[0].startsWith('{') || match[0].startsWith('image_group')) continue;
      parts.push(cleanAnswerProse(text.slice(offset, match.index), sorted));
      if (!match.groups?.thoughtTag) parts.push(match[0]);
      offset = match.index + match[0].length;
    }
    parts.push(cleanAnswerProse(text.slice(offset), sorted));
    return parts.join('');
  }

  // ==================== 可见消息、卡片正文和 sandbox 附件 ====================


  function parseConversationFast(convId, data, projectTitle, assetQueue) {
    const mapping = data.mapping || {};
    let nodeId = data.current_node;
    if (!nodeId || !mapping[nodeId]) {
      const leaf = Object.values(mapping).find((n) => !n.children || n.children.length === 0);
      nodeId = leaf ? leaf.id : Object.keys(mapping).pop();
    }

    const chain = [];
    const visited = new Set();
    while (nodeId && mapping[nodeId] && !visited.has(nodeId)) {
      visited.add(nodeId);
      chain.push(mapping[nodeId]);
      nodeId = mapping[nodeId].parent;
    }
    chain.reverse();

    function registerFilePointer(rawId, suggestedName, isImg) {
      const fileId = String(rawId || '')
        .replace(/^file-service:\/\//, '')
        .replace(/^sediment:\/\//, '')
        .trim();
      if (!fileId) return null;

      const keyId = hashStr('file:' + fileId);
      if (knownAssets.has(keyId)) {
        const realName = knownAssets.get(keyId);
        return { keyId, filename: realName, refPath: `../assets/${realName}`, isImage: isImg };
      }
      if (!assetQueue.has(keyId)) {
        assetQueue.set(keyId, { kind: 'file', fileId, keyId, suggestedName, isImage: isImg });
      }
      return { keyId, filename: `__ASSET__${keyId}__`, refPath: `../assets/__ASSET__${keyId}__`, isImage: isImg };
    }

    function registerSandboxLink(messageId, sandboxUri) {
      const m = /^sandbox:(\/mnt\/data\/.+)$/.exec(sandboxUri);
      if (!m || !messageId) return null;
      let sandboxPath = m[1];
      try { sandboxPath = decodeURIComponent(sandboxPath); } catch {}
      const baseName = sandboxPath.split('/').pop() || 'sandbox_file';
      const isImg = /\.(png|jpe?g|webp|gif|svg)$/i.test(baseName);
      const customKey = `sandbox:${convId}:${messageId}:${sandboxPath}`;
      const keyId = hashStr(customKey);

      if (knownAssets.has(keyId)) {
        const realName = knownAssets.get(keyId);
        return { keyId, filename: realName, refPath: `../assets/${realName}`, isImage: isImg };
      }
      if (!assetQueue.has(keyId)) {
        assetQueue.set(keyId, {
          kind: 'sandbox',
          convId,
          messageId,
          sandboxPath,
          customKey,
          keyId,
          suggestedName: baseName,
          isImage: isImg,
        });
      }
      return { keyId, filename: `__ASSET__${keyId}__`, refPath: `../assets/__ASSET__${keyId}__`, isImage: isImg };
    }

    // 只过滤带有频道、接收方或元数据标记的过程消息。

    const messages = [];
    let pendingToolAssets = [];
    let pendingToolImageMd = [];

    for (const node of chain) {
      const msg = node.message;
      if (!msg || !msg.content) continue;
      if (node.parent === undefined) continue;

      const role = msg.author?.role;
      const contentObj = msg.content;
      const ct = contentObj.content_type;
      const meta = msg.metadata || {};
      const channel = msg.channel || meta.channel;
      if (meta.is_visually_hidden_from_conversation || meta.is_thinking_preamble_message ||
          meta.is_reasoning || meta.is_thinking || channel === 'analysis') continue;

      if (role === 'tool') {
        const generator = /^(?:dalle|image_gen|imagegen|python|python_user_visible|code_interpreter|t2i)(?:[./]|$)/i;
        const hasImagePointer = ct === 'multimodal_text' && Array.isArray(contentObj.parts) &&
          contentObj.parts.some((p) => p && typeof p === 'object' && p.asset_pointer && (p.content_type === 'image_asset_pointer' || p.width));
        if ((generator.test(msg.author?.name || '') || hasImagePointer) && meta.command !== 'context_stuff') {
          if (ct === 'multimodal_text' && Array.isArray(contentObj.parts)) {
            for (const p of contentObj.parts) {
              if (p && typeof p === 'object' && p.asset_pointer && (p.content_type === 'image_asset_pointer' || p.width)) {
                const ref = registerFilePointer(p.asset_pointer, 'generated_image.png', true);
                if (ref) {
                  pendingToolAssets.push({ keyId: ref.keyId, filename: ref.filename, isImage: true });
                  pendingToolImageMd.push(`![generated_image](${ref.refPath})`);
                }
              }
            }
          } else if (ct === 'execution_output' && Array.isArray(msg.metadata?.aggregate_result?.messages)) {
            for (const em of msg.metadata.aggregate_result.messages) {
              if (em?.message_type === 'image' && em.image_url) {
                const ref = registerFilePointer(em.image_url, 'chart.png', true);
                if (ref) {
                  pendingToolAssets.push({ keyId: ref.keyId, filename: ref.filename, isImage: true });
                  pendingToolImageMd.push(`![chart](${ref.refPath})`);
                }
              }
            }
          }
          const toolAtts = Array.isArray(msg.metadata?.attachments) ? msg.metadata.attachments : [];
          for (const att of toolAtts) {
            if (!att?.id) continue;
            const isImg = /^image\//i.test(att.mime_type || '');
            if (!isImg) continue;
            const ref = registerFilePointer(att.id, att.name || 'generated_image.png', true);
            if (ref && !pendingToolAssets.some((a) => a.keyId === ref.keyId)) {
              pendingToolAssets.push({ keyId: ref.keyId, filename: ref.filename, isImage: true });
              pendingToolImageMd.push(`![${att.name || 'generated_image'}](${ref.refPath})`);
            }
          }
        }
        continue;
      }

      if (role !== 'user' && role !== 'assistant') continue;
      if (msg.recipient && msg.recipient !== 'all') continue;
      if (channel && channel !== 'final') continue;
      if (role === 'assistant' && !['text', 'multimodal_text', 'audio_transcription'].includes(ct)) continue;
      if ([
        'thoughts', 'reasoning_recap', 'code', 'execution_output',
        'model_editable_context', 'user_editable_context',
        'tether_browsing_display', 'tether_browsing_code', 'tether_quote', 'system_error',
      ].includes(ct)) continue;

      const textChunks = [];
      const assets = [];

      if (role === 'assistant' && pendingToolImageMd.length) {
        textChunks.push(...pendingToolImageMd);
        assets.push(...pendingToolAssets);
        pendingToolImageMd = [];
        pendingToolAssets = [];
      }

      const fallbackMd = msg.metadata?.model_dil_v2?.fallbackMarkdown;
      let parts;
      if (ct === 'text' && typeof fallbackMd === 'string' && fallbackMd.trim()) {
        parts = [fallbackMd.replace(/<escape>([\s\S]*?)<\/escape>/g, '$1')];
      } else {
        parts = Array.isArray(contentObj.parts) ? contentObj.parts : [];
      }

      for (const p of parts) {
        if (typeof p === 'string') {
          if (p.trim()) textChunks.push(p);
        } else if (p && typeof p === 'object') {
          const kind = p.content_type || p.type;
          if (role === 'assistant' && kind &&
              !['text', 'output_text', 'audio_transcription', 'image_asset_pointer', 'audio_asset_pointer', 'file_asset_pointer', 'asset_pointer'].includes(kind)) continue;
          if (p.asset_pointer) {
            const isImg = p.content_type === 'image_asset_pointer' || Boolean(p.width);
            const ref = registerFilePointer(p.asset_pointer, isImg ? 'image.png' : 'file', isImg);
            if (ref) {
              assets.push({ keyId: ref.keyId, filename: ref.filename, isImage: ref.isImage });
              textChunks.push(
                ref.isImage ? `\n![image](${ref.refPath})\n` : `\n📎 附件：[文件](${ref.refPath})\n`
              );
            }
          } else if (p.content_type === 'audio_transcription' && p.text) {
            textChunks.push(p.text);
          } else if (p.text) {
            textChunks.push(p.text);
          }
        }
      }

      let joinedText = textChunks.join('\n');
      if (role === 'assistant') joinedText = cleanAssistantText(joinedText, meta);
      if (role === 'assistant' && joinedText.includes('sandbox:/mnt/data/')) {
        joinedText = joinedText.replace(
          /(!?\[[^\]]*\])\((sandbox:\/mnt\/data\/(?:[^()\s]|\([^()\s]*\))+)\)/g,
          (full, bracketLabel, sUri) => {
            const ref = registerSandboxLink(msg.id, sUri);
            if (!ref) return full;
            if (!assets.some((a) => a.keyId === ref.keyId)) {
              assets.push({ keyId: ref.keyId, filename: ref.filename, isImage: ref.isImage });
            }
            const prefix = bracketLabel.startsWith('!') ? bracketLabel : `[📎 ${bracketLabel.slice(1)}`;
            return `${prefix}(${ref.refPath})`;
          }
        );
      }

      const attachments = Array.isArray(msg.metadata?.attachments) ? msg.metadata.attachments : [];
      for (const att of attachments) {
        if (!att?.id) continue;
        const isImg = /^image\//i.test(att.mime_type || '');
        const ref = registerFilePointer(att.id, att.name || 'attachment', isImg);
        if (ref && !assets.some((a) => a.keyId === ref.keyId)) {
          assets.push({ keyId: ref.keyId, filename: ref.filename, isImage: ref.isImage });
          joinedText += ref.isImage
            ? `\n\n![${att.name || 'image'}](${ref.refPath})`
            : `\n\n📎 附件：[${att.name || '附件'}](${ref.refPath})`;
        }
      }

      const content = joinedText.trim();
      if (!content && !assets.length) continue;

      const prev = messages[messages.length - 1];
      if (prev && prev.role === 'assistant' && role === 'assistant') {
        prev.content = (prev.content + '\n\n' + content).trim();
        assets.forEach((a) => {
          if (!prev.assets.some((x) => x.keyId === a.keyId)) prev.assets.push(a);
        });
      } else {
        messages.push({ role, content, assets });
      }
    }

    if (pendingToolImageMd.length) {
      const last = messages[messages.length - 1];
      if (last?.role === 'assistant') {
        last.content += '\n\n' + pendingToolImageMd.join('\n\n');
        last.assets.push(...pendingToolAssets.filter((a) => !last.assets.some((b) => b.keyId === a.keyId)));
      } else {
        messages.push({ role: 'assistant', content: pendingToolImageMd.join('\n\n'), assets: pendingToolAssets });
      }
    }

    if (!messages.length) return null;
    const updatedMs = versionTime(data.update_time) ?? versionTime(data.create_time) ?? Date.now();
    return {
      id: convId,
      title: (data.title || 'Untitled').trim(),
      project: projectTitle || '',
      url: `https://chatgpt.com/c/${convId}`,
      updatedAt: new Date(updatedMs).toISOString(),
      remoteUpdateTime: data.update_time ?? null,
      messageCount: messages.length,
      messages,
    };
  }

  async function downloadQueuedAsset(a, headers, onWait, signal) {
    if (a.kind === 'sandbox') {
      const url = `/backend-api/conversation/${encodeURIComponent(a.convId)}/interpreter/download?message_id=${encodeURIComponent(a.messageId)}&sandbox_path=${encodeURIComponent(a.sandboxPath)}`;
      const r = await apiFetchWithRetry(url, headers, onWait, signal);
      if (!r.ok) return null;
      const d = await r.json();
      if (d?.download_url) {
        return await fetchAndSaveAssetToDisk(
          d.download_url,
          a.suggestedName || d.file_name || 'sandbox_file',
          a.isImage,
          a.customKey,
          signal
        );
      }
      return null;
    }

    let r = await apiFetchWithRetry(
      `/backend-api/files/download/${encodeURIComponent(a.fileId)}?post_id=&inline=false`,
      headers,
      onWait, signal
    );
    if (!r.ok && r.status !== 429) {
      r = await apiFetchWithRetry(
        `/backend-api/files/${encodeURIComponent(a.fileId)}/download`,
        headers,
        onWait, signal
      );
    }
    if (!r.ok) return null;
    const d = await r.json();
    if (d?.download_url) {
      return await fetchAndSaveAssetToDisk(
        d.download_url,
        a.suggestedName || d.file_name || (a.isImage ? 'image.png' : 'file'),
        a.isImage,
        'file:' + a.fileId,
        signal
      );
    }
    return null;
  }

  const TASK_PREFIX = 'asset-task-v62/';
  const CHECKPOINT_PREFIX = 'conversation-v62/';
  const CONTENT_REVISION = 2;
  let diskUpdateTail = Promise.resolve();
  let saveSequence = 0;

  function serializeDiskUpdate(write) {
    if (navigator.locks?.request) return navigator.locks.request('cgpt-backup-disk-update', write);
    const next = diskUpdateTail.then(write);
    diskUpdateTail = next.catch(() => {});
    return next;
  }

  // 修复无时区后缀 ISO 字符串被按东八区解析（偏差 8 小时）的问题
  function versionTime(value) {
    if (!['number', 'string'].includes(typeof value) || String(value).trim() === '') return null;
    const numeric = Number(value);
    if (Number.isFinite(numeric)) {
      if (Math.abs(numeric) >= 1e11) return Math.trunc(numeric);
      if (Math.abs(numeric) < 0.001) return 0;
      // 与 ISO 解析一样截断小数，并避免浮点乘法跨过毫秒边界。
      const [seconds, fraction = ''] = String(Math.abs(numeric)).split('.');
      return Math.sign(numeric) * (Number(seconds) * 1000 + Number(fraction.padEnd(3, '0').slice(0, 3)));
    }
    let s = String(value).trim();
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?$/.test(s)) s += 'Z';
    const ms = Date.parse(s);
    return Number.isFinite(ms) ? ms : null;
  }

  async function readDiskStatus() {
    const status = await serverRequest('GET', '/status');
    if (!status?.conversations || typeof status.conversations !== 'object' || Array.isArray(status.conversations)) {
      throw new Error('本机服务未返回会话索引');
    }
    knownAssets.clear();
    for (const [id, filename] of Object.entries(status.assetMap || {})) knownAssets.set(id, filename);
    return status.conversations;
  }

  // 修复 Date.parse 截断毫秒 vs Math.round(sec*1000) 四舍五入相差 1ms 导致约 50% 旧会话反复重拉的问题
  function needsBackup(item, disk) {
    if (!Object.hasOwn(disk, item.id)) return true;
    const checkpoint = GM_getValue(CHECKPOINT_PREFIX + item.id, null);
    const remote = versionTime(item.update_time);
    const entry = disk[item.id];
    const saved = versionTime(entry?.remoteUpdateTime ?? entry) ?? checkpoint?.version;
    const savedProject = entry?.project ?? checkpoint?.project ?? '';
    const verified = checkpoint?.checkedListTime === remote && checkpoint.version === saved;
    const timeChanged = !verified && remote !== null && saved != null && remote > saved;
    const projectChanged = Boolean(item.project && item.project !== savedProject);
    return timeChanged || projectChanged;
  }

  function pendingTasks(visibleIds) {
    const tasks = [];
    for (const key of GM_listValues()) {
      if (!key.startsWith(TASK_PREFIX)) continue;
      const id = key.slice(TASK_PREFIX.length).split('/')[0];
      if (!visibleIds.has(id)) continue;
      const task = GM_getValue(key, null);
      if (task) tasks.push({ id, key, task });
    }
    return tasks;
  }

  function oldTaskKeysByConversation(ids) {
    const groups = new Map();
    for (const { id, key, task } of pendingTasks(ids)) {
      if (task.contentRevision === CONTENT_REVISION) continue;
      if (!groups.has(id)) groups.set(id, []);
      groups.get(id).push(key);
    }
    return groups;
  }

  async function saveDetail(item, headers, disk, onWait, signal, oldTaskKeys = []) {
    const previous = GM_getValue(CHECKPOINT_PREFIX + item.id, null);
    const r = await apiFetchWithRetry('/backend-api/conversation/' + encodeURIComponent(item.id), headers, onWait, signal);
    if (!r.ok) throw new Error('会话详情 HTTP ' + r.status);
    const detail = await r.json();
    const queue = new Map();
    const project = item.project || disk[item.id]?.project || previous?.project || '';
    const parsed = parseConversationFast(item.id, detail, project, queue);
    if (!parsed) throw new Error('会话详情中没有可备份的消息');
    if (parsed.remoteUpdateTime == null && item.update_time != null) parsed.remoteUpdateTime = item.update_time;
    return serializeDiskUpdate(async () => {
      signal?.throwIfAborted();
      const latest = GM_getValue(CHECKPOINT_PREFIX + item.id, null);
      const version = versionTime(parsed.remoteUpdateTime);
      const entry = disk[item.id];
      const diskVersion = versionTime(entry?.remoteUpdateTime ?? entry);
      // 旧版检查点使用四舍五入；只有新版记录的原始时间才参与写入判断。
      const recent = entry != null || latest?.remoteTime !== previous?.remoteTime
        ? versionTime(latest?.remoteTime) : null;
      if ([diskVersion, recent].some((saved) => saved != null && (version == null || saved > version))) return 'stale';

      const priorTasks = new Map();
      const writeId = TAB_ID + ':' + (++saveSequence);
      for (const task of queue.values()) {
        const key = TASK_PREFIX + item.id + '/' + task.keyId;
        priorTasks.set(key, GM_getValue(key, null));
        GM_setValue(key, { ...task, contentRevision: CONTENT_REVISION, writeId });
      }
      const reply = await serverRequest('POST', '/conversation', {
        ...parsed, expectedWriteRevision: entry?.writeRevision ?? null,
      });
      if (reply.written === false && !reply.unchanged) {
        for (const [key, prior] of priorTasks) {
          if (GM_getValue(key, null)?.writeId !== writeId) continue;
          if (prior == null) GM_deleteValue(key);
          else GM_setValue(key, prior);
        }
        return 'stale';
      }
      for (const key of oldTaskKeys) {
        if (GM_getValue(key, null)?.contentRevision !== CONTENT_REVISION) GM_deleteValue(key);
      }
      const checkedListTime = versionTime(item.update_time) ?? (latest?.version === version ? latest.checkedListTime : null);
      GM_setValue(CHECKPOINT_PREFIX + item.id, { version, remoteTime: parsed.remoteUpdateTime, project,
        checkedListTime, writeRevision: reply.writeRevision ?? null, contentRevision: CONTENT_REVISION });
      return reply.unchanged ? 'unchanged' : 'written';
    });
  }

  async function reconcileOldTasks(visibleIds, disk) {
    const old = pendingTasks(visibleIds).filter(({ id, task }) =>
      Object.hasOwn(disk, id) && task.contentRevision !== CONTENT_REVISION);
    if (!old.length) return;
    const requested = Object.create(null);
    for (const { id, task } of old) (requested[id] ??= []).push(task.keyId);
    const reply = await serverRequest('POST', '/asset-references', { conversations: requested });
    for (const { id, key, task } of old) {
      const refs = reply.references?.[id];
      const current = GM_getValue(key, null);
      if (!Array.isArray(refs) || !current || current.contentRevision === CONTENT_REVISION) continue;
      if (refs.includes(task.keyId)) GM_setValue(key, { ...current, contentRevision: CONTENT_REVISION });
      else GM_deleteValue(key);
    }
  }

  async function finishAssets(visibleIds, headers, setStatus, signal, attempted = new Set()) {
    const jobs = pendingTasks(visibleIds).filter(({ key, task }) => task.contentRevision === CONTENT_REVISION && !attempted.has(key));
    const ready = [];
    let renderError = '';
    for (const [i, { id, key, task }] of jobs.entries()) {
      signal?.throwIfAborted();
      attempted.add(key);
      if (setStatus) setStatus('补齐附件 ' + (i + 1) + '/' + jobs.length);
      try {
        if (knownAssets.has(task.keyId)) {
          ready.push({ id, key });
        } else {
          const onWait = setStatus && ((s) => setStatus('文件接口冷却，' + s + ' 秒后继续'));
          const saved = await downloadQueuedAsset(task, headers, onWait, signal);
          if (saved) ready.push({ id, key });
          if (signal && i + 1 < jobs.length) await pause(jitter(), signal);
        }
      } catch (error) {
        signal?.throwIfAborted();
        console.debug('[ChatGPT落盘备份] 附件保留待补', task.keyId, error);
      }
    }
    if (ready.length) {
      try {
        await serializeDiskUpdate(async () => {
          const ids = [...new Set(ready.map(({ id }) => id))];
          const reply = await serverRequest('POST', '/rerender', { conversationIds: ids });
          const acknowledged = new Set(reply.completed || []);
          for (const { id, key } of ready) if (acknowledged.has(id)) GM_deleteValue(key);
          if (ids.some((id) => !acknowledged.has(id))) throw new Error('部分会话仍待回填');
        });
      } catch (error) {
        renderError = error.message;
      }
    }
    return { pending: pendingTasks(visibleIds).length, renderError };
  }

  async function collectAllConversationStubs(headers, setStatus, signal) {
    const stubs = new Map();
    const issues = [];

    async function page(url, label) {
      try {
        const r = await apiFetchWithRetry(url, headers, (s) => setStatus(label + '冷却，' + s + ' 秒后继续'), signal);
        if (!r.ok) throw new Error('HTTP ' + r.status);
        const data = await r.json();
        if (!Array.isArray(data?.items)) throw new Error('返回的列表格式异常');
        return data;
      } catch (error) {
        signal.throwIfAborted();
        issues.push(label + '（' + error.message + '）');
        return null;
      }
    }

    function add(item, project = '') {
      if (!item?.id) return;
      const old = stubs.get(item.id);
      const newer = (versionTime(item.update_time) ?? -1) >= (versionTime(old?.update_time) ?? -1);
      stubs.set(item.id, {
        id: item.id, title: item.title || old?.title || 'Untitled',
        project: project || old?.project || '',
        update_time: newer ? item.update_time : old.update_time,
      });
    }

    for (const archived of [false, true]) {
      const label = archived ? '归档会话列表' : '会话列表';
      let offset = 0;
      while (true) {
        const url = '/backend-api/conversations?offset=' + offset + '&limit=100&order=updated' + (archived ? '&is_archived=true' : '');
        const data = await page(url, label);
        if (!data) break;
        data.items.forEach((item) => add(item));
        offset += data.items.length;
        setStatus('核对' + label + '：已发现 ' + stubs.size + ' 条，仅检查目录');
        const total = data.total == null ? null : Number(data.total);
        if (!data.items.length) {
          if (total !== null && offset < total) issues.push(label + '提前返回空页');
          break;
        }
        if (total !== null && Number.isFinite(total) ? offset >= total : data.items.length < 100) break;
        await pause(jitter(), signal);
      }
    }

    async function cursorPages(path, label, collect, firstCursor) {
      let cursor = firstCursor;
      const seen = new Set();
      do {
        const url = new URL(path, location.origin);
        if (cursor != null) url.searchParams.set('cursor', cursor);
        const data = await page(url.pathname + url.search, label);
        if (!data) break;
        data.items.forEach(collect);
        if (data.has_more === false) break;
        const next = data.cursor;
        if (next == null || next === '') {
          if (data.has_more === true) issues.push(label + '缺少下一页游标');
          break;
        }
        if (String(next) === String(cursor) || seen.has(String(next))) {
          issues.push(label + '返回了重复游标');
          break;
        }
        seen.add(String(next));
        cursor = next;
        await pause(jitter(), signal);
      } while (true);
    }

    const projects = new Map();
    await cursorPages('/backend-api/gizmos/snorlax/sidebar?conversations_per_gizmo=0', '项目列表', (item) => {
      const g = item?.gizmo?.gizmo || item?.gizmo;
      if (g?.id && g.display?.name) projects.set(g.id, g.display.name);
    });
    for (const [id, title] of projects) {
      await cursorPages('/backend-api/gizmos/' + encodeURIComponent(id) + '/conversations', '项目「' + title + '」',
        (item) => add(item, title), '0');
    }
    return { items: Array.from(stubs.values()), issues };
  }

  // ==================== 微缩科幻 HUD 状态胶囊 & 同步面板 ====================

  let hudHideTimer = null;

  function ensureHudStyles() {
    if (document.getElementById('cgpt-scifi-hud-style')) return;
    const style = document.createElement('style');
    style.id = 'cgpt-scifi-hud-style';
    style.textContent = `
      @keyframes cgptHudScan {
        0% { transform: translateX(-120%); }
        100% { transform: translateX(220%); }
      }
      @keyframes cgptHudPulse {
        0%, 100% { transform: scale(1); opacity: 0.95; }
        50% { transform: scale(1.85); opacity: 0; }
      }
      #cgpt-hud-capsule {
        position: fixed;
        right: 18px;
        bottom: 18px;
        z-index: 999998;
        pointer-events: none;
        display: flex;
        align-items: center;
        gap: 9px;
        height: 32px;
        padding: 0 13px;
        border-radius: 999px;
        background: linear-gradient(135deg, rgba(6, 11, 22, 0.88), rgba(12, 20, 36, 0.84));
        backdrop-filter: blur(14px) saturate(170%);
        -webkit-backdrop-filter: blur(14px) saturate(170%);
        border: 1px solid rgba(56, 189, 248, 0.38);
        box-shadow: 0 0 16px rgba(34, 211, 238, 0.16), 0 6px 20px rgba(0, 0, 0, 0.38), inset 0 1px 0 rgba(255, 255, 255, 0.08);
        color: #e2e8f0;
        font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", sans-serif;
        font-size: 11.5px;
        letter-spacing: 0.2px;
        overflow: hidden;
        opacity: 0;
        transform: translateY(8px) scale(0.96);
        transition: opacity 0.26s cubic-bezier(0.16, 1, 0.3, 1), transform 0.26s cubic-bezier(0.16, 1, 0.3, 1), border-color 0.25s;
      }
      #cgpt-hud-capsule.show {
        opacity: 1;
        transform: translateY(0) scale(1);
      }
      #cgpt-hud-capsule.warn {
        border-color: rgba(251, 146, 60, 0.55);
        box-shadow: 0 0 16px rgba(251, 146, 60, 0.2), 0 6px 20px rgba(0, 0, 0, 0.38);
      }
      #cgpt-hud-capsule::before {
        content: "";
        position: absolute;
        top: 0;
        left: 0;
        width: 55%;
        height: 1.5px;
        background: linear-gradient(90deg, transparent, #38bdf8, #34d399, transparent);
        animation: cgptHudScan 2.2s linear infinite;
      }
      .cgpt-hud-orb-wrap {
        position: relative;
        width: 7px;
        height: 7px;
        display: flex;
        align-items: center;
        justify-content: center;
      }
      .cgpt-hud-orb {
        width: 6px;
        height: 6px;
        border-radius: 50%;
        background: #22d3ee;
        box-shadow: 0 0 8px #22d3ee;
      }
      .cgpt-hud-orb-ring {
        position: absolute;
        inset: -2px;
        border-radius: 50%;
        border: 1px solid #22d3ee;
        animation: cgptHudPulse 1.8s ease-out infinite;
      }
      #cgpt-hud-capsule.saved .cgpt-hud-orb { background: #34d399; box-shadow: 0 0 8px #34d399; }
      #cgpt-hud-capsule.saved .cgpt-hud-orb-ring { border-color: #34d399; }
      #cgpt-hud-capsule.warn .cgpt-hud-orb { background: #fb923c; box-shadow: 0 0 8px #fb923c; }
      #cgpt-hud-capsule.warn .cgpt-hud-orb-ring { border-color: #fb923c; }
      .cgpt-hud-tag {
        font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
        font-size: 10.5px;
        font-weight: 700;
        color: #38bdf8;
        letter-spacing: 0.6px;
      }
      #cgpt-hud-capsule.saved .cgpt-hud-tag { color: #34d399; }
      #cgpt-hud-capsule.warn .cgpt-hud-tag { color: #fb923c; }
      .cgpt-hud-sep {
        width: 1px;
        height: 11px;
        background: rgba(148, 163, 184, 0.28);
      }
      .cgpt-hud-msg {
        color: #f1f5f9;
        font-weight: 500;
        white-space: nowrap;
      }
    `;
    (document.head || document.documentElement).appendChild(style);
  }

  function showHudCapsule(mode, tag, text, durationMs = 2600) {
    if (!document.body) return;
    // 若大号批量同步面板正开着，则不叠放微胶囊
    if (document.getElementById('cgpt-sync-toast')) return;
    ensureHudStyles();

    let el = document.getElementById('cgpt-hud-capsule');
    if (!el) {
      el = document.createElement('div');
      el.id = 'cgpt-hud-capsule';
      el.innerHTML = `
        <span class="cgpt-hud-orb-wrap"><span class="cgpt-hud-orb"></span><span class="cgpt-hud-orb-ring"></span></span>
        <span class="cgpt-hud-tag"></span>
        <span class="cgpt-hud-sep"></span>
        <span class="cgpt-hud-msg"></span>
      `;
      document.body.appendChild(el);
    }

    el.className = mode === 'warn' ? 'warn' : mode === 'saved' ? 'saved' : '';
    el.querySelector('.cgpt-hud-tag').textContent = tag;
    el.querySelector('.cgpt-hud-msg').textContent = text;

    requestAnimationFrame(() => el.classList.add('show'));
    clearTimeout(hudHideTimer);
    if (durationMs > 0) {
      hudHideTimer = setTimeout(() => {
        el.classList.remove('show');
      }, durationMs);
    }
  }

  function createProgressToast(onStop) {
    ensureHudStyles();
    const mini = document.getElementById('cgpt-hud-capsule');
    if (mini) mini.classList.remove('show');

    let box = document.getElementById('cgpt-sync-toast');
    if (box) box.remove();
    box = document.createElement('div');
    box.id = 'cgpt-sync-toast';
    box.style.cssText = [
      'position:fixed', 'right:18px', 'bottom:18px', 'z-index:999999',
      'background:linear-gradient(145deg, rgba(7,12,24,0.92), rgba(14,23,42,0.89))',
      'backdrop-filter:blur(16px) saturate(170%)', '-webkit-backdrop-filter:blur(16px) saturate(170%)',
      'border:1px solid rgba(56,189,248,0.38)',
      'box-shadow:0 0 22px rgba(34,211,238,0.16), 0 10px 28px rgba(0,0,0,0.45), inset 0 1px 0 rgba(255,255,255,0.08)',
      'color:#f1f5f9', 'padding:12px 15px',
      'border-radius:12px', 'font-size:12px', 'line-height:1.55', 'max-width:330px',
      'font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",sans-serif',
      'white-space:pre-line', 'overflow:hidden',
      'opacity:0', 'transform:translateY(10px) scale(0.97)',
      'transition:opacity 0.28s cubic-bezier(0.16,1,0.3,1), transform 0.28s cubic-bezier(0.16,1,0.3,1), border-color 0.25s'
    ].join(';');
    box.innerHTML = `
      <div style="position:absolute;top:0;left:0;width:55%;height:1.5px;background:linear-gradient(90deg,transparent,#38bdf8,#34d399,transparent);animation:cgptHudScan 2.4s linear infinite;"></div>
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:5px;">
        <div style="display:flex;align-items:center;gap:7px;">
          <span id="cgpt-sync-orb" style="width:6px;height:6px;border-radius:50%;background:#22d3ee;box-shadow:0 0 8px #22d3ee;display:inline-block;"></span>
          <span id="cgpt-sync-title" style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;font-weight:700;color:#38bdf8;letter-spacing:0.6px;">VAULT // QUANTUM SYNC v6.4</span>
        </div>
      </div>
      <div id="cgpt-sync-text" style="color:#cbd5e1;font-size:11.5px;">正在连接本机备份核心...</div>
      <div style="margin-top:8px;display:flex;gap:6px;justify-content:flex-end;">
        <button id="cgpt-sync-min" style="background:rgba(51,65,85,0.65);color:#cbd5e1;border:1px solid rgba(148,163,184,0.25);border-radius:6px;padding:3px 9px;cursor:pointer;font-size:11px;">收起</button>
        <button id="cgpt-sync-stop" style="background:rgba(239,68,68,0.85);color:#fff;border:1px solid rgba(248,113,113,0.4);border-radius:6px;padding:3px 9px;cursor:pointer;font-size:11px;">中止</button>
      </div>
    `;
    document.body.appendChild(box);
    requestAnimationFrame(() => {
      box.style.opacity = '1';
      box.style.transform = 'translateY(0) scale(1)';
    });

    let autoCloseTimer = null;
    const hideAndRemove = () => {
      clearTimeout(autoCloseTimer);
      box.style.opacity = '0';
      box.style.transform = 'translateY(10px) scale(0.96)';
      setTimeout(() => box.remove(), 300);
    };

    box.querySelector('#cgpt-sync-min').onclick = (ev) => {
      const t = box.querySelector('#cgpt-sync-text');
      const hidden = t.style.display === 'none';
      t.style.display = hidden ? '' : 'none';
      ev.target.textContent = hidden ? '收起' : '展开';
    };
    box.querySelector('#cgpt-sync-stop').onclick = () => {
      onStop();
      box.querySelector('#cgpt-sync-text').textContent = '正在中止，已落盘数据安全保留...';
    };
    return {
      update: (txt) => {
        clearTimeout(autoCloseTimer);
        const el = box.querySelector('#cgpt-sync-text');
        if (el) el.textContent = txt;
      },
      done: (txt, delayMs = 2600) => {
        const el = box.querySelector('#cgpt-sync-text');
        const btn = box.querySelector('#cgpt-sync-stop');
        const orb = box.querySelector('#cgpt-sync-orb');
        const titleEl = box.querySelector('#cgpt-sync-title');
        if (el) el.textContent = txt;
        if (orb) {
          orb.style.background = '#34d399';
          orb.style.boxShadow = '0 0 8px #34d399';
        }
        if (titleEl) titleEl.style.color = '#34d399';
        box.style.borderColor = 'rgba(52,211,153,0.45)';
        if (btn) {
          btn.textContent = '关闭';
          btn.style.background = 'rgba(16,185,129,0.88)';
          btn.style.borderColor = 'rgba(52,211,153,0.45)';
          btn.onclick = hideAndRemove;
        }
        clearTimeout(autoCloseTimer);
        if (delayMs > 0) {
          autoCloseTimer = setTimeout(hideAndRemove, delayMs);
        }
      },
    };
  }

  async function syncAllToDisk(includeUpdates = false, isAuto = false) {
    if (isSyncing || !tryAcquireLock()) {
      if (!isAuto) alert('已有同步任务在运行。');
      return;
    }
    isSyncing = true;
    const controller = new AbortController();
    const signal = controller.signal;
    let toast;
    let synced = 0;
    let skipped = 0;
    let bodyFailures = 0;
    const visibleIds = new Set();
    function show() {
      if (!toast) toast = createProgressToast(() => controller.abort());
      return toast;
    }
    // 自动静默核对阶段：尚未确认有新会话前，只更新微缩胶囊，不弹大面板
    const setStatus = (message, forcePanel = false) => {
      if (!isAuto || forcePanel || toast) {
        show().update(message);
      } else {
        showHudCapsule('info', 'VAULT // SCAN', '云端增量核对中...', 4000);
      }
    };
    try {
      setStatus('正在读取本机备份索引…');
      const disk = await readDiskStatus();
      cachedTotalConvs = Object.keys(disk).length;
      setStatus('硬盘已有 ' + cachedTotalConvs + ' 条会话，正在核对当前空间目录');
      const headers = await buildApiHeaders();
      const { items, issues } = await collectAllConversationStubs(headers, setStatus, signal);
      items.forEach((item) => visibleIds.add(item.id));
      await reconcileOldTasks(visibleIds, disk);
      const oldTasks = oldTaskKeysByConversation(visibleIds);
      const changed = items.filter((item) =>
        includeUpdates ? needsBackup(item, disk) : !Object.hasOwn(disk, item.id));
      skipped = items.length - changed.length;
      const pendingBefore = pendingTasks(visibleIds).filter(({ task }) => task.contentRevision === CONTENT_REVISION).length;

      // 自动增量模式下：如果云端没有任何新增/变更，也没有待补附件，仅用科幻微胶囊轻闪提示，不留弹窗！
      if (isAuto && changed.length === 0 && pendingBefore === 0 && !issues.length) {
        showHudCapsule('saved', 'VAULT // IN SYNC', `云端已同步 · ${cachedTotalConvs} 篇`, 2600);
        return;
      }

      const attempted = new Set();
      const resumed = await finishAssets(visibleIds, headers, (m) => setStatus(m, true), signal, attempted);
      for (const [i, item] of changed.entries()) {
        signal.throwIfAborted();
        setStatus('已跳过 ' + skipped + ' 条；待同步 ' + changed.length +
          ' 条，正在写入第 ' + (i + 1) + ' 条\n' + item.title.slice(0, 30), true);
        try {
          const result = await saveDetail(item, headers, disk, (s) => setStatus('接口冷却，' + s + ' 秒后继续', true), signal, oldTasks.get(item.id));
          if (result === 'written') synced++;
          else skipped++;
        } catch (error) {
          signal.throwIfAborted();
          bodyFailures++;
          console.warn('[ChatGPT落盘备份] 会话写入失败', item.id, error);
        }
        if (i + 1 < changed.length) await pause(jitter(), signal);
      }
      const completed = await finishAssets(visibleIds, headers, (m) => setStatus(m, true), signal, attempted);
      const pending = completed.pending;
      const renderError = completed.renderError || resumed.renderError;
      signal.throwIfAborted();
      const incomplete = issues.length || bodyFailures || pending || renderError;
      if (!items.length && !issues.length) {
        if (!isAuto) show().done('扫描完成，当前空间没有历史对话。');
        return;
      }
      const rows = [
        incomplete ? '同步未全部完成。' : '✅ 增量同步完成。',
        '新增/更新 ' + synced + ' 条，已对齐 ' + skipped + ' 条' + (bodyFailures ? '，失败 ' + bodyFailures + ' 条' : '') + '。',
      ];
      if (pending) rows.push('待补附件 ' + pending + ' 项。');
      if (issues.length) rows.push('目录提示：' + issues.join('、'));
      if (renderError) rows.push('回填提示：' + renderError);
      show().done(rows.join('\n'), incomplete ? 4500 : 2500);
    } catch (error) {
      if (signal.aborted) {
        show().done('已中止。已写入 ' + synced + ' 条正文，待补附件下次继续。', 2500);
      } else if (!isAuto || toast) {
        show().done('同步异常：' + error.message, 5000);
      } else {
        showHudCapsule('warn', 'VAULT // OFFLINE', '本机备份服务未响应', 4000);
      }
    } finally {
      isSyncing = false;
      releaseLock();
      if (saveAfterSync) {
        saveAfterSync = false;
        scheduleSave();
      }
    }
  }

  // ==================== 日常当前聊天实时静默落盘 + 最近活跃会话极速雷达 ====================

  function buildPageSignature(id) {
    const nodes = Array.from(document.querySelectorAll('[data-message-author-role]'));
    if (nodes.length > 0) {
      return JSON.stringify([id, document.title, nodes.map((n) => [
        n.getAttribute('data-message-id'),
        n.getAttribute('data-message-author-role'),
        (n.innerText || '').length,
        (n.innerText || '').slice(-120),
      ])]);
    }
    // 兜底：即使 ChatGPT 前端调整了 data-message-author-role 属性，也能通过主容器文本变化精准感知新回复
    const mainEl = document.querySelector('main') || document.body;
    const txt = mainEl ? (mainEl.innerText || '') : '';
    return JSON.stringify([id, document.title, txt.length, txt.slice(-200)]);
  }

  async function saveCurrentConversationToDisk(force = false) {
    if (isSyncing || savingCurrent) {
      if (force) alert('另一个保存任务正在运行，请在结束后再试。');
      else if (isSyncing) saveAfterSync = true;
      else scheduleSave(2000);
      return;
    }
    const id = getConversationId();
    if (!id) {
      if (force) alert('请先打开要保存的对话。');
      return;
    }
    if (!force && isGeneratingReply() && consecutiveGenSkips < 4) {
      consecutiveGenSkips++;
      scheduleSave(2000);
      return;
    }
    consecutiveGenSkips = 0;

    const signature = buildPageSignature(id);
    if (!force && signature === lastSavedSig) return;
    savingCurrent = true;
    try {
      const disk = await readDiskStatus();
      cachedTotalConvs = Object.keys(disk).length;
      const entry = disk[id];
      const headers = await buildApiHeaders();
      const oldKeys = oldTaskKeysByConversation(new Set([id])).get(id);
      if (!force) {
        showHudCapsule('info', 'VAULT // SYNCING', '正在实时落盘...', 3500);
      }
      const result = await saveDetail({ id }, headers, disk, undefined, undefined, oldKeys);
      if (result === 'stale') {
        if (force) alert('硬盘上已有较新或同时写入的备份，已保留该版本。');
        return;
      }
      if (result === 'unchanged') {
        // 刚回答完但远端接口可能延迟 1~2 秒才提交新节点：不锁死签名，4 秒后自动复核一次
        if (!force && unchangedRetries < 2) {
          unchangedRetries++;
          showHudCapsule('saved', 'VAULT // IN SYNC', `当前对话已对齐 · ${cachedTotalConvs} 篇`, 1800);
          setTimeout(() => saveCurrentConversationToDisk(false), 4000);
        } else {
          unchangedRetries = 0;
          lastSavedSig = signature;
          if (force) alert('当前对话已在硬盘上，内容相同。');
        }
        return;
      }

      unchangedRetries = 0;
      lastSavedSig = signature;
      const { pending, renderError } = await finishAssets(new Set([id]), headers);
      if (result === 'written') {
        const latestInfo = await serverRequest('GET', '/health').catch(() => null);
        const totalNow = latestInfo?.conversations ?? (entry == null ? (cachedTotalConvs || 0) + 1 : cachedTotalConvs);
        cachedTotalConvs = totalNow;
        const shortTitle = (document.title || '当前对话').replace(/\s*[-|]\s*ChatGPT\s*$/i, '').trim().slice(0, 14);
        showHudCapsule('saved', 'VAULT // SAVED', `已落盘《${shortTitle || '新对话'}》· ${totalNow} 篇`, 2800);
      }
      if (force) {
        if (pending || renderError) {
          alert('正文已写入。还有 ' + pending + ' 项附件待下载或回填。' + (renderError || '下次同步将重试。'));
        } else {
          alert('✅ 当前对话及附件已写入本地备份。');
        }
      }
    } catch (error) {
      if (force) alert('保存失败：' + error.message);
      else console.warn('[ChatGPT落盘备份] 自动保存失败', error);
    } finally {
      savingCurrent = false;
    }
  }

  // 极轻量最近 8 条雷达：仅 1 个列表请求，实时兜底捕获新建对话、改标题、或其他窗口刚聊完的会话（无需等 45 分钟！）
  async function quickSyncRecentConversations() {
    if (isSyncing || savingCurrent || radarRunning) return;
    if (document.visibilityState === 'hidden') return;
    if (isGeneratingReply()) return;
    // 距离上次页面活动超过 3 分钟则静默休眠，0 请求
    if (Date.now() - lastActivityTs > 3 * 60 * 1000) return;

    radarRunning = true;
    try {
      const disk = await readDiskStatus();
      cachedTotalConvs = Object.keys(disk).length;
      const headers = await buildApiHeaders();
      const r = await pageFetch('/backend-api/conversations?offset=0&limit=8&order=updated', {
        credentials: 'include',
        cache: 'no-store',
        headers,
      });
      if (!r.ok) return;
      const data = await r.json();
      const items = Array.isArray(data?.items) ? data.items : [];
      const toSync = items.filter((it) => it?.id && (!Object.hasOwn(disk, it.id) || needsBackup(it, disk)));
      if (!toSync.length) return;

      showHudCapsule('info', 'VAULT // SYNCING', `发现 ${toSync.length} 条新变动，正在落盘...`, 5000);
      let wroteCount = 0;
      let latestTitle = '';
      for (const item of toSync.slice(0, 4)) {
        const oldKeys = oldTaskKeysByConversation(new Set([item.id])).get(item.id);
        const res = await saveDetail(item, headers, disk, undefined, undefined, oldKeys);
        if (res === 'written') {
          wroteCount++;
          latestTitle = (item.title || '新对话').slice(0, 14);
        }
        await finishAssets(new Set([item.id]), headers);
      }
      if (wroteCount > 0) {
        const info = await serverRequest('GET', '/health').catch(() => null);
        cachedTotalConvs = info?.conversations ?? cachedTotalConvs;
        showHudCapsule(
          'saved',
          'VAULT // SAVED',
          wroteCount === 1
            ? `已落盘《${latestTitle}》· ${cachedTotalConvs} 篇`
            : `已实时同步 ${wroteCount} 条更新 · ${cachedTotalConvs} 篇`,
          2800
        );
      }
    } catch (e) {
      console.debug('[ChatGPT落盘备份] 实时雷达跳过:', e);
    } finally {
      radarRunning = false;
    }
  }

  function scheduleRecentRadar(delayMs = 4500) {
    clearTimeout(recentRadarTimer);
    recentRadarTimer = setTimeout(quickSyncRecentConversations, delayMs);
  }

  function scheduleSave(delayMs = 2200) {
    lastActivityTs = Date.now();
    // 节流保护：如果定时器已在排队中，不无限推迟，确保流式输出期间和结束时都能准时触发
    if (saveTimer && delayMs >= 2000) return;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      saveTimer = null;
      saveCurrentConversationToDisk(false);
    }, delayMs);
  }

  async function announceStartupAndAutoSync() {
    try {
      const info = await serverRequest('GET', '/health');
      cachedTotalConvs = info.conversations;
      showHudCapsule('info', 'VAULT // ONLINE', `守护就绪 · ${info.conversations} 篇`, 2800);

      // 定时自动增量同步（每 45 分钟打开网页时静默核对一次手机端/跨设备新增或漏网会话）
      const lastAutoTs = Number(localStorage.getItem('cgpt_last_autosync_ts') || '0');
      if (Date.now() - lastAutoTs >= AUTO_SYNC_INTERVAL_MS) {
        localStorage.setItem('cgpt_last_autosync_ts', String(Date.now()));
        setTimeout(() => syncAllToDisk(true, true), 3500);
      }
    } catch {
      showHudCapsule('warn', 'VAULT // OFFLINE', '本机备份服务未启动', 4500);
    }
  }

  function initWatcher() {
    if (!document.body) {
      setTimeout(initWatcher, 500);
      return;
    }
    lastObservedHref = location.href;

    // 1. 页面变化监听（过滤掉我们自己的 HUD 胶囊节点，避免自我触发重置定时器）
    const observer = new MutationObserver((records) => {
      const onlySelf = records.every((r) => {
        const el = r.target?.nodeType === 1 ? r.target : r.target?.parentElement;
        return el?.closest?.('#cgpt-hud-capsule, #cgpt-sync-toast, #cgpt-scifi-hud-style');
      });
      if (onlySelf) return;

      if (location.href !== lastObservedHref) {
        lastObservedHref = location.href;
        lastSavedSig = '';
      }
      scheduleSave(2200);
      scheduleRecentRadar(5500);
    });
    observer.observe(document.body, { childList: true, characterData: true, subtree: true });

    // 2. 8 秒单会话巡检 + 25 秒活跃期最近 8 条增量雷达（彻底做到每聊完一句几秒内全自动落盘，无需手动点、无需等 1 小时！）
    setInterval(() => {
      if (location.href !== lastObservedHref) {
        lastObservedHref = location.href;
        lastSavedSig = '';
      }
      saveCurrentConversationToDisk(false);
    }, 8000);

    setInterval(quickSyncRecentConversations, 25000);

    // 3. 页面启动科幻 HUD 在线提示 + 首次立刻跑一次最近 8 条快速核对（秒补刚漏掉的会话）+ 45 分钟全库深度核对
    setTimeout(announceStartupAndAutoSync, 1000);
    setTimeout(quickSyncRecentConversations, 2800);
    scheduleSave(2000);
  }

  initWatcher();

  // ==================== 篡改猴菜单 ====================

  GM_registerMenuCommand('🛡️ 继续备份：只补硬盘缺少的会话', () => syncAllToDisk(false, false));

  GM_registerMenuCommand('📦 一键打包下载整个本地文件夹 (ZIP)', () => {
    window.open(SERVER + '/export-zip', '_blank');
  });

  GM_registerMenuCommand('📊 查看本地文件夹备份状态', async () => {
    try {
      const info = await serverRequest('GET', '/health');
      alert(
        `✅ 本机备份服务运行正常！(脚本 v6.4.2)\n\n` +
        `📁 备份目录：\n${info.backupDir}\n\n` +
        `💬 已落盘对话：${info.conversations} 个\n` +
        `🖼️ 已落盘图片/附件：${info.assets} 个`
      );
    } catch (e) {
      alert(`❌ ${e.message}`);
    }
  });

  GM_registerMenuCommand('💾 立即保存当前对话到本地文件夹', () => saveCurrentConversationToDisk(true));
  GM_registerMenuCommand('🔄 同步新增及已更新的会话', () => syncAllToDisk(true, false));
})();
