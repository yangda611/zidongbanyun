import React, { memo, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import {
  Activity,
  AlertTriangle,
  Archive,
  ArrowRight,
  Clock,
  Download,
  Monitor,
  Play,
  Radar,
  Search,
  ShieldCheck,
  Square,
  Terminal,
  Trash2,
  Users,
  Video,
} from 'lucide-react';
import { api } from '../api';
import { logStore } from '../liveStores';
import { getPollNowToast, getSchedulerLoopErrors } from '../taskPresentation.js';
import QuickStartWizard from './QuickStartWizard';
import { Tooltip } from './Tooltip';

const LOG_LEVEL_COLORS = {
  INFO: 'text-[#a7c7e9]',
  SUCCESS: 'text-[#a9dbb3]',
  WARN: 'text-[#efd192]',
  ERROR: 'text-[#efa7a2]',
};

const DashboardView = memo(function DashboardView({
  stats,
  scheduler,
  profiles,
  onRefresh,
  onNavigate,
  showOnboarding,
  onboardingCompleted,
  onOnboardingComplete,
  onToggleOnboarding,
  onOpenTutorial,
  ffmpegInstallProgress,
  notify,
}) {
  const logs = useSyncExternalStore(logStore.subscribe, logStore.getSnapshot, logStore.getSnapshot);
  const [busy, setBusy] = useState(false);
  const [levelFilter, setLevelFilter] = useState('ALL');
  const [browserFilter, setBrowserFilter] = useState('');
  const [keyword, setKeyword] = useState('');
  const [autoScroll, setAutoScroll] = useState(true);
  const [readiness, setReadiness] = useState({ doneCount: 0, total: 5 });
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

  const lastLog = filteredLogs[filteredLogs.length - 1];
  const lastLogToken = lastLog
    ? lastLog.id ?? `${lastLog.timestamp || ''}-${lastLog.module || ''}-${lastLog.message || ''}`
    : null;

  useEffect(() => {
    if (autoScroll && logEndRef.current) {
      logEndRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  }, [lastLogToken, filteredLogs.length, autoScroll]);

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
      const { message, type } = getPollNowToast(res.result);
      notify(message, type);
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
    try {
      await api.clearLogs();
      logStore.clear();
      notify('实时运行日志已清空', 'info');
    } catch (err) {
      notify(err.message || '清空日志失败', 'error');
    }
  };

  const handleExportLogs = async () => {
    try {
      const blobUrl = await api.fetchBlobUrl(api.exportLogsUrl());
      const a = document.createElement('a');
      a.href = blobUrl;
      a.download = 't2y_logs.txt';
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
    } catch (err) {
      notify(err.message || '导出日志失败', 'error');
    }
  };

  const running = Boolean(scheduler?.running);
  const loopErrors = getSchedulerLoopErrors(scheduler);

  return (
    <div className="space-y-5">
      {/* Page Header */}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-[28px] font-bold tracking-tight leading-tight">总览与实时监控</h1>
          <p className="text-[13px] text-[var(--muted)] mt-1">
            TikTok <span className="mx-1 text-[var(--subtle)]">→</span> YouTube Shorts
          </p>
        </div>
      </div>

      {/* First-Run 5-Step Guided Onboarding (auto-hides once completed) */}
      <QuickStartWizard
        stats={stats}
        scheduler={scheduler}
        onNavigate={onNavigate}
        onRefresh={onRefresh}
        notify={notify}
        visible={showOnboarding}
        onboardingCompleted={onboardingCompleted}
        onComplete={onOnboardingComplete}
        onDismiss={onToggleOnboarding}
        onOpenTutorial={onOpenTutorial}
        onReadinessChange={setReadiness}
        ffmpegInstallProgress={ffmpegInstallProgress}
      />

      {/* Engine Control Bar */}
      <section className="panel p-4" data-tour="dashboard-engine">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-[8px] bg-[var(--soft)] border border-[var(--line)] flex items-center justify-center text-[var(--text)] shrink-0">
              <Activity className="w-5 h-5" strokeWidth={1.75} />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h2 className="text-[15px] font-semibold">自动任务引擎</h2>
                <span className={`chip ${running ? 'chip-green' : ''}`}>
                  <i className={`live-dot ${running ? 'running' : ''}`} />
                  {running ? '运行中' : '已暂停'}
                </span>
              </div>
              <div className="t2y-mono text-[11px] text-[var(--muted)] mt-0.5">
                {running
                  ? `并发执行窗口 ${scheduler.active_workers || 0} 个 · 定时监控与存量调度`
                  : '定时监控与存量调度待命'}
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={onToggleOnboarding}
              className="btn-secondary btn-compact"
            >
              <ShieldCheck className="w-3.5 h-3.5" />
              <span>{readiness.doneCount === 5 ? '环境就绪' : '环境自检'}</span>
              <span className="t2y-mono text-[11px] text-[var(--muted)]">
                {readiness.doneCount}/5
              </span>
            </button>

            <Tooltip content="立即轮询全部已启用博主，首次监控只建基线，后续新发布自动高优入队">
              <button
                type="button"
                onClick={handlePollNow}
                disabled={busy}
                className="btn-secondary"
              >
                <Radar className={`w-4 h-4 ${busy ? 'animate-spin' : ''}`} />
                检测新视频
              </button>
            </Tooltip>

            <Tooltip content="按各窗口的时间窗、间隔与存量配额，立即触发一次历史待发视频调度">
              <button
                type="button"
                onClick={handleDispatchBacklog}
                disabled={busy}
                className="btn-secondary"
              >
                <Clock className="w-4 h-4" />
                存量调度
              </button>
            </Tooltip>

            <button
              type="button"
              onClick={handleToggleEngine}
              disabled={busy}
              className={running ? 'btn-danger' : 'btn-primary'}
            >
              {running ? <Square className="w-3.5 h-3.5" /> : <Play className="w-3.5 h-3.5" />}
              {running ? '停止全自动任务' : '启动全自动任务'}
            </button>
          </div>
        </div>

        {!running && loopErrors.length > 0 && (
          <div className="mt-3 pt-3 border-t border-[var(--line)]">
            <div className="rounded-[8px] border border-[var(--red)]/35 bg-[var(--red-bg)] px-3.5 py-2.5 text-[12.5px] space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 font-semibold text-[var(--red)]">
                  <AlertTriangle className="w-4 h-4 shrink-0" />
                  后台调度循环异常退出，引擎已自动停止
                </span>
                <button
                  type="button"
                  onClick={() => onNavigate('settings')}
                  className="btn-secondary btn-compact"
                >
                  检查系统配置
                </button>
              </div>
              <ul className="space-y-1 text-[12px] text-[var(--text)]">
                {loopErrors.map((loop) => (
                  <li key={loop.key} className="break-all">
                    <span className="font-semibold">{loop.label}</span>
                    <span className="t2y-mono text-[11px] text-[var(--muted)] ml-1">
                      ({loop.key})
                    </span>
                    ：<span className="text-[var(--red)]">{loop.lastError}</span>
                  </li>
                ))}
              </ul>
              <div className="text-[11.5px] text-[var(--muted)]">
                请先核查相关配置并修复异常后，再点击右上角「启动全自动任务」重新启动引擎。
              </div>
            </div>
          </div>
        )}
      </section>

      {/* 5 KPI Cards */}
      <section className="grid grid-cols-2 lg:grid-cols-5 gap-3">
        <article className="panel p-4 flex flex-col justify-between gap-2">
          <span className="flex items-center gap-1.5 text-[12px] font-medium text-[var(--muted)]">
            <Monitor className="w-3.5 h-3.5" />
            已启用窗口
          </span>
          <div className="t2y-mono text-[26px] font-bold tracking-tight leading-none">
            {stats.enabled_profiles || 0}
            <span className="text-[13px] font-medium text-[var(--muted)] ml-1">
              / {stats.total_profiles || 0}
            </span>
          </div>
          <div className="text-[11px] text-[var(--muted)]">启用 / 已同步</div>
        </article>

        <article className="panel p-4 flex flex-col justify-between gap-2">
          <span className="flex items-center gap-1.5 text-[12px] font-medium text-[var(--muted)]">
            <ShieldCheck className="w-3.5 h-3.5" />
            账号健康
          </span>
          <div className="t2y-mono text-[26px] font-bold tracking-tight leading-none">
            {stats.normal_accounts || 0}
            <span className="text-[13px] font-medium text-[var(--muted)] ml-1">
              / {stats.total_profiles || 0}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-1">
            <span className="chip chip-green">正常 {stats.normal_accounts || 0}</span>
            <span className="chip chip-amber">未登 {stats.not_logged_in_accounts || 0}</span>
            <span className="chip chip-red">异常 {stats.abnormal_accounts || 0}</span>
          </div>
        </article>

        <article className="panel p-4 flex flex-col justify-between gap-2">
          <span className="flex items-center gap-1.5 text-[12px] font-medium text-[var(--muted)]">
            <Users className="w-3.5 h-3.5" />
            监控 TikTok 博主
          </span>
          <div className="t2y-mono text-[26px] font-bold tracking-tight leading-none">
            {stats.monitored_creators || 0}
          </div>
          <div className="text-[11px] text-[var(--muted)]">启用窗口已绑定博主</div>
        </article>

        <article className="panel p-4 flex flex-col justify-between gap-2">
          <span className="flex items-center gap-1.5 text-[12px] font-medium text-[var(--muted)]">
            <Video className="w-3.5 h-3.5" />
            今日已发布 Shorts
          </span>
          <div className="t2y-mono text-[26px] font-bold tracking-tight leading-none text-[var(--green)]">
            {stats.today_published || 0}
          </div>
          <div className="text-[11px] text-[var(--muted)]">今日累计成功</div>
        </article>

        <article className="panel p-4 flex flex-col justify-between gap-2">
          <span className="flex items-center gap-1.5 text-[12px] font-medium text-[var(--muted)]">
            <Archive className="w-3.5 h-3.5" />
            待发队列 / 存量
          </span>
          <div className="t2y-mono text-[26px] font-bold tracking-tight leading-none">
            {stats.active_queue || 0}
            <span className="text-[13px] font-medium text-[var(--muted)] ml-1">
              / {stats.backlog_queued_videos || 0}
            </span>
          </div>
          <div className="text-[11px] text-[var(--muted)]">执行队列 / 存量待发</div>
        </article>
      </section>

      {/* Terminal Live Log Console */}
      <section className="t2y-terminal">
        <div className="t2y-terminal-bar flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-[14px] font-semibold">
            <Terminal className="w-4 h-4 text-[#a9dbb3]" />
            <span>实时运行日志</span>
          </div>
          <span className="t2y-mono text-[11px] text-[#a9dbb3] flex items-center gap-1.5">
            <i className={`live-dot ${running ? 'running' : ''}`} />
            {running ? '实时监听' : '监听待命'}
          </span>
        </div>

        <div className="px-3.5 py-2 border-b border-[var(--terminal-line)] bg-[var(--terminal-top)] flex flex-wrap items-center gap-2">
          <div className="inline-flex items-center gap-0.5 p-0.5 rounded-[6px] bg-[#181b19] border border-[#373b38]">
            {['ALL', 'INFO', 'SUCCESS', 'WARN', 'ERROR'].map((lvl) => (
              <button
                key={lvl}
                type="button"
                onClick={() => setLevelFilter(lvl)}
                className={`px-2 py-1 rounded-[4px] t2y-mono text-[11px] font-semibold transition-colors ${
                  levelFilter === lvl
                    ? 'bg-[#393e3a] text-[#f0f3f0]'
                    : 'text-[#9ba59d] hover:text-[#e2e8e2]'
                }`}
              >
                {lvl}
              </button>
            ))}
          </div>

          <select
            value={browserFilter}
            onChange={(e) => setBrowserFilter(e.target.value)}
            className="h-[29px] px-2 rounded-[6px] bg-[#1b1e1c] border border-[#444b45] text-[#d5ddd7] text-[11.5px] focus:outline-none"
          >
            <option value="">全部窗口</option>
            {profiles.map((p) => (
              <option key={p.browser_id} value={p.browser_id}>
                {p.name || p.browser_id}
              </option>
            ))}
          </select>

          <div className="relative">
            <Search className="w-3.5 h-3.5 text-[#8a948c] absolute left-2.5 top-1/2 -translate-y-1/2" />
            <input
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              placeholder="搜索关键词"
              className="h-[29px] w-40 pl-7 pr-2 rounded-[6px] bg-[#1b1e1c] border border-[#444b45] text-[#e2e8e2] placeholder-[#8a948c] text-[11.5px] focus:outline-none"
            />
          </div>

          <div className="ml-auto flex items-center gap-2">
            <label className="inline-flex items-center gap-1.5 text-[11px] text-[#b4beb6] cursor-pointer select-none">
              <input
                type="checkbox"
                checked={autoScroll}
                onChange={(e) => setAutoScroll(e.target.checked)}
                className="accent-[#90b79a]"
              />
              自动滚动
            </label>
            <button
              type="button"
              onClick={handleExportLogs}
              className="inline-flex items-center gap-1 h-[28px] px-2.5 rounded-[6px] border border-[#3a403b] text-[#e2e8e2] hover:bg-[#353a36] text-[11.5px] font-medium transition-colors"
            >
              <Download className="w-3.5 h-3.5" />
              导出
            </button>
            <button
              type="button"
              onClick={handleClear}
              className="inline-flex items-center justify-center w-[28px] h-[28px] rounded-[6px] border border-[#3a403b] text-[#d5ddd7] hover:bg-[#353a36] transition-colors"
              aria-label="清空日志"
            >
              <Trash2 className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        <div className="h-[340px] overflow-y-auto px-3.5 py-2.5 t2y-mono text-[12px] leading-[1.8] space-y-0.5">
          {filteredLogs.length === 0 ? (
            <div className="h-full flex items-center justify-center text-[#7d877f] text-[12.5px]">
              暂无匹配日志
            </div>
          ) : (
            filteredLogs.map((entry, idx) => (
              <div
                key={entry.id ?? `${entry.timestamp}-${entry.module || ''}-${idx}`}
                className="grid grid-cols-[136px_64px_minmax(0,1fr)] gap-2 items-baseline hover:bg-white/[0.03] px-1 rounded"
              >
                <span className="text-[#8d978f] text-[11px] shrink-0">
                  {entry.timestamp?.replace('T', ' ').slice(0, 19)}
                </span>
                <span
                  className={`font-semibold text-[11px] ${
                    LOG_LEVEL_COLORS[entry.level] || 'text-[#d5ddd7]'
                  }`}
                >
                  {entry.level}
                </span>
                <span className="break-all">
                  {(entry.profile_name || entry.browser_id) && (
                    <span className="text-[#a5b5aa] mr-1.5">
                      [{entry.profile_name || entry.browser_id}]
                    </span>
                  )}
                  <span className={entry.level === 'ERROR' ? 'text-[#efa7a2]' : 'text-[#e2e8e2]'}>
                    {entry.message}
                  </span>
                </span>
              </div>
            ))
          )}
          <div ref={logEndRef} />
        </div>

        <div className="px-3.5 py-1.5 border-t border-[var(--terminal-line)] bg-[var(--terminal-top)] flex items-center justify-between t2y-mono text-[11px] text-[var(--terminal-muted)]">
          <span>
            {filteredLogs.length} / {logs.length} 条日志
          </span>
          <span>UTF-8 · T2Y Console</span>
        </div>
      </section>

      {/* Bottom Overview: Profiles Snapshot */}
      <section className="panel overflow-hidden">
        <div className="panel-head">
          <h2 className="text-[14px] font-semibold">窗口概况</h2>
          <button
            type="button"
            onClick={() => onNavigate('profiles')}
            className="btn-ghost btn-compact"
          >
            管理窗口
            <ArrowRight className="w-3.5 h-3.5" />
          </button>
        </div>
        {profiles.length === 0 ? (
          <div className="py-8 text-center text-[13px] text-[var(--muted)]">
            暂无窗口，请先同步比特浏览器或新建窗口
          </div>
        ) : (
          <div className="divide-y divide-[var(--line)]">
            {profiles.slice(0, 4).map((p) => {
              const st = p.account_status || 'unknown';
              const chipCls =
                st === 'normal'
                  ? 'chip-green'
                  : st === 'not_logged_in'
                  ? 'chip-amber'
                  : st === 'abnormal'
                  ? 'chip-red'
                  : '';
              const label =
                st === 'normal'
                  ? '正常'
                  : st === 'not_logged_in'
                  ? '未登录'
                  : st === 'abnormal'
                  ? '异常'
                  : '未检测';
              return (
                <div
                  key={p.id}
                  className="px-4 py-2.5 flex items-center justify-between gap-3 hover:bg-[var(--soft)] transition-colors"
                >
                  <div className="flex items-center gap-3 min-w-0">
                    <span className="w-7 h-7 rounded-[6px] bg-[var(--soft)] border border-[var(--line)] flex items-center justify-center text-[var(--muted)] shrink-0">
                      <Monitor className="w-3.5 h-3.5" />
                    </span>
                    <div className="min-w-0">
                      <div className="text-[13px] font-semibold truncate">
                        {p.name || p.browser_id}
                      </div>
                      <div className="text-[11px] text-[var(--muted)] truncate">
                        {p.account_channel_name || p.channel_name || '未关联频道'} · 绑定 {(p.creators || []).length} 位博主
                      </div>
                    </div>
                  </div>
                  <Tooltip content={p.account_status_detail || ''}>
                    <span className={`chip ${chipCls}`}>
                      <i className="live-dot" />
                      {label}
                    </span>
                  </Tooltip>
                </div>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
});

export default DashboardView;
