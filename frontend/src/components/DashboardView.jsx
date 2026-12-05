import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  CheckCircle2,
  Download,
  ListChecks,
  Play,
  RefreshCw,
  Search,
  Square,
  Trash2,
  Users,
  Video,
} from 'lucide-react';
import { api } from '../api';

const LEVEL_STYLES = {
  INFO: 'text-sky-400',
  SUCCESS: 'text-emerald-400',
  WARN: 'text-amber-400',
  ERROR: 'text-rose-400 font-semibold',
};

const LEVEL_BADGES = {
  INFO: 'bg-sky-500/15 text-sky-400 border-sky-500/30',
  SUCCESS: 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30',
  WARN: 'bg-amber-500/15 text-amber-400 border-amber-500/30',
  ERROR: 'bg-rose-500/15 text-rose-400 border-rose-500/30',
};

export default function DashboardView({ stats, scheduler, logs, profiles, onRefresh, onClearLogs, notify }) {
  const [busy, setBusy] = useState(false);
  const [levelFilter, setLevelFilter] = useState('ALL');
  const [browserFilter, setBrowserFilter] = useState('');
  const [keyword, setKeyword] = useState('');
  const [autoScroll, setAutoScroll] = useState(true);
  const logEndRef = useRef(null);

  const filteredLogs = useMemo(() => {
    return logs.filter((entry) => {
      if (levelFilter !== 'ALL' && entry.level !== levelFilter) return false;
      if (browserFilter && entry.browser_id !== browserFilter) return false;
      if (keyword) {
        const kw = keyword.toLowerCase();
        const hay = `${entry.message} ${entry.profile_name} ${entry.browser_id} ${entry.module}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
  }, [logs, levelFilter, browserFilter, keyword]);

  useEffect(() => {
    if (autoScroll && logEndRef.current) {
      logEndRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  }, [filteredLogs.length, autoScroll]);

  const handleToggleEngine = async () => {
    setBusy(true);
    try {
      if (scheduler.running) {
        await api.stopScheduler();
        notify('全自动监控与搬运引擎已停止', 'warn');
      } else {
        await api.startScheduler();
        notify('全自动监控与搬运引擎已启动', 'success');
      }
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setBusy(false);
    }
  };

  const handlePollNow = async () => {
    setBusy(true);
    try {
      const res = await api.pollNow();
      const r = res.result || {};
      notify(
        `新视频检测完成：新增入队 ${r.new_enqueued || 0} 条，新建基线 ${r.baselines_set || 0} 个`,
        'success'
      );
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setBusy(false);
    }
  };

  const handleDispatchBacklog = async () => {
    setBusy(true);
    try {
      const res = await api.dispatchBacklog();
      notify(`存量配额调度完成：本次入队 ${res.dispatched || 0} 条`, 'info');
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setBusy(false);
    }
  };

  const handleClear = async () => {
    await api.clearLogs();
    onClearLogs();
  };

  return (
    <div className="space-y-5">
      {/* Top Action Control Bar */}
      <div className="card p-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <div
            className={`h-3 w-3 rounded-full ${
              scheduler.running ? 'bg-emerald-500 animate-pulse' : 'bg-slate-400'
            }`}
          />
          <div>
            <h2 className="text-base font-semibold">全自动监控搬运控制台</h2>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              {scheduler.running
                ? `运行中 · 当前并发执行窗口 ${scheduler.active_workers || 0} 个`
                : '引擎已暂停 · 点击右侧按钮启动实时监控与历史配额调度'}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={handleToggleEngine}
            disabled={busy}
            className={scheduler.running ? 'btn-danger' : 'btn-success'}
          >
            {scheduler.running ? <Square className="w-4 h-4" /> : <Play className="w-4 h-4" />}
            {scheduler.running ? '停止全自动任务' : '启动全自动任务'}
          </button>
          <button onClick={handlePollNow} disabled={busy} className="btn-primary">
            <RefreshCw className={`w-4 h-4 ${busy ? 'animate-spin' : ''}`} />
            立即检测一次新视频
          </button>
          <button onClick={handleDispatchBacklog} disabled={busy} className="btn-secondary">
            <ListChecks className="w-4 h-4" />
            立即执行存量配额调度
          </button>
        </div>
      </div>

      {/* KPI Metric Cards */}
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-3.5">
        <div className="card p-4">
          <div className="flex items-center justify-between text-xs text-slate-500 dark:text-slate-400">
            <span>已启用窗口</span>
            <Activity className="w-4 h-4 text-indigo-500" />
          </div>
          <div className="mt-2 text-2xl font-bold">
            {stats.enabled_profiles || 0}
            <span className="text-xs font-normal text-slate-400 ml-1">/ {stats.total_profiles || 0}</span>
          </div>
        </div>

        <div className="card p-4">
          <div className="flex items-center justify-between text-xs text-slate-500 dark:text-slate-400">
            <span>账号健康状态</span>
            <CheckCircle2 className="w-4 h-4 text-emerald-500" />
          </div>
          <div className="mt-2 flex items-center gap-2 text-xs font-medium">
            <span className="px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-500">
              正常 {stats.normal_accounts || 0}
            </span>
            <span className="px-2 py-0.5 rounded bg-slate-500/15 text-slate-400">
              未登 {stats.not_logged_in_accounts || 0}
            </span>
            <span className="px-2 py-0.5 rounded bg-rose-500/15 text-rose-500">
              异常 {stats.abnormal_accounts || 0}
            </span>
          </div>
        </div>

        <div className="card p-4">
          <div className="flex items-center justify-between text-xs text-slate-500 dark:text-slate-400">
            <span>监控 TikTok 博主</span>
            <Users className="w-4 h-4 text-sky-500" />
          </div>
          <div className="mt-2 text-2xl font-bold">{stats.monitored_creators || 0}</div>
        </div>

        <div className="card p-4">
          <div className="flex items-center justify-between text-xs text-slate-500 dark:text-slate-400">
            <span>今日已发布 Shorts</span>
            <Video className="w-4 h-4 text-emerald-500" />
          </div>
          <div className="mt-2 text-2xl font-bold text-emerald-500">{stats.today_published || 0}</div>
        </div>

        <div className="card p-4">
          <div className="flex items-center justify-between text-xs text-slate-500 dark:text-slate-400">
            <span>待发队列 / 存量待发</span>
            <ListChecks className="w-4 h-4 text-amber-500" />
          </div>
          <div className="mt-2 text-2xl font-bold">
            {stats.active_queue || 0}
            <span className="text-xs font-normal text-slate-400 ml-1">
              (存量 {stats.backlog_queued_videos || 0})
            </span>
          </div>
        </div>
      </div>

      {/* Live Color-Coded Log Console */}
      <div className="card overflow-hidden flex flex-col">
        <div className="p-3.5 border-b border-slate-200 dark:border-slate-800 flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex items-center gap-2">
            <span className="font-semibold text-sm">实时彩色日志控制台</span>
            <span className="text-xs px-2 py-0.5 rounded-full bg-slate-100 dark:bg-slate-800 text-slate-500">
              {filteredLogs.length} 条
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <div className="flex rounded-lg border border-slate-200 dark:border-slate-700 overflow-hidden text-xs">
              {['ALL', 'INFO', 'SUCCESS', 'WARN', 'ERROR'].map((lvl) => (
                <button
                  key={lvl}
                  onClick={() => setLevelFilter(lvl)}
                  className={`px-2.5 py-1 font-medium transition-colors ${
                    levelFilter === lvl
                      ? 'bg-indigo-600 text-white'
                      : 'bg-white dark:bg-slate-900 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
                  }`}
                >
                  {lvl}
                </button>
              ))}
            </div>

            <select
              value={browserFilter}
              onChange={(e) => setBrowserFilter(e.target.value)}
              className="input-field py-1 text-xs w-40"
            >
              <option value="">全部窗口</option>
              {profiles.map((p) => (
                <option key={p.browser_id} value={p.browser_id}>
                  {p.name || p.browser_id}
                </option>
              ))}
            </select>

            <div className="relative">
              <Search className="w-3.5 h-3.5 absolute left-2.5 top-2 text-slate-400" />
              <input
                type="text"
                value={keyword}
                onChange={(e) => setKeyword(e.target.value)}
                placeholder="关键词搜索..."
                className="input-field py-1 pl-8 text-xs w-44"
              />
            </div>

            <label className="flex items-center gap-1.5 text-xs text-slate-500 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={autoScroll}
                onChange={(e) => setAutoScroll(e.target.checked)}
                className="accent-indigo-600"
              />
              自动滚屏
            </label>

            <button onClick={handleClear} className="btn-secondary py-1 px-2.5 text-xs" title="清空当前日志">
              <Trash2 className="w-3.5 h-3.5" />
              清空
            </button>
            <a
              href={api.exportLogsUrl()}
              download="zidongbanyun_logs.txt"
              className="btn-secondary py-1 px-2.5 text-xs"
            >
              <Download className="w-3.5 h-3.5" />
              导出
            </a>
          </div>
        </div>

        <div className="bg-slate-950 text-slate-200 font-mono text-xs p-3 h-[420px] overflow-y-auto space-y-1">
          {filteredLogs.length === 0 ? (
            <div className="h-full flex items-center justify-center text-slate-500">
              暂无匹配日志记录...
            </div>
          ) : (
            filteredLogs.map((entry) => (
              <div
                key={entry.id}
                className="flex items-start gap-2 leading-relaxed hover:bg-slate-900/70 px-1.5 py-0.5 rounded"
              >
                <span className="text-slate-500 shrink-0">{entry.timestamp}</span>
                <span
                  className={`shrink-0 px-1.5 py-0 rounded border text-[10px] ${
                    LEVEL_BADGES[entry.level] || LEVEL_BADGES.INFO
                  }`}
                >
                  {entry.level}
                </span>
                {(entry.profile_name || entry.browser_id) && (
                  <span className="text-indigo-400 shrink-0">
                    [{entry.profile_name || entry.browser_id}]
                  </span>
                )}
                <span className={`${LEVEL_STYLES[entry.level] || 'text-slate-200'} break-all`}>
                  {entry.message}
                </span>
              </div>
            ))
          )}
          <div ref={logEndRef} />
        </div>
      </div>
    </div>
  );
}
