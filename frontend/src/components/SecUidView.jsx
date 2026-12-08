import React, { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowRight,
  CheckCircle2,
  Clock,
  Copy,
  Link2,
  Plus,
  Radar,
  RefreshCw,
  Square,
  XCircle,
} from 'lucide-react';
import { api } from '../api';
import { bufferSecUidJobSnapshot, claimSecUidBufferedSnapshot } from '../liveStores';
import {
  formatTikTokAccessProbe,
  maskProxyDisplay,
  resolveSecUidProxyMode,
  shouldApplySecUidJobUpdate,
  summarizeSecUidJob,
} from '../taskPresentation.js';
import { InfoTip } from './Tooltip';

function renderRowStatus(item) {
  const status = item?.status;
  if (status === 'pending') {
    return (
      <span className="chip">
        <Clock className="w-3 h-3" />
        排队中
      </span>
    );
  }
  if (status === 'running') {
    return (
      <span className="chip chip-blue">
        <RefreshCw className="w-3 h-3 animate-spin" />
        解析中…
      </span>
    );
  }
  if (status === 'success') {
    return (
      <span className="chip chip-green">
        <CheckCircle2 className="w-3 h-3" />
        成功
      </span>
    );
  }
  if (status === 'cancelled') {
    return <span className="chip chip-amber">已取消</span>;
  }
  return (
    <span className="inline-flex items-center gap-1 text-[var(--red)] text-[12px]">
      <XCircle className="w-3.5 h-3.5 shrink-0" />
      {item?.error || '失败'}
    </span>
  );
}

