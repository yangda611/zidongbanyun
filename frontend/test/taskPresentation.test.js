import assert from 'node:assert/strict';
import { test } from 'node:test';
import { formatRetryCount, getPollNowToast } from '../src/taskPresentation.js';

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
