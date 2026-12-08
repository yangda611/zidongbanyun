import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  api,
  createEventsSocket,
  getAuthToken,
  openExternalUrl,
  setAuthToken,
  setUnauthorizedHandler,
} from '../src/api.js';
import { clampDedupField, normalizeDedupOptionsDraft } from '../src/dedupOptions.js';
import {
  bufferSecUidJobSnapshot,
  claimSecUidBufferedSnapshot,
  createLogStore,
  createTaskProgressBus,
} from '../src/liveStores.js';
import {
  formatCancelledPendingToast,
  formatImportConfigToast,
  formatProxyTestResult,
  normalizeFetchCount,
  sanitizeBitBrowserPort,
  shouldApplySecUidJobUpdate,
} from '../src/taskPresentation.js';

function createMemoryStorage() {
  const map = new Map();
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => map.set(k, String(v)),
    removeItem: (k) => map.delete(k),
  };
}

test('createLogStore isolates log updates, caps at 1501 entries, and keeps monotonic ids', () => {
  const store = createLogStore(1501);
  let notifications = 0;
  const unsub = store.subscribe(() => {
    notifications += 1;
  });

  const initial = Array.from({ length: 1501 }, (_, i) => ({
    id: i + 1,
    timestamp: '2026-12-08 10:00:00',
    level: 'INFO',
    message: `msg-${i + 1}`,
  }));
  store.init(initial);
  assert.equal(store.getSnapshot().length, 1501);
  assert.equal(store.getSnapshot()[0].id, 1);
  assert.equal(store.getSnapshot()[1500].id, 1501);

  store.append({
    id: 1502,
    timestamp: '2026-12-08 10:00:01',
    level: 'SUCCESS',
    message: 'msg-1502',
  });
  const snap = store.getSnapshot();
  assert.equal(snap.length, 1501);
  assert.equal(snap[0].id, 2);
  assert.equal(snap[1500].id, 1502);

  store.clear();
  assert.equal(store.getSnapshot().length, 0);
  assert.equal(notifications, 3);

  unsub();
  store.append({ id: 1503, message: 'after-unsub' });
  assert.equal(notifications, 3);
});

test('createTaskProgressBus delivers every burst task_progress event without single-slot loss', () => {
  const bus = createTaskProgressBus();
  const seenA = [];
  const seenB = [];
  const unsubA = bus.subscribe((task) => seenA.push(`${task.id}:${task.status}:${task.progress}`));
  const unsubB = bus.subscribe((task) => seenB.push(task.id));

  const burst = [
    { id: 101, status: 'downloading', progress: 25 },
    { id: 102, status: 'uploading', progress: 80 },
    { id: 101, status: 'published', progress: 100 },
    { id: 103, status: 'failed', progress: 40 },
  ];
  burst.forEach((item) => bus.emit(item));

  assert.deepEqual(seenA, [
    '101:downloading:25',
    '102:uploading:80',
    '101:published:100',
    '103:failed:40',
  ]);
  assert.deepEqual(seenB, [101, 102, 101, 103]);

  unsubA();
  bus.emit({ id: 104, status: 'pending', progress: 0 });
  assert.equal(seenA.length, 4);
  assert.deepEqual(seenB, [101, 102, 101, 103, 104]);
  unsubB();
});

