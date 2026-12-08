export function getPollNowToast(result) {
  const { new_enqueued, baselines_set, errors = 0 } = result || {};
  const message = `检测完成：新增入队 ${new_enqueued || 0} 条，新建基线 ${baselines_set || 0} 个`;
  if (errors > 0) {
    return { message: `${message}，失败 ${errors} 个（请查看实时日志）`, type: 'warn' };
  }
  return { message, type: 'success' };
}

export function formatRetryCount({ retry_count, max_retries }) {
  return retry_count > 0 && max_retries > 0 ? ` · 重试 ${retry_count}/${max_retries}` : '';
}

const STAGE_ORDER = { downloading: 0, deduping: 1, uploading: 2 };
const STATUS_RANK = {
  pending: 0,
  downloading: 1,
  deduping: 2,
  uploading: 3,
  failed: 4,
  cancelled: 4,
  published: 5,
};

export function computeStageFills(status, progress, failedStage = '') {
  const pct = Math.max(0, Math.min(100, Math.round(Number(progress || 0))));
  if (status === 'published') {
    return { downloading: 100, deduping: 100, uploading: 100 };
  }
  if (status === 'pending' || status === 'cancelled') {
    return { downloading: 0, deduping: 0, uploading: 0 };
  }
  if (status === 'failed') {
    const fIdx = STAGE_ORDER[failedStage];
    if (fIdx === undefined) {
      return { downloading: 0, deduping: 0, uploading: 0 };
    }
    return {
      downloading: fIdx > 0 ? 100 : pct,
      deduping: fIdx > 1 ? 100 : fIdx === 1 ? pct : 0,
      uploading: fIdx === 2 ? pct : 0,
    };
  }
  const activeIdx = STAGE_ORDER[status];
  if (activeIdx === undefined) {
    return { downloading: 0, deduping: 0, uploading: 0 };
  }
  return {
    downloading: activeIdx > 0 ? 100 : pct,
    deduping: activeIdx > 1 ? 100 : activeIdx === 1 ? pct : 0,
    uploading: activeIdx === 2 ? pct : 0,
  };
}

export function shouldApplyTaskUpdate(existing, incoming) {
  if (!existing) return true;
  if (!incoming) return false;
  const prevTs = existing.updated_at ? Date.parse(existing.updated_at) : NaN;
  const nextTs = incoming.updated_at ? Date.parse(incoming.updated_at) : NaN;
  if (!Number.isNaN(prevTs) && !Number.isNaN(nextTs)) {
    if (nextTs < prevTs) return false;
    if (nextTs > prevTs) return true;
  }
  // Same-second timestamp tie-breaker: never let an older pending event revert an active/terminal status
  const prevRank = STATUS_RANK[existing.status] ?? 0;
  const nextRank = STATUS_RANK[incoming.status] ?? 0;
  if (nextRank < prevRank && incoming.status === 'pending' && incoming.stage_message === '已插队优先执行') {
    return false;
  }
  if (nextRank === prevRank && Number(incoming.progress || 0) < Number(existing.progress || 0)) {
    return false;
  }
  return true;
}

const SECUID_TERMINAL_JOB_STATUSES = new Set(['completed', 'cancelled']);

