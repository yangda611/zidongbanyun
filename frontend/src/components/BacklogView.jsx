import React, { memo, useEffect, useRef, useState } from 'react';
import {
  ChevronLeft,
  ChevronRight,
  Download,
  DownloadCloud,
  ExternalLink,
  FolderOpen,
  LayoutGrid,
  List,
  Loader2,
  Play,
  RefreshCw,
  Search,
  Send,
  SkipForward,
  X,
} from 'lucide-react';
import { api, openExternalUrl } from '../api';
import {
  formatBatchUpdateToast,
  formatFetchHistoryToast,
  normalizeFetchCount,
} from '../taskPresentation.js';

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

const BacklogView = memo(function BacklogView({
  isActive = true,
  profiles,
  initialFilter = null,
  initialBrowserId: initialBrowserIdProp = '',
  onNavigate,
  notify,
}) {
  const initialBrowserId =
    initialFilter && typeof initialFilter === 'object'
      ? initialFilter.browserId || ''
      : initialBrowserIdProp || '';
  const initialFilterSeq =
    initialFilter && typeof initialFilter === 'object' ? Number(initialFilter.seq || 0) : 0;

  const [creators, setCreators] = useState([]);
  const [videos, setVideos] = useState([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(false);
  const [fetching, setFetching] = useState(false);
  const [batchBusy, setBatchBusy] = useState(false);

  const [filters, setFilters] = useState(() => ({ ...DEFAULT_FILTERS, target_browser_id: initialBrowserId }));
  const currentFilters = useRef(filters);
  const previousBrowserId = useRef(initialBrowserId);
  const previousFilterSeq = useRef(initialFilterSeq);
  const lastVideoRequest = useRef(0);
  const [fetchCount, setFetchCount] = useState(50);
  const [viewMode, setViewMode] = useState('grid');

  const [selectedIds, setSelectedIds] = useState(new Set());
  const [batchTarget, setBatchTarget] = useState('');
  const [partialSources, setPartialSources] = useState([]);
  const [previewState, setPreviewState] = useState(null);
  const [previewActionBusy, setPreviewActionBusy] = useState(false);
  const previewReqIdRef = useRef(0);
  const previewBlobUrlRef = useRef('');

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
    const seqChanged = initialFilterSeq > 0 && previousFilterSeq.current !== initialFilterSeq;
    const browserChanged = previousBrowserId.current !== initialBrowserId;
    previousFilterSeq.current = initialFilterSeq;
    previousBrowserId.current = initialBrowserId;
    if ((seqChanged || browserChanged) && initialBrowserId) {
      updateFilters({ target_browser_id: initialBrowserId }, true);
    } else {
      loadVideos(page);
    }
  }, [isActive, initialBrowserId, initialFilterSeq]);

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
    const safeCount = normalizeFetchCount(fetchCount, 50, 500);
    if (String(safeCount) !== String(fetchCount)) {
      setFetchCount(safeCount);
    }
    setFetching(true);
    setPartialSources([]);
    try {
      const payload = { count: safeCount };
      if (creatorId) {
        payload.creator_id = Number(creatorId);
      } else if (targetBrowserId) {
        const prof = profiles.find((p) => p.browser_id === targetBrowserId);
        if (prof) payload.profile_id = prof.id;
      }
      const res = await api.fetchHistory(payload);
      const toast = formatFetchHistoryToast(res);
      setPartialSources(toast.partialSources);
      notify(toast.message, toast.type);
      await loadVideos(1);
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setFetching(false);
    }
  };

  const closePreview = () => {
    previewReqIdRef.current += 1;
    if (previewBlobUrlRef.current) {
      URL.revokeObjectURL(previewBlobUrlRef.current);
      previewBlobUrlRef.current = '';
    }
    setPreviewState(null);
    setPreviewActionBusy(false);
  };

  useEffect(() => {
    return () => {
      previewReqIdRef.current += 1;
      if (previewBlobUrlRef.current) {
        URL.revokeObjectURL(previewBlobUrlRef.current);
        previewBlobUrlRef.current = '';
      }
    };
  }, []);

  useEffect(() => {
    if (!previewState) return undefined;
    const onKeyDown = (e) => {
      if (e.key === 'Escape') closePreview();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [Boolean(previewState)]);

  const triggerBlobDownload = (blobUrl, filename) => {
    const a = document.createElement('a');
    a.href = blobUrl;
    a.download = filename || 'tiktok_video.mp4';
    document.body.appendChild(a);
    a.click();
    a.remove();
  };

  const openPreview = async (video) => {
    const reqId = ++previewReqIdRef.current;
    if (previewBlobUrlRef.current) {
      URL.revokeObjectURL(previewBlobUrlRef.current);
      previewBlobUrlRef.current = '';
    }
    setPreviewState({
      video,
      loading: true,
      downloading: false,
      result: null,
      blobUrl: '',
      error: '',
    });
    try {
      const res = await api.prepareVideoMedia(video.id);
      if (reqId !== previewReqIdRef.current) return;
      let blobUrl = '';
      if (res?.stream_url) {
        blobUrl = await api.fetchBlobUrl(res.stream_url);
        if (reqId !== previewReqIdRef.current) {
          URL.revokeObjectURL(blobUrl);
          return;
        }
        previewBlobUrlRef.current = blobUrl;
      }
      setPreviewState({
        video,
        loading: false,
        downloading: false,
        result: res,
        blobUrl,
        error: '',
      });
    } catch (err) {
      if (reqId !== previewReqIdRef.current) return;
      setPreviewState({
        video,
        loading: false,
        downloading: false,
        result: null,
        blobUrl: '',
        error: err.message || '获取视频失败',
        errorStatus: err.status || null,
      });
      notify(err.message || '获取视频失败', 'error');
    }
  };

  const handleDownloadPreviewVideo = async () => {
    if (!previewState?.video) return;
    const { video, result, blobUrl } = previewState;
    const filename =
      result?.download_filename ||
      result?.filename ||
      `tt_${video.tiktok_video_id || video.id}.mp4`;
    if (blobUrl && result) {
      triggerBlobDownload(blobUrl, filename);
      notify(`已开始下载 ${filename}（本地已保存在 data/downloads/）`, 'success');
      return;
    }
    const reqId = previewReqIdRef.current;
    setPreviewState((prev) =>
      prev && prev.video.id === video.id ? { ...prev, downloading: true } : prev
    );
    try {
      const media = result || (await api.prepareVideoMedia(video.id));
      if (reqId !== previewReqIdRef.current) return;
      const dlUrl = await api.fetchBlobUrl(media.download_url || media.stream_url);
      if (reqId !== previewReqIdRef.current) {
        URL.revokeObjectURL(dlUrl);
        return;
      }
      triggerBlobDownload(dlUrl, media.download_filename || media.filename || filename);
      setTimeout(() => URL.revokeObjectURL(dlUrl), 30000);
      notify(
        `已开始下载 ${media.download_filename || media.filename || filename}（本地已保存在 data/downloads/）`,
        'success'
      );
      setPreviewState((prev) =>
        prev && prev.video.id === video.id
          ? { ...prev, downloading: false, result: media, error: '', errorStatus: null }
          : prev
      );
    } catch (err) {
      if (reqId !== previewReqIdRef.current) return;
      setPreviewState((prev) =>
        prev && prev.video.id === video.id
          ? {
              ...prev,
              downloading: false,
              error: prev.result ? prev.error : err.message || '下载视频失败',
              errorStatus: prev.result ? prev.errorStatus : err.status || null,
            }
          : prev
      );
      notify(err.message || '下载视频失败', 'error');
    }
  };

  const handleOpenDownloadsDir = async () => {
    try {
      const res = await api.openDataDir('downloads');
      if (!res?.ok) notify(res?.message || `下载目录: ${res?.path || 'data/downloads'}`, 'info');
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleOpenOriginalUrl = async (url) => {
    await openExternalUrl(url);
  };

  const handleSingleVideoAction = async (video, action) => {
    setPreviewActionBusy(true);
    try {
      let nextStatus = video.selection_status;
      if (action === 'skip') {
        const res = await api.batchUpdateVideos({
          video_ids: [video.id],
          selection_status: 'skipped',
        });
        if (res.updated > 0) {
          nextStatus = 'skipped';
        }
        const toast = formatBatchUpdateToast(res);
        notify(toast.message, toast.type);
      } else {
        const immediate = action === 'immediate';
        const res = await api.enqueueVideos({ video_ids: [video.id], immediate });
        const created = Number(res.created || 0);
        if (immediate) {
          notify(
            created > 0
              ? `已加入立即发布队列${res.warning ? `。${res.warning}` : ''}`
              : '该视频未入队（可能已发布、已在队列中或未指定目标窗口）',
            created > 0 && !res.warning ? 'success' : 'warn'
          );
          if (created > 0) nextStatus = 'queued';
        } else {
          notify(
            created > 0
              ? '已标记为待发，将按窗口配额自动匀速发布'
              : '该视频未指定目标窗口或已在待发队列中',
            created > 0 ? 'success' : 'warn'
          );
          if (created > 0) nextStatus = 'queued';
        }
      }
      setPreviewState((prev) =>
        prev && prev.video.id === video.id
          ? { ...prev, video: { ...prev.video, selection_status: nextStatus } }
          : prev
      );
      await loadVideos(page);
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setPreviewActionBusy(false);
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
    if (batchBusy) return;
    const ids = Array.from(selectedIds);
    if (ids.length === 0) {
      notify('请先勾选至少一条视频', 'warn');
      return;
    }
    setBatchBusy(true);
    try {
      const res = await api.batchUpdateVideos({ video_ids: ids, ...patch });
      const toast = formatBatchUpdateToast(res);
      notify(toast.message, toast.type);
      await loadVideos(page);
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setBatchBusy(false);
    }
  };

  const handleEnqueue = async (immediate) => {
    if (batchBusy) return;
    const ids = Array.from(selectedIds);
    if (ids.length === 0) {
      notify('请先勾选至少一条视频', 'warn');
      return;
    }
    setBatchBusy(true);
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
    } finally {
      setBatchBusy(false);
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
          <p className="text-[13px] text-[var(--muted)] mt-1">
            <span className="t2y-mono">{total}</span> 条作品 · 点击视频封面或标题可预览与下载无水印 MP4，右上角勾选框用于批量操作
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 min-w-0" data-tour="backlog-fetch">
          <input
            type="number"
            min="1"
            max="500"
            value={fetchCount}
            onChange={(e) => setFetchCount(e.target.value)}
            onBlur={() => setFetchCount(normalizeFetchCount(fetchCount, 50, 500))}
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

      {/* Partial fetch warning banner */}
      {partialSources.length > 0 && (
        <section className="px-4 py-3 rounded-[10px] border border-[var(--amber)]/35 bg-[var(--amber-bg)] text-[12.5px] flex items-start justify-between gap-3">
          <div className="space-y-1 text-[var(--text)]">
            <div className="font-semibold text-[var(--amber)]">
              部分博主仅拉取到预算上限内的视频（共 {partialSources.length} 位），尚未拉全：
            </div>
            <ul className="list-disc pl-4 space-y-0.5 text-[12px] text-[var(--muted)]">
              {partialSources.map((src, idx) => (
                <li key={`${src.sec_uid || 'src'}-${idx}`}>
                  <span className="t2y-mono text-[var(--text)]">{src.sec_uid || '未知来源'}</span>
                  ：{src.reason || '达到分页预算上限'}
                </li>
              ))}
            </ul>
          </div>
          <button
            type="button"
            onClick={() => setPartialSources([])}
            className="icon-btn shrink-0"
            aria-label="关闭部分拉取提示"
          >
            <X className="w-4 h-4" />
          </button>
        </section>
      )}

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
                  onClick={() => openPreview(v)}
                  title="点击预览并下载无水印视频"
                  className="group relative aspect-[9/16] bg-[#1e2220] overflow-hidden cursor-pointer select-none"
                >
                  <VideoCover key={v.cover_url} url={v.cover_url} title={v.title} />
                  <div className="absolute inset-0 bg-black/0 group-hover:bg-black/25 transition-colors flex items-center justify-center pointer-events-none">
                    <span className="w-11 h-11 rounded-full bg-black/65 text-white flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity shadow-md">
                      <Play className="w-5 h-5 fill-current ml-0.5" />
                    </span>
                  </div>
                  <label
                    onClick={(e) => e.stopPropagation()}
                    className="absolute top-1.5 right-1.5 z-10 p-1.5 rounded-md cursor-pointer"
                    title="勾选用于批量操作"
                  >
                    <input
                      type="checkbox"
                      checked={selected}
                      onChange={() => toggleSelect(v.id)}
                      className="w-4 h-4 accent-[var(--primary)] cursor-pointer block"
                      aria-label={`选择 ${v.title}`}
                    />
                  </label>
                  <div className="absolute bottom-2 left-2 flex items-center gap-1 pointer-events-none">
                    <span className="px-1.5 py-0.5 rounded bg-black/75 text-white t2y-mono text-[10.5px]">
                      {fmtDuration(v.duration)}
                    </span>
                    <span className="px-1.5 py-0.5 rounded bg-black/75 text-white t2y-mono text-[10.5px]">
                      {fmtNum(v.play_count)}
                    </span>
                  </div>
                </div>

                <div className="p-2.5 flex-1 flex flex-col justify-between gap-1.5">
                  <div className="space-y-1.5">
                    <h3
                      onClick={() => openPreview(v)}
                      title="点击预览并下载无水印视频"
                      className="text-[12.5px] font-semibold leading-snug line-clamp-2 cursor-pointer hover:text-[var(--blue)] transition-colors"
                    >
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
                        <button
                          type="button"
                          onClick={() => openPreview(v)}
                          className="font-medium truncate text-left max-w-full hover:text-[var(--blue)] transition-colors block cursor-pointer"
                          title="点击预览并下载无水印视频"
                        >
                          {v.title || v.tiktok_video_id}
                        </button>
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
                          onClick={() => openPreview(v)}
                          className="btn-secondary btn-compact"
                        >
                          <Play className="w-3.5 h-3.5" />
                          预览 / 下载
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
            <button type="button" onClick={selectAll} disabled={batchBusy} className="btn-ghost btn-compact">
              全选
            </button>
            <button type="button" onClick={invertSelect} disabled={batchBusy} className="btn-ghost btn-compact">
              反选
            </button>
            <button
              type="button"
              onClick={() => handleBatchUpdate({ selection_status: 'skipped' })}
              disabled={batchBusy}
              className="btn-ghost btn-compact"
            >
              <SkipForward className="w-3.5 h-3.5" />
              跳过
            </button>

            <div className="flex flex-wrap items-center gap-1 min-w-0 border-l border-[var(--line)] pl-2">
              <select
                value={batchTarget}
                onChange={(e) => setBatchTarget(e.target.value)}
                disabled={batchBusy}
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
                  disabled={batchBusy}
                  className="btn-secondary btn-compact"
                >
                  应用
                </button>
              )}
            </div>

            <button
              type="button"
              onClick={() => handleEnqueue(false)}
              disabled={batchBusy}
              className="btn-secondary btn-compact"
            >
              <Play className="w-3.5 h-3.5" />
              加入待发
            </button>
            <button
              type="button"
              onClick={() => handleEnqueue(true)}
              disabled={batchBusy}
              className="btn-primary btn-compact"
            >
              <Send className="w-3.5 h-3.5" />
              立即发布
            </button>
          </div>
        </div>
      )}

      {/* Video Preview & Download Modal */}
      {previewState && (
        <div className="t2y-backdrop" onClick={closePreview}>
          <div
            className="t2y-modal w-full max-w-3xl overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="px-4 py-3 border-b border-[var(--line)] flex items-center justify-between gap-3">
              <div className="flex items-center gap-2 min-w-0">
                <Play className="w-4 h-4 text-[var(--blue)] shrink-0" />
                <h3 className="text-[14px] font-semibold truncate">
                  视频预览与下载 · @{previewState.video.author_username || '—'}
                </h3>
                {previewState.result?.cached && (
                  <span className="chip chip-green shrink-0">本地已缓存</span>
                )}
              </div>
              <button
                type="button"
                onClick={closePreview}
                className="icon-btn shrink-0"
                aria-label="关闭"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="p-4 max-h-[82vh] overflow-y-auto text-[13px]">
              <div className="grid grid-cols-1 md:grid-cols-[270px_1fr] gap-4 items-start">
                {/* Player Column */}
                <div className="relative w-full rounded-[10px] bg-[#141716] overflow-hidden aspect-[9/16] max-h-[480px] mx-auto">
                  {previewState.loading ? (
                    <>
                      <div className="w-full h-full opacity-35">
                        <VideoCover
                          key={previewState.video.cover_url}
                          url={previewState.video.cover_url}
                          title={previewState.video.title}
                        />
                      </div>
                      <div className="absolute inset-0 flex flex-col items-center justify-center gap-2.5 p-4 text-center text-white">
                        <Loader2 className="w-7 h-7 animate-spin" />
                        <div className="text-[12.5px] font-medium">正在获取无水印视频…</div>
                        <div className="text-[11px] text-white/75">本地已缓存则秒开，首次加载需稍候</div>
                      </div>
                    </>
                  ) : previewState.error ? (
                    <div className="w-full h-full flex flex-col items-center justify-center gap-3 p-4 text-center">
                      {previewState.errorStatus === 503 && (
                        <span className="chip chip-amber">缺少 ffprobe 校验工具</span>
                      )}
                      <div className="text-[12.5px] text-[#fca5a5] leading-relaxed break-words max-w-full">
                        {previewState.error}
                      </div>
                      <div className="flex flex-wrap items-center justify-center gap-2">
                        {previewState.errorStatus === 503 && onNavigate && (
                          <button
                            type="button"
                            onClick={() => {
                              closePreview();
                              onNavigate('settings');
                            }}
                            className="btn-primary btn-compact"
                          >
                            前往系统设置安装
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => openPreview(previewState.video)}
                          className="btn-secondary btn-compact"
                        >
                          <RefreshCw className="w-3.5 h-3.5" />
                          重试加载
                        </button>
                      </div>
                    </div>
                  ) : (
                    <video
                      src={previewState.blobUrl || previewState.result?.stream_url}
                      controls
                      autoPlay
                      playsInline
                      className="w-full h-full object-contain bg-black"
                    />
                  )}
                </div>

                {/* Details & Actions Column */}
                <div className="space-y-3.5 min-w-0">
                  <div className="space-y-1.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span
                        className={`chip ${
                          (STATUS_META[previewState.video.selection_status] || STATUS_META.unselected)
                            .cls
                        }`}
                      >
                        {
                          (STATUS_META[previewState.video.selection_status] || STATUS_META.unselected)
                            .label
                        }
                      </span>
                      <span className="text-[12px] text-[var(--muted)]">
                        @{previewState.video.author_username || '—'}
                      </span>
                      <span className="text-[12px] text-[var(--subtle)]">·</span>
                      <span className="text-[12px] text-[var(--muted)]">
                        {profileNameOf(previewState.video.target_browser_id)}
                      </span>
                    </div>
                    <h4 className="text-[14.5px] font-semibold leading-snug break-words">
                      {previewState.video.title || previewState.video.tiktok_video_id}
                    </h4>
                  </div>

                  <div className="grid grid-cols-2 gap-2 p-3 rounded-[8px] bg-[var(--soft)] border border-[var(--line)] text-[12px] t2y-mono">
                    <div>
                      <span className="text-[var(--subtle)]">时长：</span>
                      {fmtDuration(previewState.result?.duration || previewState.video.duration)}
                    </div>
                    <div>
                      <span className="text-[var(--subtle)]">播放：</span>
                      {fmtNum(previewState.video.play_count)}
                    </div>
                    <div>
                      <span className="text-[var(--subtle)]">发布日期：</span>
                      {fmtDate(previewState.video.create_time)}
                    </div>
                    <div>
                      <span className="text-[var(--subtle)]">文件大小：</span>
                      {previewState.result
                        ? `${previewState.result.file_size_mb} MB`
                        : previewState.loading
                        ? '加载中…'
                        : '—'}
                    </div>
                    {(previewState.result?.width > 0 || previewState.video.width > 0) && (
                      <div>
                        <span className="text-[var(--subtle)]">分辨率：</span>
                        {previewState.result?.width || previewState.video.width}×
                        {previewState.result?.height || previewState.video.height}
                      </div>
                    )}
                    <div className="truncate col-span-2">
                      <span className="text-[var(--subtle)]">视频 ID：</span>
                      {previewState.video.tiktok_video_id}
                    </div>
                    {previewState.result?.filename && (
                      <div className="truncate col-span-2 text-[11px] text-[var(--muted)]">
                        缓存文件：data/downloads/{previewState.result.filename}
                      </div>
                    )}
                  </div>

                  {previewState.video.description && (
                    <div className="space-y-1">
                      <div className="text-[11.5px] font-medium text-[var(--muted)]">原始文案</div>
                      <div className="p-2.5 rounded-[8px] border border-[var(--line)] bg-[var(--surface)] max-h-28 overflow-y-auto whitespace-pre-wrap break-words text-[12px] leading-relaxed text-[var(--muted)]">
                        {previewState.video.description}
                      </div>
                    </div>
                  )}

                  {/* Primary Download / File Actions */}
                  <div className="flex flex-wrap items-center gap-2 pt-1">
                    <button
                      type="button"
                      onClick={handleDownloadPreviewVideo}
                      disabled={previewState.loading || previewState.downloading || Boolean(previewState.error)}
                      className="btn-primary"
                    >
                      {previewState.downloading ? (
                        <Loader2 className="w-4 h-4 animate-spin" />
                      ) : (
                        <Download className="w-4 h-4" />
                      )}
                      {previewState.downloading ? '正在准备下载…' : '下载无水印 MP4'}
                    </button>
                    <button
                      type="button"
                      onClick={handleOpenDownloadsDir}
                      className="btn-secondary"
                    >
                      <FolderOpen className="w-4 h-4" />
                      打开下载目录
                    </button>
                    {previewState.video.video_url && (
                      <button
                        type="button"
                        onClick={() => handleOpenOriginalUrl(previewState.video.video_url)}
                        className="btn-ghost btn-compact"
                      >
                        <ExternalLink className="w-3.5 h-3.5" />
                        原链接
                      </button>
                    )}
                  </div>

                  {/* Quick Single-Video Queue Actions */}
                  <div className="pt-3 border-t border-[var(--line)] space-y-1.5">
                    <div className="text-[11.5px] font-medium text-[var(--muted)]">快捷调度</div>
                    <div className="flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        disabled={previewActionBusy}
                        onClick={() => handleSingleVideoAction(previewState.video, 'queue')}
                        className="btn-secondary btn-compact"
                      >
                        <Play className="w-3.5 h-3.5" />
                        加入待发
                      </button>
                      <button
                        type="button"
                        disabled={previewActionBusy}
                        onClick={() => handleSingleVideoAction(previewState.video, 'immediate')}
                        className="btn-secondary btn-compact"
                      >
                        <Send className="w-3.5 h-3.5" />
                        立即发布
                      </button>
                      <button
                        type="button"
                        disabled={previewActionBusy}
                        onClick={() => handleSingleVideoAction(previewState.video, 'skip')}
                        className="btn-ghost btn-compact"
                      >
                        <SkipForward className="w-3.5 h-3.5" />
                        跳过
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
});

export default BacklogView;