const SecUidView = memo(function SecUidView({
  profiles,
  settings,
  onRefresh,
  onNavigate,
  notify,
  secuidJobUpdate = null,
}) {
  const [rawInput, setRawInput] = useState('');
  const [proxyOverride, setProxyOverride] = useState('');
  const [concurrency, setConcurrency] = useState(5);
  const [running, setRunning] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [binding, setBinding] = useState(false);
  const [jobState, setJobState] = useState(null);
  const [elapsedSeconds, setElapsedSeconds] = useState(0);
  const [targetProfileId, setTargetProfileId] = useState('');
  const [lastBoundInfo, setLastBoundInfo] = useState(null);
  const [testingAccess, setTestingAccess] = useState(false);
  const [accessProbe, setAccessProbe] = useState(null);
  const [openingCollector, setOpeningCollector] = useState(false);

  const activeJobIdRef = useRef(null);
  const jobStateRef = useRef(null);
  const notifiedJobsRef = useRef(new Set());
  const startedAtMsRef = useRef(0);
  const prevProfilesLenRef = useRef(profiles.length);
  const wsSnapshotBufferRef = useRef(new Map());

  useEffect(() => {
    setTargetProfileId((prev) => {
      if (profiles.length === 0) return '';
      if (prev && profiles.some((p) => String(p.id) === String(prev))) {
        return prev;
      }
      if (prev === '' && prevProfilesLenRef.current > 0) {
        return '';
      }
      return String(profiles[0].id);
    });
    prevProfilesLenRef.current = profiles.length;
  }, [profiles]);

  const applyIncomingJob = useCallback((incoming, { forceReset = false } = {}) => {
    if (!incoming || !incoming.job_id) return false;
    const current = forceReset ? null : jobStateRef.current;
    if (!shouldApplySecUidJobUpdate(current, incoming)) {
      return false;
    }
    jobStateRef.current = incoming;
    setJobState(incoming);
    return true;
  }, []);

  // Elapsed timer (250ms while running)
  useEffect(() => {
    if (!running) return undefined;
    const updateElapsed = () => {
      const base = startedAtMsRef.current || Date.now();
      setElapsedSeconds(Math.max(0, (Date.now() - base) / 1000));
    };
    updateElapsed();
    const timer = setInterval(updateElapsed, 250);
    return () => clearInterval(timer);
  }, [running]);

  // Handle terminal job transitions & once-per-job notification
  useEffect(() => {
    if (!jobState || !jobState.job_id) return;
    if (jobState.status === 'completed' || jobState.status === 'cancelled') {
      setRunning(false);
      setCancelling(false);
      if (startedAtMsRef.current > 0) {
        setElapsedSeconds(Math.max(0, (Date.now() - startedAtMsRef.current) / 1000));
      }
      if (!notifiedJobsRef.current.has(jobState.job_id)) {
        notifiedJobsRef.current.add(jobState.job_id);
        const summary = summarizeSecUidJob(jobState);
        if (jobState.status === 'cancelled') {
          notify(
            `解析已停止：已完成 ${summary.completed} / ${summary.total}（成功 ${summary.successCount}，已取消 ${summary.cancelledCount}）`,
            'warn'
          );
        } else {
          notify(
            summary.successCount > 0
              ? `解析完成：成功 ${summary.successCount} / ${summary.total}，点击「一键绑定」即可绑定至窗口`
              : `解析完成：成功 0 / ${summary.total}，请查看下方失败原因`,
            summary.successCount > 0 ? 'success' : 'warn'
          );
        }
      }
    }
  }, [jobState, notify]);

  // WebSocket live updates filtered by activeJobIdRef.current (with pre-HTTP buffer)
  useEffect(() => {
    if (!secuidJobUpdate || !secuidJobUpdate.job_id) return;
    if (activeJobIdRef.current && secuidJobUpdate.job_id === activeJobIdRef.current) {
      applyIncomingJob(secuidJobUpdate);
      return;
    }
    if (!activeJobIdRef.current) {
      bufferSecUidJobSnapshot(
        wsSnapshotBufferRef.current,
        secuidJobUpdate,
        shouldApplySecUidJobUpdate
      );
    }
  }, [secuidJobUpdate, applyIncomingJob]);

  // Single-flight 600ms fallback/reconciliation polling while running
  const activeJobId = jobState?.job_id || '';
  useEffect(() => {
    if (!running || !activeJobId) return undefined;
    let disposed = false;
    let timerId = null;
    let inFlight = false;

    const scheduleNext = () => {
      if (disposed) return;
      timerId = setTimeout(pollOnce, 600);
    };

    const pollOnce = async () => {
      if (disposed || inFlight) return;
      inFlight = true;
      try {
        const latest = await api.getSecUidJob(activeJobId);
        if (disposed) return;
        if (activeJobIdRef.current === activeJobId) {
          applyIncomingJob(latest);
        }
      } catch (err) {
        if (disposed) return;
        if (err?.status === 404 || /404|not found|不存在/i.test(String(err?.message || ''))) {
          disposed = true;
          setRunning(false);
          setCancelling(false);
          if (!notifiedJobsRef.current.has(activeJobId)) {
            notifiedJobsRef.current.add(activeJobId);
            notify('解析任务已失效或服务已重启', 'warn');
          }
          return;
        }
      } finally {
        inFlight = false;
        if (!disposed) {
          scheduleNext();
        }
      }
    };

    scheduleNext();
    return () => {
      disposed = true;
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    };
  }, [running, activeJobId, applyIncomingJob, notify]);

  const handleFetch = async () => {
    const lines = rawInput
      .split('\n')
      .map((l) => l.trim())
      .filter(Boolean);
    if (lines.length === 0) {
      notify('请输入至少一个 TikTok 用户名或主页链接', 'warn');
      return;
    }
    const parsedConc = Math.round(Number(concurrency));
    const safeConc = Number.isFinite(parsedConc) && parsedConc >= 1 ? Math.min(20, parsedConc) : 5;
    if (safeConc !== Number(concurrency)) {
      setConcurrency(safeConc);
    }

    setRunning(true);
    setCancelling(false);
    setLastBoundInfo(null);
    startedAtMsRef.current = Date.now();
    setElapsedSeconds(0);
    activeJobIdRef.current = null;
    jobStateRef.current = null;
    wsSnapshotBufferRef.current.clear();
    setJobState(null);

    try {
      const created = await api.createSecUidJob({
        inputs: lines,
        proxy_url: proxyOverride.trim() || null,
        concurrency: safeConc,
      });
      const merged = claimSecUidBufferedSnapshot(
        wsSnapshotBufferRef.current,
        created,
        shouldApplySecUidJobUpdate
      );
      activeJobIdRef.current = merged.job_id;
      applyIncomingJob(merged, { forceReset: true });
      setRunning(merged.status === 'running');
    } catch (err) {
      setRunning(false);
      notify(err.message, 'error');
    }
  };

  const handleCancel = async () => {
    const jobId = activeJobIdRef.current || jobState?.job_id;
    if (!jobId || cancelling) return;
    setCancelling(true);
    try {
      const res = await api.cancelSecUidJob(jobId);
      applyIncomingJob(res);
    } catch (err) {
      if (err?.status === 404 || /404|not found|不存在/i.test(String(err?.message || ''))) {
        setRunning(false);
        setCancelling(false);
        if (!notifiedJobsRef.current.has(jobId)) {
          notifiedJobsRef.current.add(jobId);
          notify('解析任务已失效或服务已重启', 'warn');
        }
      } else {
        notify(err.message, 'error');
        setCancelling(false);
      }
    }
  };

  const results = jobState?.items || [];
  const summary = useMemo(() => summarizeSecUidJob(jobState), [jobState]);
  const successItems = results.filter((r) => r.status === 'success' && r.sec_uid);

  const proxyInfo = useMemo(
    () => resolveSecUidProxyMode(proxyOverride, settings?.proxy_url || ''),
    [proxyOverride, settings?.proxy_url]
  );
  const globalProxyTip = maskProxyDisplay(settings?.proxy_url || '') || '直连';
  const configuredCollectorBid = String(settings?.tiktok_collector_browser_id || '').trim();
  const configuredCollectorProfile = useMemo(
    () =>
      configuredCollectorBid
        ? profiles.find((p) => String(p.browser_id || '').trim() === configuredCollectorBid) || null
        : null,
    [configuredCollectorBid, profiles]
  );
  const primaryChannelLabel = configuredCollectorBid
    ? `主通道 · 比特浏览器 (${
        configuredCollectorProfile?.name || configuredCollectorBid.slice(0, 8)
      })`
    : '主通道 · 比特浏览器 (自动)';
  const proxyModeLabel =
    proxyInfo.mode === 'override'
      ? `临时代理（跳过比特浏览器）· ${proxyInfo.display}`
      : proxyInfo.mode === 'global'
      ? `备用代理 · ${proxyInfo.display}`
      : '备用 · 直连';

  const handleCopyText = async (text, label) => {
    try {
      await navigator.clipboard.writeText(text);
      notify(label, 'success');
    } catch {
      notify('复制失败，请手动选中复制', 'warn');
    }
  };

  const handleTestAccess = async () => {
    if (testingAccess) return;
    setTestingAccess(true);
    setAccessProbe(null);
    const trimmedOverride = proxyOverride.trim();
    try {
      const payload = trimmedOverride
        ? { mode: 'proxy', proxy_url: trimmedOverride, sample_username: 'tiktok' }
        : { mode: 'auto', sample_username: 'tiktok' };
      const res = await api.testTikTokAccess(payload);
      setAccessProbe(res);
      notify(
        res.message || (res.ok ? '采集通道可用' : '采集通道检测异常'),
        res.ok ? 'success' : res.category === 'risk_control' ? 'warn' : 'error'
      );
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setTestingAccess(false);
    }
  };

  const formattedAccessProbe = useMemo(
    () => formatTikTokAccessProbe(accessProbe),
    [accessProbe]
  );

  const handleOpenCollectorProfile = async (profileId) => {
    if (!profileId || openingCollector) return;
    setOpeningCollector(true);
    try {
      await api.openProfile(profileId);
      notify('已打开可见采集窗口，请在窗口中测试访问 tiktok.com、过滑块或登录 1 个小号', 'info');
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setOpeningCollector(false);
    }
  };

  const handleBindToProfile = async () => {
    if (!targetProfileId) {
      notify('请选择目标指纹浏览器窗口', 'warn');
      return;
    }
    if (successItems.length === 0) {
      notify('暂无成功获取的 secUid 可绑定', 'warn');
      return;
    }
    setBinding(true);
    try {
      const res = await api.bindSecUid({
        profile_id: Number(targetProfileId),
        creators: successItems.map((r) => ({
          sec_uid: r.sec_uid,
          username: r.username,
          display_name: r.display_name || '',
          avatar_url: r.avatar_url || '',
          video_count: r.video_count || 0,
        })),
      });
      const prof = profiles.find((p) => String(p.id) === String(targetProfileId));
      setLastBoundInfo({
        profileName: prof?.name || prof?.browser_id || `窗口 #${targetProfileId}`,
        added: res.result.added,
        updated: res.result.updated,
      });
      notify(`绑定成功：新增 ${res.result.added} 个博主，更新 ${res.result.updated} 个`, 'success');
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setBinding(false);
    }
  };

  return (
    <div className="space-y-5">
      {/* Page Header */}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-[28px] font-bold tracking-tight leading-tight">TikTok获取助手</h1>
          <p className="text-[13px] text-[var(--muted)] mt-1">TikTok 账号解析与窗口绑定</p>
        </div>
        {profiles.length === 0 && onNavigate && (
          <button
            type="button"
            onClick={() => onNavigate('profiles')}
            className="btn-secondary btn-compact"
          >
            先去同步窗口
          </button>
        )}
      </div>

      {/* Batch Input Panel */}
      <section className="panel" data-tour="secuid-input">
        <div className="panel-head">
          <div className="flex items-center gap-2 flex-wrap">
            <h2 className="text-[15px] font-semibold">批量输入</h2>
            {proxyInfo.mode !== 'override' && (
              <span
                className="chip chip-blue t2y-mono"
                title="优先使用比特浏览器常驻采集窗口（留空临时代理时生效）"
              >
                {primaryChannelLabel}
              </span>
            )}
            <span
              className={`chip t2y-mono ${
                proxyInfo.mode === 'override' ? 'chip-amber' : ''
              }`}
              title={proxyModeLabel}
            >
              {proxyModeLabel}
            </span>
          </div>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={handleTestAccess}
              disabled={testingAccess || running}
              className="btn-ghost btn-compact"
              title={
                proxyInfo.mode === 'override'
                  ? '检测当前填写的临时代理能否免登录访问 TikTok'
                  : '检测比特浏览器常驻采集窗口 / 当前全局配置能否免登录访问 TikTok'
              }
            >
              <RefreshCw className={`w-3.5 h-3.5 ${testingAccess ? 'animate-spin' : ''}`} />
              {testingAccess ? '检测中…' : '检测采集通道'}
            </button>
            <button
              type="button"
              onClick={() =>
                setRawInput('@ridhztempesto\nhttps://www.tiktok.com/@mrbeast\nkhaby.lame')
              }
              className="btn-ghost btn-compact"
            >
              <Plus className="w-3.5 h-3.5" />
              填入示例
            </button>
          </div>
        </div>
        <div className="panel-body space-y-4">
          {formattedAccessProbe && (
            <div className="rounded-[8px] border border-[var(--line)] bg-[var(--soft)] px-3 py-2 flex flex-wrap items-start justify-between gap-2 text-[12px]">
              <div className="space-y-1 min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span
                    className={`chip ${
                      formattedAccessProbe.tone === 'ok'
                        ? 'chip-green'
                        : formattedAccessProbe.tone === 'warn'
                        ? 'chip-amber'
                        : 'chip-red'
                    }`}
                  >
                    {formattedAccessProbe.statusLabel}
                  </span>
                  <span className="chip t2y-mono">{formattedAccessProbe.channelLabel}</span>
                  {formattedAccessProbe.msTokenLabel && (
                    <span className="chip t2y-mono">{formattedAccessProbe.msTokenLabel}</span>
                  )}
                  {formattedAccessProbe.latencyLabel && (
                    <span className="chip t2y-mono">{formattedAccessProbe.latencyLabel}</span>
                  )}
                </div>
                {formattedAccessProbe.message && (
                  <p className="text-[var(--text)] leading-snug">{formattedAccessProbe.message}</p>
                )}
                {formattedAccessProbe.advice && (
                  <p className="text-[11.5px] text-[var(--muted)] leading-snug">
                    {formattedAccessProbe.advice}
                  </p>
                )}
              </div>
              <div className="flex items-center gap-2 shrink-0">
                {!formattedAccessProbe.ok && accessProbe?.profile_id && (
                  <button
                    type="button"
                    onClick={() => handleOpenCollectorProfile(accessProbe.profile_id)}
                    disabled={openingCollector}
                    className="btn-secondary btn-compact"
                  >
                    {openingCollector ? '打开中…' : '打开采集窗口'}
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setAccessProbe(null)}
                  className="text-[11.5px] text-[var(--muted)] hover:text-[var(--text)]"
                >
                  收起
                </button>
              </div>
            </div>
          )}
          <div className="space-y-1.5">
            <div className="flex items-center gap-1.5 text-[12px] font-semibold">
              <label htmlFor="secuid-input">用户名或 TikTok 主页链接</label>
              <InfoTip content="每行输入一条，支持纯用户名、@用户名或完整主页链接；保持比特浏览器运行时会自动借用访客会话完成解析" />
            </div>
            <textarea
              id="secuid-input"
              rows={5}
              value={rawInput}
              onChange={(e) => setRawInput(e.target.value)}
              placeholder={'每行一条，例如：\n@ridhztempesto\nhttps://www.tiktok.com/@mrbeast'}
              className="input-field t2y-mono text-[12.5px] leading-relaxed"
            />
          </div>

          <div className="flex flex-wrap items-end gap-3">
            <div className="flex-1 min-w-[220px] space-y-1">
              <div className="flex items-center gap-1.5 text-[12px] font-semibold text-[var(--muted)]">
                <label htmlFor="secuid-proxy" className="text-[var(--text)]">
                  临时代理
                </label>
                <InfoTip
                  content={`仅本次查询生效，留空则沿用全局代理（当前：${globalProxyTip}）`}
                />
              </div>
              <input
                id="secuid-proxy"
                value={proxyOverride}
                onChange={(e) => setProxyOverride(e.target.value)}
                placeholder="socks5://127.0.0.1:10808（留空使用全局设置）"
                className="input-field t2y-mono text-[12.5px]"
              />
            </div>

            <div className="w-28 space-y-1">
              <div className="flex items-center gap-1.5 text-[12px] font-semibold text-[var(--muted)]">
                <label htmlFor="secuid-conc" className="text-[var(--text)]">
                  并发数
                </label>
                <InfoTip content="同时发起解析的线程数，允许 1–20" />
              </div>
              <input
                id="secuid-conc"
                type="number"
                min="1"
                max="20"
                value={concurrency}
                onChange={(e) => setConcurrency(e.target.value)}
                className="input-field t2y-mono"
              />
            </div>

            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={handleFetch}
                disabled={running}
                className="btn-primary"
              >
                <Radar className={`w-4 h-4 ${running ? 'animate-spin' : ''}`} />
                {running ? '正在解析…' : '开始批量获取'}
              </button>

              {running && (
                <button
                  type="button"
                  onClick={handleCancel}
                  disabled={cancelling || !activeJobId}
                  className="btn-danger"
                >
                  <Square className="w-3.5 h-3.5" />
                  {cancelling ? '正在停止…' : '停止解析'}
                </button>
              )}
            </div>
          </div>
        </div>
      </section>

      {/* Results & Quick Bind Panel */}
      <section className="panel overflow-hidden">
        <div className="panel-head flex-wrap gap-3">
          <div className="flex items-center gap-2 shrink-0">
            <h2 className="text-[15px] font-semibold">获取结果</h2>
            {results.length > 0 && (
              <span className="chip t2y-mono">
                成功 {successItems.length} / {results.length}
              </span>
            )}
          </div>

          <div className="flex items-center gap-2 flex-nowrap">
            <select
              value={targetProfileId}
              onChange={(e) => setTargetProfileId(e.target.value)}
              className="input-field w-44"
            >
              <option value="">选择目标窗口…</option>
              {profiles.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name || p.browser_id}
                </option>
              ))}
            </select>

            <button
              type="button"
              onClick={() =>
                handleCopyText(
                  successItems.map((r) => r.sec_uid).join('\n'),
                  `已复制 ${successItems.length} 条 secUid`
                )
              }
              disabled={successItems.length === 0}
              className="btn-secondary shrink-0 whitespace-nowrap"
            >
              <Copy className="w-3.5 h-3.5" />
              复制全部
            </button>

            <button
              type="button"
              onClick={handleBindToProfile}
              disabled={!targetProfileId || successItems.length === 0 || binding}
              className="btn-primary shrink-0 whitespace-nowrap"
            >
              <Link2 className="w-3.5 h-3.5" />
              {binding ? '绑定中…' : '一键绑定'}
            </button>
          </div>
        </div>

        {(running || jobState) && (
          <div className="px-5 py-3 border-b border-[var(--line)] bg-[var(--soft)] space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
              <div className="flex items-center gap-2 text-[var(--text)] font-medium">
                <span>
                  已完成 {summary.completed} / {summary.total} · 成功 {summary.successCount}
                </span>
                {summary.failedCount > 0 && (
                  <span className="text-[var(--red)]">· 失败 {summary.failedCount}</span>
                )}
                {summary.cancelledCount > 0 && (
                  <span className="text-[var(--amber)]">· 已取消 {summary.cancelledCount}</span>
                )}
                {running && jobState?.stage_message && (
                  <span className="text-[11.5px] font-normal text-[var(--muted)]">
                    · {jobState.stage_message}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-3 t2y-mono text-[var(--muted)]">
                <span>{summary.percent}%</span>
                <span>耗时 {elapsedSeconds.toFixed(1)}s</span>
              </div>
            </div>
            <div className="t2y-progress">
              <div
                className="t2y-progress-fill"
                style={{
                  width: `${summary.percent}%`,
                  background:
                    jobState?.status === 'cancelled'
                      ? 'var(--amber)'
                      : jobState?.status === 'completed'
                      ? summary.successCount > 0
                        ? 'var(--green)'
                        : 'var(--red)'
                      : 'var(--blue)',
                }}
              />
            </div>
            {jobState?.cdp_warning && (
              <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-[11.5px] text-[var(--amber)]">
                <span className="leading-snug min-w-0 flex-1">{jobState.cdp_warning}</span>
                {jobState?.collector_profile_id && (
                  <button
                    type="button"
                    onClick={() => handleOpenCollectorProfile(jobState.collector_profile_id)}
                    disabled={openingCollector}
                    className="btn-secondary btn-compact shrink-0"
                  >
                    {openingCollector ? '打开中…' : '打开采集窗口'}
                  </button>
                )}
              </div>
            )}
          </div>
        )}

        {lastBoundInfo && (
          <div className="px-5 py-2.5 bg-[var(--green-bg)] border-b border-[var(--line)] flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
            <span className="text-[var(--green)] font-medium flex items-center gap-1.5">
              <CheckCircle2 className="w-4 h-4 shrink-0" />
              已绑定到「{lastBoundInfo.profileName}」（新增 {lastBoundInfo.added} / 更新 {lastBoundInfo.updated}）
            </span>
            {onNavigate && (
              <button
                type="button"
                onClick={() => onNavigate('backlog')}
                className="btn-secondary btn-compact"
              >
                前往历史存量库拉取视频
                <ArrowRight className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        )}

        <div className="overflow-x-auto">
          {results.length === 0 ? (
            <div className="py-12 text-center text-[13px] text-[var(--muted)]">
              {running ? '正在创建解析任务…' : '暂无结果，点击「开始批量获取」后将展示在这里'}
            </div>
          ) : (
            <table className="t2y-table">
              <thead>
                <tr>
                  <th>标准化用户名</th>
                  <th>状态</th>
                  <th>作品数</th>
                  <th>secUid</th>
                </tr>
              </thead>
              <tbody>
                {results.map((r, i) => (
                  <tr key={`${r.raw_input || ''}-${i}`}>
                    <td>
                      <div className="font-semibold">
                        {r.username ? `@${r.username}` : r.raw_input}
                      </div>
                      {r.display_name && (
                        <div className="text-[11px] text-[var(--muted)]">{r.display_name}</div>
                      )}
                    </td>
                    <td>{renderRowStatus(r)}</td>
                    <td className="t2y-mono">{r.video_count || 0}</td>
                    <td>
                      {r.sec_uid ? (
                        <button
                          type="button"
                          onClick={() => handleCopyText(r.sec_uid, '已复制该条 secUid')}
                          className="t2y-mono text-[11.5px] text-left break-all max-w-md px-1.5 py-0.5 rounded hover:bg-[var(--hover)] transition-colors"
                        >
                          {r.sec_uid}
                        </button>
                      ) : (
                        <span className="text-[var(--subtle)]">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </section>
    </div>
  );
});

export default SecUidView;
