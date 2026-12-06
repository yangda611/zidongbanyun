import React, { useEffect, useRef, useState } from 'react';
import {
  ChevronLeft,
  ChevronRight,
  DownloadCloud,
  FlaskConical,
  LayoutGrid,
  List,
  Play,
  RefreshCw,
  Search,
  Send,
  SkipForward,
  X,
} from 'lucide-react';
import { api } from '../api';
import { Tooltip } from './Tooltip';

const STATUS_META = {
  unselected: { label: '未调度', cls: '' },
  queued: { label: '待发队列', cls: 'chip-blue' },
  published: { label: '已发布', cls: 'chip-green' },
  skipped: { label: '已跳过', cls: 'chip-amber' },
};

function fmtDuration(sec) {
  const s = Math.round(Number(sec || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, '0')}`;
}

function fmtNum(n) {
  const v = Number(n || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(v);
}

function fmtDate(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return '—';
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

const PAGE_SIZE = 60;
const DEFAULT_FILTERS = {
  creator_id: '',
  target_browser_id: '',
  selection_status: 'all',
  keyword: '',
  min_duration: '',
  max_duration: '',
  min_plays: '',
  sort_by: 'newest_first',
};

function VideoCover({ url, title }) {
  const [failed, setFailed] = useState(false);
  if (!url || failed) {
    return (
      <div className="w-full h-full flex items-center justify-center text-[#8f9991] text-[12px]">
        {failed ? '封面已过期' : '暂无封面'}
      </div>
    );
  }
  return (
    <img
      src={url}
      alt={title}
      loading="lazy"
      className="w-full h-full object-cover"
      onError={() => setFailed(true)}
    />
  );
}

export default function BacklogView({ isActive = true, profiles, initialBrowserId = '', onNavigate, notify }) {
  const [creators, setCreators] = useState([]);
  const [videos, setVideos] = useState([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(false);
  const [fetching, setFetching] = useState(false);

  const [filters, setFilters] = useState(() => ({ ...DEFAULT_FILTERS, target_browser_id: initialBrowserId }));
  const currentFilters = useRef(filters);
  const previousBrowserId = useRef(initialBrowserId);
  const lastVideoRequest = useRef(0);
  const [fetchCount, setFetchCount] = useState(50);
  const [viewMode, setViewMode] = useState('grid');

  const [selectedIds, setSelectedIds] = useState(new Set());
  const [batchTarget, setBatchTarget] = useState('');
  const [dryRunState, setDryRunState] = useState(null);

  const {
    creator_id: creatorId,
    target_browser_id: targetBrowserId,
    selection_status: statusFilter,
    keyword,
    min_duration: minDuration,
    max_duration: maxDuration,
    min_plays: minPlays,
    sort_by: sortBy,
  } = filters;

  const loadCreators = async () => {
    try {
      const res = await api.listCreators();
      setCreators(res.items || []);
    } catch {
      // ignore
    }
  };

  const loadVideos = async (targetPage, query = currentFilters.current) => {
    const requestId = ++lastVideoRequest.current;
    const safePage = Math.max(1, targetPage);
    setLoading(true);
    try {
      const res = await api.listVideos({
        ...query,
        limit: PAGE_SIZE,
        offset: (safePage - 1) * PAGE_SIZE,
      });
      if (requestId !== lastVideoRequest.current) return;
      setVideos(res.items || []);
      setTotal(res.total || 0);
      setPage(safePage);
      setSelectedIds(new Set());
    } catch (err) {
      if (requestId === lastVideoRequest.current) notify(err.message, 'error');
    } finally {
      if (requestId === lastVideoRequest.current) setLoading(false);
    }
  };

  const updateFilters = (patch, apply = false) => {
    const next = { ...currentFilters.current, ...patch };
    currentFilters.current = next;
    setFilters(next);
    if (apply) loadVideos(1, next);
  };

  useEffect(() => {
    if (isActive) loadCreators();
  }, [isActive, profiles]);

  useEffect(() => {
    if (!isActive) return;
    const browserChanged = previousBrowserId.current !== initialBrowserId;
    previousBrowserId.current = initialBrowserId;
    if (initialBrowserId && browserChanged) {
      updateFilters({ target_browser_id: initialBrowserId }, true);
    } else {
      loadVideos(page);
    }
  }, [isActive, initialBrowserId]);

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const goToPage = (nextPage) => {
    const clamped = Math.max(1, Math.min(totalPages, nextPage));
    loadVideos(clamped);
  };

  const handleFetchHistory = async () => {
    if (!creatorId && !targetBrowserId && creators.length === 0) {
      notify('暂无已绑定的 TikTok 博主，请先前往「TikTok获取助手」解析并绑定', 'warn');
      if (onNavigate) onNavigate('secuid');
      return;
    }
    setFetching(true);
    try {
      const payload = { count: Number(fetchCount) };
      if (creatorId) {
        payload.creator_id = Number(creatorId);
      } else if (targetBrowserId) {
        const prof = profiles.find((p) => p.browser_id === targetBrowserId);
        if (prof) payload.profile_id = prof.id;
      }
      const res = await api.fetchHistory(payload);
      const fetched = res.fetched_raw ?? res.inserted + res.updated;
      const summary = [`抓取 ${fetched} 条`, `新增 ${res.inserted} 条`, `更新 ${res.updated} 条`];
      if (res.filtered_out > 0) summary.push(`按时长或竖屏条件过滤 ${res.filtered_out} 条`);
      const failedCreators = res.errors?.length || 0;
      if (failedCreators) summary.push(`${failedCreators} 位博主拉取失败`);
      notify(`拉取完成：${summary.join('，')}`, failedCreators ? 'warn' : 'success');
      await loadVideos(1);
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setFetching(false);
    }
  };

  const closeDryRun = () => {
    setDryRunState((prev) => {
      if (prev?.blobUrl) URL.revokeObjectURL(prev.blobUrl);
      return null;
    });
  };

  const handleDryRun = async (video, forceDedup = null) => {
    setDryRunState((prev) => {
      if (prev?.blobUrl) URL.revokeObjectURL(prev.blobUrl);
      return { video, loading: true, result: null, blobUrl: '', error: '' };
    });
    try {
      const res = await api.dryRunVideo(video.id, forceDedup);
      let blobUrl = '';
      if (res?.preview_url) {
        try {
          blobUrl = await api.fetchBlobUrl(res.preview_url);
        } catch {
          blobUrl = '';
        }
      }
      setDryRunState({ video, loading: false, result: res, blobUrl, error: '' });
      notify('试跑演练完成（未上传 YouTube）', 'success');
    } catch (err) {
      setDryRunState({ video, loading: false, result: null, blobUrl: '', error: err.message });
      notify(err.message, 'error');
    }
  };

  const toggleSelect = (id) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const selectAll = () => {
    if (selectedIds.size === videos.length) setSelectedIds(new Set());
    else setSelectedIds(new Set(videos.map((v) => v.id)));
  };

  const invertSelect = () => {
    const next = new Set();
    videos.forEach((v) => {
      if (!selectedIds.has(v.id)) next.add(v.id);
    });
    setSelectedIds(next);
  };

  const handleBatchUpdate = async (patch) => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) {
      notify('请先勾选至少一条视频', 'warn');
      return;
    }
    try {
      const res = await api.batchUpdateVideos({ video_ids: ids, ...patch });
      const skips = [];
      if (res.skipped_active > 0) skips.push(`跳过 ${res.skipped_active} 条正在执行或待核实任务`);
      if (res.skipped_duplicates > 0) skips.push(`跳过 ${res.skipped_duplicates} 条目标窗口已存在记录`);
      notify(
        `已批量更新 ${res.updated} 条视频${skips.length ? `（${skips.join('，')}）` : ''}`,
        skips.length ? 'warn' : 'success'
      );
      await loadVideos(page);
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleEnqueue = async (immediate) => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) {
      notify('请先勾选至少一条视频', 'warn');
      return;
    }
    try {
      const res = await api.enqueueVideos({ video_ids: ids, immediate });
      const created = Number(res.created || 0);
      const skipped = Number(res.skipped || 0);
      notify(
        immediate
          ? `已将 ${created} 条视频加入立即发布队列${skipped ? `（跳过 ${skipped} 条）` : ''}${res.warning ? `。${res.warning}` : ''}`
          : created > 0
          ? `已标记 ${created} 条为待发${skipped ? `（跳过 ${skipped} 条未指定窗口）` : ''}，将按窗口配额自动匀速发布`
          : '所选视频均未指定目标窗口，请先批量指定目标窗口',
        res.warning || created === 0 ? 'warn' : 'success'
      );
      await loadVideos(page);
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const profileNameOf = (bid) =>
    profiles.find((p) => p.browser_id === bid)?.name || bid || '未指定';

  return (
    <div className="space-y-5">
      {/* Header */}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-[28px] font-bold tracking-tight leading-tight">历史存量视频库</h1>
          <p className="text-[13px] text-[var(--muted)] mt-1 t2y-mono">{total} 条作品</p>
        </div>
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <input
            type="number"
            min="10"
            max="500"
            value={fetchCount}
            onChange={(e) => setFetchCount(e.target.value)}
            className="input-field max-w-20 t2y-mono text-center"
            aria-label="拉取条数"
          />
          <button
            type="button"
            onClick={handleFetchHistory}
            disabled={fetching}
            className="btn-primary"
          >
            <DownloadCloud className={`w-4 h-4 ${fetching ? 'animate-pulse' : ''}`} />
            {fetching ? '正在拉取…' : '拉取历史视频'}
          </button>
        </div>
      </div>

      {/* Filters Panel: Clean 2 rows × 4 columns */}
      <section className="panel panel-body space-y-3">
        <div className="grid grid-cols-1 min-[400px]:grid-cols-2 lg:grid-cols-4 gap-3 [&>div]:min-w-0">
          <div className="space-y-1">
            <label className="block text-[11.5px] font-medium text-[var(--muted)]">博主</label>
            <select
              value={creatorId}
              onChange={(e) => updateFilters({ creator_id: e.target.value }, true)}
              className="input-field"
            >
              <option value="">全部博主</option>
              {creators.map((c) => (
                <option key={c.id} value={c.id}>
                  @{c.username || c.sec_uid?.slice(0, 10)}
                </option>
              ))}
            </select>
          </div>

          <div className="space-y-1">
            <label className="block text-[11.5px] font-medium text-[var(--muted)]">窗口</label>
            <select
              value={targetBrowserId}
              onChange={(e) => updateFilters({ target_browser_id: e.target.value }, true)}
              className="input-field"
            >
              <option value="">全部窗口</option>
              {profiles.map((p) => (
                <option key={p.browser_id} value={p.browser_id}>
                  {p.name || p.browser_id}
                </option>
              ))}
            </select>
          </div>

          <div className="space-y-1">
            <label className="block text-[11.5px] font-medium text-[var(--muted)]">状态</label>
            <select
              value={statusFilter}
              onChange={(e) => updateFilters({ selection_status: e.target.value }, true)}
              className="input-field"
            >
              <option value="all">全部状态</option>
              <option value="unselected">未调度</option>
              <option value="queued">待发队列</option>
              <option value="published">已发布</option>
              <option value="skipped">已跳过</option>
            </select>
          </div>

          <div className="space-y-1">
            <label className="block text-[11.5px] font-medium text-[var(--muted)]">排序</label>
            <select
              value={sortBy}
              onChange={(e) => updateFilters({ sort_by: e.target.value }, true)}
              className="input-field"
            >
              <option value="newest_first">最新优先</option>
              <option value="oldest_first">最早优先</option>
              <option value="most_played">播放最高</option>
            </select>
          </div>

          <div className="space-y-1">
            <label className="block text-[11.5px] font-medium text-[var(--muted)]">关键词</label>
            <div className="relative">
              <Search className="w-3.5 h-3.5 text-[var(--subtle)] absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
              <input
                value={keyword}
                onChange={(e) => updateFilters({ keyword: e.target.value })}
                onKeyDown={(e) => e.key === 'Enter' && loadVideos(1)}
                placeholder="搜索标题 / 博主"
                className="input-field pl-8"
              />
            </div>
          </div>

          <div className="space-y-1">
            <label className="block text-[11.5px] font-medium text-[var(--muted)]">最短时长（秒）</label>
            <input
              type="number"
              min="0"
              value={minDuration}
              onChange={(e) => updateFilters({ min_duration: e.target.value })}
              placeholder="不限"
              className="input-field t2y-mono"
            />
          </div>

          <div className="space-y-1">
            <label className="block text-[11.5px] font-medium text-[var(--muted)]">最长时长（秒）</label>
            <input
              type="number"
              min="0"
              value={maxDuration}
              onChange={(e) => updateFilters({ max_duration: e.target.value })}
              placeholder="不限"
              className="input-field t2y-mono"
            />
          </div>

          <div className="space-y-1">
            <label className="block text-[11.5px] font-medium text-[var(--muted)]">最低播放量</label>
            <input
              type="number"
              min="0"
              value={minPlays}
              onChange={(e) => updateFilters({ min_plays: e.target.value })}
              placeholder="不限"
              className="input-field t2y-mono"
            />
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-[var(--line)]">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => loadVideos(1)}
              disabled={loading}
              className="btn-secondary btn-compact"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
              筛选
            </button>
            {(creatorId ||
              targetBrowserId ||
              statusFilter !== 'all' ||
              keyword ||
              minDuration ||
              maxDuration ||
              minPlays ||
              sortBy !== 'newest_first') && (
              <button
                type="button"
                onClick={() => updateFilters(DEFAULT_FILTERS, true)}
                className="btn-ghost btn-compact"
              >
                重置
              </button>
            )}
          </div>

          <div className="segment">
            <button
              type="button"
              data-active={viewMode === 'grid'}
              onClick={() => setViewMode('grid')}
              className="segment-btn flex items-center gap-1"
            >
              <LayoutGrid className="w-3.5 h-3.5" />
              网格
            </button>
            <button
              type="button"
              data-active={viewMode === 'list'}
              onClick={() => setViewMode('list')}
              className="segment-btn flex items-center gap-1"
            >
              <List className="w-3.5 h-3.5" />
              列表
            </button>
          </div>
        </div>
      </section>

      {/* Video Grid / List */}
      {videos.length === 0 ? (
        <section className="panel py-16 text-center text-[13px] text-[var(--muted)]">
          暂无匹配视频，请选择博主或窗口后点击「拉取历史视频」
        </section>
      ) : viewMode === 'grid' ? (
        <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
          {videos.map((v) => {
            const selected = selectedIds.has(v.id);
            const st = STATUS_META[v.selection_status] || STATUS_META.unselected;
            return (
              <article
                key={v.id}
                className={`panel overflow-hidden flex flex-col transition-all ${
                  selected ? 'ring-2 ring-[var(--focus)] border-[var(--focus)]' : ''
                }`}
              >
                <div
                  onClick={() => toggleSelect(v.id)}
                  className="relative aspect-[9/16] bg-[#1e2220] overflow-hidden cursor-pointer select-none"
                >
                  <VideoCover key={v.cover_url} url={v.cover_url} title={v.title} />
                  <input
                    type="checkbox"
                    checked={selected}
                    onChange={() => {}}
                    className="absolute top-2.5 right-2.5 w-4 h-4 accent-[var(--primary)] cursor-pointer"
                    aria-label={`选择 ${v.title}`}
                  />
                  <div className="absolute bottom-2 left-2 flex items-center gap-1">
                    <span className="px-1.5 py-0.5 rounded bg-black/75 text-white t2y-mono text-[10.5px]">
                      {fmtDuration(v.duration)}
                    </span>
                    <span className="px-1.5 py-0.5 rounded bg-black/75 text-white t2y-mono text-[10.5px]">
                      {fmtNum(v.play_count)}
                    </span>
                  </div>
                </div>

                <div className="p-2.5 flex-1 flex flex-col justify-between gap-2">
                  <div className="space-y-1.5">
                    <h3 className="text-[12.5px] font-semibold leading-snug line-clamp-2">
                      {v.title || v.tiktok_video_id}
                    </h3>
                    <div className="flex flex-wrap items-center justify-between gap-1 text-[11px] text-[var(--muted)]">
                      <span className="truncate">@{v.author_username || '—'}</span>
                      <span className={`chip ${st.cls}`}>{st.label}</span>
                    </div>
                    <div className="text-[10.5px] text-[var(--subtle)] truncate">
                      {profileNameOf(v.target_browser_id)} · {fmtDate(v.create_time)}
                    </div>
                  </div>

                  <Tooltip content="本地下载并按当前去重配置试跑预览成片，绝不上传 YouTube">
                    <button
                      type="button"
                      onClick={() => handleDryRun(v)}
                      className="btn-secondary btn-compact w-full"
                    >
                      <FlaskConical className="w-3.5 h-3.5" />
                      试跑演练
                    </button>
                  </Tooltip>
                </div>
              </article>
            );
          })}
        </div>
      ) : (
        <section className="panel overflow-hidden">
          <div className="overflow-x-auto">
            <table className="t2y-table">
              <thead>
                <tr>
                  <th className="w-10">
                    <input
                      type="checkbox"
                      checked={videos.length > 0 && selectedIds.size === videos.length}
                      onChange={selectAll}
                    />
                  </th>
                  <th>视频标题</th>
                  <th>博主</th>
                  <th>目标窗口</th>
                  <th>状态</th>
                  <th>时长 / 播放</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {videos.map((v) => {
                  const st = STATUS_META[v.selection_status] || STATUS_META.unselected;
                  return (
                    <tr key={v.id}>
                      <td>
                        <input
                          type="checkbox"
                          checked={selectedIds.has(v.id)}
                          onChange={() => toggleSelect(v.id)}
                        />
                      </td>
                      <td className="max-w-xs">
                        <div className="font-medium truncate">{v.title || v.tiktok_video_id}</div>
                        <div className="t2y-mono text-[11px] text-[var(--muted)]">
                          {fmtDate(v.create_time)}
                        </div>
                      </td>
                      <td className="text-[var(--muted)]">@{v.author_username || '—'}</td>
                      <td className="text-[12px]">{profileNameOf(v.target_browser_id)}</td>
                      <td>
                        <span className={`chip ${st.cls}`}>{st.label}</span>
                      </td>
                      <td className="t2y-mono text-[12px]">
                        {fmtDuration(v.duration)} · {fmtNum(v.play_count)}
                      </td>
                      <td>
                        <button
                          type="button"
                          onClick={() => handleDryRun(v)}
                          className="btn-secondary btn-compact"
                        >
                          <FlaskConical className="w-3.5 h-3.5" />
                          试跑
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {/* Pagination */}
      {totalPages > 1 && (
        <div className="flex items-center justify-center gap-2 text-[12px]">
          <button
            type="button"
            disabled={page <= 1}
            onClick={() => goToPage(page - 1)}
            className="btn-secondary btn-compact"
          >
            <ChevronLeft className="w-3.5 h-3.5" />
            上一页
          </button>
          <span className="t2y-mono text-[var(--muted)] px-2">
            {page} / {totalPages}
          </span>
          <button
            type="button"
            disabled={page >= totalPages}
            onClick={() => goToPage(page + 1)}
            className="btn-secondary btn-compact"
          >
            下一页
            <ChevronRight className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {/* Sticky Floating Bulk Action Capsule */}
      {selectedIds.size > 0 && (
        <div className="sticky bottom-3 z-20 flex justify-center">
          <div className="t2y-enter flex flex-wrap items-center gap-2 min-w-0 max-w-full px-3 py-2 rounded-[14px] border border-[var(--line-strong)] bg-[var(--surface)] shadow-lg">
            <strong className="t2y-mono text-[12px] px-1.5">已选 {selectedIds.size} 条</strong>
            <button type="button" onClick={selectAll} className="btn-ghost btn-compact">
              全选
            </button>
            <button type="button" onClick={invertSelect} className="btn-ghost btn-compact">
              反选
            </button>
            <button
              type="button"
              onClick={() => handleBatchUpdate({ selection_status: 'skipped' })}
              className="btn-ghost btn-compact"
            >
              <SkipForward className="w-3.5 h-3.5" />
              跳过
            </button>

            <div className="flex flex-wrap items-center gap-1 min-w-0 border-l border-[var(--line)] pl-2">
              <select
                value={batchTarget}
                onChange={(e) => setBatchTarget(e.target.value)}
                className="input-field min-h-[28px] py-0.5 max-w-36 text-[12px]"
              >
                <option value="">改目标窗口…</option>
                {profiles.map((p) => (
                  <option key={p.browser_id} value={p.browser_id}>
                    {p.name || p.browser_id}
                  </option>
                ))}
              </select>
              {batchTarget && (
                <button
                  type="button"
                  onClick={() => handleBatchUpdate({ target_browser_id: batchTarget })}
                  className="btn-secondary btn-compact"
                >
                  应用
                </button>
              )}
            </div>

            <button
              type="button"
              onClick={() => handleEnqueue(false)}
              className="btn-secondary btn-compact"
            >
              <Play className="w-3.5 h-3.5" />
              加入待发
            </button>
            <button
              type="button"
              onClick={() => handleEnqueue(true)}
              className="btn-primary btn-compact"
            >
              <Send className="w-3.5 h-3.5" />
              立即发布
            </button>
          </div>
        </div>
      )}

      {/* Dry-Run Preview Modal */}
      {dryRunState && (
        <div className="t2y-backdrop" onClick={closeDryRun}>
          <div
            className="t2y-modal w-full max-w-2xl overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="px-4 py-3 border-b border-[var(--line)] flex items-center justify-between">
              <h3 className="text-[14px] font-semibold">
                试跑演练（Dry-Run）· 仅本地预览不上传
              </h3>
              <button type="button" onClick={closeDryRun} className="icon-btn">
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="p-4 space-y-3 max-h-[80vh] overflow-y-auto text-[13px]">
              {dryRunState.loading ? (
                <div className="py-12 text-center text-[var(--muted)]">
                  正在下载原视频并执行本地演练，请稍候…
                </div>
              ) : dryRunState.error ? (
                <div className="p-3 rounded-[8px] bg-[var(--red-bg)] text-[var(--red)]">
                  {dryRunState.error}
                </div>
              ) : (
                dryRunState.result && (
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                    <video
                      src={dryRunState.blobUrl || dryRunState.result.preview_url}
                      controls
                      className="w-full rounded-[8px] bg-black aspect-[9/16] max-h-[420px]"
                    />
                    <div className="space-y-3">
                      <div className="p-3 rounded-[8px] bg-[var(--soft)] border border-[var(--line)] space-y-1.5">
                        <div className="text-[11px] text-[var(--muted)]">最终发布标题</div>
                        <div className="font-semibold">{dryRunState.result.final_title}</div>
                        <div className="text-[11px] text-[var(--muted)] pt-2">最终描述</div>
                        <div className="text-[12px] whitespace-pre-wrap text-[var(--muted)]">
                          {dryRunState.result.final_description}
                        </div>
                      </div>
                      <div className="text-[12px] space-y-1 text-[var(--muted)] t2y-mono">
                        <div>去重状态：{dryRunState.result.dedup_used ? '已执行去重' : '直发原片'}</div>
                        <div>编码器：{dryRunState.result.encoder || '原片直出'}</div>
                        {dryRunState.result.applied_stages?.length > 0 && (
                          <div>阶段：{dryRunState.result.applied_stages.join(' → ')}</div>
                        )}
                      </div>
                      <button
                        type="button"
                        onClick={() => handleDryRun(dryRunState.video, !dryRunState.result.dedup_used)}
                        className="btn-secondary btn-compact"
                      >
                        切换为{dryRunState.result.dedup_used ? '原片直出' : '强制去重'}再演练
                      </button>
                    </div>
                  </div>
                )
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
