import React, { memo, useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowUpCircle,
  ExternalLink,
  Image as ImageIcon,
  Play,
  RefreshCw,
  RotateCcw,
  X,
  XCircle,
} from 'lucide-react';
import { api, openExternalUrl } from '../api';
import { taskProgressBus } from '../liveStores';
import {
  computeStageFills,
  formatFailedStageLabel,
  formatRetryCount,
  shouldApplyTaskUpdate,
} from '../taskPresentation.js';
import { Tooltip } from './Tooltip';

const STATUS_META = {
  pending: { label: '排队中', cls: 'chip-amber' },
  downloading: { label: '下载中', cls: 'chip-blue' },
  deduping: { label: '去重中', cls: 'chip-blue' },
  uploading: { label: '上传中', cls: 'chip-blue' },
  published: { label: '已发布', cls: 'chip-green' },
  failed: { label: '失败', cls: 'chip-red' },
  cancelled: { label: '已取消', cls: '' },
};

const SOURCE_META = {
  realtime: { label: '实时新视频', cls: 'chip-blue' },
  backlog: { label: '历史存量', cls: 'chip-amber' },
  local: { label: '本地目录', cls: '' },
};

function formatTaskTime(...values) {
  for (const iso of values) {
    if (typeof iso !== 'string' || !iso.trim()) continue;
    const time = iso.trim().replace(' ', 'T');
    const hasNoZone = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(time);
    const date = new Date(hasNoZone ? `${time}Z` : time);
    if (Number.isNaN(date.getTime())) continue;

    const pad = (part) => String(part).padStart(2, '0');
    const day = [String(date.getFullYear()).padStart(4, '0'), pad(date.getMonth() + 1), pad(date.getDate())];
    const clock = [date.getHours(), date.getMinutes(), date.getSeconds()].map(pad);
    return `${day.join('-')} ${clock.join(':')}`;
  }
  return '—';
}

function StageProgress({ status, progress, failedStage = '' }) {
  const fills = computeStageFills(status, progress, failedStage);
  const stages = [
    { key: 'downloading', label: '下载' },
    { key: 'deduping', label: '去重' },
    { key: 'uploading', label: '上传' },
  ];
  return (
    <div className="grid grid-cols-3 gap-1.5 min-w-[160px]">
      {stages.map((st) => {
        const fill = fills[st.key] || 0;
        const active = status === st.key;
        const failedHere = status === 'failed' && failedStage === st.key;
        return (
          <div key={st.key} className="space-y-1">
            <div
              className={`text-[10.5px] ${
                failedHere
                  ? 'text-[var(--red)] font-semibold'
                  : active
                  ? 'text-[var(--blue)] font-semibold'
                  : 'text-[var(--muted)]'
              }`}
            >
              {st.label}
            </div>
            <div className="t2y-progress">
              <div
                className="t2y-progress-fill"
                style={{
                  width: `${fill}%`,
                  background:
                    status === 'failed' && failedStage
                      ? failedHere
                        ? 'var(--red)'
                        : 'var(--green)'
                      : active
                      ? 'var(--blue)'
                      : 'var(--green)',
                }}
              />
            </div>
          </div>
        );
      })}
    </div>
  );
}

