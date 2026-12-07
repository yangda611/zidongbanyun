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
