import React, { useEffect, useState } from 'react';
import {
  ArrowUpCircle,
  ExternalLink,
  Image as ImageIcon,
  RefreshCw,
  RotateCcw,
  X,
  XCircle,
} from 'lucide-react';
import { api } from '../api';

const STATUS_BADGE = {
  pending: { label: '排队中', cls: 'bg-slate-500/15 text-slate-400' },
  downloading: { label: '下载中', cls: 'bg-sky-500/15 text-sky-400' },
  deduping: { label: '去重中', cls: 'bg-violet-500/15 text-violet-400' },
  uploading: { label: '上传中', cls: 'bg-indigo-500/15 text-indigo-400' },
  published: { label: '已发布', cls: 'bg-emerald-500/15 text-emerald-400' },
  failed: { label: '失败', cls: 'bg-rose-500/15 text-rose-400' },
  cancelled: { label: '已取消', cls: 'bg-amber-500/15 text-amber-400' },
};

const SOURCE_LABEL = {
  realtime: { label: '实时新视频', cls: 'bg-emerald-500/10 text-emerald-400' },
  backlog: { label: '历史存量', cls: 'bg-indigo-500/10 text-indigo-400' },
  local: { label: '本地目录', cls: 'bg-amber-500/10 text-amber-400' },
};

export default function QueueHistoryView({ liveTaskUpdates, notify }) {
  const [tab, setTab] = useState('queue'); // queue | history
  const [queueItems, setQueueItems] = useState([]);
  const [historyItems, setHistoryItems] = useState([]);
  const [loading, setLoading] = useState(false);
  const [previewShot, setPreviewShot] = useState(null);

  const loadData = async () => {
    setLoading(true);
    try {
      const [qRes, hRes] = await Promise.all([api.getQueue(), api.getHistory()]);
      setQueueItems(qRes.items || []);
      setHistoryItems(hRes.items || []);
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadData();
  }, [tab]);

  // Apply real-time WebSocket progress patch into current list
  useEffect(() => {
    if (!liveTaskUpdates) return;
    setQueueItems((prev) => {
      const idx = prev.findIndex((t) => t.id === liveTaskUpdates.id);
      if (idx === -1) return prev;
      const copy = [...prev];
      copy[idx] = { ...copy[idx], ...liveTaskUpdates };
      return copy;
    });
    if (['published', 'failed', 'cancelled'].includes(liveTaskUpdates.status)) {
      loadData();
    }
  }, [liveTaskUpdates]);

  const handleRetry = async (id) => {
    try {
      await api.retryTask(id);
      notify(`任务 #${id} 已重新加入队列`, 'success');
      await loadData();
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleCancel = async (id) => {
    try {
      await api.cancelTask(id);
      notify(`任务 #${id} 已取消`, 'warn');
      await loadData();
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handlePrioritize = async (id) => {
    try {
      await api.prioritizeTask(id);
      notify(`任务 #${id} 已设为最高优先级插队`, 'info');
      await loadData();
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  return (
    <div className="space-y-4">
      <div className="card p-3 flex items-center justify-between">
        <div className="flex gap-2">
          <button
            onClick={() => setTab('queue')}
            className={`px-4 py-1.5 rounded-lg text-sm font-medium transition-colors ${
              tab === 'queue'
                ? 'bg-indigo-600 text-white'
                : 'text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            实时队列 ({queueItems.length})
          </button>
          <button
            onClick={() => setTab('history')}
            className={`px-4 py-1.5 rounded-lg text-sm font-medium transition-colors ${
              tab === 'history'
                ? 'bg-indigo-600 text-white'
                : 'text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800'
            }`}
          >
            发布记录 ({historyItems.length})
          </button>
        </div>
        <button onClick={loadData} className="btn-secondary text-xs py-1.5">
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
          刷新
        </button>
      </div>

      {tab === 'queue' ? (
        <div className="space-y-2.5">
          {queueItems.length === 0 ? (
            <div className="card p-12 text-center text-slate-400 text-sm">当前任务队列为空</div>
          ) : (
            queueItems.map((t) => {
              const st = STATUS_BADGE[t.status] || STATUS_BADGE.pending;
              const src = SOURCE_LABEL[t.source_mode] || SOURCE_LABEL.backlog;
              return (
                <div key={t.id} className="card p-4 space-y-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      <span className="font-mono text-xs text-slate-400">#{t.id}</span>
                      <span className={`px-2 py-0.5 rounded text-[11px] font-medium ${src.cls}`}>
                        {src.label}
                      </span>
                      <span className={`px-2 py-0.5 rounded text-[11px] font-medium ${st.cls}`}>
                        {st.label}
                      </span>
                      <span className="font-medium text-sm truncate max-w-lg">
                        {t.final_title || t.title || t.tiktok_video_id}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5">
                      {t.status === 'pending' && (
                        <button
                          onClick={() => handlePrioritize(t.id)}
                          className="btn-secondary py-1 px-2 text-xs"
                          title="插队优先执行"
                        >
                          <ArrowUpCircle className="w-3.5 h-3.5 text-indigo-400" />
                          插队
                        </button>
                      )}
                      {t.status === 'failed' && (
                        <button
                          onClick={() => handleRetry(t.id)}
                          className="btn-primary py-1 px-2 text-xs"
                        >
                          <RotateCcw className="w-3.5 h-3.5" />
                          重试
                        </button>
                      )}
                      {t.error_screenshot_path && (
                        <button
                          onClick={() => setPreviewShot(api.screenshotUrl(t.error_screenshot_path))}
                          className="btn-secondary py-1 px-2 text-xs text-amber-400"
                        >
                          <ImageIcon className="w-3.5 h-3.5" />
                          错误截图
                        </button>
                      )}
                      <button
                        onClick={() => handleCancel(t.id)}
                        className="btn-secondary py-1 px-2 text-xs text-rose-400"
                      >
                        <XCircle className="w-3.5 h-3.5" />
                        取消
                      </button>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center justify-between text-xs text-slate-400">
                    <span>
                      目标窗口：{t.profile_name || t.target_browser_id} · 重试 {t.retry_count}/{t.max_retries}
                    </span>
                    <span>
                      {t.stage_message} ({Math.round(t.progress || 0)}%)
                    </span>
                  </div>

                  <div className="h-2 rounded-full bg-slate-200 dark:bg-slate-800 overflow-hidden">
                    <div
                      style={{ width: `${Math.min(100, Math.max(0, t.progress || 0))}%` }}
                      className={`h-full transition-all duration-300 ${
                        t.status === 'failed'
                          ? 'bg-rose-500'
                          : t.status === 'deduping'
                          ? 'bg-violet-500'
                          : 'bg-indigo-500'
                      }`}
                    />
                  </div>

                  {t.error_message && (
                    <div className="text-xs text-rose-400 bg-rose-500/10 border border-rose-500/20 rounded px-2.5 py-1.5">
                      错误详情：{t.error_message}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      ) : (
        <div className="card overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-50 dark:bg-slate-800/60 text-slate-500 uppercase">
              <tr>
                <th className="px-3 py-3">完成时间</th>
                <th className="px-3 py-3">视频标题 / 源链接</th>
                <th className="px-3 py-3">目标窗口 / 频道</th>
                <th className="px-3 py-3">YouTube Shorts 链接</th>
                <th className="px-3 py-3 text-center">二创去重</th>
                <th className="px-3 py-3">状态</th>
                <th className="px-3 py-3">错误 / 截图</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {historyItems.length === 0 ? (
                <tr>
                  <td colSpan={7} className="px-4 py-12 text-center text-slate-400">
                    暂无历史发布记录
                  </td>
                </tr>
              ) : (
                historyItems.map((t) => {
                  const st = STATUS_BADGE[t.status] || STATUS_BADGE.failed;
                  return (
                    <tr key={t.id} className="hover:bg-slate-50 dark:hover:bg-slate-800/40">
                      <td className="px-3 py-2.5 font-mono text-slate-400 whitespace-nowrap">
                        {(t.completed_at || t.updated_at || '').replace('T', ' ').slice(0, 19)}
                      </td>
                      <td className="px-3 py-2.5 max-w-xs">
                        <div className="font-medium truncate">{t.final_title || t.title}</div>
                        {t.video_url && (
                          <a
                            href={t.video_url}
                            target="_blank"
                            rel="noreferrer"
                            className="text-[11px] text-sky-400 hover:underline inline-flex items-center gap-1"
                          >
                            TikTok 源视频 <ExternalLink className="w-3 h-3" />
                          </a>
                        )}
                      </td>
                      <td className="px-3 py-2.5">
                        <div>{t.profile_name || t.target_browser_id}</div>
                        {t.account_channel_name && (
                          <div className="text-[11px] text-indigo-400">{t.account_channel_name}</div>
                        )}
                      </td>
                      <td className="px-3 py-2.5">
                        {t.youtube_url ? (
                          <a
                            href={t.youtube_url}
                            target="_blank"
                            rel="noreferrer"
                            className="text-emerald-400 hover:underline inline-flex items-center gap-1"
                          >
                            打开 Shorts <ExternalLink className="w-3 h-3" />
                          </a>
                        ) : (
                          <span className="text-slate-500">-</span>
                        )}
                      </td>
                      <td className="px-3 py-2.5 text-center">
                        {t.dedup_used ? (
                          <span
                            title={t.dedup_applied_stages}
                            className="px-2 py-0.5 rounded bg-violet-500/15 text-violet-400"
                          >
                            已去重
                          </span>
                        ) : (
                          <span className="text-slate-400">原片</span>
                        )}
                      </td>
                      <td className="px-3 py-2.5">
                        <span className={`px-2 py-0.5 rounded font-medium ${st.cls}`}>{st.label}</span>
                      </td>
                      <td className="px-3 py-2.5 max-w-xs">
                        {t.error_message && (
                          <div className="text-rose-400 truncate" title={t.error_message}>
                            {t.error_message}
                          </div>
                        )}
                        <div className="flex items-center gap-2 mt-1">
                          {t.error_screenshot_path && (
                            <button
                              onClick={() => setPreviewShot(api.screenshotUrl(t.error_screenshot_path))}
                              className="text-amber-400 hover:underline inline-flex items-center gap-1"
                            >
                              <ImageIcon className="w-3.5 h-3.5" /> 查看截图
                            </button>
                          )}
                          {t.status === 'failed' && (
                            <button
                              onClick={() => handleRetry(t.id)}
                              className="text-indigo-400 hover:underline inline-flex items-center gap-1"
                            >
                              <RotateCcw className="w-3.5 h-3.5" /> 重试
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      )}

      {/* Error Screenshot Modal */}
      {previewShot && (
        <div
          onClick={() => setPreviewShot(null)}
          className="fixed inset-0 z-50 bg-black/80 flex items-center justify-center p-6"
        >
          <div
            onClick={(e) => e.stopPropagation()}
            className="card max-w-5xl w-full p-4 space-y-3"
          >
            <div className="flex items-center justify-between">
              <h3 className="font-semibold text-sm">上传错误现场自动截图</h3>
              <button onClick={() => setPreviewShot(null)} className="text-slate-400 hover:text-white">
                <X className="w-5 h-5" />
              </button>
            </div>
            <img src={previewShot} alt="Error Screenshot" className="w-full max-h-[75vh] object-contain rounded" />
          </div>
        </div>
      )}
    </div>
  );
}
