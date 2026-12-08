import assert from 'node:assert/strict';
import { test } from 'node:test';
import { api } from '../src/api.js';
import {
  formatBatchUpdateToast,
  formatFailedStageLabel,
  formatFetchHistoryToast,
  formatImportConfigToast,
  getSchedulerLoopErrors,
  isValidLocalDateKey,
  maskProxyDisplay,
  reconcileUiPrefs,
  reportUiReadyWithRetry,
  shouldRunDailyUpdateCheck,
  summarizePreflightEnv,
} from '../src/taskPresentation.js';
import { shouldAutoOpenTutorial } from '../src/tutorialTour.js';

test('api.getUiPrefs, updateUiPrefs, and reportUiReady use exact endpoints and preserve HTTP status', async (t) => {
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    calls.push({
      path,
      method: options?.method || 'GET',
      body: options?.body ? JSON.parse(options.body) : null,
    });
    if (path === '/api/settings/ui-prefs' && (options?.method || 'GET') === 'GET') {
      return Response.json({
        ui_prefs: {
          theme: 'dark',
          tutorial_completed: true,
          last_update_check_date: '2026-12-08',
        },
      });
    }
    if (path === '/api/settings/ui-prefs' && options?.method === 'PUT') {
      return Response.json({
        ui_prefs: {
          theme: 'light',
          tutorial_completed: true,
          last_update_check_date: '2026-12-08',
        },
      });
    }
    if (path === '/api/health/ui-ready') {
      return Response.json({ detail: '数据库正在恢复，请重试' }, { status: 503 });
    }
    return Response.json({ detail: 'not found' }, { status: 404 });
  });

  const got = await api.getUiPrefs();
  assert.equal(got.ui_prefs.tutorial_completed, true);

  const put = await api.updateUiPrefs({ theme: 'light' });
  assert.equal(put.ui_prefs.theme, 'light');

  await assert.rejects(
    () => api.reportUiReady('1.0.9'),
    (err) => err instanceof Error && err.status === 503 && err.message.includes('数据库正在恢复')
  );

  assert.deepEqual(calls, [
    { path: '/api/settings/ui-prefs', method: 'GET', body: null },
    { path: '/api/settings/ui-prefs', method: 'PUT', body: { theme: 'light' } },
    { path: '/api/health/ui-ready', method: 'POST', body: { version: '1.0.9' } },
  ]);
});

test('maskProxyDisplay masks passwords containing @ and scheme-less proxy strings for ProfilesView', () => {
  assert.equal(
    maskProxyDisplay('socks5://alice:p@ss@word@127.0.0.1:10808'),
    'socks5://***@127.0.0.1:10808'
  );
  assert.equal(maskProxyDisplay('user:p@ss@127.0.0.1:7897'), '***@127.0.0.1:7897');
  assert.equal(maskProxyDisplay('   '), '');
});

test('isValidLocalDateKey validates strict YYYY-MM-DD calendar dates', () => {
  assert.equal(isValidLocalDateKey('2026-12-08'), true);
  assert.equal(isValidLocalDateKey(' 2026-02-28 '), true);
  assert.equal(isValidLocalDateKey('2026-02-30'), false);
  assert.equal(isValidLocalDateKey('2026-13-01'), false);
  assert.equal(isValidLocalDateKey('2026/12/08'), false);
  assert.equal(isValidLocalDateKey(null), false);
});

test('reconcileUiPrefs migrates valid non-default localStorage values when server is at defaults', () => {
  const res = reconcileUiPrefs(
    { theme: 'dark', tutorial_completed: false, last_update_check_date: null },
    { theme: 'light', tutorialCompleted: true, lastUpdateCheckDate: '2026-12-08' }
  );
  assert.deepEqual(res.prefs, {
    theme: 'light',
    tutorial_completed: true,
    last_update_check_date: '2026-12-08',
  });
  assert.deepEqual(res.migrationPatch, {
    theme: 'light',
    tutorial_completed: true,
    last_update_check_date: '2026-12-08',
  });
  assert.equal(res.hasMigration, true);
});