test('api 401 unauthorized handler clears token on protected endpoints, blob fetch, and WS auth failures, but skips pairSession', async (t) => {
  const origSessionStorage = globalThis.sessionStorage;
  const origWindow = globalThis.window;
  const origWebSocket = globalThis.WebSocket;
  globalThis.sessionStorage = createMemoryStorage();
  setAuthToken('stale-token');

  let unauthorizedCalls = 0;
  setUnauthorizedHandler(() => {
    unauthorizedCalls += 1;
  });

  t.after(() => {
    setUnauthorizedHandler(null);
    setAuthToken('');
    globalThis.sessionStorage = origSessionStorage;
    globalThis.window = origWindow;
    globalThis.WebSocket = origWebSocket;
  });

  // 1. pairSession 401 must NOT trigger global unauthorized handler
  t.mock.method(globalThis, 'fetch', async (path) => {
    if (path === '/api/auth/pair') {
      return Response.json({ detail: '配对码无效或已过期' }, { status: 401 });
    }
    return Response.json({ detail: '未授权访问' }, { status: 401 });
  });

  await assert.rejects(() => api.pairSession('bad-code'), (err) => err.status === 401);
  assert.equal(unauthorizedCalls, 0);
  assert.equal(getAuthToken(), 'stale-token');

  // 2. Normal request 401 clears token and triggers unauthorized handler
  await assert.rejects(() => api.getSettings(), (err) => err.status === 401);
  assert.equal(unauthorizedCalls, 1);
  assert.equal(getAuthToken(), '');

  // 3. fetchBlobUrl 401 triggers unauthorized handler
  setAuthToken('another-stale');
  await assert.rejects(() => api.fetchBlobUrl('/api/tasks/screenshots/a.png'), (err) => err.status === 401);
  assert.equal(unauthorizedCalls, 2);
  assert.equal(getAuthToken(), '');

  // 4. createEventsSocket ticket 401 stops reconnect and triggers unauthorized handler
  globalThis.window = { location: { protocol: 'http:', host: '127.0.0.1:8765' } };
  setAuthToken('ws-stale');
  const closeWs = createEventsSocket(() => {});
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(unauthorizedCalls, 3);
  assert.equal(getAuthToken(), '');
  closeWs();

  // 5. WebSocket close code 1008 triggers unauthorized handler without reconnect
  t.mock.method(globalThis, 'fetch', async (path) => {
    if (path === '/api/auth/ws-ticket') {
      return Response.json({ ticket: 't-1', expires_in: 30 });
    }
    return Response.json({});
  });
  let createdSocket = null;
  class FakeWebSocket {
    constructor(url) {
      this.url = url;
      createdSocket = this;
    }
    close() {}
  }
  globalThis.WebSocket = FakeWebSocket;
  setAuthToken('ws-token-1008');
  const closeWs2 = createEventsSocket(() => {});
  await new Promise((r) => setTimeout(r, 15));
  assert.ok(createdSocket);
  assert.ok(createdSocket.url.includes('ticket=t-1'));
  createdSocket.onclose({ code: 1008 });
  assert.equal(unauthorizedCalls, 4);
  assert.equal(getAuthToken(), '');
  closeWs2();
});

test('openExternalUrl uses backend openUrl when ok=true and falls back to window.open on ok=false or error', async (t) => {
  const origWindow = globalThis.window;
  const openedArgs = [];
  globalThis.window = {
    open: (...args) => openedArgs.push(args),
  };
  t.after(() => {
    globalThis.window = origWindow;
  });

  // Case 1: backend returns ok: true -> no window.open fallback
  t.mock.method(globalThis, 'fetch', async () => Response.json({ ok: true, url: 'https://example.com/1' }));
  const r1 = await openExternalUrl('https://example.com/1');
  assert.deepEqual(r1, { ok: true, fallback: false });
  assert.equal(openedArgs.length, 0);

  // Case 2: backend returns ok: false -> fallback to window.open(..., '_blank', 'noopener,noreferrer')
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ ok: false, url: 'https://example.com/2', message: 'no browser' })
  );
  const r2 = await openExternalUrl('https://example.com/2');
  assert.deepEqual(r2, { ok: true, fallback: true });
  assert.deepEqual(openedArgs[0], ['https://example.com/2', '_blank', 'noopener,noreferrer']);

  // Case 3: backend throws -> fallback to window.open
  t.mock.method(globalThis, 'fetch', async () => {
    throw new Error('network down');
  });
  const r3 = await openExternalUrl('https://example.com/3');
  assert.deepEqual(r3, { ok: true, fallback: true });
  assert.deepEqual(openedArgs[1], ['https://example.com/3', '_blank', 'noopener,noreferrer']);
});

