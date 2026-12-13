// ==UserScript==
// @name         ChatGPT 实时落盘本地备份 v6 (融合 pionxzh 5大特性 + 自适应稳速同步)
// @namespace    local.chatgpt.disk.backup.v4
// @version      6.6.2
// @downloadURL  http://127.0.0.1:18765/chatgpt_backup.user.js
// @updateURL    http://127.0.0.1:18765/chatgpt_backup.user.js
// @description  多账号本地备份、会话原始 JSON 与分支、历史快照、附件完整性校验。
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
  let capturedWorkspaceTs = 0;
  let cookieWorkspaceChangeTs = 0;

  // 多账号 / 多空间运行时上下文
  let currentAccountInfo = null; // { id, label, sub, fetchedAt, sessionAccountId, sessionStructure }
  const workspaceNameCache = new Map(); // workspaceId -> { name, structure, planType }
  let workspaceDirectoryLoadedFor = '';
  let activeScopeKey = '';
  let activeScope = null;
  let legacyPendingFlag = true;
  let scopeCheckTimer = null;

  let saveTimer = null;
  let recentRadarTimer = null;
  let genWatchTimer = null;
  let lastSavedSig = '';
  let lastObservedHref = '';
  let lastActivityTs = Date.now();
  let consecutiveGenSkips = 0;
  let saveCheck = null; // 仅保留当前账号、空间、会话和页面内容对应的一轮复核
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
    let originId = getConversationId();
    const originScope = activeScopeKey;
    let ticks = 0;
    const timer = setInterval(() => {
      if (timer !== genWatchTimer) return;
      const id = getConversationId();
      if (!originId && id) originId = id; // 新对话开始生成时可能还没有 ID
      ticks++;
      if (ticks > 240 || (originId && originId !== id) || (originScope && originScope !== activeScopeKey)) {
        clearInterval(genWatchTimer);
        genWatchTimer = null;
        return;
      }
      if (!isGeneratingReply()) {
        clearInterval(genWatchTimer);
        genWatchTimer = null;
        const target = id && { id, scopeKey: activeScopeKey, signature: buildPageSignature(id) };
        lastSavedSig = ''; // 强制重新核对远端最新消息
        scheduleSave(1200);
        scheduleRecentRadar(3500);
        setTimeout(() => {
          if (!target || saveCheck || !isCurrentSaveTarget(target)) return;
          lastSavedSig = '';
          scheduleSave(500);
          scheduleRecentRadar(2000);
        }, 7500);
      }
    }, 1200);
    genWatchTimer = timer;
  }

  function parseJwtPayload(token) {
    try {
      const part = String(token || '').split('.')[1];
      if (!part) return null;
      const b64 = part.replace(/-/g, '+').replace(/_/g, '/');
      return JSON.parse(atob(b64));
    } catch {
      return null;
    }
  }

  function readHeaderValue(headersInit, name) {
    if (!headersInit) return '';
    const target = name.toLowerCase();
    if (headersInit instanceof Headers) {
      return headersInit.get(name) || headersInit.get(target) || '';
    }
    if (Array.isArray(headersInit)) {
      for (const pair of headersInit) {
        if (Array.isArray(pair) && String(pair[0] || '').toLowerCase() === target) {
          return String(pair[1] || '');
        }
      }
      return '';
    }
    if (typeof headersInit === 'object') {
      for (const [k, v] of Object.entries(headersInit)) {
        if (k.toLowerCase() === target) return String(v || '');
      }
    }
    return '';
  }

  // ==================== 零侵入拦截页面真实鉴权头 & 捕获对话发送与空间切换事件 ====================
  (function interceptAuth() {
    try {
      const origFetch = pageWin.fetch;
      pageWin.fetch = async function (resource, options) {
        try {
          const urlStr = typeof resource === 'string' ? resource : (resource?.url || '');
          const isBackendApi = /\/backend-api\//.test(urlStr);
          const method = (options?.method || resource?.method || 'GET').toUpperCase();
          if (method === 'POST' && /\/backend-api\/(?:f\/)?conversation(?:\?|$)/.test(urlStr)) {
            watchGenerationFinish();
          }
          const reqHeaders = (typeof Request !== 'undefined' && resource instanceof Request) ? resource.headers : null;
          const optHeaders = options?.headers || null;
          if (isBackendApi && (optHeaders || reqHeaders)) {
            const auth = readHeaderValue(optHeaders, 'Authorization') || readHeaderValue(reqHeaders, 'Authorization');
            if (typeof auth === 'string' && auth.startsWith('Bearer ')) {
              const tk = auth.slice(7).trim();
              if (tk && tk.toLowerCase() !== 'dummy') {
                if (tk !== capturedToken) {
                  const prevSub = currentAccountInfo?.sub || parseJwtPayload(capturedToken)?.sub || '';
                  const nextSub = parseJwtPayload(tk)?.sub || '';
                  capturedToken = tk;
                  if (prevSub && nextSub && prevSub !== nextSub) {
                    currentAccountInfo = null;
                    workspaceDirectoryLoadedFor = '';
                    workspaceNameCache.clear();
                  }
                }
              }
            }
            const ws = (
              readHeaderValue(optHeaders, 'ChatGPT-Account-Id') ||
              readHeaderValue(reqHeaders, 'ChatGPT-Account-Id')
            ).trim();
            if (ws) {
              capturedWorkspaceTs = Date.now();
              if (ws !== capturedWorkspaceId) {
                capturedWorkspaceId = ws;
                scheduleScopeSwitchCheck(250);
              }
            } else if (/\/backend-api\/(?:conversations?(?:\/|\?|$)|gizmos\/snorlax\/sidebar)/.test(urlStr)) {
              capturedWorkspaceTs = Date.now();
              if (capturedWorkspaceId !== 'personal') {
                capturedWorkspaceId = 'personal';
                scheduleScopeSwitchCheck(250);
              }
            }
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

  // ==================== 与本机 Python 服务通信（携带账号/空间 Scope） ====================

  function buildScopePayload(scope) {
    if (!scope) return null;
    return {
      account: scope.account || '',
      accountLabel: scope.accountLabel || '',
      workspace: scope.workspace || 'personal',
      workspaceLabel: scope.workspaceLabel || '',
    };
  }

  function appendScopeQuery(path, scope) {
    const sc = buildScopePayload(scope);
    if (!sc || (!sc.account && !sc.workspace)) return path;
    const sep = path.includes('?') ? '&' : '?';
    const params = new URLSearchParams();
    if (sc.account) params.set('account', sc.account);
    if (sc.accountLabel) params.set('accountLabel', sc.accountLabel);
    if (sc.workspace) params.set('workspace', sc.workspace);
    if (sc.workspaceLabel) params.set('workspaceLabel', sc.workspaceLabel);
    return path + sep + params.toString();
  }

  function serverRequest(method, path, jsonBody = null, scopeOverride = null) {
    const scope = scopeOverride || activeScope;
    const isGet = String(method || 'GET').toUpperCase() === 'GET';
    const finalPath = isGet ? appendScopeQuery(path, scope) : path;
    const finalBody = !isGet && jsonBody && typeof jsonBody === 'object'
      ? { ...jsonBody, ...(buildScopePayload(scope) ? { scope: buildScopePayload(scope) } : {}) }
      : jsonBody;

    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method,
        url: SERVER + finalPath,
        headers: finalBody ? { 'Content-Type': 'application/json' } : {},
        data: finalBody ? JSON.stringify(finalBody) : undefined,
        timeout: ['/rerender', '/verify-assets'].includes(path) ? 300000 : 20000,
        onload: (r) => {
          if (r.status >= 200 && r.status < 300) {
            try {
              const reply = JSON.parse(r.responseText || '{}');
              if (reply?.ok === false || reply?.error) reject(new Error(reply.error || '本机服务未完成请求'));
              else resolve(reply);
            } catch { reject(new Error('本机备份服务返回了无效的 JSON')); }
          } else {
            let reason;
            try { reason = JSON.parse(r.responseText).error; } catch {}
            reject(new Error(reason || `本机服务返回 HTTP ${r.status}`));
          }
        },
        onerror: () => reject(new Error('无法连接本机备份服务 (127.0.0.1:18765)，请确认后台服务已运行')),
        ontimeout: () => reject(new Error('连接本机备份服务超时')),
      });
    });
  }

  function assetError(code, httpStatus) {
    return Object.assign(new Error(code), { assetCode: code, httpStatus });
  }

  async function sha256Hex(blob) {
    const hash = await crypto.subtle.digest('SHA-256', await blob.arrayBuffer());
    return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
  }

  async function fetchAndSaveAssetToDisk(url, suggestedName = '', isImage = false, customKey = '', signal, scope = null) {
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
            onprogress: event => {
              if (event.loaded > MAX_ASSET_BYTES) {
                reject(assetError('oversize'));
                request?.abort();
              }
            },
            onload: (r) => {
              if (r.status >= 200 && r.status < 300 && r.response) resolve(r.response);
              else reject(assetError('download', r.status));
            },
            onerror: reject,
            onabort: () => reject(new Error('附件下载已中止')),
            ontimeout: () => reject(assetError('timeout')),
          });
          signal?.addEventListener('abort', cancel, { once: true });
        }).finally(() => signal?.removeEventListener('abort', cancel));
      }

      if (!blob || !blob.size) throw assetError('empty');
      if (blob.size > MAX_ASSET_BYTES) throw assetError('oversize');

      const sniffed = await sniffImageMime(blob);
      const mime = sniffed || blob.type || (isImage ? 'image/png' : 'application/octet-stream');
      const finalIsImg = Boolean(sniffed) || isImage || /^image\//i.test(mime);

      const hasKnownExt = /\.[a-zA-Z0-9]{2,5}$/.test(suggestedName) && !sniffed;
      const ext = hasKnownExt
        ? suggestedName.split('.').pop().toLowerCase()
        : guessExtFromMime(mime, finalIsImg ? 'png' : 'bin');
      const cleanBase = sanitizeFilename(suggestedName.replace(/\.[^.]+$/, ''), 40)
        .replace(/^\.+/, '').replace(/[\u0000-\u001f]/g, '_') || (finalIsImg ? 'image' : 'file');
      const filename = `${cleanBase}_${keyId}.${ext}`;
      const sha256 = await sha256Hex(blob);
      const base64 = await blobToBase64(blob);

      signal?.throwIfAborted();
      const reply = await serverRequest('POST', '/asset', { keyId, filename, base64, sha256, size: blob.size }, scope)
        .catch(error => { throw assetError(/SHA-256/.test(error.message) ? 'checksum' : 'write'); });
      if (reply.sha256 !== sha256 || reply.size !== blob.size || !reply.filename) throw assetError('checksum');
      if (!scope || scope.scopeKey === activeScopeKey) knownAssets.set(keyId, reply.filename);
      return { keyId, filename: reply.filename, isImage: finalIsImg };
    } finally {
      pendingAssets.delete(keyId);
    }
  }

  // ==================== 构造完整原生请求头、账号/空间识别 & 自适应限速控制 ====================

  function getRawWorkspaceId() {
    const cookieWs = getCookie('_account');
    // 优先采用页面实时发出的 ChatGPT-Account-Id（比可能残留的 _account Cookie 更准确）；
    // 若用户刚通过 Cookie 触发切换且尚未发出新 fetch，则使用最新的 _account Cookie。
    if (capturedWorkspaceId && capturedWorkspaceTs >= cookieWorkspaceChangeTs) {
      return capturedWorkspaceId;
    }
    if (cookieWs) return cookieWs;
    if (capturedWorkspaceId) return capturedWorkspaceId;
    if (currentAccountInfo?.sessionStructure === 'workspace' && currentAccountInfo?.sessionAccountId) {
      return currentAccountInfo.sessionAccountId;
    }
    return 'personal';
  }

  async function ensureAccountInfo(force = false) {
    if (!force && currentAccountInfo && Date.now() - currentAccountInfo.fetchedAt < 10 * 60 * 1000) {
      return currentAccountInfo;
    }
    try {
      const res = await pageFetch('/api/auth/session?unstable_client=true', {
        credentials: 'include',
        cache: 'no-store',
      });
      if (!res.ok) return currentAccountInfo;
      const session = await res.json();
      if (session?.accessToken) capturedToken = session.accessToken;
      const jwt = parseJwtPayload(session?.accessToken || capturedToken);
      const email = String(session?.user?.email || jwt?.['https://api.openai.com/profile']?.email || '').trim().toLowerCase();
      const uid = String(session?.user?.id || '').trim();
      const name = String(session?.user?.name || '').trim();
      const sub = String(jwt?.sub || uid || email || '').trim();
      const id = email || uid || 'default';
      const label = email || name || uid || 'default';
      if (currentAccountInfo && currentAccountInfo.id !== id) {
        workspaceDirectoryLoadedFor = '';
        workspaceNameCache.clear();
      }
      currentAccountInfo = {
        id,
        label,
        sub,
        fetchedAt: Date.now(),
        sessionAccountId: String(session?.account?.id || '').trim(),
        sessionStructure: String(session?.account?.structure || '').trim(),
      };
      return currentAccountInfo;
    } catch {
      return currentAccountInfo;
    }
  }

  async function ensureWorkspaceDirectory(headers, accountId) {
    if (!headers || !accountId) return;
    if (workspaceDirectoryLoadedFor === accountId && workspaceNameCache.size > 0) return;
    try {
      const checkHeaders = { ...headers };
      delete checkHeaders['ChatGPT-Account-Id'];
      const r = await pageFetch('/backend-api/accounts/check/v4-2023-04-27', {
        credentials: 'include',
        cache: 'no-store',
        headers: checkHeaders,
      });
      if (!r.ok) return;
      const data = await r.json();
      const accounts = data?.accounts && typeof data.accounts === 'object' ? data.accounts : {};
      for (const [k, entry] of Object.entries(accounts)) {
        const acc = entry?.account || {};
        const info = {
          name: String(acc.name || '').trim(),
          structure: String(acc.structure || '').trim(),
          planType: String(acc.plan_type || '').trim(),
        };
        if (acc.account_id) workspaceNameCache.set(String(acc.account_id), info);
        if (k && k !== 'default') workspaceNameCache.set(String(k), info);
      }
      workspaceDirectoryLoadedFor = accountId;
    } catch (_) {}
  }

  function getAutoSyncKey(scope) {
    return 'cgpt_last_autosync_ts::' + (scope?.scopeKey || 'default');
  }

  function scheduleScopeSwitchCheck(delayMs = 500) {
    clearTimeout(scopeCheckTimer);
    scopeCheckTimer = setTimeout(() => {
      resolveCurrentScope(null, { triggerSyncOnSwitch: true }).catch(() => {});
    }, delayMs);
  }

  async function resolveCurrentScope(headers = null, opts = {}) {
    const acc = await ensureAccountInfo(false);
    const accountId = acc?.id || 'default';
    const accountLabel = acc?.label || accountId;

    let apiHeaders = headers;
    if (!apiHeaders && capturedToken) {
      apiHeaders = {
        Authorization: `Bearer ${capturedToken}`,
        'X-Authorization': `Bearer ${capturedToken}`,
      };
    }
    if (apiHeaders && accountId !== 'default') {
      await ensureWorkspaceDirectory(apiHeaders, accountId);
    }

    const rawWsId = getRawWorkspaceId();
    const wsMeta = workspaceNameCache.get(rawWsId);
    const isPersonal =
      !rawWsId ||
      rawWsId === 'personal' ||
      wsMeta?.structure === 'personal';

    const workspaceId = isPersonal ? 'personal' : rawWsId;
    const workspaceLabel = isPersonal
      ? '个人空间'
      : (wsMeta?.name || `空间_${workspaceId.slice(0, 8)}`);

    const scopeKey = `${accountId}::${workspaceId}`;
    const shortAcc = accountLabel.includes('@') ? accountLabel.split('@')[0] : accountLabel;
    const scope = {
      account: accountId,
      accountLabel,
      workspace: workspaceId,
      workspaceLabel,
      scopeKey,
      shortLabel: `${shortAcc} / ${workspaceLabel}`,
    };

    const switched = Boolean(activeScopeKey && activeScopeKey !== scopeKey);
    activeScopeKey = scopeKey;
    activeScope = scope;

    if (switched) {
      knownAssets.clear();
      pendingAssets.clear();
      lastSavedSig = '';
      cachedTotalConvs = null;
      cancelSaveCheck();
      showHudCapsule('info', 'VAULT // SPACE', `已切换 · ${scope.shortLabel}`, 3200);
      if (opts.triggerSyncOnSwitch !== false) {
        scheduleSave(1500);
        scheduleRecentRadar(2200);
        const lastAutoTs = Number(localStorage.getItem(getAutoSyncKey(scope)) || '0');
        if (Date.now() - lastAutoTs >= AUTO_SYNC_INTERVAL_MS) {
          localStorage.setItem(getAutoSyncKey(scope), String(Date.now()));
          setTimeout(() => syncAllToDisk(true, true), 3200);
        }
      }
    }
    return scope;
  }

  async function buildApiHeaders() {
    let token = capturedToken;
    if (!token || !currentAccountInfo) {
      await ensureAccountInfo(!token);
      token = capturedToken;
    }
    if (!token) throw new Error('未获取到有效 Token，请刷新页面后重试');

    const headers = {
      Authorization: `Bearer ${token}`,
      'X-Authorization': `Bearer ${token}`,
      'oai-language': navigator.language || 'zh-CN',
    };

    const deviceId = getOaiDeviceId();
    if (deviceId) headers['oai-device-id'] = deviceId;

    const rawWsId = getRawWorkspaceId();
    if (rawWsId && rawWsId !== 'personal') {
      headers['ChatGPT-Account-Id'] = rawWsId;
    }
    return headers;
  }

  // 跨标签页同步锁（按账号/空间隔离，多空间并行不互相阻塞）
  const TAB_ID = Math.random().toString(36).slice(2);
  let lockTimer = null;
  let heldLockKey = '';
  function getLockKey(scope) {
    return 'cgpt_bak_sync_lock::' + (scope?.scopeKey || activeScopeKey || 'default');
  }
  function writeLock(key) {
    try { localStorage.setItem(key, JSON.stringify({ owner: TAB_ID, ts: Date.now() })); } catch {}
  }
  function tryAcquireLock(scope) {
    const key = getLockKey(scope);
    try {
      const cur = JSON.parse(localStorage.getItem(key) || 'null');
      if (cur && cur.owner !== TAB_ID && Date.now() - cur.ts < 90000) return false;
    } catch {}
    heldLockKey = key;
    writeLock(key);
    lockTimer = setInterval(() => writeLock(key), 5000);
    return true;
  }
  function releaseLock() {
    clearInterval(lockTimer);
    lockTimer = null;
    if (!heldLockKey) return;
    try {
      const cur = JSON.parse(localStorage.getItem(heldLockKey) || 'null');
      if (cur && cur.owner === TAB_ID) localStorage.removeItem(heldLockKey);
    } catch {}
    heldLockKey = '';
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

    if (!Object.keys(mapping).length) return null;
    // Visit each off-path node once, without changing the active transcript or the raw tree.
    const branchAssets = [];
    for (const [branchNodeId, other] of Object.entries(mapping)) {
      if (visited.has(branchNodeId)) continue;
      const msg = other?.message;
      if (!msg || !['user', 'assistant', 'tool'].includes(msg.author?.role)) continue;
      const seen = new Set();
      function remember(ref) {
        if (!ref || seen.has(ref.keyId)) return;
        seen.add(ref.keyId);
        branchAssets.push({ nodeId: branchNodeId, keyId: ref.keyId, filename: ref.filename, isImage: ref.isImage });
      }
      const parts = Array.isArray(msg.content?.parts) ? msg.content.parts : [];
      for (const part of parts) {
        if (typeof part?.asset_pointer !== 'string') continue;
        const img = part.content_type === 'image_asset_pointer' || Boolean(part.width);
        remember(registerFilePointer(part.asset_pointer, img ? 'image.png' : 'file', img));
      }
      const meta = msg.metadata || {};
      for (const att of Array.isArray(meta.attachments) ? meta.attachments : []) {
        if (att?.id) remember(registerFilePointer(att.id, att.name || 'attachment', /^image\//i.test(att.mime_type || '')));
      }
      const outputs = meta.aggregate_result?.messages;
      for (const output of Array.isArray(outputs) ? outputs : []) {
        if (output?.message_type === 'image' && output.image_url) {
          remember(registerFilePointer(output.image_url, 'chart.png', true));
        }
      }
      if (msg.author.role === 'assistant') {
        for (const part of [...parts, meta.model_dil_v2?.fallbackMarkdown]) {
          const text = typeof part === 'string' ? part : part?.text;
          if (typeof text !== 'string') continue;
          for (const m of text.matchAll(/\]\((sandbox:\/mnt\/data\/(?:[^()\s]|\([^()\s]*\))+)\)/g)) {
            remember(registerSandboxLink(msg.id, m[1]));
          }
        }
      }
    }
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
      branchAssets,
    };
  }

  async function downloadQueuedAsset(a, headers, onWait, signal, scope = null) {
    if (a.kind === 'sandbox') {
      const url = `/backend-api/conversation/${encodeURIComponent(a.convId)}/interpreter/download?message_id=${encodeURIComponent(a.messageId)}&sandbox_path=${encodeURIComponent(a.sandboxPath)}`;
      const r = await apiFetchWithRetry(url, headers, onWait, signal);
      if (!r.ok) throw assetError('download', r.status);
      const d = await r.json();
      if (d?.download_url) {
        return await fetchAndSaveAssetToDisk(
          d.download_url,
          a.suggestedName || d.file_name || 'sandbox_file',
          a.isImage,
          a.customKey,
          signal,
          scope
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
    if (!r.ok) throw assetError('download', r.status);
    const d = await r.json();
    if (d?.download_url) {
      return await fetchAndSaveAssetToDisk(
        d.download_url,
        a.suggestedName || d.file_name || (a.isImage ? 'image.png' : 'file'),
        a.isImage,
        'file:' + a.fileId,
        signal,
        scope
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

  async function readDiskStatus(scope = null, checkRaw = false) {
    const status = await serverRequest('GET', checkRaw ? '/status?checkRaw=1' : '/status', null, scope);
    if (!status?.rawArchive) throw new Error('请先更新并重启本机备份服务至 v6.6.0 或更高版本');
    if (!status?.conversations || typeof status.conversations !== 'object' || Array.isArray(status.conversations)) {
      throw new Error('本机服务未返回会话索引');
    }
    legacyPendingFlag = Boolean(status.legacyPending);
    if (!scope || scope.scopeKey === activeScopeKey) {
      knownAssets.clear();
      for (const [id, filename] of Object.entries(status.assetMap || {})) knownAssets.set(id, filename);
    }
    return status.conversations;
  }

  async function maybeClaimLegacy(scope, sampleIds) {
    if (!legacyPendingFlag || !scope || !Array.isArray(sampleIds) || !sampleIds.length) return false;
    try {
      const reply = await serverRequest('POST', '/claim-legacy', { sampleIds }, scope);
      legacyPendingFlag = Boolean(reply?.legacyPending);
      if (reply?.migrated) {
        showHudCapsule(
          'saved',
          'VAULT // MIGRATED',
          `已将 ${reply.count} 篇旧备份平滑归入 ${scope.workspaceLabel}`,
          3600
        );
        return true;
      }
    } catch (_) {}
    return false;
  }

  async function maybeReclaimFromSiblings(scope, conversationIds) {
    if (!scope || !Array.isArray(conversationIds) || !conversationIds.length) return 0;
    try {
      const reply = await serverRequest('POST', '/reclaim-conversations', { conversationIds }, scope);
      const moved = Number(reply?.moved || 0);
      if (moved > 0) {
        showHudCapsule(
          'saved',
          'VAULT // SEPARATED',
          `已拆分 ${moved} 篇历史混存对话至 ${scope.workspaceLabel}`,
          3600
        );
      }
      return moved;
    } catch (_) {
      return 0;
    }
  }

  // 复用本轮已读取的项目目录，按账号和空间隔离。普通 GPT 的 gizmo_id 不是项目 ID。
  const projectNamesByScope = new Map();
  const projectText = value => typeof value === 'string' ? value.trim() : '';

  function projectHint(source, names) {
    const gizmo = projectText(source?.gizmo_id || source?.gizmo?.id);
    const projectId = projectText(source?.projectId || source?.project_id || source?.project?.id)
      || (names?.has(gizmo) || /^g-p-.+/.test(gizmo) ? gizmo : '');
    const project = projectText(source?.project) || projectText(source?.project_name || source?.projectName ||
      source?.project?.name || source?.project?.display?.name);
    return { project, projectId };
  }

  function storedProject(entry, checkpoint, scopeKey) {
    // 6.6.0 的 /status 只有名称。仅在同一空间、同一写入版本复用本脚本记录的 ID。
    const legacy = entry && !Object.hasOwn(entry, 'projectId') && checkpoint?.scopeKey === scopeKey
      && entry.writeRevision && checkpoint?.writeRevision === entry.writeRevision;
    const saved = legacy ? checkpoint : entry;
    return { project: projectText(saved?.project), projectId: projectText(saved?.projectId) };
  }

  function resolveProject(item, detail, saved, scopeKey) {
    const names = projectNamesByScope.get(scopeKey);
    const listed = projectHint(item, names);
    const info = projectHint(detail, names);
    const projectId = listed.projectId || info.projectId;
    // 项目专属列表优先，详情负责补全。新 ID 不能套用另一项目的旧名称。
    const project = listed.project || (info.projectId && info.projectId !== projectId ? '' : info.project);
    if (projectId || project) {
      const compatible = !saved.projectId || saved.projectId === projectId;
      return {
        project: project || names?.get(projectId) || (compatible ? saved.project : ''),
        projectId: projectId || (project === saved.project ? saved.projectId : ''),
      };
    }
    // 必须在普通列表看到本会话，并且完整遍历了原项目及其他项目。详情仍有归属时以上面为准。
    const checked = item.checkedProjects;
    if (checked && checked.scopeKey === scopeKey && !detail?.is_archived &&
        (saved.projectId ? checked.ids.has(saved.projectId) : checked.uniqueNames.has(saved.project))) {
      return { project: '', projectId: '', projectRemoved: true };
    }
    return saved;
  }

  function needsBackup(item, disk, scope = null) {
    if (!Object.hasOwn(disk, item.id)) return true;
    const checkpoint = GM_getValue(CHECKPOINT_PREFIX + item.id, null);
    const remote = versionTime(item.update_time);
    const entry = disk[item.id];
    const saved = versionTime(entry?.remoteUpdateTime ?? entry) ?? checkpoint?.version;
    const scopeKey = scope?.scopeKey || activeScopeKey;
    const prior = storedProject(entry, checkpoint, scopeKey);
    const next = resolveProject(item, null, prior, scopeKey);
    const verified = checkpoint?.checkedListTime === remote && checkpoint.version === saved;
    const timeChanged = !verified && remote !== null && saved != null && remote > saved;
    const projectChanged = next.project !== prior.project || next.projectId !== prior.projectId;
    return timeChanged || projectChanged;
  }

  function pendingTasks(visibleIds, scopeKey = '') {
    const tasks = [];
    for (const key of GM_listValues()) {
      if (!key.startsWith(TASK_PREFIX)) continue;
      const id = key.slice(TASK_PREFIX.length).split('/')[0];
      if (!visibleIds.has(id)) continue;
      const task = GM_getValue(key, null);
      if (!task) continue;
      if (scopeKey && task.scopeKey && task.scopeKey !== scopeKey) continue;
      tasks.push({ id, key, task });
    }
    return tasks;
  }

  function oldTaskKeysByConversation(ids, scopeKey = '') {
    const groups = new Map();
    for (const { id, key, task } of pendingTasks(ids, scopeKey)) {
      if (task.contentRevision === CONTENT_REVISION) continue;
      if (!groups.has(id)) groups.set(id, []);
      groups.get(id).push(key);
    }
    return groups;
  }

  async function saveDetail(item, headers, disk, onWait, signal, oldTaskKeys = [], scope = null) {
    const previous = GM_getValue(CHECKPOINT_PREFIX + item.id, null);
    const r = await apiFetchWithRetry('/backend-api/conversation/' + encodeURIComponent(item.id), headers, onWait, signal);
    if (!r.ok) throw new Error('会话详情 HTTP ' + r.status);
    // 保留原始 JSON 文本，避免 JS 数字精度、重新序列化和正文清洗改变原始记录。
    const rawConversation = await r.text();
    const detail = JSON.parse(rawConversation);
    const queue = new Map();
    const scopeKey = scope?.scopeKey || activeScopeKey;
    const prior = storedProject(disk[item.id], previous, scopeKey);
    const { project, projectId, projectRemoved } = resolveProject(item, detail, prior, scopeKey);
    const parsed = parseConversationFast(item.id, detail, project, queue);
    if (!parsed) throw new Error('会话详情中没有可备份的消息');
    parsed.projectId = projectId;
    if (projectRemoved) parsed.projectRemoved = true;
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
        GM_setValue(key, { ...task, contentRevision: CONTENT_REVISION, writeId, scopeKey: scope?.scopeKey || '' });
      }
      const reply = await serverRequest('POST', '/conversation', {
        ...parsed, rawConversation, expectedWriteRevision: entry?.writeRevision ?? null,
      }, scope);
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
      GM_setValue(CHECKPOINT_PREFIX + item.id, { version, remoteTime: parsed.remoteUpdateTime, project, projectId, scopeKey,
        checkedListTime, writeRevision: reply.writeRevision ?? null, contentRevision: CONTENT_REVISION });
      return reply.unchanged ? 'unchanged' : 'written';
    });
  }

  async function reconcileOldTasks(visibleIds, disk, scope = null) {
    const old = pendingTasks(visibleIds, scope?.scopeKey || '').filter(({ id, task }) =>
      Object.hasOwn(disk, id) && task.contentRevision !== CONTENT_REVISION);
    if (!old.length) return;
    const requested = Object.create(null);
    for (const { id, task } of old) (requested[id] ??= []).push(task.keyId);
    const reply = await serverRequest('POST', '/asset-references', { conversations: requested }, scope);
    for (const { id, key, task } of old) {
      const refs = reply.references?.[id];
      const current = GM_getValue(key, null);
      if (!Array.isArray(refs) || !current || current.contentRevision === CONTENT_REVISION) continue;
      if (refs.includes(task.keyId)) GM_setValue(key, { ...current, contentRevision: CONTENT_REVISION });
      else GM_deleteValue(key);
    }
  }

  async function finishAssets(visibleIds, headers, setStatus, signal, attempted = new Set(), scope = null, allowed = null) {
    const scopeKey = scope?.scopeKey || '';
    const jobs = pendingTasks(visibleIds, scopeKey).filter(({ key, task }) =>
      task.contentRevision === CONTENT_REVISION && !attempted.has(key) && (!allowed || allowed.has(task.keyId)));
    const ready = [];
    const failures = [];
    const failure = (id, task, code, httpStatus) => ({
      conversationId: id, keyId: task.keyId, filename: task.suggestedName, code, httpStatus,
    });
    let renderError = '';
    for (const [i, { id, key, task }] of jobs.entries()) {
      signal?.throwIfAborted();
      attempted.add(key);
      const sizeKey = `asset-limit/${MAX_ASSET_BYTES}/${scopeKey}/${task.keyId}`;
      const needsDownload = !knownAssets.has(task.keyId) && !GM_getValue(sizeKey, false);
      if (setStatus) setStatus('补齐附件 ' + (i + 1) + '/' + jobs.length);
      try {
        if (knownAssets.has(task.keyId)) {
          ready.push({ id, key, task });
        } else if (GM_getValue(sizeKey, false)) {
          failures.push(failure(id, task, 'oversize'));
        } else {
          const onWait = setStatus && ((s) => setStatus('文件接口冷却，' + s + ' 秒后继续'));
          const saved = await downloadQueuedAsset(task, headers, onWait, signal, scope);
          if (!saved) throw assetError('download');
          ready.push({ id, key, task });
        }
      } catch (error) {
        signal?.throwIfAborted();
        if (error.assetCode === 'oversize') GM_setValue(sizeKey, true);
        failures.push(failure(id, task, error.assetCode || 'download', error.httpStatus));
      }
      if (signal && needsDownload && i + 1 < jobs.length) await pause(jitter(), signal);
    }
    if (ready.length) {
      try {
        await serializeDiskUpdate(async () => {
          const ids = [...new Set(ready.map(({ id }) => id))];
          const reply = await serverRequest('POST', '/rerender', { conversationIds: ids }, scope);
          const acknowledged = new Set(reply.completed || []);
          for (const { id, key } of ready) if (acknowledged.has(id)) GM_deleteValue(key);
          if (ids.some((id) => !acknowledged.has(id))) throw new Error('部分会话仍待回填');
        });
      } catch (error) {
        renderError = error.message;
        for (const { id, key, task } of ready) {
          if (GM_getValue(key, null)) failures.push(failure(id, task, 'render'));
        }
      }
    }
    if (failures.length) {
      try {
        await serverRequest('POST', '/asset-failures', { failures }, scope);
      } catch (error) {
        renderError = `失败清单未写入，${error.message}`;
      }
    }
    return { pending: pendingTasks(visibleIds, scopeKey).length, renderError };
  }

  async function collectAllConversationStubs(headers, setStatus, signal, scope = null) {
    const scopeKey = scope?.scopeKey || activeScopeKey;
    const stubs = new Map();
    const issues = [];
    const projects = new Map();
    let complete = true;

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

    function add(item, project = '', projectId = '', archived = null) {
      if (!item?.id) {
        complete = false;
        return;
      }
      const old = stubs.get(item.id);
      const newer = (versionTime(item.update_time) ?? -1) >= (versionTime(old?.update_time) ?? -1);
      const hint = projectHint(item, projects);
      stubs.set(item.id, {
        id: item.id, title: item.title || old?.title || 'Untitled',
        project: project || hint.project || old?.project || '',
        projectId: projectId || hint.projectId || old?.projectId || '',
        regular: archived === false || old?.regular || false,
        archived: Boolean(archived || item.is_archived || old?.archived),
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
        data.items.forEach((item) => add(item, '', '', archived));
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
      let received = 0;
      const seen = new Set();
      do {
        const url = new URL(path, location.origin);
        if (cursor != null) url.searchParams.set('cursor', cursor);
        const data = await page(url.pathname + url.search, label);
        if (!data) break;
        data.items.forEach(collect);
        received += data.items.length;
        const total = data.total == null ? null : Number(data.total);
        if (data.has_more === false && total !== null && received < total) complete = false;
        if (data.has_more === false) break;
        const next = data.cursor;
        if (next == null || next === '') {
          if (data.has_more === true) issues.push(label + '缺少下一页游标');
          if (total !== null ? received < total : data.cursor !== null) complete = false;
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

    await cursorPages('/backend-api/gizmos/snorlax/sidebar?conversations_per_gizmo=0', '项目列表', (item) => {
      const g = item?.gizmo?.gizmo || item?.gizmo;
      const id = projectText(g?.id);
      const name = projectText(g?.display?.name);
      if (id && name) projects.set(id, name);
      else complete = false;
    });
    for (const [id, title] of projects) {
      await cursorPages('/backend-api/gizmos/' + encodeURIComponent(id) + '/conversations', '项目「' + title + '」',
        (item) => add(item, title, id), '0');
    }
    projectNamesByScope.set(scopeKey, projects);
    if (complete && !issues.length && projects.size) {
      // 旧库只有项目名。同名项目无法确认原归属，保留原目录，等待明确的项目 ID。
      const uniqueNames = new Set(), seen = new Set();
      for (const name of projects.values()) {
        if (seen.has(name)) uniqueNames.delete(name);
        else uniqueNames.add(name);
        seen.add(name);
      }
      const checked = { scopeKey, ids: projects, uniqueNames };
      for (const item of stubs.values()) {
        if (item.regular && !item.archived && !item.projectId && !item.project) item.checkedProjects = checked;
      }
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
          <span id="cgpt-sync-title" style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;font-weight:700;color:#38bdf8;letter-spacing:0.6px;">VAULT // QUANTUM SYNC v6.5</span>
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

  async function syncAllToDisk(includeUpdates = false, isAuto = false, fillRaw = false) {
    let headers;
    let scope;
    try {
      headers = await buildApiHeaders();
      scope = await resolveCurrentScope(headers, { triggerSyncOnSwitch: false });
    } catch (error) {
      if (!isAuto) alert('同步异常：' + error.message);
      return;
    }

    if (isSyncing || !tryAcquireLock(scope)) {
      if (!isAuto) alert('当前空间已有同步任务在运行。');
      return;
    }
    isSyncing = true;
    const controller = new AbortController();
    const signal = controller.signal;
    let toast;
    let synced = 0;
    let skipped = 0;
    let bodyFailures = 0;
    let stale = 0;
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
        showHudCapsule('info', 'VAULT // SCAN', `${scope.workspaceLabel} 增量核对中...`, 4000);
      }
    };
    try {
      setStatus(`正在读取 [${scope.shortLabel}] 本机索引…`);
      let disk = await readDiskStatus(scope, fillRaw);
      cachedTotalConvs = Object.keys(disk).length;
      setStatus(`[${scope.shortLabel}] 硬盘已有 ${cachedTotalConvs} 条会话，正在核对云端目录`);
      const { items, issues } = await collectAllConversationStubs(headers, setStatus, signal, scope);
      items.forEach((item) => visibleIds.add(item.id));
      if (legacyPendingFlag && items.length) {
        const migrated = await maybeClaimLegacy(scope, items.slice(0, 30).map((it) => it.id));
        if (migrated) {
          disk = await readDiskStatus(scope, fillRaw);
          cachedTotalConvs = Object.keys(disk).length;
        }
      }
      const missingBeforeReclaim = items.filter((it) => !Object.hasOwn(disk, it.id)).map((it) => it.id);
      if (missingBeforeReclaim.length) {
        const moved = await maybeReclaimFromSiblings(scope, missingBeforeReclaim);
        if (moved > 0) {
          disk = await readDiskStatus(scope, fillRaw);
          cachedTotalConvs = Object.keys(disk).length;
          setStatus(`[${scope.shortLabel}] 已从历史混存拆分 ${moved} 条至本空间，继续核对增量…`);
        }
      }
      await reconcileOldTasks(visibleIds, disk, scope);
      const oldTasks = oldTaskKeysByConversation(visibleIds, scope.scopeKey);
      const changed = items.filter((item) => {
        if (fillRaw) return Object.hasOwn(disk, item.id) && !disk[item.id]?.hasRaw;
        return includeUpdates ? needsBackup(item, disk, scope) : !Object.hasOwn(disk, item.id);
      });
      skipped = items.length - changed.length;
      const pendingBefore = pendingTasks(visibleIds, scope.scopeKey).filter(({ task }) => task.contentRevision === CONTENT_REVISION).length;

      // 自动增量模式下：如果云端没有任何新增/变更，也没有待补附件，仅用科幻微胶囊轻闪提示，不留弹窗！
      if (isAuto && changed.length === 0 && pendingBefore === 0 && !issues.length) {
        showHudCapsule('saved', 'VAULT // IN SYNC', `${scope.workspaceLabel} 已同步 · ${cachedTotalConvs} 篇`, 2600);
        return;
      }

      const attempted = new Set();
      const resumed = await finishAssets(visibleIds, headers, (m) => setStatus(m, true), signal, attempted, scope);
      for (const [i, item] of changed.entries()) {
        signal.throwIfAborted();
        setStatus(`[${scope.workspaceLabel}] 已跳过 ${skipped} 条；待同步 ${changed.length} 条，正在写入第 ${i + 1} 条\n${item.title.slice(0, 30)}`, true);
        try {
          const result = await saveDetail(item, headers, disk, (s) => setStatus('接口冷却，' + s + ' 秒后继续', true), signal, oldTasks.get(item.id), scope);
          if (result === 'written') synced++;
          else if (result === 'stale') stale++;
          else skipped++;
        } catch (error) {
          signal.throwIfAborted();
          bodyFailures++;
          console.warn('[ChatGPT落盘备份] 会话写入失败', item.id, error);
        }
        if (i + 1 < changed.length) await pause(jitter(), signal);
      }
      const completed = await finishAssets(visibleIds, headers, (m) => setStatus(m, true), signal, attempted, scope);
      const pending = completed.pending;
      const renderError = completed.renderError || resumed.renderError;
      signal.throwIfAborted();
      const incomplete = issues.length || bodyFailures || stale || pending || renderError;
      if (!items.length && !issues.length) {
        if (!isAuto) show().done(`扫描完成，[${scope.shortLabel}] 没有历史对话。`);
        return;
      }
      const rows = [
        incomplete ? `[${scope.shortLabel}] 同步未全部完成。` : `✅ [${scope.shortLabel}] ${fillRaw ? '分支补录' : '增量同步'}完成。`,
        '新增/更新 ' + synced + (fillRaw ? ' 条，跳过 ' : ' 条，已对齐 ') + skipped + ' 条' + (bodyFailures ? '，失败 ' + bodyFailures + ' 条' : '') + '。',
      ];
      if (stale) rows.push('有 ' + stale + ' 条因本地版本较新或并发写入而未更新。');
      if (pending) rows.push('待补附件 ' + pending + ' 项，详情见空间目录下的「附件校验报告.md」。');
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
      return JSON.stringify([activeScopeKey, id, document.title, nodes.map((n) => {
        const text = n.innerText || '';
        return [n.getAttribute('data-message-id'), n.getAttribute('data-message-author-role'),
          text.length, text.slice(-120)];
      })]);
    }
    // 页面结构变化时回退到正文，排除脚本自己的提示和进度面板，避免复核使自身失效。
    const main = document.querySelector('main');
    const body = document.body;
    const txt = main?.innerText ?? (body?.childNodes?.length
      ? Array.from(body.childNodes)
        .filter(n => n.id !== 'cgpt-hud-capsule' && n.id !== 'cgpt-sync-toast'
          && n.nodeName !== 'SCRIPT' && n.nodeName !== 'STYLE')
        .map(n => n.innerText ?? (n.nodeType === 3 ? n.textContent : '')).join('\n')
      : body?.innerText || '');
    return JSON.stringify([activeScopeKey, id, document.title, txt.length, txt.slice(-200)]);
  }

  function isCurrentSaveTarget(target) {
    return target.scopeKey === activeScopeKey && target.id === getConversationId()
      && target.signature === buildPageSignature(target.id);
  }

  function cancelSaveCheck() {
    if (saveCheck?.timer != null) clearTimeout(saveCheck.timer);
    saveCheck = null;
  }

  function queueSaveCheck(check, attachmentStatus) {
    check.retries++;
    showHudCapsule('info', 'VAULT // VERIFYING',
      `正在复核正文（${check.retries}/2）${attachmentStatus ? ' · ' + attachmentStatus : ''}`, 4000);
    check.timer = setTimeout(() => {
      // 已进入事件队列的旧回调即使来不及取消，也不能触发其他对话的保存。
      if (saveCheck !== check) return;
      check.timer = null;
      if (!isCurrentSaveTarget(check)) {
        cancelSaveCheck();
        return;
      }
      return saveCurrentConversationToDisk(false, check);
    }, 4000);
  }

  async function saveCurrentConversationToDisk(force = false, retry = null) {
    if (isSyncing || savingCurrent) {
      if (force) alert('另一个保存任务正在运行，请在结束后再试。');
      else if (isSyncing) saveAfterSync = true;
      else scheduleSave(2000);
      return;
    }
    const id = getConversationId();
    if (saveCheck && (force || !isCurrentSaveTarget(saveCheck))) cancelSaveCheck();
    if (retry && retry !== saveCheck) return;
    // DOM 变化和定时巡检可能同时触发。等待中的同一轮复核由自己的计时器推进。
    if (saveCheck?.timer != null) return;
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

    savingCurrent = true;
    let check;
    try {
      const headers = await buildApiHeaders();
      const scope = await resolveCurrentScope(headers, { triggerSyncOnSwitch: false });
      if (id !== getConversationId() || scope.scopeKey !== activeScopeKey) return;
      const signature = buildPageSignature(id);
      if (saveCheck && saveCheck.signature !== signature) cancelSaveCheck();
      if (retry && retry !== saveCheck) return;
      if (!force && signature === lastSavedSig) return;
      saveCheck ??= { id, scopeKey: scope.scopeKey, signature, retries: 0, timer: null, attempted: new Set() };
      check = saveCheck;
      const stillCurrent = () => saveCheck === check && isCurrentSaveTarget(check);

      let disk = await readDiskStatus(scope);
      if (legacyPendingFlag) {
        const migrated = await maybeClaimLegacy(scope, [id]);
        if (migrated) disk = await readDiskStatus(scope);
      }
      if (!Object.hasOwn(disk, id)) {
        const moved = await maybeReclaimFromSiblings(scope, [id]);
        if (moved > 0) disk = await readDiskStatus(scope);
      }
      if (!stillCurrent()) return;
      cachedTotalConvs = Object.keys(disk).length;
      const entry = disk[id];
      const oldKeys = oldTaskKeysByConversation(new Set([id]), scope.scopeKey).get(id);
      if (!force) {
        showHudCapsule('info', 'VAULT // SYNCING', `${scope.workspaceLabel} 实时落盘...`, 3500);
      }
      const result = await saveDetail({ id }, headers, disk, undefined, undefined, oldKeys, scope);
      if (!stillCurrent()) return;
      if (result === 'stale') {
        if (force) alert('硬盘上已有较新或同时写入的备份，已保留该版本。');
        return;
      }
      const { pending, renderError } = await finishAssets(new Set([id]), headers, undefined, undefined, check.attempted, scope);
      if (!stillCurrent()) return;
      const attachmentStatus = pending ? `${pending} 项附件待核对` : renderError ? '附件回填待核对' : '';
      // 接口可能还没返回新回复。既不能因旧附件待补而提前锁定正文，也不能提前报告成功。
      if (result === 'unchanged' && !force && check.retries < 2) {
        queueSaveCheck(check, attachmentStatus);
        return;
      }

      lastSavedSig = signature;
      if (attachmentStatus) {
        showHudCapsule('warn', 'VAULT // PARTIAL', `正文已保存 · ${attachmentStatus}`, 4800);
        if (force) {
          alert(`正文已写入 [${scope.shortLabel}]。${attachmentStatus}。\n${renderError || '请查看空间目录下的「附件校验报告.md」。'}`);
        }
        return;
      }
      if (result === 'unchanged') {
        showHudCapsule('saved', 'VAULT // IN SYNC', `${scope.workspaceLabel} 已对齐 · ${cachedTotalConvs} 篇`, 1800);
        if (force) alert(`当前对话已在 [${scope.shortLabel}] 备份中，内容相同。`);
        return;
      }
      if (result === 'written') {
        const latestInfo = await serverRequest('GET', '/health', null, scope).catch(() => null);
        if (!stillCurrent()) return;
        const totalNow = latestInfo?.conversations ?? (entry == null ? (cachedTotalConvs || 0) + 1 : cachedTotalConvs);
        cachedTotalConvs = totalNow;
        const shortTitle = (document.title || '当前对话').replace(/\s*[-|]\s*ChatGPT\s*$/i, '').trim().slice(0, 14);
        showHudCapsule('saved', 'VAULT // SAVED', `[${scope.workspaceLabel}] 《${shortTitle || '新对话'}》· ${totalNow} 篇`, 2800);
      }
      if (force) alert(`✅ 当前对话及附件已写入 [${scope.shortLabel}] 本地备份。`);
    } catch (error) {
      if (force) alert('保存失败：' + error.message);
      else console.warn('[ChatGPT落盘备份] 自动保存失败', error);
    } finally {
      if (check && saveCheck === check && check.timer === null) cancelSaveCheck();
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
      const headers = await buildApiHeaders();
      const scope = await resolveCurrentScope(headers, { triggerSyncOnSwitch: false });
      let disk = await readDiskStatus(scope);
      cachedTotalConvs = Object.keys(disk).length;
      const r = await pageFetch('/backend-api/conversations?offset=0&limit=8&order=updated', {
        credentials: 'include',
        cache: 'no-store',
        headers,
      });
      if (!r.ok) return;
      const data = await r.json();
      const items = Array.isArray(data?.items) ? data.items : [];
      if (legacyPendingFlag && items.length) {
        const migrated = await maybeClaimLegacy(scope, items.map((it) => it?.id).filter(Boolean));
        if (migrated) {
          disk = await readDiskStatus(scope);
          cachedTotalConvs = Object.keys(disk).length;
        }
      }
      const missingRecent = items.filter((it) => it?.id && !Object.hasOwn(disk, it.id)).map((it) => it.id);
      if (missingRecent.length) {
        const moved = await maybeReclaimFromSiblings(scope, missingRecent);
        if (moved > 0) {
          disk = await readDiskStatus(scope);
          cachedTotalConvs = Object.keys(disk).length;
        }
      }
      const toSync = items.filter((it) => it?.id && (!Object.hasOwn(disk, it.id) || needsBackup(it, disk, scope)));
      if (!toSync.length) return;

      showHudCapsule('info', 'VAULT // SYNCING', `[${scope.workspaceLabel}] 发现 ${toSync.length} 条新变动...`, 5000);
      let wroteCount = 0;
      let pendingCount = 0;
      let latestTitle = '';
      for (const item of toSync.slice(0, 4)) {
        const oldKeys = oldTaskKeysByConversation(new Set([item.id]), scope.scopeKey).get(item.id);
        const res = await saveDetail(item, headers, disk, undefined, undefined, oldKeys, scope);
        if (res === 'written') {
          wroteCount++;
          latestTitle = (item.title || '新对话').slice(0, 14);
        }
        const result = await finishAssets(new Set([item.id]), headers, undefined, undefined, new Set(), scope);
        pendingCount += result.pending || (result.renderError ? 1 : 0);
      }
      if (pendingCount) {
        showHudCapsule('warn', 'VAULT // PARTIAL', `正文已保存 · ${pendingCount} 项附件待核对`, 4800);
      } else if (wroteCount > 0) {
        const info = await serverRequest('GET', '/health', null, scope).catch(() => null);
        cachedTotalConvs = info?.conversations ?? cachedTotalConvs;
        showHudCapsule(
          'saved',
          'VAULT // SAVED',
          wroteCount === 1
            ? `[${scope.workspaceLabel}] 《${latestTitle}》· ${cachedTotalConvs} 篇`
            : `[${scope.workspaceLabel}] 实时同步 ${wroteCount} 条 · ${cachedTotalConvs} 篇`,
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
      const headers = await buildApiHeaders().catch(() => null);
      const scope = await resolveCurrentScope(headers, { triggerSyncOnSwitch: false });
      const info = await serverRequest('GET', '/health', null, scope);
      legacyPendingFlag = Boolean(info.legacyPending);
      cachedTotalConvs = info.conversations;
      showHudCapsule('info', 'VAULT // ONLINE', `${scope.shortLabel} · ${info.conversations} 篇`, 3000);

      // 定时自动增量同步（每个账号/空间独立计时，切入新空间或满 45 分钟自动静默核对）
      const autoKey = getAutoSyncKey(scope);
      const lastAutoTs = Number(localStorage.getItem(autoKey) || '0');
      if (Date.now() - lastAutoTs >= AUTO_SYNC_INTERVAL_MS) {
        localStorage.setItem(autoKey, String(Date.now()));
        setTimeout(() => syncAllToDisk(true, true), 3500);
      }
    } catch {
      showHudCapsule('warn', 'VAULT // OFFLINE', '本机备份服务未启动', 4500);
    }
  }

  let lastObservedAccountCookie = '';

  function checkCookieOrRouteChange() {
    const curCookie = getCookie('_account');
    if (curCookie !== lastObservedAccountCookie) {
      cancelSaveCheck();
      lastSavedSig = '';
      lastObservedAccountCookie = curCookie;
      cookieWorkspaceChangeTs = Date.now();
      capturedWorkspaceId = curCookie || 'personal';
      scheduleScopeSwitchCheck(250);
    }
    if (location.href !== lastObservedHref) {
      lastObservedHref = location.href;
      cancelSaveCheck();
      lastSavedSig = '';
      scheduleScopeSwitchCheck(400);
    }
  }

  function initWatcher() {
    if (!document.body) {
      setTimeout(initWatcher, 500);
      return;
    }
    lastObservedHref = location.href;
    lastObservedAccountCookie = getCookie('_account');

    // 1. 页面变化监听（过滤掉我们自己的 HUD 胶囊节点，避免自我触发重置定时器）
    const observer = new MutationObserver((records) => {
      const onlySelf = records.every((r) => {
        const el = r.target?.nodeType === 1 ? r.target : r.target?.parentElement;
        return el?.closest?.('#cgpt-hud-capsule, #cgpt-sync-toast, #cgpt-scifi-hud-style');
      });
      if (onlySelf) return;

      checkCookieOrRouteChange();
      scheduleSave(2200);
      scheduleRecentRadar(5500);
    });
    observer.observe(document.body, { childList: true, characterData: true, subtree: true });

    // 2. 8 秒单会话巡检 + 25 秒活跃期最近 8 条增量雷达（实时感知空间切换与新回复）
    setInterval(() => {
      checkCookieOrRouteChange();
      saveCurrentConversationToDisk(false);
    }, 8000);

    setInterval(quickSyncRecentConversations, 25000);

    // 3. 页面启动科幻 HUD 在线提示 + 首次立刻跑一次最近 8 条快速核对（秒补漏网会话并自动认领旧库）+ 45 分钟全库深度核对
    setTimeout(announceStartupAndAutoSync, 1000);
    setTimeout(quickSyncRecentConversations, 2800);
    scheduleSave(2000);
  }

  initWatcher();

  function verificationSummary(result) {
    return `已核验 ${result.verified} 个文件，含 ${result.baselined} 个首次建立本机基准的旧文件。\n` +
      `异常 ${result.issues} 项，无法读取的会话 ${result.unreadable} 个。\n报告位置\n${result.report}`;
  }

  async function verifyWorkspaceAssets() {
    const headers = await buildApiHeaders();
    const scope = await resolveCurrentScope(headers, { triggerSyncOnSwitch: false });
    if (isSyncing || radarRunning || savingCurrent || !tryAcquireLock(scope)) {
      alert('另一个同步任务正在运行，请稍后重试。');
      return;
    }
    isSyncing = true;
    const controller = new AbortController();
    const signal = controller.signal;
    const progress = createProgressToast(() => controller.abort());
    const update = text => progress.update(text);
    try {
      update(`[${scope.shortLabel}] 正在校验本地文件的 SHA-256…`);
      const result = await serverRequest('POST', '/verify-assets', {}, scope);
      signal.throwIfAborted();
      const repair = Object.entries(result.repairKeys);
      const summary = verificationSummary(result);
      if (!repair.length) {
        alert(summary);
        return;
      }
      if (!confirm(summary + `\n\n是否尝试修复 ${repair.length} 条会话的附件？必要时会重新获取这些会话与附件。超限文件将跳过。`)) return;
      await readDiskStatus(scope);
      for (const [i, [id, keys]] of repair.entries()) {
        signal.throwIfAborted();
        if (scope.scopeKey !== activeScopeKey) throw new Error('工作空间已切换，已停止修复。');
        update(`修复附件 ${i + 1}/${repair.length}`);
        const ids = new Set([id]);
        const queued = new Set(pendingTasks(ids, scope.scopeKey)
          .filter(({ task }) => task.contentRevision === CONTENT_REVISION).map(({ task }) => task.keyId));
        const needed = keys.filter(key => !knownAssets.has(key) && !queued.has(key));
        if (needed.length) {
          // Repair only files referenced by the archived version. Never replace the transcript.
          const response = await apiFetchWithRetry('/backend-api/conversation/' + encodeURIComponent(id), headers, undefined, signal);
          if (response.ok) {
            const queue = new Map();
            parseConversationFast(id, await response.json(), '', queue);
            for (const key of needed) {
              const task = queue.get(key);
              if (task) GM_setValue(TASK_PREFIX + id + '/' + key, {
                ...task, scopeKey: scope.scopeKey, contentRevision: CONTENT_REVISION,
              });
            }
          }
        }
        await finishAssets(ids, headers, update, signal, new Set(), scope, new Set(keys));
        await serverRequest('POST', '/rerender', { conversationIds: [id] }, scope);
        if (i + 1 < repair.length) await pause(jitter(), signal);
      }
      update('正在重新核验修复结果…');
      alert(verificationSummary(await serverRequest('POST', '/verify-assets', {}, scope)));
    } finally {
      progress.done(signal.aborted ? '已停止。' : '校验任务结束。', 1800);
      isSyncing = false;
      releaseLock();
      if (saveAfterSync) {
        saveAfterSync = false;
        scheduleSave(2000);
      }
    }
  }

  // ==================== 篡改猴菜单 ====================

  GM_registerMenuCommand('🔎 校验当前空间附件并查看失败清单', () =>
    verifyWorkspaceAssets().catch(error => {
      if (error.name !== 'AbortError') alert('附件校验未完成：' + error.message);
    })
  );

  GM_registerMenuCommand('🛡️ 继续备份：只补当前空间缺少的会话', () => syncAllToDisk(false, false));

  GM_registerMenuCommand('🔄 同步当前空间新增及已更新的会话', () => syncAllToDisk(true, false));

  GM_registerMenuCommand('🌿 补录当前空间旧备份的原始 JSON 和分支', () => syncAllToDisk(false, false, true));

  GM_registerMenuCommand('💾 立即保存当前对话到当前空间', () => saveCurrentConversationToDisk(true));

  GM_registerMenuCommand('📊 查看当前账号/空间与全库备份状态', async () => {
    try {
      const headers = await buildApiHeaders().catch(() => null);
      const scope = await resolveCurrentScope(headers, { triggerSyncOnSwitch: false });
      const info = await serverRequest('GET', '/health', null, scope);
      alert(
        `✅ 本机备份服务运行正常！(脚本 v6.6.2 / 服务 v${info.version || '?'})\n\n` +
        `👤 当前账号：${scope.accountLabel}\n` +
        `🏢 当前空间：${scope.workspaceLabel}\n` +
        `📁 当前空间目录：\n${info.backupDir}\n\n` +
        `💬 当前空间对话：${info.conversations} 个\n` +
        `🖼️ 当前空间附件：${info.assets} 个\n` +
        `🌐 本地总库：共 ${info.totalSpaces || 0} 个空间 / ${info.totalConversations || info.conversations} 个对话` +
        (info.legacyPending ? '\n\nℹ️ 检测到尚未归位的旧版备份，切换到原账号/空间后会自动迁移。' : '')
      );
    } catch (e) {
      alert(`❌ ${e.message}`);
    }
  });

  GM_registerMenuCommand('📦 打包下载当前空间备份 (ZIP)', async () => {
    const headers = await buildApiHeaders().catch(() => null);
    const scope = await resolveCurrentScope(headers, { triggerSyncOnSwitch: false }).catch(() => activeScope);
    window.open(SERVER + appendScopeQuery('/export-zip', scope), '_blank');
  });

  GM_registerMenuCommand('📦 打包下载全部账号与空间总库 (ZIP)', () => {
    window.open(SERVER + '/export-zip?all=1', '_blank');
  });
})();
