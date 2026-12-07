import assert from 'node:assert/strict';
import { test } from 'node:test';
import { api } from '../src/api.js';
import {
  DAILY_UPDATE_CHECK_STORAGE_KEY,
  getLocalDateKey,
  shouldRunDailyUpdateCheck,
} from '../src/taskPresentation.js';

test('getLocalDateKey formats local calendar date as YYYY-MM-DD and guards invalid dates', () => {
  const sample = new Date(2026, 0, 5, 9, 8, 7); // 2026-01-05 local
  assert.equal(getLocalDateKey(sample), '2026-01-05');
  assert.equal(getLocalDateKey(new Date(2026, 11, 29, 23, 59, 59)), '2026-12-29');
  assert.equal(getLocalDateKey('not-a-date'), '');
  assert.equal(typeof DAILY_UPDATE_CHECK_STORAGE_KEY, 'string');
  assert.ok(DAILY_UPDATE_CHECK_STORAGE_KEY.length > 0);
});

test('shouldRunDailyUpdateCheck triggers only on first launch of the local day when enabled', () => {
  assert.equal(shouldRunDailyUpdateCheck('', '2026-12-07', true), true);
  assert.equal(shouldRunDailyUpdateCheck(null, '2026-12-07', true), true);
  assert.equal(shouldRunDailyUpdateCheck('2026-12-06', '2026-12-07', true), true);
  assert.equal(shouldRunDailyUpdateCheck('2026-12-07', '2026-12-07', true), false);
  assert.equal(shouldRunDailyUpdateCheck(' 2026-12-07 ', '2026-12-07', true), false);
  assert.equal(shouldRunDailyUpdateCheck('', '2026-12-07', false), false);
  assert.equal(shouldRunDailyUpdateCheck('', '', true), false);
});

test('api.prepareVideoMedia posts to /api/tiktok/videos/:id/prepare-media', async (t) => {
  const expected = {
    ok: true,
    video_id: 42,
    cached: true,
    stream_url: '/api/tiktok/videos/42/media',
    download_url: '/api/tiktok/videos/42/media?download=1',
  };
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.equal(path, '/api/tiktok/videos/42/prepare-media');
    assert.equal(options.method, 'POST');
    return Response.json(expected);
  });

  const res = await api.prepareVideoMedia(42);
  assert.deepEqual(res, expected);
});