export function maskProxyDisplay(url) {
  if (typeof url !== 'string') return '';
  const trimmed = url.trim();
  if (!trimmed) return '';
  const schemeMatch = trimmed.match(/^([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)(.*)$/);
  const prefix = schemeMatch ? schemeMatch[1] : '';
  const rest = schemeMatch ? schemeMatch[2] : trimmed;
  const delimIdx = rest.search(/[/?#]/);
  const authority = delimIdx === -1 ? rest : rest.slice(0, delimIdx);
  const suffix = delimIdx === -1 ? '' : rest.slice(delimIdx);
  const atIdx = authority.lastIndexOf('@');
  if (atIdx !== -1) {
    return `${prefix}***@${authority.slice(atIdx + 1)}${suffix}`;
  }
  return trimmed;
}

export function resolveSecUidProxyMode(proxyOverride, globalProxyUrl) {
  const overrideText = typeof proxyOverride === 'string' ? proxyOverride.trim() : '';
  if (overrideText) {
    return {
      mode: 'override',
      display: maskProxyDisplay(overrideText),
      isDirect: false,
    };
  }
  const globalText = typeof globalProxyUrl === 'string' ? globalProxyUrl.trim() : '';
  if (globalText) {
    return {
      mode: 'global',
      display: maskProxyDisplay(globalText),
      isDirect: false,
    };
  }
  return {
    mode: 'direct',
    display: '直连',
    isDirect: true,
  };
}

export function summarizeSecUidJob(job) {
  if (!job || typeof job !== 'object') {
    return {
      total: 0,
      completed: 0,
      successCount: 0,
      failedCount: 0,
      cancelledCount: 0,
      pendingCount: 0,
      percent: 0,
      isRunning: false,
    };
  }

  const items = Array.isArray(job.items) ? job.items : null;
  const total = items ? items.length : Math.max(0, Number(job.total || 0));

  let successCount = 0;
  let failedCount = 0;
  let cancelledCount = 0;
  let pendingCount = 0;

  if (items) {
    for (const item of items) {
      const status = item?.status;
      if (status === 'success') successCount += 1;
      else if (status === 'failed') failedCount += 1;
      else if (status === 'cancelled') cancelledCount += 1;
      else pendingCount += 1;
    }
  } else {
    successCount = Math.max(0, Number(job.success_count || 0));
    failedCount = Math.max(0, Number(job.failed_count || 0));
    cancelledCount = Math.max(0, Number(job.cancelled_count || 0));
    const summedDone = successCount + failedCount + cancelledCount;
    const rawCompleted = Number(job.completed);
    const done = Number.isFinite(rawCompleted) ? Math.max(rawCompleted, summedDone) : summedDone;
    pendingCount = Math.max(0, total - done);
  }

  const doneFromCounts = successCount + failedCount + cancelledCount;
  const rawCompleted = Number(job.completed);
  const completed = items
    ? doneFromCounts
    : Math.min(total, Number.isFinite(rawCompleted) ? Math.max(doneFromCounts, rawCompleted) : doneFromCounts);
  const percent = total > 0 ? Math.max(0, Math.min(100, Math.round((completed / total) * 100))) : 0;
  const isRunning = job.status === 'running';

  return {
    total,
    completed,
    successCount,
    failedCount,
    cancelledCount,
    pendingCount,
    percent,
    isRunning,
  };
}

export function shouldApplySecUidJobUpdate(currentJob, incomingJob) {
  if (!incomingJob || typeof incomingJob !== 'object' || !incomingJob.job_id) {
    return false;
  }
  if (!currentJob) {
    return true;
  }
  if (currentJob.job_id && currentJob.job_id !== incomingJob.job_id) {
    return false;
  }

  const currentTerminal = SECUID_TERMINAL_JOB_STATUSES.has(currentJob.status);
  const incomingTerminal = SECUID_TERMINAL_JOB_STATUSES.has(incomingJob.status);

  if (currentTerminal && !incomingTerminal) {
    return false;
  }

  const hasCurrentSeq = currentJob.seq !== null && currentJob.seq !== undefined && Number.isFinite(Number(currentJob.seq));
  const hasIncomingSeq = incomingJob.seq !== null && incomingJob.seq !== undefined && Number.isFinite(Number(incomingJob.seq));

  if (hasCurrentSeq && hasIncomingSeq) {
    const currSeq = Number(currentJob.seq);
    const nextSeq = Number(incomingJob.seq);
    if (nextSeq < currSeq) return false;
    if (nextSeq > currSeq) return true;
    if (!currentTerminal && incomingTerminal) return true;
    return false;
  }

  if (!currentTerminal && incomingTerminal) {
    return true;
  }

  const currDone =
    currentJob.completed !== null && currentJob.completed !== undefined && Number.isFinite(Number(currentJob.completed))
      ? Number(currentJob.completed)
      : summarizeSecUidJob(currentJob).completed;
  const nextDone =
    incomingJob.completed !== null && incomingJob.completed !== undefined && Number.isFinite(Number(incomingJob.completed))
      ? Number(incomingJob.completed)
      : summarizeSecUidJob(incomingJob).completed;

  if (nextDone < currDone) return false;
  if (nextDone > currDone) return true;

  if (!currentTerminal && !incomingTerminal) {
    return true;
  }
  return false;
}

export function formatCollectorProfileOption(profile) {
  if (!profile || typeof profile !== 'object') return '';
  const bid = String(profile.browser_id || '').trim();
  const name = String(profile.name || '').trim() || bid || '未命名窗口';
  const shortId = bid.length > 8 ? bid.slice(0, 8) : bid;
  const proxyRaw = String(profile.proxy_info || '').trim();
  const proxyLabel = proxyRaw ? maskProxyDisplay(proxyRaw) : '';
  const parts = [name];
  if (shortId && name !== bid) {
    parts.push(`#${shortId}`);
  }
  if (proxyLabel) {
    parts.push(proxyLabel);
  }
  return parts.join(' · ');
}

export function formatTikTokAccessProbe(result) {
  if (!result || typeof result !== 'object') return null;
  const ok = Boolean(result.ok);
  const category = String(result.category || (ok ? 'ok' : 'unknown'));
  const modeUsed = String(result.mode_used || 'auto');
  const hasLatency =
    result.latency_ms !== null && result.latency_ms !== undefined && result.latency_ms !== '';
  const latencyMs = hasLatency ? Number(result.latency_ms) : NaN;
  const latencyLabel = Number.isFinite(latencyMs) && latencyMs >= 0 ? `${Math.round(latencyMs)}ms` : '';
  const bid = String(result.browser_id || '').trim();
  const profileName = String(result.profile_name || '').trim();
  const shortId = bid.length > 8 ? bid.slice(0, 8) : bid;
  let channelLabel = '直连';
  if (modeUsed === 'bitbrowser') {
    channelLabel = profileName
      ? `比特浏览器 · ${profileName}`
      : shortId
      ? `比特浏览器 · ${shortId}`
      : '比特浏览器';
  } else if (modeUsed === 'proxy') {
    const disp = String(result.proxy_display || '').trim();
    channelLabel = disp ? `代理 · ${maskProxyDisplay(disp)}` : '代理';
  }

  const msLen = Number(result.ms_token_len || 0);
  const msTokenLabel =
    modeUsed === 'bitbrowser'
      ? msLen > 0
        ? `msToken ${msLen}位${result.ms_token_ok ? ' (OK)' : ' (偏短)'}`
        : 'msToken 未检出'
      : '';

  const tone = ok
    ? result.mode_used === 'bitbrowser' && result.ms_token_ok === false
      ? 'warn'
      : 'ok'
    : category === 'risk_control'
    ? 'warn'
    : 'error';

  const statusLabel = ok
    ? '可免登录采集'
    : category === 'risk_control'
    ? '触发风控/验证'
    : category === 'network_error'
    ? '网络/连接异常'
    : category === 'business_error'
    ? '测试账号异常'
    : '检测未通过';

  return {
    ok,
    tone,
    category,
    statusLabel,
    channelLabel,
    msTokenLabel,
    latencyLabel,
    message: String(result.message || ''),
    advice: String(result.advice || ''),
  };
}

export const DAILY_UPDATE_CHECK_STORAGE_KEY = 't2y_last_daily_update_check';

export function getLocalDateKey(date = new Date()) {
  const d = date instanceof Date ? date : new Date(date);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

export function shouldRunDailyUpdateCheck(lastCheckedDate, todayKey, autoCheckEnabled = true) {
  if (!autoCheckEnabled) return false;
  const today = String(todayKey || '').trim();
  if (!today) return false;
  const prev = String(lastCheckedDate || '').trim();
  return prev !== today;
}

export const UI_PREFS_DEFAULTS = Object.freeze({
  theme: 'dark',
  tutorial_completed: false,
  last_update_check_date: null,
});

export function isValidLocalDateKey(value) {
  if (typeof value !== 'string') return false;
  const trimmed = value.trim();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(trimmed)) return false;
  const [y, m, d] = trimmed.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d));
  return (
    dt.getUTCFullYear() === y &&
    dt.getUTCMonth() === m - 1 &&
    dt.getUTCDate() === d
  );
}

export function reconcileUiPrefs(serverPrefs = {}, localPrefs = {}) {
  const rawServer = serverPrefs && typeof serverPrefs === 'object' ? serverPrefs : {};
  const rawLocal = localPrefs && typeof localPrefs === 'object' ? localPrefs : {};

  const serverTheme =
    rawServer.theme === 'light' || rawServer.theme === 'dark'
      ? rawServer.theme
      : UI_PREFS_DEFAULTS.theme;
  const localTheme =
    rawLocal.theme === 'light' || rawLocal.theme === 'dark' ? rawLocal.theme : '';

  const serverTutorial = rawServer.tutorial_completed === true;
  const localTutorial = rawLocal.tutorialCompleted === true;

  const serverDate = isValidLocalDateKey(rawServer.last_update_check_date)
    ? rawServer.last_update_check_date.trim()
    : null;
  const localDate = isValidLocalDateKey(rawLocal.lastUpdateCheckDate)
    ? rawLocal.lastUpdateCheckDate.trim()
    : null;

  const migrationPatch = {};

  let theme = serverTheme;
  if (
    serverTheme === UI_PREFS_DEFAULTS.theme &&
    localTheme &&
    localTheme !== UI_PREFS_DEFAULTS.theme
  ) {
    theme = localTheme;
    migrationPatch.theme = localTheme;
  }

  let tutorialCompleted = serverTutorial;
  if (
    serverTutorial === UI_PREFS_DEFAULTS.tutorial_completed &&
    localTutorial === true
  ) {
    tutorialCompleted = true;
    migrationPatch.tutorial_completed = true;
  }

  let lastUpdateCheckDate = serverDate;
  if (
    serverDate === UI_PREFS_DEFAULTS.last_update_check_date &&
    localDate !== null
  ) {
    lastUpdateCheckDate = localDate;
    migrationPatch.last_update_check_date = localDate;
  }

  return {
    prefs: {
      theme,
      tutorial_completed: tutorialCompleted,
      last_update_check_date: lastUpdateCheckDate,
    },
    migrationPatch,
    hasMigration: Object.keys(migrationPatch).length > 0,
  };
}

export const UI_READY_RETRY_DELAYS_MS = [500, 1000, 1500, 2000];

export async function reportUiReadyWithRetry(
  version,
  reportFn,
  {
    retryDelays = UI_READY_RETRY_DELAYS_MS,
    sleepFn = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
    isCancelled = () => false,
  } = {}
) {
  const cleanVersion = typeof version === 'string' ? version.trim() : '';
  if (!cleanVersion || typeof reportFn !== 'function') {
    return { ok: false, skipped: true };
  }
  const maxAttempts = 1 + retryDelays.length;
  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    if (isCancelled()) return { ok: false, cancelled: true };
    try {
      const res = await reportFn(cleanVersion);
      if (isCancelled()) return { ok: false, cancelled: true };
      return {
        ok: Boolean(res?.ok ?? true),
        version: res?.version || cleanVersion,
        attempts: attempt + 1,
      };
    } catch (err) {
      if (isCancelled()) return { ok: false, cancelled: true };
      const status = err?.status;
      if (status !== 503 || attempt >= retryDelays.length) {
        return { ok: false, status: status ?? null, attempts: attempt + 1 };
      }
      const delay = Math.max(0, Number(retryDelays[attempt] || 0));
      await sleepFn(delay);
    }
  }
  return { ok: false, attempts: maxAttempts };
}

