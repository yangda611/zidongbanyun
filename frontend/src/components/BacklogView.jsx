import React, { useEffect, useState } from 'react';
import {
  CheckSquare,
  Clock,
  DownloadCloud,
  Eye,
  Heart,
  LayoutGrid,
  List,
  Play,
  RefreshCw,
  Search,
  Send,
  SkipForward,
  Square,
} from 'lucide-react';
import { api } from '../api';

const STATUS_MAP = {
  unselected: { label: '未勾选', cls: 'bg-slate-500/15 text-slate-400 border-slate-500/30' },
  queued: { label: '待发队列', cls: 'bg-indigo-500/15 text-indigo-400 border-indigo-500/30' },
  published: { label: '已发布', cls: 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30' },
  skipped: { label: '已跳过', cls: 'bg-amber-500/15 text-amber-400 border-amber-500/30' },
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
  if (!ts) return '-';
  return new Date(ts * 1000).toISOString().slice(0, 10);
}

export default function BacklogView({ profiles, initialBrowserId = '', notify }) {
  const [creators, setCreators] = useState([]);
  const [videos, setVideos] = useState([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [fetching, setFetching] = useState(false);

  // Filters
  const [creatorId, setCreatorId] = useState('');
  const [targetBrowserId, setTargetBrowserId] = useState(initialBrowserId);
  const [statusFilter, setStatusFilter] = useState('all');
  const [keyword, setKeyword] = useState('');
  const [maxDuration, setMaxDuration] = useState('');
  const [minPlays, setMinPlays] = useState('');
  const [sortBy, setSortBy] = useState('newest_first');
  const [fetchCount, setFetchCount] = useState(50);
  const [viewMode, setViewMode] = useState('grid'); // grid | list

  // Selection & batch target
  const [selectedIds, setSelectedIds] = useState(new Set());
  const [batchTarget, setBatchTarget] = useState('');

  useEffect(() => {
    if (initialBrowserId) setTargetBrowserId(initialBrowserId);
  }, [initialBrowserId]);

  const loadCreators = async () => {
    try {
      const res = await api.listCreators();
      setCreators(res.items || []);
    } catch {
      // ignore
    }
  };

  const loadVideos = async () => {
    setLoading(true);
    try {
      const res = await api.listVideos({
        creator_id: creatorId || undefined,
        target_browser_id: targetBrowserId || undefined,
        selection_status: statusFilter,
        keyword,
        max_duration: maxDuration || undefined,
        min_plays: minPlays || undefined,
        sort_by: sortBy,
        limit: 300,
      });
      setVideos(res.items || []);
      setTotal(res.total || 0);
      setSelectedIds(new Set());
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadCreators();
  }, [profiles]);

  useEffect(() => {
    loadVideos();
  }, [creatorId, targetBrowserId, statusFilter, sortBy]);

  const handleFetchHistory = async () => {
    if (!creatorId && !targetBrowserId) {
      notify('请先选择一个 TikTok 博主或指纹浏览器窗口再拉取历史视频', 'warn');
      return;
    }
    setFetching(true);
    try {
      const payload = { count: Number(fetchCount) };
      if (creatorId) {
        payload.creator_id = Number(creatorId);
      } else {
        const prof = profiles.find((p) => p.browser_id === targetBrowserId);
        if (prof) payload.profile_id = prof.id;
      }
      const res = await api.fetchHistory(payload);
      notify(`历史视频拉取完成：新增 ${res.inserted} 条，更新 ${res.updated} 条`, 'success');
      await loadVideos();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setFetching(false);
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
    if (selectedIds.size === videos.length) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(videos.map((v) => v.id)));
    }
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
      notify(`已批量更新 ${res.updated} 条视频`, 'success');
      await loadVideos();
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleEnqueueImmediate = async () => {
    const ids = Array.from(selectedIds);
    if (ids.length === 0) {
      notify('请先勾选至少一条视频', 'warn');
      return;
    }
    try {
      const res = await api.enqueueVideos({ video_ids: ids, immediate: true });
      notify(`已立即加入实时发布队列 ${res.created} 条（跳过 ${res.skipped} 条）`, 'success');
      await loadVideos();
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleSingleUpdate = async (vid, patch) => {
    try {
      await api.batchUpdateVideos({ video_ids: [vid], ...patch });
      setVideos((prev) =>
        prev.map((item) => (item.id === vid ? { ...item, ...patch } : item))
      );
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  return (
    <div className="space-y-4">
      {/* Top Fetch & Filter Bar */}
      <div className="card p-4 space-y-3">
        <div className="flex flex-wrap items-center gap-2.5">
          <select
            value={creatorId}
            onChange={(e) => setCreatorId(e.target.value)}
            className="input-field w-52 text-xs"
          >
            <option value="">全部已绑定博主</option>
            {creators.map((c) => (
              <option key={c.id} value={c.id}>
                @{c.username || c.sec_uid.slice(0, 12)} ({c.profile_name || c.browser_id})
              </option>
            ))}
          </select>

          <select
            value={targetBrowserId}
            onChange={(e) => setTargetBrowserId(e.target.value)}
            className="input-field w-48 text-xs"
          >
            <option value="">全部目标窗口</option>
            {profiles.map((p) => (
              <option key={p.browser_id} value={p.browser_id}>
                {p.name || p.browser_id}
              </option>
            ))}
          </select>

          <select
            value={fetchCount}
            onChange={(e) => setFetchCount(Number(e.target.value))}
            className="input-field w-32 text-xs"
          >
            <option value={50}>拉取 50 条</option>
            <option value={100}>拉取 100 条</option>
            <option value={200}>拉取 200 条</option>
            <option value={500}>拉取 500 条</option>
          </select>

          <button onClick={handleFetchHistory} disabled={fetching} className="btn-primary text-xs">
            <DownloadCloud className={`w-4 h-4 ${fetching ? 'animate-bounce' : ''}`} />
            {fetching ? '正在拉取历史视频...' : '拉取 / 刷新历史视频'}
          </button>

          <div className="ml-auto flex items-center gap-1.5">
            <button
              onClick={() => setViewMode('grid')}
              className={`p-2 rounded-lg border ${
                viewMode === 'grid'
                  ? 'border-indigo-500 bg-indigo-500/15 text-indigo-400'
                  : 'border-slate-300 dark:border-slate-700 text-slate-400'
              }`}
              title="封面网格视图"
            >
              <LayoutGrid className="w-4 h-4" />
            </button>
            <button
              onClick={() => setViewMode('list')}
              className={`p-2 rounded-lg border ${
                viewMode === 'list'
                  ? 'border-indigo-500 bg-indigo-500/15 text-indigo-400'
                  : 'border-slate-300 dark:border-slate-700 text-slate-400'
              }`}
              title="列表视图"
            >
              <List className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* Search & Fine Filters */}
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <div className="relative flex-1 min-w-[200px]">
            <Search className="w-3.5 h-3.5 absolute left-2.5 top-2.5 text-slate-400" />
            <input
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && loadVideos()}
              placeholder="搜索标题 / 作者 / 视频 ID..."
              className="input-field pl-8 py-1.5 text-xs"
            />
          </div>

          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="input-field w-32 py-1.5 text-xs"
          >
            <option value="all">全部状态</option>
            <option value="unselected">未勾选</option>
            <option value="queued">待发队列</option>
            <option value="published">已发布</option>
            <option value="skipped">已跳过</option>
          </select>

          <input
            type="number"
            value={maxDuration}
            onChange={(e) => setMaxDuration(e.target.value)}
            placeholder="时长≤(秒)"
            className="input-field w-28 py-1.5 text-xs"
          />

          <input
            type="number"
            value={minPlays}
            onChange={(e) => setMinPlays(e.target.value)}
            placeholder="播放≥"
            className="input-field w-28 py-1.5 text-xs"
          />

          <select
            value={sortBy}
            onChange={(e) => setSortBy(e.target.value)}
            className="input-field w-36 py-1.5 text-xs"
          >
            <option value="newest_first">发布时间: 新→旧</option>
            <option value="oldest_first">发布时间: 旧→新</option>
            <option value="most_played">播放量: 高→低</option>
            <option value="most_liked">点赞数: 高→低</option>
            <option value="shortest_first">时长: 短→长</option>
          </select>

          <button onClick={loadVideos} className="btn-secondary py-1.5 text-xs">
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            筛选
          </button>
        </div>
      </div>

      {/* Batch Action Bar */}
      <div className="card px-4 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
        <div className="flex items-center gap-2">
          <button onClick={selectAll} className="btn-secondary py-1 px-2.5 text-xs">
            {selectedIds.size === videos.length && videos.length > 0 ? (
              <CheckSquare className="w-3.5 h-3.5 text-indigo-500" />
            ) : (
              <Square className="w-3.5 h-3.5" />
            )}
            全选 ({selectedIds.size}/{total})
          </button>
          <button onClick={invertSelect} className="btn-secondary py-1 px-2.5 text-xs">
            反选
          </button>
          <span className="text-slate-400">已勾选 {selectedIds.size} 条</span>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={() => handleBatchUpdate({ selection_status: 'queued' })}
            disabled={selectedIds.size === 0}
            className="btn-primary py-1 px-2.5 text-xs"
          >
            <Send className="w-3.5 h-3.5" />
            设为「要发」(按日配额)
          </button>
          <button
            onClick={handleEnqueueImmediate}
            disabled={selectedIds.size === 0}
            className="btn-success py-1 px-2.5 text-xs"
          >
            <Play className="w-3.5 h-3.5" />
            立即入队发布
          </button>
          <button
            onClick={() => handleBatchUpdate({ selection_status: 'skipped' })}
            disabled={selectedIds.size === 0}
            className="btn-secondary py-1 px-2.5 text-xs text-amber-500"
          >
            <SkipForward className="w-3.5 h-3.5" />
            批量「跳过不发」
          </button>

          <div className="flex items-center gap-1 pl-2 border-l border-slate-200 dark:border-slate-700">
            <select
              value={batchTarget}
              onChange={(e) => setBatchTarget(e.target.value)}
              className="input-field py-1 text-xs w-40"
            >
              <option value="">批量改目标账号...</option>
              {profiles.map((p) => (
                <option key={p.browser_id} value={p.browser_id}>
                  {p.name || p.browser_id}
                </option>
              ))}
            </select>
            <button
              onClick={() => batchTarget && handleBatchUpdate({ target_browser_id: batchTarget })}
              disabled={!batchTarget || selectedIds.size === 0}
              className="btn-secondary py-1 px-2.5 text-xs"
            >
              应用
            </button>
          </div>
        </div>
      </div>

      {/* Videos Grid or List */}
      {videos.length === 0 ? (
        <div className="card p-12 text-center text-slate-400 text-sm">
          暂无历史视频数据。请先选择已绑定的 TikTok 博主并点击「拉取 / 刷新历史视频」。
        </div>
      ) : viewMode === 'grid' ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-3.5">
          {videos.map((v) => {
            const checked = selectedIds.has(v.id);
            const st = STATUS_MAP[v.selection_status] || STATUS_MAP.unselected;
            return (
              <div
                key={v.id}
                className={`card overflow-hidden flex flex-col transition-all ${
                  checked ? 'ring-2 ring-indigo-500' : ''
                }`}
              >
                <div
                  onClick={() => toggleSelect(v.id)}
                  className="relative aspect-[9/12] max-h-56 bg-slate-900 cursor-pointer overflow-hidden group"
                >
                  {v.cover_url ? (
                    <img
                      src={v.cover_url}
                      alt={v.title}
                      loading="lazy"
                      className="w-full h-full object-cover group-hover:scale-105 transition-transform duration-300"
                    />
                  ) : (
                    <div className="w-full h-full flex items-center justify-center text-slate-600 text-xs">
                      无封面预览
                    </div>
                  )}
                  <div className="absolute top-2 left-2">
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => {}}
                      className="h-4 w-4 accent-indigo-600 rounded"
                    />
                  </div>
                  <span
                    className={`absolute top-2 right-2 px-2 py-0.5 rounded-full text-[11px] border backdrop-blur-sm ${st.cls}`}
                  >
                    {st.label}
                  </span>
                  <div className="absolute bottom-2 left-2 right-2 flex items-center justify-between text-[11px] text-white bg-black/60 backdrop-blur-sm px-2 py-1 rounded">
                    <span className="flex items-center gap-1">
                      <Clock className="w-3 h-3" /> {fmtDuration(v.duration)}
                    </span>
                    <span className="flex items-center gap-2">
                      <span className="flex items-center gap-0.5">
                        <Eye className="w-3 h-3" /> {fmtNum(v.play_count)}
                      </span>
                      <span className="flex items-center gap-0.5">
                        <Heart className="w-3 h-3" /> {fmtNum(v.digg_count)}
                      </span>
                    </span>
                  </div>
                </div>

                <div className="p-3 flex-1 flex flex-col justify-between gap-2 text-xs">
                  <div>
                    <div className="font-medium line-clamp-2 text-slate-900 dark:text-slate-100" title={v.title}>
                      {v.title || v.tiktok_video_id}
                    </div>
                    <div className="text-[11px] text-slate-400 mt-1 flex items-center justify-between">
                      <span>@{v.author_username || '-'}</span>
                      <span>{fmtDate(v.create_time)}</span>
                    </div>
                  </div>

                  <div className="space-y-1.5 pt-1 border-t border-slate-100 dark:border-slate-800">
                    <select
                      value={v.target_browser_id}
                      onChange={(e) => handleSingleUpdate(v.id, { target_browser_id: e.target.value })}
                      className="input-field py-1 text-[11px]"
                      title="指定目标发布账号"
                    >
                      <option value="">选择目标发布账号...</option>
                      {profiles.map((p) => (
                        <option key={p.browser_id} value={p.browser_id}>
                          目标: {p.name || p.browser_id}
                        </option>
                      ))}
                    </select>
                    <div className="flex gap-1.5">
                      <button
                        onClick={() => handleSingleUpdate(v.id, { selection_status: 'queued' })}
                        disabled={v.selection_status === 'published'}
                        className="flex-1 py-1 rounded bg-indigo-500/15 hover:bg-indigo-500/25 text-indigo-400 font-medium disabled:opacity-40"
                      >
                        要发
                      </button>
                      <button
                        onClick={() => handleSingleUpdate(v.id, { selection_status: 'skipped' })}
                        disabled={v.selection_status === 'published'}
                        className="flex-1 py-1 rounded bg-slate-500/15 hover:bg-slate-500/25 text-slate-400 font-medium disabled:opacity-40"
                      >
                        不发
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      ) : (
        <div className="card overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-50 dark:bg-slate-800/60 text-slate-500 uppercase">
              <tr>
                <th className="px-3 py-2.5 w-10">选</th>
                <th className="px-3 py-2.5">封面 / 标题</th>
                <th className="px-3 py-2.5">时长</th>
                <th className="px-3 py-2.5">发布日期</th>
                <th className="px-3 py-2.5">播放 / 点赞</th>
                <th className="px-3 py-2.5">状态</th>
                <th className="px-3 py-2.5">目标指纹浏览器账号</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {videos.map((v) => {
                const st = STATUS_MAP[v.selection_status] || STATUS_MAP.unselected;
                return (
                  <tr key={v.id} className="hover:bg-slate-50 dark:hover:bg-slate-800/40">
                    <td className="px-3 py-2.5">
                      <input
                        type="checkbox"
                        checked={selectedIds.has(v.id)}
                        onChange={() => toggleSelect(v.id)}
                        className="accent-indigo-600"
                      />
                    </td>
                    <td className="px-3 py-2.5">
                      <div className="flex items-center gap-2.5 max-w-md">
                        {v.cover_url ? (
                          <img src={v.cover_url} alt="" className="w-10 h-14 rounded object-cover shrink-0" />
                        ) : (
                          <div className="w-10 h-14 rounded bg-slate-800 shrink-0" />
                        )}
                        <div className="min-w-0">
                          <div className="font-medium truncate">{v.title}</div>
                          <div className="text-[11px] text-slate-400">@{v.author_username}</div>
                        </div>
                      </div>
                    </td>
                    <td className="px-3 py-2.5 font-mono">{fmtDuration(v.duration)}</td>
                    <td className="px-3 py-2.5 font-mono">{fmtDate(v.create_time)}</td>
                    <td className="px-3 py-2.5 font-mono">
                      {fmtNum(v.play_count)} / {fmtNum(v.digg_count)}
                    </td>
                    <td className="px-3 py-2.5">
                      <span className={`px-2 py-0.5 rounded-full border text-[11px] ${st.cls}`}>{st.label}</span>
                    </td>
                    <td className="px-3 py-2.5">
                      <select
                        value={v.target_browser_id}
                        onChange={(e) => handleSingleUpdate(v.id, { target_browser_id: e.target.value })}
                        className="input-field py-1 text-xs w-44"
                      >
                        <option value="">选择目标账号...</option>
                        {profiles.map((p) => (
                          <option key={p.browser_id} value={p.browser_id}>
                            {p.name || p.browser_id}
                          </option>
                        ))}
                      </select>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