test('dedupOptions clamps empty strings, out-of-range inputs, and normalizes drafts before save', () => {
  assert.equal(clampDedupField('transitions.interval', ''), 5.0);
  assert.equal(clampDedupField('transitions.interval', '1'), 2);
  assert.equal(clampDedupField('transitions.interval', '99'), 15);
  assert.equal(clampDedupField('transitions.duration', ''), 0.12);
  assert.equal(clampDedupField('transitions.duration', '0.01'), 0.08);
  assert.equal(clampDedupField('transitions.duration', '0.99'), 0.28);
  assert.equal(clampDedupField('pip.opacity', ''), 2);
  assert.equal(clampDedupField('pip.opacity', '9'), 5);
  assert.equal(clampDedupField('sweep.interval', 'abc'), 4.0);
  assert.equal(clampDedupField('sweep.intensity', '5'), 10);
  assert.equal(clampDedupField('watermark.opacity', '100'), 60);
  assert.equal(clampDedupField('watermark.size', '8'), 16);

  const normalized = normalizeDedupOptionsDraft({
    pip: { enabled: true, opacity: '', preset: 'ocean_sunset' },
    transitions: { enabled: true, interval: '0', duration: '0.5' },
    watermark: { enabled: true, text: 'hello', opacity: '2', size: '' },
    sweep: { enabled: false, interval: '11', intensity: '99' },
  });
  assert.deepEqual(normalized.pip, { enabled: true, opacity: 2, preset: 'ocean_sunset' });
  assert.deepEqual(normalized.transitions, { enabled: true, interval: 2, duration: 0.28 });
  assert.deepEqual(normalized.watermark, {
    enabled: true,
    text: 'hello',
    opacity: 5,
    size: 28,
    direction: 'tl_br',
  });
  assert.deepEqual(normalized.sweep, { enabled: false, interval: 10, intensity: 80 });
});

test('sanitizeBitBrowserPort and normalizeFetchCount clamp and fall back safely', () => {
  assert.equal(sanitizeBitBrowserPort(54345), 54345);
  assert.equal(sanitizeBitBrowserPort('8080'), 8080);
  assert.equal(sanitizeBitBrowserPort('1'), 1);
  assert.equal(sanitizeBitBrowserPort('65535'), 65535);
  assert.equal(sanitizeBitBrowserPort(''), 54345);
  assert.equal(sanitizeBitBrowserPort(null), 54345);
  assert.equal(sanitizeBitBrowserPort('0'), 54345);
  assert.equal(sanitizeBitBrowserPort('-5'), 54345);
  assert.equal(sanitizeBitBrowserPort('65536'), 54345);
  assert.equal(sanitizeBitBrowserPort('not-a-port'), 54345);

  assert.equal(normalizeFetchCount(''), 50);
  assert.equal(normalizeFetchCount('0'), 50);
  assert.equal(normalizeFetchCount('-10'), 50);
  assert.equal(normalizeFetchCount('abc'), 50);
  assert.equal(normalizeFetchCount('25'), 25);
  assert.equal(normalizeFetchCount('1'), 1);
  assert.equal(normalizeFetchCount('999'), 500);
});