export function summarizePreflightEnv(preflight) {
  if (!preflight || typeof preflight !== 'object') {
    return {
      loaded: false,
      bitbrowserOk: false,
      ffmpegOk: false,
      ffprobeOk: false,
      originalUploadOk: false,
      dedupOk: false,
      toolsOk: false,
      envOk: false,
      nvencAvailable: false,
      installFfmpegUrl: '',
      isExternalInstallUrl: false,
      impactMessage: '',
      originalUploadNote: '',
      dedupNote: '',
      detail: '正在检测运行环境…',
      showFfmpegInstall: false,
      showSettingsAction: false,
    };
  }

  const bitbrowserOk = Boolean(preflight.bitbrowser?.ok);
  const ffmpegOk =
    typeof preflight.ffmpeg_ok === 'boolean'
      ? preflight.ffmpeg_ok
      : Boolean(preflight.ffmpeg?.ffmpeg_found ?? preflight.ffmpeg?.ok);
  const ffprobeOk =
    typeof preflight.ffprobe_ok === 'boolean'
      ? preflight.ffprobe_ok
      : Boolean(preflight.ffmpeg?.ffprobe_found ?? preflight.ffmpeg?.ok);
  const originalUploadOk =
    typeof preflight.original_upload_ok === 'boolean' ? preflight.original_upload_ok : ffprobeOk;
  const dedupOk =
    typeof preflight.dedup_ok === 'boolean' ? preflight.dedup_ok : Boolean(ffmpegOk && ffprobeOk);
  const toolsOk = ffmpegOk && ffprobeOk;
  const envOk = bitbrowserOk && toolsOk;
  const nvencAvailable = Boolean(preflight.ffmpeg?.nvenc_available);

  const impact = preflight.impact && typeof preflight.impact === 'object' ? preflight.impact : null;
  const installFfmpegUrl =
    typeof impact?.install_ffmpeg_url === 'string' ? impact.install_ffmpeg_url.trim() : '';
  const isExternalInstallUrl = /^https?:\/\//i.test(installFfmpegUrl);
  const impactMessage =
    typeof impact?.message === 'string' && impact.message.trim()
      ? impact.message.trim()
      : !toolsOk
      ? '原片上传/校验需要 ffprobe，视频去重需要 FFmpeg + ffprobe。'
      : '已找到 FFmpeg 和 ffprobe。';

  let detail = '';
  if (envOk) {
    detail = `已连通 · FFmpeg 与 ffprobe 就绪${nvencAvailable ? ' (NVENC)' : ''}`;
  } else {
    const missingParts = [];
    if (!bitbrowserOk) missingParts.push('未连接比特浏览器');
    if (!ffmpegOk) missingParts.push('缺少 FFmpeg');
    if (!ffprobeOk) missingParts.push('缺少 ffprobe');
    detail = missingParts.join(' · ');
  }

  return {
    loaded: true,
    bitbrowserOk,
    ffmpegOk,
    ffprobeOk,
    originalUploadOk,
    dedupOk,
    toolsOk,
    envOk,
    nvencAvailable,
    installFfmpegUrl,
    isExternalInstallUrl,
    impactMessage,
    originalUploadNote:
      typeof impact?.original_upload === 'string' && impact.original_upload.trim()
        ? impact.original_upload.trim()
        : '原片上传与视频校验需要 ffprobe',
    dedupNote:
      typeof impact?.dedup === 'string' && impact.dedup.trim()
        ? impact.dedup.trim()
        : '视频去重需要 FFmpeg + ffprobe',
    detail,
    showFfmpegInstall: !toolsOk,
    showSettingsAction: !envOk,
  };
}