test('reconcileUiPrefs prefers persisted server values and ignores invalid localStorage data', () => {
  const serverWins = reconcileUiPrefs(
    { theme: 'light', tutorial_completed: true, last_update_check_date: '2026-12-08' },
    { theme: 'dark', tutorialCompleted: false, lastUpdateCheckDate: '' }
  );
  assert.deepEqual(serverWins.prefs, {
    theme: 'light',
    tutorial_completed: true,
    last_update_check_date: '2026-12-08',
  });
  assert.deepEqual(serverWins.migrationPatch, {});
  assert.equal(serverWins.hasMigration, false);

  const invalidLocal = reconcileUiPrefs(
    { theme: 'dark', tutorial_completed: false, last_update_check_date: null },
    { theme: 'neon', tutorialCompleted: 'yes', lastUpdateCheckDate: '2026-02-30' }
  );
  assert.deepEqual(invalidLocal.prefs, {
    theme: 'dark',
    tutorial_completed: false,
    last_update_check_date: null,
  });
  assert.deepEqual(invalidLocal.migrationPatch, {});
  assert.equal(invalidLocal.hasMigration, false);

  // Reconciled server preferences prevent duplicate tutorial / update-check popups after cache clear
  assert.equal(
    shouldAutoOpenTutorial({
      seenFlag: serverWins.prefs.tutorial_completed ? '1' : '',
      tutorialCompleted: serverWins.prefs.tutorial_completed,
      authReady: true,
      uiPrefsReady: true,
      hasSettings: true,
    }),
    false
  );
  assert.equal(
    shouldRunDailyUpdateCheck(serverWins.prefs.last_update_check_date, '2026-12-08', true),
    false
  );
});

test('reportUiReadyWithRetry retries on 503 with bounded backoff and stays silent on non-503 errors', async () => {
  // 1. Retries 503 and succeeds on 3rd attempt
  let attempts503 = 0;
  const sleeps = [];
  const resOk = await reportUiReadyWithRetry(
    '1.0.9',
    async (ver) => {
      attempts503 += 1;
      assert.equal(ver, '1.0.9');
      if (attempts503 < 3) {
        const err = new Error('数据库正在恢复，请重试');
        err.status = 503;
        throw err;
      }
      return { ok: true, version: ver };
    },
    {
      retryDelays: [500, 1000, 1500, 2000],
      sleepFn: async (ms) => {
        sleeps.push(ms);
      },
    }
  );
  assert.deepEqual(resOk, { ok: true, version: '1.0.9', attempts: 3 });
  assert.deepEqual(sleeps, [500, 1000]);

  // 2. Non-503 (409) stops immediately without retrying
  let attempts409 = 0;
  const res409 = await reportUiReadyWithRetry(
    '1.0.9',
    async () => {
      attempts409 += 1;
      const err = new Error('版本不匹配');
      err.status = 409;
      throw err;
    },
    { sleepFn: async () => assert.fail('should not sleep on 409') }
  );
  assert.deepEqual(res409, { ok: false, status: 409, attempts: 1 });
  assert.equal(attempts409, 1);

  // 3. Persistent 503 exhausts bounded retries cleanly without throwing
  let attemptsExhaust = 0;
  const resExhaust = await reportUiReadyWithRetry(
    '1.0.9',
    async () => {
      attemptsExhaust += 1;
      const err = new Error('busy');
      err.status = 503;
      throw err;
    },
    { retryDelays: [10, 20], sleepFn: async () => {} }
  );
  assert.deepEqual(resExhaust, { ok: false, status: 503, attempts: 3 });
  assert.equal(attemptsExhaust, 3);

  // 4. Cancellation aborts further retries
  let cancelled = false;
  let cancelAttempts = 0;
  const resCancelled = await reportUiReadyWithRetry(
    '1.0.9',
    async () => {
      cancelAttempts += 1;
      const err = new Error('busy');
      err.status = 503;
      throw err;
    },
    {
      retryDelays: [10, 20],
      sleepFn: async () => {
        cancelled = true;
      },
      isCancelled: () => cancelled,
    }
  );
  assert.deepEqual(resCancelled, { ok: false, cancelled: true });
  assert.equal(cancelAttempts, 1);

  // 5. Blank version is skipped
  const skipped = await reportUiReadyWithRetry('', async () => assert.fail('should not call'));
  assert.deepEqual(skipped, { ok: false, skipped: true });
});