test('formatProxyTestResult formats all 8 backend categories and never marks non-ok as connected', () => {
  const categories = [
    { category: 'ok', ok: true, status_code: 200, expectedTone: 'ok', expectedToast: 'success' },
    { category: 'network_error', ok: false, status_code: null, expectedTone: 'error', expectedToast: 'error' },
    { category: 'proxy_authentication', ok: false, status_code: 407, expectedTone: 'error', expectedToast: 'error' },
    { category: 'risk_control', ok: false, status_code: 403, expectedTone: 'warn', expectedToast: 'warn' },
    { category: 'rate_limited', ok: false, status_code: 429, expectedTone: 'warn', expectedToast: 'warn' },
    { category: 'http_error', ok: false, status_code: 502, expectedTone: 'error', expectedToast: 'error' },
    { category: 'configuration_error', ok: false, status_code: null, expectedTone: 'error', expectedToast: 'error' },
    { category: 'mixed', ok: false, status_code: 403, expectedTone: 'warn', expectedToast: 'warn' },
  ];

  for (const item of categories) {
    const res = formatProxyTestResult({
      ok: item.ok,
      proxy_url: 'socks5://***@127.0.0.1:10808',
      category: item.category,
      status_code: item.status_code,
      message: `msg-${item.category}`,
      checks: {
        tiktok: { ok: item.ok, category: item.category, status_code: item.status_code, latency_ms: 120 },
      },
    });
    assert.equal(res.ok, item.ok);
    assert.equal(res.category, item.category);
    assert.equal(res.tone, item.expectedTone);
    assert.equal(res.toastType, item.expectedToast);
    assert.ok(res.categoryLabel.length > 0);
    assert.ok(res.toastMessage.includes(res.categoryLabel));
    if (!item.ok && item.status_code) {
      assert.ok(res.toastMessage.includes(`HTTP ${item.status_code}`));
    }
    assert.equal(res.checks.length, 1);
  }

  // Guard mismatched ok=true with non-ok category
  const mismatched = formatProxyTestResult({
    ok: true,
    category: 'risk_control',
    status_code: 403,
    message: 'blocked',
  });
  assert.equal(mismatched.ok, false);
  assert.equal(mismatched.tone, 'warn');
});

test('formatCancelledPendingToast and formatImportConfigToast surface cancelled_pending > 0', () => {
  const disabledToast = formatCancelledPendingToast('已停用窗口「01」', { cancelled_pending: 3 }, 'warn');
  assert.equal(disabledToast.type, 'warn');
  assert.equal(disabledToast.cancelledPending, 3);
  assert.ok(disabledToast.message.includes('已自动取消 3 条未提交待发任务'));

  const deletedToast = formatCancelledPendingToast('已移除窗口配置', { deleted: true, cancelled_pending: 0 }, 'warn');
  assert.equal(deletedToast.message, '已移除窗口配置');

  const importSummaryToast = formatImportConfigToast({
    summary: { imported_profiles: 2, cancelled_pending: 4 },
    ignored_security_fields: [],
  });
  assert.equal(importSummaryToast.type, 'warn');
  assert.equal(importSummaryToast.cancelledPending, 4);
  assert.ok(importSummaryToast.message.includes('已自动取消 4 条未提交待发任务'));

  const importTopLevelToast = formatImportConfigToast({
    summary: { imported_profiles: 1 },
    cancelled_pending: 2,
    ignored_security_fields: ['proxy_url'],
  });
  assert.equal(importTopLevelToast.type, 'warn');
  assert.ok(importTopLevelToast.message.includes('已自动取消 2 条未提交待发任务'));
  assert.ok(importTopLevelToast.message.includes('proxy_url'));
});

test('SecUid WS snapshot buffer reconciles fast terminal WS event arriving before createSecUidJob HTTP resolves', () => {
  const buffer = new Map();
  const wsTerminal = {
    job_id: 'job-fast-1',
    seq: 3,
    status: 'completed',
    total: 1,
    completed: 1,
    items: [{ raw_input: '@a', status: 'success', sec_uid: 'MS4w' }],
  };

  // WS arrives before activeJobIdRef is set
  const buffered = bufferSecUidJobSnapshot(buffer, wsTerminal, shouldApplySecUidJobUpdate);
  assert.equal(buffered, true);

  // HTTP POST /secuid/jobs returns an earlier snapshot with status='running'
  const httpCreated = {
    job_id: 'job-fast-1',
    seq: 1,
    status: 'running',
    total: 1,
    completed: 0,
    items: [{ raw_input: '@a', status: 'pending' }],
  };
  const merged = claimSecUidBufferedSnapshot(buffer, httpCreated, shouldApplySecUidJobUpdate);
  assert.equal(merged.status, 'completed');
  assert.equal(merged.seq, 3);
  assert.equal(buffer.size, 0);
});