export function extractCancelledPending(res) {
  const raw = res?.summary?.cancelled_pending ?? res?.cancelled_pending ?? 0;
  const count = Number(raw);
  return Number.isFinite(count) && count > 0 ? Math.trunc(count) : 0;
}

export function formatCancelledPendingToast(baseMessage, res, defaultType = 'success') {
  const cancelled = extractCancelledPending(res);
  if (cancelled > 0) {
    return {
      message: `${baseMessage}（已自动取消 ${cancelled} 条未提交待发任务）`,
      type: defaultType === 'error' ? 'error' : 'warn',
      cancelledPending: cancelled,
    };
  }
  return {
    message: baseMessage,
    type: defaultType,
    cancelledPending: 0,
  };
}

export function formatImportConfigToast(res) {
  const imported = Number(res?.summary?.imported_profiles ?? 0);
  const cancelledPending = extractCancelledPending(res);
  const ignored = Array.isArray(res?.ignored_security_fields)
    ? res.ignored_security_fields
    : Array.isArray(res?.summary?.ignored_security_fields)
    ? res.summary.ignored_security_fields
    : [];

  const parts = [`导入成功：共导入 ${imported} 个窗口`];
  if (cancelledPending > 0) {
    parts.push(`已自动取消 ${cancelledPending} 条未提交待发任务`);
  }
  if (ignored.length > 0) {
    parts.push(`已安全跳过本机路径/脱敏字段：${ignored.join('、')}`);
  }
  const hasWarn = ignored.length > 0 || cancelledPending > 0;
  return {
    message: parts.join('；'),
    type: hasWarn ? 'warn' : 'success',
    ignoredFields: ignored,
    cancelledPending,
  };
}