test('summarizePreflightEnv aligns new fields, falls back to legacy shape, and keeps Settings entry on !bitbrowser.ok', () => {
  // Partial tools + BitBrowser disconnected -> MUST show Settings action AND FFmpeg install
  const missingBoth = summarizePreflightEnv({
    bitbrowser: { ok: false },
    ffmpeg: { ok: false, ffmpeg_found: true, ffprobe_found: false, nvenc_available: false },
    ffmpeg_ok: true,
    ffprobe_ok: false,
    original_upload_ok: false,
    dedup_ok: false,
    impact: {
      original_upload: '原片上传需要 ffprobe 校验源视频',
      dedup: '启用去重需要 FFmpeg 处理及 ffprobe 校验',
      install_ffmpeg_url: '/api/settings/install-ffmpeg',
      message: '缺少媒体工具。请在系统设置中一键安装 FFmpeg，或配置包含两个工具的目录。',
    },
  });
  assert.equal(missingBoth.envOk, false);
  assert.equal(missingBoth.ffmpegOk, true);
  assert.equal(missingBoth.ffprobeOk, false);
  assert.equal(missingBoth.originalUploadOk, false);
  assert.equal(missingBoth.dedupOk, false);
  assert.equal(missingBoth.showSettingsAction, true);
  assert.equal(missingBoth.showFfmpegInstall, true);
  assert.equal(missingBoth.isExternalInstallUrl, false);
  assert.ok(missingBoth.detail.includes('未连接比特浏览器'));
  assert.ok(missingBoth.detail.includes('缺少 ffprobe'));

  // External install URL detection
  const externalUrl = summarizePreflightEnv({
    bitbrowser: { ok: true },
    ffmpeg_ok: false,
    ffprobe_ok: false,
    original_upload_ok: false,
    dedup_ok: false,
    impact: { install_ffmpeg_url: 'https://ffmpeg.org/download.html' },
  });
  assert.equal(externalUrl.isExternalInstallUrl, true);
  assert.equal(externalUrl.showFfmpegInstall, true);

  // Legacy response fallback
  const legacy = summarizePreflightEnv({
    bitbrowser: { ok: true },
    ffmpeg: { ok: true, nvenc_available: true },
  });
  assert.equal(legacy.envOk, true);
  assert.equal(legacy.ffmpegOk, true);
  assert.equal(legacy.ffprobeOk, true);
  assert.equal(legacy.originalUploadOk, true);
  assert.equal(legacy.dedupOk, true);
  assert.equal(legacy.showSettingsAction, false);
  assert.equal(legacy.showFfmpegInstall, false);
  assert.ok(legacy.detail.includes('NVENC'));
});

test('formatImportConfigToast, formatBatchUpdateToast, and formatFetchHistoryToast format backend feedback clearly', () => {
  const impWarn = formatImportConfigToast({
    summary: { imported_profiles: 2, ignored_security_fields: ['ffmpeg_path'] },
    ignored_security_fields: ['ffmpeg_path', 'llm.api_key'],
  });
  assert.equal(impWarn.type, 'warn');
  assert.ok(impWarn.message.includes('ffmpeg_path'));
  assert.ok(impWarn.message.includes('llm.api_key'));
  assert.deepEqual(impWarn.ignoredFields, ['ffmpeg_path', 'llm.api_key']);

  const impOk = formatImportConfigToast({ summary: { imported_profiles: 1 }, ignored_security_fields: [] });
  assert.equal(impOk.type, 'success');

  const batchMsg = formatBatchUpdateToast({
    updated: 1,
    cancelled_pending: 1,
    skipped_active: 2,
    skipped_submitted: 1,
    skipped_published: 0,
    message: '已更新 1 条并取消 1 个待执行任务。2 条涉及活跃或待核实任务，其中已提交 1 条。',
  });
  assert.equal(batchMsg.type, 'warn');
  assert.ok(batchMsg.message.includes('取消 1 个待执行任务'));
  assert.ok(batchMsg.message.includes('已提交 1 条'));

  const batchFallback = formatBatchUpdateToast({ updated: 3, cancelled_pending: 2 });
  assert.equal(batchFallback.type, 'success');
  assert.ok(batchFallback.message.includes('3'));
  assert.ok(batchFallback.message.includes('取消 2 个待执行任务'));

  const histPartial = formatFetchHistoryToast({
    fetched_raw: 100,
    inserted: 20,
    updated: 80,
    filtered_out: 0,
    errors: [],
    partial_sources: [{ sec_uid: 'MS4wLjABAAAA_1234', reason: '达到 32 页分页上限' }],
  });
  assert.equal(histPartial.type, 'warn');
  assert.ok(histPartial.message.includes('1 位博主达到分页预算仅部分拉取'));
  assert.ok(histPartial.message.includes('达到 32 页分页上限'));
  assert.equal(histPartial.partialSources.length, 1);
});

test('getSchedulerLoopErrors and formatFailedStageLabel handle scheduler loops and failed_stage', () => {
  const errors = getSchedulerLoopErrors({
    running: false,
    loops: {
      realtime_monitor: { alive: true, last_error: null },
      backlog_scheduler: { alive: false, last_error: 'RuntimeError: db locked' },
      worker_dispatcher: { alive: true, last_error: '' },
    },
  });
  assert.deepEqual(errors, [
    {
      key: 'backlog_scheduler',
      label: '存量调度循环',
      alive: false,
      lastError: 'RuntimeError: db locked',
    },
  ]);

  assert.deepEqual(
    getSchedulerLoopErrors({
      running: true,
      loops: { backlog_scheduler: { alive: false, last_error: 'stale' } },
    }),
    []
  );

  assert.equal(formatFailedStageLabel('local_source'), '本地源文件');
  assert.equal(formatFailedStageLabel('downloading'), '下载阶段');
  assert.equal(formatFailedStageLabel('deduping'), '去重阶段');
  assert.equal(formatFailedStageLabel('uploading'), '上传阶段');
  assert.equal(formatFailedStageLabel(''), '');
});
