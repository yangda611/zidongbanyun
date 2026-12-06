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