export function formatBatchUpdateToast(res) {
  const updated = Number(res?.updated || 0);
  const cancelledPending = Number(res?.cancelled_pending || 0);
  const skippedActive = Number(res?.skipped_active || 0);
  const skippedSubmitted = Number(res?.skipped_submitted || 0);
  const skippedPublished = Number(res?.skipped_published || 0);
  const skippedDuplicates = Number(res?.skipped_duplicates || 0);
  const hasSkips =
    skippedActive > 0 ||
    skippedSubmitted > 0 ||
    skippedPublished > 0 ||
    skippedDuplicates > 0;

  const backendMessage = typeof res?.message === 'string' ? res.message.trim() : '';
  if (backendMessage) {
    return {
      message: backendMessage,
      type: hasSkips ? 'warn' : 'success',
    };
  }

  const parts = [`已批量更新 ${updated} 条视频`];
  if (cancelledPending > 0) parts.push(`取消 ${cancelledPending} 个待执行任务`);
  const skips = [];
  if (skippedActive > 0) {
    skips.push(
      `跳过 ${skippedActive} 条活跃/待核实任务${
        skippedSubmitted > 0 ? `（含已提交 ${skippedSubmitted} 条）` : ''
      }`
    );
  }
  if (skippedPublished > 0) skips.push(`跳过 ${skippedPublished} 条已发布`);
  if (skippedDuplicates > 0) skips.push(`跳过 ${skippedDuplicates} 条目标窗口已存在记录`);
  const message = skips.length > 0 ? `${parts.join('并')}（${skips.join('，')}）` : parts.join('并');
  return {
    message,
    type: hasSkips ? 'warn' : 'success',
  };
}

