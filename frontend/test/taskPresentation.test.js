import assert from 'node:assert/strict';
import { test } from 'node:test';
import { formatApiErrorDetail } from '../src/api.js';
import {
  computeStageFills,
  formatRetryCount,
  getPollNowToast,
  shouldApplyTaskUpdate,
} from '../src/taskPresentation.js';

test('poll-now warns and shows the failure count alongside successful work', () => {
  assert.deepEqual(getPollNowToast({ new_enqueued: 3, baselines_set: 2, errors: 1 }), {
    message: '检测完成：新增入队 3 条，新建基线 2 个，失败 1 个（请查看实时日志）',
    type: 'warn',
  });
});

test('poll-now warns when errors occur and nothing is enqueued or baselined', () => {
  assert.deepEqual(getPollNowToast({ errors: 2 }), {
    message: '检测完成：新增入队 0 条，新建基线 0 个，失败 2 个（请查看实时日志）',
    type: 'warn',
  });
});

test('poll-now reports success when no failures are reported', () => {
  assert.deepEqual(getPollNowToast({ new_enqueued: 3, errors: 0 }), {
    message: '检测完成：新增入队 3 条，新建基线 0 个',
    type: 'success',
  });
});

test('queue history omits retry counts when retries are disabled or unused', () => {
  assert.equal(formatRetryCount({ retry_count: 1, max_retries: 0 }), '');
  assert.equal(formatRetryCount({ retry_count: 0, max_retries: 0 }), '');
  assert.equal(formatRetryCount({ retry_count: 0, max_retries: 2 }), '');
  assert.equal(formatRetryCount({ retry_count: 1, max_retries: 2 }), ' · 重试 1/2');
});

test('computeStageFills tracks download, dedup, upload, and failed stages accurately', () => {
  assert.deepEqual(computeStageFills('pending', 0), { downloading: 0, deduping: 0, uploading: 0 });
  assert.deepEqual(computeStageFills('downloading', 80), { downloading: 80, deduping: 0, uploading: 0 });
  assert.deepEqual(computeStageFills('deduping', 45), { downloading: 100, deduping: 45, uploading: 0 });
  assert.deepEqual(computeStageFills('uploading', 20), { downloading: 100, deduping: 100, uploading: 20 });
  assert.deepEqual(computeStageFills('published', 100), { downloading: 100, deduping: 100, uploading: 100 });
  assert.deepEqual(computeStageFills('failed', 65, 'uploading'), { downloading: 100, deduping: 100, uploading: 65 });
  assert.deepEqual(computeStageFills('failed', 65, ''), { downloading: 0, deduping: 0, uploading: 0 });
});

test('shouldApplyTaskUpdate drops stale out-of-order WS updates', () => {
  const newer = { id: 1, status: 'downloading', progress: 30, updated_at: '2026-12-06T12:00:05+00:00' };
  const older = { id: 1, status: 'pending', progress: 0, updated_at: '2026-12-06T12:00:04+00:00' };
  const sameSecPrio = {
    id: 1,
    status: 'pending',
    progress: 0,
    stage_message: '已插队优先执行',
    updated_at: '2026-12-06T12:00:05+00:00',
  };
  assert.equal(shouldApplyTaskUpdate(newer, older), false);
  assert.equal(shouldApplyTaskUpdate(newer, sameSecPrio), false);
  assert.equal(shouldApplyTaskUpdate(older, newer), true);
});

test('formatApiErrorDetail formats FastAPI 422 validation arrays cleanly', () => {
  const msg = formatApiErrorDetail(
    { detail: [{ loc: ['body', 'concurrency'], msg: 'Input should be >= 1' }] },
    'HTTP 422'
  );
  assert.equal(msg, 'concurrency: Input should be >= 1');
});
