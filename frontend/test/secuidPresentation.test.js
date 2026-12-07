import assert from 'node:assert/strict';
import { test } from 'node:test';
import { api } from '../src/api.js';
import {
  maskProxyDisplay,
  resolveSecUidProxyMode,
  shouldApplySecUidJobUpdate,
  summarizeSecUidJob,
} from '../src/taskPresentation.js';

test('api.createSecUidJob posts JSON payload including null proxy_url when blank', async (t) => {
  const created = {
    job_id: 'job_001',
    seq: 1,
    status: 'running',
    total: 2,
    completed: 0,
    items: [
      { raw_input: '@a', username: 'a', status: 'pending' },
      { raw_input: 'b', username: 'b', status: 'pending' },
    ],
  };

  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.equal(path, '/api/tiktok/secuid/jobs');
    assert.equal(options.method, 'POST');
    assert.equal(options.headers['Content-Type'], 'application/json');
    assert.deepEqual(JSON.parse(options.body), {
      inputs: ['@a', 'b'],
      proxy_url: null,
      concurrency: 5,
    });
    return Response.json(created);
  });

  const res = await api.createSecUidJob({ inputs: ['@a', 'b'], proxy_url: null, concurrency: 5 });
  assert.deepEqual(res, created);
});

test('api.createSecUidJob propagates HTTP 400 error with status and formatted detail', async (t) => {
  t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ detail: '代理端口无效，必须为 1-65535 之间的整数' }, { status: 400 })
  );

  await assert.rejects(
    () => api.createSecUidJob({ inputs: ['@a'], proxy_url: 'http://127.0.0.1:99999', concurrency: 5 }),
    (err) => err instanceof Error && err.status === 400 && err.message.includes('代理端口无效')
  );
});

test('api.getSecUidJob and api.cancelSecUidJob encode jobId and preserve err.status on 404', async (t) => {
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    calls.push({ path, method: options?.method || 'GET' });
    if (path.endsWith('/cancel') && path.includes('ok_job')) {
      return Response.json({ job_id: 'ok_job', seq: 4, status: 'cancelled' });
    }
    if (path.includes('ok_job')) {
      return Response.json({ job_id: 'ok_job', seq: 2, status: 'running' });
    }
    return Response.json({ detail: '解析任务不存在' }, { status: 404 });
  });

  const snap = await api.getSecUidJob('ok_job');
  assert.equal(snap.status, 'running');

  const cancelled = await api.cancelSecUidJob('ok_job');
  assert.equal(cancelled.status, 'cancelled');

  await assert.rejects(
    () => api.getSecUidJob('missing/id'),
    (err) => err instanceof Error && err.status === 404 && err.message === '解析任务不存在'
  );
  await assert.rejects(
    () => api.cancelSecUidJob('missing/id'),
    (err) => err instanceof Error && err.status === 404 && err.message === '解析任务不存在'
  );

  assert.deepEqual(calls, [
    { path: '/api/tiktok/secuid/jobs/ok_job', method: 'GET' },
    { path: '/api/tiktok/secuid/jobs/ok_job/cancel', method: 'POST' },
    { path: '/api/tiktok/secuid/jobs/missing%2Fid', method: 'GET' },
    { path: '/api/tiktok/secuid/jobs/missing%2Fid/cancel', method: 'POST' },
  ]);
});

test('maskProxyDisplay hides user:pass@ credentials across schemes and formats', () => {
  assert.equal(maskProxyDisplay(''), '');
  assert.equal(maskProxyDisplay('   '), '');
  assert.equal(maskProxyDisplay(null), '');
  assert.equal(maskProxyDisplay('http://127.0.0.1:7897'), 'http://127.0.0.1:7897');
  assert.equal(maskProxyDisplay('http://user:secret@127.0.0.1:8888'), 'http://***@127.0.0.1:8888');
  assert.equal(
    maskProxyDisplay('socks5://alice:p@ss:word@127.0.0.1:10808'),
    'socks5://***@127.0.0.1:10808'
  );
  assert.equal(maskProxyDisplay('user:secret@127.0.0.1:8888'), '***@127.0.0.1:8888');
  assert.equal(
    maskProxyDisplay('http://user:secret@127.0.0.1:8888/proxy?x=1'),
    'http://***@127.0.0.1:8888/proxy?x=1'
  );
});