export function formatFetchHistoryToast(res) {
  const fetched = res?.fetched_raw ?? Number(res?.inserted || 0) + Number(res?.updated || 0);
  const summary = [`抓取 ${fetched} 条`, `新增 ${res?.inserted || 0} 条`, `更新 ${res?.updated || 0} 条`];
  if (Number(res?.filtered_out || 0) > 0) {
    summary.push(`按时长或竖屏条件过滤 ${res.filtered_out} 条`);
  }
  const partialSources = Array.isArray(res?.partial_sources) ? res.partial_sources : [];
  if (partialSources.length > 0) {
    const preview = partialSources
      .slice(0, 2)
      .map((item) => {
        const sid = item?.sec_uid ? String(item.sec_uid).slice(0, 12) : '部分博主';
        const reason = item?.reason ? String(item.reason) : '达到分页预算上限';
        return `${sid}: ${reason}`;
      })
      .join('；');
    summary.push(
      `${partialSources.length} 位博主达到分页预算仅部分拉取（${preview}${partialSources.length > 2 ? '…' : ''}）`
    );
  }
  const failedCreators = Array.isArray(res?.errors) ? res.errors.length : 0;
  if (failedCreators > 0) {
    summary.push(`${failedCreators} 位博主拉取失败`);
  }
  return {
    message: `拉取完成：${summary.join('，')}`,
    type: failedCreators > 0 || partialSources.length > 0 ? 'warn' : 'success',
    partialSources,
  };
}

const SCHEDULER_LOOP_LABELS = {
  realtime_monitor: '实时监控循环',
  backlog_scheduler: '存量调度循环',
  worker_dispatcher: '任务分发循环',
};

export function getSchedulerLoopErrors(scheduler) {
  if (!scheduler || scheduler.running) return [];
  const loops = scheduler.loops;
  if (!loops || typeof loops !== 'object') return [];
  const out = [];
  for (const [key, info] of Object.entries(loops)) {
    const lastError = typeof info?.last_error === 'string' ? info.last_error.trim() : '';
    if (lastError) {
      out.push({
        key,
        label: SCHEDULER_LOOP_LABELS[key] || key,
        alive: Boolean(info?.alive),
        lastError,
      });
    }
  }
  return out;
}