const QueueHistoryView = memo(function QueueHistoryView({
  isActive = true,
  scheduler = { running: false },
  onRefresh,
  wsInitSeq = 0,
  notify,
}) {
  const [tab, setTab] = useState('queue');
  const [queueItems, setQueueItems] = useState([]);
  const [historyItems, setHistoryItems] = useState([]);
  const [loading, setLoading] = useState(false);
  const [startingEngine, setStartingEngine] = useState(false);
  const [busyTaskIds, setBusyTaskIds] = useState(() => new Set());
  const [previewShot, setPreviewShot] = useState(null);

  const isActiveRef = useRef(isActive);
  isActiveRef.current = isActive;
  const loadSeqRef = useRef(0);
  const shotSeqRef = useRef(0);
  const shotBlobUrlRef = useRef('');
  const pendingRefreshRef = useRef(false);

  const setTaskBusy = useCallback((id, busy) => {
    setBusyTaskIds((prev) => {
      const next = new Set(prev);
      if (busy) next.add(id);
      else next.delete(id);
      return next;
    });
  }, []);

  const handleStartEngine = async () => {
    setStartingEngine(true);
    try {
      await api.startScheduler();
      notify('全自动搬运引擎已启动，排队任务将立刻开始执行', 'success');
      if (onRefresh) await onRefresh();
      await loadData();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setStartingEngine(false);
    }
  };

  const loadData = useCallback(async () => {
    const reqId = ++loadSeqRef.current;
    setLoading(true);
    try {
      const [qRes, hRes] = await Promise.all([api.getQueue(), api.getHistory()]);
      if (reqId !== loadSeqRef.current) return;
      pendingRefreshRef.current = false;
      setQueueItems(qRes.items || []);
      setHistoryItems(hRes.items || []);
    } catch (err) {
      if (reqId === loadSeqRef.current) notify(err.message, 'error');
    } finally {
      if (reqId === loadSeqRef.current) setLoading(false);
    }
  }, [notify]);

  useEffect(() => {
    if (isActive) {
      loadData();
    }
  }, [tab, isActive, wsInitSeq, loadData]);

  useEffect(() => {
    return taskProgressBus.subscribe((task) => {
      if (!task || task.id === undefined || task.id === null) return;
      if (['published', 'failed', 'cancelled'].includes(task.status)) {
        if (isActiveRef.current) {
          loadData();
        } else {
          pendingRefreshRef.current = true;
        }
        return;
      }
      setQueueItems((prev) => {
        const idx = prev.findIndex((t) => t.id === task.id);
        if (idx === -1) return [task, ...prev];
        if (!shouldApplyTaskUpdate(prev[idx], task)) return prev;
        const copy = [...prev];
        copy[idx] = { ...copy[idx], ...task };
        return copy;
      });
    });
  }, [loadData]);

  const handleRetry = async (task) => {
    if (busyTaskIds.has(task.id)) return;
    const confirmMsg = `任务 #${task.id} 已点击发布但结果待核实。请先在 YouTube Studio 确认未重复发布后再继续重试？`;
    let confirmUncertain = false;
    if (task.submission_uncertain) {
      if (!window.confirm(confirmMsg)) return;
      confirmUncertain = true;
    }
    setTaskBusy(task.id, true);
    try {
      await api.retryTask(task.id, confirmUncertain);
      notify(`任务 #${task.id} 已重新加入队列`, 'success');
      await loadData();
    } catch (err) {
      if (
        !confirmUncertain &&
        err.status === 409 &&
        (task.submission_uncertain || /明确确认后再重试/.test(err.message || ''))
      ) {
        if (!window.confirm(confirmMsg)) {
          await loadData();
          return;
        }
        try {
          await api.retryTask(task.id, true);
          notify(`任务 #${task.id} 已重新加入队列`, 'success');
          await loadData();
          return;
        } catch (retryErr) {
          notify(retryErr.message, 'error');
          return;
        }
      }
      notify(err.message, 'error');
    } finally {
      setTaskBusy(task.id, false);
    }
  };

  const handleCancel = async (id) => {
    if (busyTaskIds.has(id)) return;
    setTaskBusy(id, true);
    try {
      await api.cancelTask(id);
      notify(`任务 #${id} 已取消`, 'warn');
      await loadData();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setTaskBusy(id, false);
    }
  };

  const handlePrioritize = async (id) => {
    if (busyTaskIds.has(id)) return;
    setTaskBusy(id, true);
    try {
      await api.prioritizeTask(id);
      notify(`任务 #${id} 已设为最高优先级插队`, 'info');
      await loadData();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setTaskBusy(id, false);
    }
  };

  const closeScreenshotPreview = useCallback(() => {
    shotSeqRef.current += 1;
    if (shotBlobUrlRef.current) {
      URL.revokeObjectURL(shotBlobUrlRef.current);
      shotBlobUrlRef.current = '';
    }
    setPreviewShot(null);
  }, []);

  useEffect(() => {
    return () => {
      shotSeqRef.current += 1;
      if (shotBlobUrlRef.current) {
        URL.revokeObjectURL(shotBlobUrlRef.current);
        shotBlobUrlRef.current = '';
      }
    };
  }, []);

  useEffect(() => {
    if (!previewShot) return undefined;
    const onKeyDown = (e) => {
      if (e.key === 'Escape') closeScreenshotPreview();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [Boolean(previewShot), closeScreenshotPreview]);

  const openScreenshotPreview = async (task, url) => {
    const reqId = ++shotSeqRef.current;
    if (shotBlobUrlRef.current) {
      URL.revokeObjectURL(shotBlobUrlRef.current);
      shotBlobUrlRef.current = '';
    }
    setPreviewShot({
      url,
      blobUrl: '',
      loading: true,
      failed: false,
      title: `任务 #${task.id} 失败截图`,
      error: task.error_message,
    });
    try {
      const blobUrl = await api.fetchBlobUrl(url);
      if (reqId !== shotSeqRef.current) {
        URL.revokeObjectURL(blobUrl);
        return;
      }
      shotBlobUrlRef.current = blobUrl;
      setPreviewShot((cur) => {
        if (!cur || cur.url !== url) {
          URL.revokeObjectURL(blobUrl);
          return cur;
        }
        return { ...cur, blobUrl, loading: false, failed: false };
      });
    } catch {
      if (reqId !== shotSeqRef.current) return;
      setPreviewShot((cur) => (cur && cur.url === url ? { ...cur, loading: false, failed: true } : cur));
    }
  };

  const rows = tab === 'queue' ? queueItems : historyItems;
  const publishedCount = historyItems.filter((h) => h.status === 'published').length;
  const pendingCount = queueItems.filter((t) => t.status === 'pending').length;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-[28px] font-bold tracking-tight leading-tight">任务队列与记录</h1>
          <p className="text-[13px] text-[var(--muted)] mt-1">
            {queueItems.length} 条运行或等待 · {publishedCount} 条已发布
          </p>
        </div>
      </div>

      {!scheduler?.running && pendingCount > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 rounded-[10px] border border-[var(--amber)]/35 bg-[var(--amber-bg)] text-[13px]">
          <div className="flex items-center gap-2 text-[var(--text)]">
            <AlertTriangle className="w-4 h-4 shrink-0 text-[var(--amber)]" />
            <span>
              搬运引擎当前<strong>未启动</strong>，队列中 {pendingCount} 条排队任务暂不会执行
            </span>
          </div>
          <button
            type="button"
            onClick={handleStartEngine}
            disabled={startingEngine}
            className="btn-primary btn-compact"
          >
            <Play className="w-3.5 h-3.5" />
            {startingEngine ? '启动中…' : '立即启动引擎'}
          </button>
        </div>
      )}

      <section className="panel overflow-hidden">
        <div className="panel-head">
          <div className="segment" role="group">
            <button
              type="button"
              data-active={tab === 'queue'}
              onClick={() => setTab('queue')}
              className="segment-btn"
            >
              实时队列 ({queueItems.length})
            </button>
            <button
              type="button"
              data-active={tab === 'history'}
              onClick={() => setTab('history')}
              className="segment-btn"
            >
              发布历史 ({historyItems.length})
            </button>
          </div>

          <button
            type="button"
            onClick={loadData}
            disabled={loading}
            className="btn-secondary btn-compact"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            刷新
          </button>
        </div>

        <div className="overflow-x-auto">
          {rows.length === 0 ? (
            <div className="py-14 text-center text-[13px] text-[var(--muted)]">
              {tab === 'queue'
                ? '当前实时队列为空，可在历史存量库勾选视频加入待发'
                : '暂无发布历史记录'}
            </div>
          ) : (
            <table className="t2y-table">
              <thead>
                <tr>
                  <th>任务</th>
                  <th>来源</th>
                  <th>目标窗口</th>
                  <th>状态</th>
                  <th>{tab === 'queue' ? '阶段进度' : '完成时间'}</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((t) => {
                  const st = STATUS_META[t.status] || { label: t.status, cls: '' };
                  const src = SOURCE_META[t.source_mode] || { label: t.source_mode, cls: '' };
                  const failedStageLabel =
                    t.status === 'failed' ? formatFailedStageLabel(t.failed_stage) : '';
                  const screenshotUrl = api.screenshotUrl(t.error_screenshot_path || t.error_screenshot);
                  return (
                    <tr key={t.id}>
                      <td className="max-w-[280px]">
                        <div className="font-semibold truncate">{t.title || t.tiktok_video_id}</div>
                        <div className="t2y-mono text-[11px] text-[var(--muted)] flex flex-wrap items-center gap-1.5">
                          <span>
                            #{t.id}
                            {t.priority >= 100 ? ' · 优先' : ''}
                            {formatRetryCount(t)}
                          </span>
                          {failedStageLabel && (
                            <span className="chip chip-red">失败阶段：{failedStageLabel}</span>
                          )}
                        </div>
                        {t.error_message && (
                          <div className="text-[11px] text-[var(--red)] mt-0.5 break-all">
                            {t.error_message}
                          </div>
                        )}
                      </td>
                      <td>
                        <span className={`chip ${src.cls}`}>{src.label}</span>
                      </td>
                      <td className="t2y-mono text-[12px]">
                        {t.profile_name || t.target_browser_id}
                      </td>
                      <td>
                        <Tooltip content={t.stage_message || t.error_message || ''}>
                          <span className={`chip ${st.cls}`}>
                            <i className="live-dot" />
                            {st.label}
                          </span>
                        </Tooltip>
                      </td>
                      <td>
                        {tab === 'queue' ? (
                          <div className="space-y-1">
                            <StageProgress
                              status={t.status}
                              progress={t.progress}
                              failedStage={t.failed_stage || ''}
                            />
                            {t.stage_message && (
                              <div className="text-[11px] text-[var(--muted)] truncate max-w-[200px]">
                                {t.stage_message}
                              </div>
                            )}
                          </div>
                        ) : (
                          <span className="t2y-mono text-[11.5px] text-[var(--muted)]">
                            {formatTaskTime(t.completed_at, t.updated_at, t.created_at)}
                          </span>
                        )}
                      </td>
                      <td>
                        <div className="flex items-center gap-1">
                          {tab === 'queue' && t.status === 'pending' && (
                            <button
                              type="button"
                              onClick={() => handlePrioritize(t.id)}
                              disabled={busyTaskIds.has(t.id)}
                              className="btn-secondary btn-compact"
                            >
                              <ArrowUpCircle className="w-3.5 h-3.5" />
                              插队
                            </button>
                          )}
                          {['failed', 'cancelled'].includes(t.status) && (
                            <button
                              type="button"
                              onClick={() => handleRetry(t)}
                              disabled={busyTaskIds.has(t.id)}
                              className="btn-secondary btn-compact"
                            >
                              <RotateCcw className="w-3.5 h-3.5" />
                              重试
                            </button>
                          )}
                          {screenshotUrl && (
                            <button
                              type="button"
                              onClick={() => openScreenshotPreview(t, screenshotUrl)}
                              className="btn-secondary btn-compact"
                            >
                              <ImageIcon className="w-3.5 h-3.5" />
                              截图
                            </button>
                          )}
                          {t.youtube_url && (
                            <button
                              type="button"
                              onClick={() => openExternalUrl(t.youtube_url)}
                              className="btn-secondary btn-compact"
                            >
                              <ExternalLink className="w-3.5 h-3.5" />
                              查看
                            </button>
                          )}
                          {tab === 'queue' &&
                            ['pending', 'downloading', 'deduping', 'uploading'].includes(t.status) && (
                              <button
                                type="button"
                                onClick={() => handleCancel(t.id)}
                                disabled={busyTaskIds.has(t.id)}
                                className="icon-btn danger"
                                aria-label="取消任务"
                              >
                                <XCircle className="w-4 h-4" />
                              </button>
                            )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      </section>

      {previewShot && (
        <div className="t2y-backdrop" onClick={closeScreenshotPreview}>
          <div
            className="t2y-modal w-full max-w-3xl overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="px-4 py-3 border-b border-[var(--line)] flex items-center justify-between">
              <h3 className="text-[14px] font-semibold">{previewShot.title}</h3>
              <button
                type="button"
                onClick={closeScreenshotPreview}
                className="icon-btn"
                aria-label="关闭"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="p-4 space-y-3 max-h-[80vh] overflow-y-auto">
              {previewShot.error && (
                <div className="text-[12px] text-[var(--red)] bg-[var(--red-bg)] px-3 py-2 rounded-[6px]">
                  {previewShot.error}
                </div>
              )}
              {previewShot.loading ? (
                <p role="status" className="py-8 text-center text-[13px] text-[var(--muted)]">
                  正在加载截图…
                </p>
              ) : previewShot.failed || !previewShot.blobUrl ? (
                <p role="status" className="py-8 text-center text-[13px] text-[var(--muted)]">
                  截图无法加载，文件可能已被清理。
                </p>
              ) : (
                <img
                  src={previewShot.blobUrl}
                  alt="失败现场截图"
                  className="w-full rounded-[8px] border border-[var(--line)]"
                  onError={() =>
                    setPreviewShot((current) =>
                      current === previewShot ? { ...current, failed: true } : current
                    )
                  }
                />
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
});

export default QueueHistoryView;
