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