test('resolveSecUidProxyMode handles override, global fallback, direct mode, and credential masking', () => {
  assert.deepEqual(resolveSecUidProxyMode('', ''), {
    mode: 'direct',
    display: '直连',
    isDirect: true,
  });
  assert.deepEqual(resolveSecUidProxyMode('   ', null), {
    mode: 'direct',
    display: '直连',
    isDirect: true,
  });
  assert.deepEqual(resolveSecUidProxyMode('   ', 'http://u:secret@127.0.0.1:7897'), {
    mode: 'global',
    display: 'http://***@127.0.0.1:7897',
    isDirect: false,
  });
  assert.deepEqual(
    resolveSecUidProxyMode('socks5://tmp:pw@127.0.0.1:10808', 'http://127.0.0.1:7897'),
    {
      mode: 'override',
      display: 'socks5://***@127.0.0.1:10808',
      isDirect: false,
    }
  );
});

test('summarizeSecUidJob aggregates item statuses and fallback counts accurately', () => {
  assert.deepEqual(summarizeSecUidJob(null), {
    total: 0,
    completed: 0,
    successCount: 0,
    failedCount: 0,
    cancelledCount: 0,
    pendingCount: 0,
    percent: 0,
    isRunning: false,
  });

  assert.deepEqual(
    summarizeSecUidJob({
      status: 'running',
      items: [
        { status: 'success' },
        { status: 'failed' },
        { status: 'cancelled' },
        { status: 'running' },
        { status: 'pending' },
      ],
    }),
    {
      total: 5,
      completed: 3,
      successCount: 1,
      failedCount: 1,
      cancelledCount: 1,
      pendingCount: 2,
      percent: 60,
      isRunning: true,
    }
  );

  assert.deepEqual(
    summarizeSecUidJob({
      status: 'completed',
      total: 4,
      success_count: 3,
      failed_count: 1,
      cancelled_count: 0,
      completed: 4,
    }),
    {
      total: 4,
      completed: 4,
      successCount: 3,
      failedCount: 1,
      cancelledCount: 0,
      pendingCount: 0,
      percent: 100,
      isRunning: false,
    }
  );
});

test('shouldApplySecUidJobUpdate enforces job_id guard, monotonic seq, and terminal precedence', () => {
  const initial = { job_id: 'j1', seq: 1, status: 'running', completed: 0 };
  const mid = { job_id: 'j1', seq: 3, status: 'running', completed: 2 };
  const stale = { job_id: 'j1', seq: 2, status: 'running', completed: 1 };
  const otherJob = { job_id: 'j2', seq: 99, status: 'completed', completed: 5 };
  const completed = { job_id: 'j1', seq: 5, status: 'completed', completed: 5 };
  const cancelled = { job_id: 'j1', seq: 4, status: 'cancelled', completed: 5 };
  const lateRunningHigherSeq = { job_id: 'j1', seq: 99, status: 'running', completed: 4 };

  assert.equal(shouldApplySecUidJobUpdate(null, null), false);
  assert.equal(shouldApplySecUidJobUpdate(null, {}), false);
  assert.equal(shouldApplySecUidJobUpdate(null, initial), true);

  // job_id guard
  assert.equal(shouldApplySecUidJobUpdate(initial, otherJob), false);

  // seq ordering
  assert.equal(shouldApplySecUidJobUpdate(initial, mid), true);
  assert.equal(shouldApplySecUidJobUpdate(mid, stale), false);
  assert.equal(shouldApplySecUidJobUpdate(mid, { ...mid }), false);
  assert.equal(shouldApplySecUidJobUpdate(mid, { ...mid, status: 'completed' }), true);

  // terminal precedence (never revert completed/cancelled back to running)
  assert.equal(shouldApplySecUidJobUpdate(completed, lateRunningHigherSeq), false);
  assert.equal(shouldApplySecUidJobUpdate(cancelled, lateRunningHigherSeq), false);

  // fallback when seq is absent
  assert.equal(
    shouldApplySecUidJobUpdate(
      { job_id: 'j3', status: 'running', completed: 2 },
      { job_id: 'j3', status: 'running', completed: 1 }
    ),
    false
  );
  assert.equal(
    shouldApplySecUidJobUpdate(
      { job_id: 'j3', status: 'running', completed: 2 },
      { job_id: 'j3', status: 'running', completed: 3 }
    ),
    true
  );
});