const FAILED_STAGE_LABELS = {
  local_source: '本地源文件',
  downloading: '下载阶段',
  deduping: '去重阶段',
  uploading: '上传阶段',
};

export function formatFailedStageLabel(failedStage) {
  const key = String(failedStage || '').trim();
  if (!key) return '';
  return FAILED_STAGE_LABELS[key] || key;
}

export function sanitizeBitBrowserPort(value, fallback = 54345) {
  if (value === '' || value === null || value === undefined) return fallback;
  const trimmed = typeof value === 'string' ? value.trim() : value;
  if (trimmed === '') return fallback;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) return fallback;
  const port = Math.round(parsed);
  if (port < 1 || port > 65535) return fallback;
  return port;
}

export function normalizeFetchCount(value, fallback = 50, max = 500) {
  if (value === '' || value === null || value === undefined) return fallback;
  const trimmed = typeof value === 'string' ? value.trim() : value;
  if (trimmed === '') return fallback;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed) || parsed < 1) return fallback;
  return Math.min(max, Math.round(parsed));
}

const PROXY_CATEGORY_META = {
  ok: { label: '连通正常', tone: 'ok' },
  network_error: { label: '网络连接异常', tone: 'error' },
  proxy_authentication: { label: '代理鉴权失败', tone: 'error' },
  risk_control: { label: '目标风控拦截', tone: 'warn' },
  rate_limited: { label: '请求频率受限', tone: 'warn' },
  http_error: { label: 'HTTP 状态异常', tone: 'error' },
  configuration_error: { label: '代理配置无效', tone: 'error' },
  mixed: { label: '部分连接异常', tone: 'warn' },
};

export function formatProxyTestResult(res) {
  if (!res || typeof res !== 'object') return null;
  const rawCategory = String(res.category || '').trim();
  const ok = Boolean(res.ok) && (!rawCategory || rawCategory === 'ok');
  const category = ok
    ? 'ok'
    : rawCategory && rawCategory !== 'ok'
    ? rawCategory
    : 'network_error';
  const meta = PROXY_CATEGORY_META[category] || {
    label: ok ? '连通正常' : '连接异常',
    tone: ok ? 'ok' : 'error',
  };
  const hasStatus =
    res.status_code !== null && res.status_code !== undefined && res.status_code !== '';
  const parsedStatus = hasStatus ? Number(res.status_code) : NaN;
  const statusCode = Number.isFinite(parsedStatus) && parsedStatus > 0 ? Math.trunc(parsedStatus) : null;
  const proxyUrl = String(res.proxy_url || '').trim();
  const message = String(res.message || '').trim() || (ok ? '代理连通性正常' : '代理连接异常');

  const rawChecks = res.checks && typeof res.checks === 'object' ? res.checks : {};
  const checks = Object.entries(rawChecks).map(([name, info]) => {
    const checkOk = Boolean(info?.ok);
    const checkCategory = String(info?.category || (checkOk ? 'ok' : 'network_error'));
    const checkHasStatus =
      info?.status_code !== null && info?.status_code !== undefined && info?.status_code !== '';
    const checkStatusNum = checkHasStatus ? Number(info.status_code) : NaN;
    return {
      name,
      ok: checkOk,
      category: checkCategory,
      categoryLabel: PROXY_CATEGORY_META[checkCategory]?.label || checkCategory,
      statusCode: Number.isFinite(checkStatusNum) && checkStatusNum > 0 ? Math.trunc(checkStatusNum) : null,
      latencyMs: Number.isFinite(Number(info?.latency_ms)) ? Math.round(Number(info.latency_ms)) : null,
      error: typeof info?.error === 'string' ? info.error.trim() : '',
    };
  });

  const statusSuffix = statusCode ? ` (HTTP ${statusCode})` : '';
  const toastMessage = ok
    ? `${meta.label}${proxyUrl ? ` (${proxyUrl})` : ''}：${message}`
    : `${meta.label}${statusSuffix}：${message}`;

  return {
    ok,
    tone: ok ? 'ok' : meta.tone,
    category,
    categoryLabel: meta.label,
    statusCode,
    proxyUrl,
    message,
    checks,
    toastMessage,
    toastType: ok ? 'success' : meta.tone === 'warn' ? 'warn' : 'error',
  };
}
