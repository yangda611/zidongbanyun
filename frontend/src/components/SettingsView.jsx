import React, { memo, useEffect, useRef, useState } from 'react';
import {
  Download,
  Edit3,
  FolderOpen,
  Globe,
  Plus,
  Radar,
  RefreshCw,
  Save,
  Sliders,
  Sparkles,
  Terminal,
  Trash2,
  Upload,
} from 'lucide-react';
import { api } from '../api';
import {
  formatCollectorProfileOption,
  formatProxyTestResult,
  formatTikTokAccessProbe,
  sanitizeBitBrowserPort,
} from '../taskPresentation.js';
import DedupForm, { DEFAULT_DEDUP_OPTS, normalizeDedupOptionsDraft } from './DedupForm';
import { InfoTip } from './Tooltip';

function numberOrDefault(value, fallback) {
  if (value === '' || value === null || value === undefined) return fallback;
  const parsed = Number(value);
  return Number.isNaN(parsed) ? fallback : parsed;
}

function previewPublishMetadata(pub) {
  const sampleTitle = 'Check @friend funny TikTok cat jump! #cats #viral';
  const sampleAuthor = 'ridhztempesto';
  const hashtags = (sampleTitle.match(/#\S+/g) || []).join(' ');
  let title = sampleTitle;
  if (pub.strip_mentions) {
    title = title.replace(/@[\w.-]+/g, '');
  }
  for (const rule of pub.sensitive_words || []) {
    if (rule?.find) {
      title = title.split(rule.find).join(rule.replace || '');
    }
  }
  title = title.replace(/\s{2,}/g, ' ').trim();
  if (pub.title_prefix) title = `${pub.title_prefix}${title}`;
  if (pub.title_suffix) title = `${title}${pub.title_suffix}`;
  if (pub.append_shorts_tag && !title.toLowerCase().includes('#shorts')) {
    title =
      title.length + 8 <= 100
        ? `${title} #Shorts`
        : `${title.slice(0, 92).trimEnd()} #Shorts`;
  }
  title = title.trim().slice(0, 100) || 'Shorts';

  let desc = String(pub.description_template || '{origin_title}')
    .replaceAll('{origin_title}', sampleTitle)
    .replaceAll('{author}', sampleAuthor)
    .replaceAll('{hashtags}', hashtags)
    .trim();
  for (const rule of pub.sensitive_words || []) {
    if (rule?.find) {
      desc = desc.split(rule.find).join(rule.replace || '');
    }
  }
  return { title, desc };
}

const SettingsView = memo(function SettingsView({
  settings,
  profiles = [],
  onSaved,
  ffmpegInstallProgress,
  appVersion = '1.0.0',
  updateInfo = null,
  checkingUpdate = false,
  onCheckUpdate,
  onOpenUpdateModal,
  notify,
}) {
  const [draft, setForm] = useState(null);
  const form = draft ?? settings;
  const isDirty = draft !== null;
  const [ffmpegInfo, setFfmpegInfo] = useState(null);
  const [saving, setSaving] = useState(false);
  const [testingBit, setTestingBit] = useState(false);
  const [testingProxy, setTestingProxy] = useState(false);
  const [proxyTestResult, setProxyTestResult] = useState(null);
  const [testingTikTokAccess, setTestingTikTokAccess] = useState(false);
  const [tiktokAccessResult, setTikTokAccessResult] = useState(null);
  const [openingCollector, setOpeningCollector] = useState(false);
  const [testingLlm, setTestingLlm] = useState(false);
  const [llmPreview, setLlmPreview] = useState(null);
  const [uploadingPip, setUploadingPip] = useState(false);
  const [installingFfmpeg, setInstallingFfmpeg] = useState(false);
  const [cleaningCache, setCleaningCache] = useState(false);
  const pipFileRef = useRef(null);
  const ruleSeqRef = useRef(0);
  const ruleKeyMapRef = useRef(new WeakMap());

  const getRuleKey = (rule) => {
    if (rule && typeof rule === 'object') {
      if (rule._key) return rule._key;
      let key = ruleKeyMapRef.current.get(rule);
      if (!key) {
        key = `sw-${++ruleSeqRef.current}`;
        ruleKeyMapRef.current.set(rule, key);
      }
      return key;
    }
    return `sw-${++ruleSeqRef.current}`;
  };

  const loadFfmpeg = async () => {
    try {
      const info = await api.getFfmpegStatus();
      setFfmpegInfo(info);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    loadFfmpeg();
  }, []);

  if (!form) return null;

  const pub = form.publish_options || {};
  const llm = form.llm || {};
  const updatePub = (patch) => setForm({ ...form, publish_options: { ...pub, ...patch } });
  const updateLlm = (patch) => {
    const nextLlm = { ...llm, ...patch };
    const nextPub =
      'enabled' in patch ? { ...pub, llm_rewrite_enabled: Boolean(patch.enabled) } : pub;
    setForm({ ...form, llm: nextLlm, publish_options: nextPub });
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      const cleanRules = Array.isArray(form.publish_options?.sensitive_words)
        ? form.publish_options.sensitive_words.map((r) => ({
            find: String(r?.find ?? ''),
            replace: String(r?.replace ?? ''),
          }))
        : [];
      const nextPub = {
        ...(form.publish_options || {}),
        sensitive_words: cleanRules,
        schedule_delay_minutes: Math.max(
          15,
          Math.min(43200, Math.round(numberOrDefault(form.publish_options?.schedule_delay_minutes, 60)))
        ),
      };
      const safePort = sanitizeBitBrowserPort(form.bitbrowser_port, 54345);
      const payload = {
        ...form,
        publish_options: nextPub,
        dedup_options: form.dedup_options ? normalizeDedupOptionsDraft(form.dedup_options) : form.dedup_options,
        poll_interval_minutes: Math.max(0, numberOrDefault(form.poll_interval_minutes, 12)),
        poll_jitter_minutes: Math.max(0, numberOrDefault(form.poll_jitter_minutes, 0)),
        bitbrowser_port: safePort,
        max_concurrent_browsers: Math.max(0, Math.min(10, numberOrDefault(form.max_concurrent_browsers, 2))),
        max_retries: Math.max(0, Math.min(10, numberOrDefault(form.max_retries, 3))),
        shorts_max_duration: Math.max(0, numberOrDefault(form.shorts_max_duration, 180)),
        cache_retention_days: Math.max(0, numberOrDefault(form.cache_retention_days, 7)),
        log_retention_days: Math.max(0, Math.min(365, numberOrDefault(form.log_retention_days, 7))),
      };
      const res = await api.updateSettings(payload);
      onSaved(res.settings);
      setForm((current) => (current === draft ? null : current));
      if (res.autostart_warning) {
        notify(`其余设置已保存，但${res.autostart_warning}`, 'warn');
      } else {
        notify('系统设置已保存生效', 'success');
      }
      await loadFfmpeg();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setSaving(false);
    }
  };

  const handleTestBit = async () => {
    setTestingBit(true);
    try {
      const safePort = sanitizeBitBrowserPort(form.bitbrowser_port, 54345);
      const res = await api.testBitBrowser(form.bitbrowser_host || '127.0.0.1', safePort);
      notify(
        res.ok ? `比特浏览器连接成功，共 ${res.total_profiles} 个窗口` : res.message,
        res.ok ? 'success' : 'error'
      );
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setTestingBit(false);
    }
  };

  const handleTestProxy = async () => {
    setTestingProxy(true);
    setProxyTestResult(null);
    try {
      const res = await api.testProxy(form.proxy_url || '');
      const formatted = formatProxyTestResult(res);
      setProxyTestResult(formatted);
      notify(formatted.toastMessage, formatted.toastType);
    } catch (err) {
      setProxyTestResult(null);
      notify(err.message, 'error');
    } finally {
      setTestingProxy(false);
    }
  };

  const handleTestTikTokAccess = async () => {
    setTestingTikTokAccess(true);
    setTikTokAccessResult(null);
    try {
      const res = await api.testTikTokAccess({
        mode: 'auto',
        browser_id: String(form.tiktok_collector_browser_id || '').trim(),
        proxy_url: form.proxy_url || '',
        host: form.bitbrowser_host || '127.0.0.1',
        port: sanitizeBitBrowserPort(form.bitbrowser_port, 54345),
        sample_username: 'tiktok',
      });
      setTikTokAccessResult(res);
      notify(
        res.message || (res.ok ? 'TikTok 采集通道就绪' : 'TikTok 采集通道检测未通过'),
        res.ok ? 'success' : res.category === 'risk_control' ? 'warn' : 'error'
      );
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setTestingTikTokAccess(false);
    }
  };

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

  const handleTestLlm = async () => {
    setTestingLlm(true);
    setLlmPreview(null);
    try {
      const res = await api.testLlm({
        sample_title: 'Check @friend funny TikTok cat jump! #cats #viral',
        llm,
      });
      if (res?.ok) {
        setLlmPreview(res);
        notify('LLM 标题改写测试成功', 'success');
      } else {
        notify(res?.message || 'LLM 标题改写测试失败', 'error');
      }
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setTestingLlm(false);
    }
  };

  const handleInstallFfmpeg = async () => {
    setInstallingFfmpeg(true);
    try {
      const res = await api.installFfmpeg();
      notify(`FFmpeg 安装完成（${res.encoder}）`, 'success');
      await loadFfmpeg();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setInstallingFfmpeg(false);
    }
  };

  const handleUploadPip = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setUploadingPip(true);
    try {
      const res = await api.uploadCustomPip(file);
      if (Array.isArray(res.pip_presets)) {
        setFfmpegInfo((current) => ({ ...current, pip_presets: res.pip_presets }));
      }
      await loadFfmpeg();
      notify(`已上传画中画素材：${res.filename || res.name || file.name}`, 'success');
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setUploadingPip(false);
      e.target.value = '';
    }
  };

  const handleCleanupCache = async () => {
    if (cleaningCache) return;
    setCleaningCache(true);
    try {
      const res = await api.cleanupCache();
      const removedLogs = Number(res.removed_logs || 0);
      const totalFreed = res.total_freed_mb ?? res.freed_mb ?? 0;
      const msg = removedLogs > 0
        ? `已清理 ${res.removed_files} 个缓存文件与 ${removedLogs} 个过期日志，共释放 ${totalFreed} MB`
        : `已清理 ${res.removed_files} 个缓存文件，释放 ${res.freed_mb} MB`;
      notify(msg, 'success');
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setCleaningCache(false);
    }
  };

  const preview = previewPublishMetadata(pub);
  const sensitiveWords = Array.isArray(pub.sensitive_words) ? pub.sensitive_words : [];

  return (
    <div className="space-y-5">
      <div>
        <h1 className="text-[28px] font-bold tracking-tight leading-tight">系统设置</h1>
        <p className="text-[13px] text-[var(--muted)] mt-1">本地连接、定时爬取、编码与发布规则</p>
      </div>

      <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
        {/* Card 1: BitBrowser, Proxy & Auto Polling */}
        <section className="panel">
          <div data-tour="settings-bitbrowser">
            <div className="panel-head">
              <h2 className="text-[15px] font-semibold flex items-center gap-2">
                <Globe className="w-4 h-4 text-[var(--muted)]" />
                比特浏览器与定时爬取
              </h2>
              <button
                type="button"
                onClick={handleTestBit}
                disabled={testingBit}
                className="btn-secondary btn-compact"
              >
                <Radar className={`w-3.5 h-3.5 ${testingBit ? 'animate-spin' : ''}`} />
                连接测试
              </button>
            </div>
            <div className="px-4 pt-4 pb-1 grid grid-cols-3 gap-3">
              <div className="col-span-2 space-y-1">
                <label className="text-[12px] font-semibold">比特浏览器地址</label>
                <input
                  value={form.bitbrowser_host ?? '127.0.0.1'}
                  onChange={(e) => setForm({ ...form, bitbrowser_host: e.target.value })}
                  placeholder="127.0.0.1"
                  className="input-field t2y-mono"
                />
              </div>
              <div className="space-y-1">
                <label className="text-[12px] font-semibold">端口</label>
                <input
                  type="number"
                  min="1"
                  max="65535"
                  value={form.bitbrowser_port ?? 54345}
                  onChange={(e) => setForm({ ...form, bitbrowser_port: e.target.value })}
                  onBlur={() =>
                    setForm((cur) =>
                      cur ? { ...cur, bitbrowser_port: sanitizeBitBrowserPort(cur.bitbrowser_port, 54345) } : cur
                    )
                  }
                  className="input-field t2y-mono"
                />
              </div>
            </div>
          </div>
          <div className="panel-body space-y-3.5">

            <div className="flex items-center justify-between gap-3 py-2 px-3 rounded-[8px] border border-[var(--line)] bg-[var(--soft)]">
              <div className="flex items-center gap-1.5 text-[12.5px] font-medium">
                <span>比特浏览器无头静默运行</span>
                <InfoTip content="开启后，TikTok 解析/拉取、YouTube 账号检测与自动上传均在后台无头模式执行，不弹出浏览器窗口；点击「打开浏览器」手动登录时仍会正常弹出可见窗口" />
              </div>
              <input
                type="checkbox"
                className="t2y-switch"
                checked={form.bitbrowser_headless !== false}
                onChange={(e) => setForm({ ...form, bitbrowser_headless: e.target.checked })}
              />
            </div>

            <div className="space-y-1.5" data-tour="settings-collector">
              <div className="flex items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 text-[12px] font-semibold">
                  <label htmlFor="tiktok-collector-select">TikTok 采集专用窗口</label>
                  <InfoTip content="留空则自动选择（优先复用已打开窗口，遇风控或超时会自动切换 1 次备用窗口）。多 YouTube 账号场景推荐单独建 1 个不登 YouTube 的比特浏览器窗口作为全局采集窗口，所有账号共用它，无需每个窗口都登 TikTok。" />
                </span>
                <button
                  type="button"
                  onClick={handleTestTikTokAccess}
                  disabled={testingTikTokAccess}
                  className="text-[11.5px] font-medium text-[var(--muted)] hover:text-[var(--text)] disabled:opacity-50"
                >
                  {testingTikTokAccess ? '检测中…' : '一键检测 TikTok 采集'}
                </button>
              </div>
              <select
                id="tiktok-collector-select"
                value={form.tiktok_collector_browser_id || ''}
                onChange={(e) =>
                  setForm({ ...form, tiktok_collector_browser_id: e.target.value })
                }
                className="input-field text-[12.5px]"
              >
                <option value="">自动选择（优先复用已打开窗口）</option>
                {form.tiktok_collector_browser_id &&
                  !profiles.some(
                    (p) => String(p.browser_id || '') === String(form.tiktok_collector_browser_id)
                  ) && (
                    <option value={form.tiktok_collector_browser_id}>
                      已保存窗口（未在当前列表） · {String(form.tiktok_collector_browser_id).slice(0, 12)}
                    </option>
                  )}
                {profiles.map((p) => (
                  <option key={p.browser_id} value={p.browser_id}>
                    {formatCollectorProfileOption(p)}
                  </option>
                ))}
              </select>
              {(() => {
                const probe = formatTikTokAccessProbe(tiktokAccessResult);
                if (!probe) return null;
                const chipClass =
                  probe.tone === 'ok'
                    ? 'chip-green'
                    : probe.tone === 'warn'
                    ? 'chip-amber'
                    : 'chip-red';
                return (
                  <div className="rounded-[8px] border border-[var(--line)] bg-[var(--soft)] p-2.5 space-y-1 text-[12px]">
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className={`chip ${chipClass}`}>{probe.statusLabel}</span>
                        <span className="chip t2y-mono">{probe.channelLabel}</span>
                        {probe.msTokenLabel && (
                          <span className="chip t2y-mono">{probe.msTokenLabel}</span>
                        )}
                        {probe.latencyLabel && (
                          <span className="chip t2y-mono">{probe.latencyLabel}</span>
                        )}
                      </div>
                      {!probe.ok && tiktokAccessResult?.profile_id && (
                        <button
                          type="button"
                          onClick={() => handleOpenCollectorProfile(tiktokAccessResult.profile_id)}
                          disabled={openingCollector}
                          className="btn-secondary btn-compact shrink-0"
                        >
                          {openingCollector ? '打开中…' : '打开采集窗口'}
                        </button>
                      )}
                    </div>
                    {probe.message && <p className="text-[var(--text)] leading-snug">{probe.message}</p>}
                    {probe.advice && (
                      <p className="text-[11.5px] text-[var(--muted)] leading-snug">{probe.advice}</p>
                    )}
                  </div>
                );
              })()}
            </div>

            <div className="space-y-1">
              <div className="flex items-center justify-between">
                <span className="flex items-center gap-1.5 text-[12px] font-semibold">
                  <label>全局网络代理</label>
                  <InfoTip content="支持 HTTP / HTTPS / SOCKS5；用于 TikTok 采集与视频下载，留空则直连" />
                </span>
                <button
                  type="button"
                  onClick={handleTestProxy}
                  disabled={testingProxy}
                  className="text-[11.5px] font-medium text-[var(--muted)] hover:text-[var(--text)]"
                >
                  {testingProxy ? '测试中…' : '测试代理'}
                </button>
              </div>
              <input
                value={form.proxy_url || ''}
                onChange={(e) => setForm({ ...form, proxy_url: e.target.value })}
                placeholder="socks5://127.0.0.1:10808 或 http://127.0.0.1:7897"
                className="input-field t2y-mono text-[12.5px]"
              />
              {proxyTestResult && (
                <div className="rounded-[8px] border border-[var(--line)] bg-[var(--soft)] p-2.5 space-y-1.5 text-[12px]">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span
                      className={`chip ${
                        proxyTestResult.tone === 'ok'
                          ? 'chip-green'
                          : proxyTestResult.tone === 'warn'
                          ? 'chip-amber'
                          : 'chip-red'
                      }`}
                    >
                      {proxyTestResult.categoryLabel}
                    </span>
                    <span className="chip t2y-mono">{proxyTestResult.category}</span>
                    {proxyTestResult.statusCode && (
                      <span className="chip t2y-mono">HTTP {proxyTestResult.statusCode}</span>
                    )}
                    {proxyTestResult.proxyUrl && (
                      <span className="chip t2y-mono">{proxyTestResult.proxyUrl}</span>
                    )}
                  </div>
                  <p className="text-[var(--text)] leading-snug">{proxyTestResult.message}</p>
                  {proxyTestResult.checks.length > 0 && (
                    <div className="flex flex-wrap gap-1.5 text-[11px] t2y-mono">
                      {proxyTestResult.checks.map((chk) => (
                        <span
                          key={chk.name}
                          className={`chip ${chk.ok ? 'chip-green' : 'chip-red'}`}
                          title={chk.error || chk.categoryLabel}
                        >
                          {chk.name}: {chk.ok ? 'OK' : chk.categoryLabel}
                          {chk.statusCode ? ` (${chk.statusCode})` : ''}
                          {chk.latencyMs !== null ? ` · ${chk.latencyMs}ms` : ''}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1">
                <div className="flex items-center gap-1.5 text-[12px] font-semibold">
                  <label>自动爬取间隔（分钟）</label>
                  <InfoTip content="启动全自动任务后，每隔该分钟数定时轮询一次已绑定 TikTok 博主的新作品（默认 12 分钟；若监控 20 位以上博主建议调回 20–30 分钟）。首次轮询只记录基线，之后新发布的作品会自动入队" />
                </div>
                <input
                  type="number"
                  min="0"
                  max="1440"
                  value={form.poll_interval_minutes ?? 12}
                  onChange={(e) =>
                    setForm({ ...form, poll_interval_minutes: e.target.value })
                  }
                  className="input-field t2y-mono"
                />
              </div>
              <div className="space-y-1">
                <div className="flex items-center gap-1.5 text-[12px] font-semibold">
                  <label>轮询随机抖动（分钟）</label>
                  <InfoTip content="在爬取间隔基础上随机加减该分钟数，避免固定整点请求触发风控" />
                </div>
                <input
                  type="number"
                  min="0"
                  max="120"
                  value={form.poll_jitter_minutes ?? 3}
                  onChange={(e) =>
                    setForm({ ...form, poll_jitter_minutes: e.target.value })
                  }
                  className="input-field t2y-mono"
                />
              </div>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1">
                <label className="text-[12px] font-semibold">最大并发窗口数</label>
                <input
                  type="number"
                  min="0"
                  max="10"
                  value={form.max_concurrent_browsers ?? 2}
                  onChange={(e) =>
                    setForm({ ...form, max_concurrent_browsers: e.target.value })
                  }
                  className="input-field t2y-mono"
                />
              </div>
              <div className="space-y-1">
                <label className="text-[12px] font-semibold">失败自动重试次数</label>
                <input
                  type="number"
                  min="0"
                  max="10"
                  value={form.max_retries ?? 3}
                  onChange={(e) => setForm({ ...form, max_retries: e.target.value })}
                  className="input-field t2y-mono"
                />
              </div>
            </div>

            <div className="space-y-1">
              <div className="flex items-center gap-1.5 text-[12px] font-semibold">
                <label>TikTok Cookie（可选）</label>
                <InfoTip content="通常留空即可——比特浏览器运行时系统会自动借用访客会话；仅在未开比特浏览器且直连被限流时才需手动填写" />
              </div>
              <input
                value={form.tiktok_cookie || ''}
                onChange={(e) => setForm({ ...form, tiktok_cookie: e.target.value })}
                placeholder="留空自动借用比特浏览器访客会话"
                className="input-field t2y-mono text-[12px]"
              />
            </div>
          </div>
        </section>

        {/* Card 2: FFmpeg, Shorts Filter & System Behavior */}
        <section className="panel">
          <div className="panel-head">
            <h2 className="text-[15px] font-semibold flex items-center gap-2">
              <Terminal className="w-4 h-4 text-[var(--muted)]" />
              FFmpeg 与系统运行
            </h2>
            {ffmpegInfo?.ffmpeg_found !== undefined && (
              <span className={`chip ${ffmpegInfo.ffmpeg_found ? 'chip-green' : 'chip-red'}`}>
                <i className="live-dot" />
                {ffmpegInfo.ffmpeg_found
                  ? ffmpegInfo.nvenc_available
                    ? 'NVENC 硬件加速'
                    : 'CPU 软编就绪'
                  : '未检测到 FFmpeg'}
              </span>
            )}
          </div>
          <div className="panel-body space-y-3.5">
            <div className="space-y-1">
              <label className="text-[12px] font-semibold">自定义 FFmpeg 路径（可选）</label>
              <input
                value={form.ffmpeg_path || ''}
                onChange={(e) => setForm({ ...form, ffmpeg_path: e.target.value })}
                placeholder="留空自动查找内置 tools/ffmpeg 或系统 PATH"
                className="input-field t2y-mono text-[12px]"
              />
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={handleInstallFfmpeg}
                disabled={installingFfmpeg}
                className="btn-secondary btn-compact"
              >
                <Download className="w-3.5 h-3.5" />
                {installingFfmpeg
                  ? `安装中 ${Math.round(ffmpegInstallProgress?.progress || 0)}%`
                  : '一键安装 FFmpeg'}
              </button>
              <button
                type="button"
                onClick={() => pipFileRef.current?.click()}
                disabled={uploadingPip}
                className="btn-secondary btn-compact"
              >
                <Upload className="w-3.5 h-3.5" />
                {uploadingPip ? '上传中…' : '上传画中画 MP4'}
              </button>
              <input
                ref={pipFileRef}
                type="file"
                accept=".mp4,video/mp4"
                className="hidden"
                onChange={handleUploadPip}
              />
              <button
                type="button"
                onClick={() =>
                  api
                    .openDataDir('data')
                    .then((res) => {
                      if (!res?.ok) notify(res?.message || `数据目录: ${res?.path || ''}`, 'info');
                    })
                    .catch((err) => notify(err.message, 'error'))
                }
                className="btn-ghost btn-compact"
              >
                <FolderOpen className="w-3.5 h-3.5" />
                打开数据目录
              </button>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 pt-2 border-t border-[var(--line)]">
              <div className="space-y-1">
                <label className="text-[12px] font-semibold">Shorts 最大时长（秒）</label>
                <input
                  type="number"
                  min="0"
                  max="600"
                  value={form.shorts_max_duration ?? 180}
                  onChange={(e) =>
                    setForm({ ...form, shorts_max_duration: e.target.value })
                  }
                  className="input-field t2y-mono"
                />
              </div>
              <div className="space-y-1">
                <div className="flex items-center justify-between">
                  <label className="text-[12px] font-semibold">缓存保留天数</label>
                  <button
                    type="button"
                    onClick={handleCleanupCache}
                    disabled={cleaningCache}
                    className="text-[11.5px] font-medium text-[var(--muted)] hover:text-[var(--text)] disabled:opacity-50"
                  >
                    {cleaningCache ? '清理中…' : '立即清理'}
                  </button>
                </div>
                <input
                  type="number"
                  min="0"
                  max="365"
                  value={form.cache_retention_days ?? 7}
                  onChange={(e) =>
                    setForm({ ...form, cache_retention_days: e.target.value })
                  }
                  className="input-field t2y-mono"
                />
              </div>
              <div className="space-y-1">
                <label className="text-[12px] font-semibold inline-flex items-center gap-1">
                  日志保留天数
                  <InfoTip content="每次启动及运行期间每 6 小时自动删除过期日志，总大小上限 50 MB（单日超过 20 MB 自动裁剪）；填 0 表示仅保留今日日志。" />
                </label>
                <input
                  type="number"
                  min="0"
                  max="365"
                  value={form.log_retention_days ?? 7}
                  onChange={(e) =>
                    setForm({ ...form, log_retention_days: e.target.value })
                  }
                  className="input-field t2y-mono"
                />
              </div>
            </div>

            <div className="space-y-2.5 pt-2 border-t border-[var(--line)] text-[12.5px]">
              <div className="flex items-center justify-between">
                <span>仅采集竖屏视频（高 &gt; 宽）</span>
                <input
                  type="checkbox"
                  className="t2y-switch"
                  checked={Boolean(form.shorts_vertical_only)}
                  onChange={(e) => setForm({ ...form, shorts_vertical_only: e.target.checked })}
                />
              </div>
              <div className="flex items-center justify-between">
                <span>上传成功后自动清理本地缓存文件</span>
                <input
                  type="checkbox"
                  className="t2y-switch"
                  checked={Boolean(form.auto_cleanup_after_upload)}
                  onChange={(e) =>
                    setForm({ ...form, auto_cleanup_after_upload: e.target.checked })
                  }
                />
              </div>
              <div className="flex items-center justify-between">
                <span>关闭窗口时最小化到系统托盘</span>
                <input
                  type="checkbox"
                  className="t2y-switch"
                  checked={Boolean(form.minimize_to_tray)}
                  onChange={(e) => setForm({ ...form, minimize_to_tray: e.target.checked })}
                />
              </div>
              <div className="flex items-center justify-between">
                <span>Windows 开机自启动</span>
                <input
                  type="checkbox"
                  className="t2y-switch"
                  checked={Boolean(form.auto_start)}
                  onChange={(e) => setForm({ ...form, auto_start: e.target.checked })}
                />
              </div>
              <div className="flex items-center justify-between">
                <span>每天首次启动自动检查新版本并弹窗提醒</span>
                <input
                  type="checkbox"
                  className="t2y-switch"
                  checked={form.auto_check_update !== false}
                  onChange={(e) => setForm({ ...form, auto_check_update: e.target.checked })}
                />
              </div>
            </div>

            <div className="pt-2.5 border-t border-[var(--line)] space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-[12.5px]">
                  <span className="font-semibold">软件版本</span>
                  <span className="chip t2y-mono">v{appVersion}</span>
                  {updateInfo?.has_update && (
                    <button
                      type="button"
                      onClick={onOpenUpdateModal}
                      className="chip chip-blue t2y-mono cursor-pointer hover:opacity-90"
                    >
                      可升级至 v{updateInfo.latest_version}
                    </button>
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => onCheckUpdate && onCheckUpdate(form.update_repo || '')}
                  disabled={checkingUpdate}
                  className="btn-secondary btn-compact"
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${checkingUpdate ? 'animate-spin' : ''}`} />
                  {checkingUpdate ? '检查中…' : '检查更新'}
                </button>
              </div>
              <div className="space-y-1">
                <label className="text-[11.5px] font-medium text-[var(--muted)]">
                  GitHub Release 仓库（owner/repo）
                </label>
                <input
                  value={form.update_repo ?? 'yangda611/zidongbanyun'}
                  onChange={(e) => setForm({ ...form, update_repo: e.target.value })}
                  placeholder="yangda611/zidongbanyun"
                  className="input-field t2y-mono text-[12px]"
                />
              </div>
            </div>
          </div>
        </section>

        {/* Card 3: Global Dedup Engine (Default OFF) */}
        <section className="panel">
          <div className="panel-head">
            <h2 className="text-[15px] font-semibold flex items-center gap-2">
              <Sliders className="w-4 h-4 text-[var(--muted)]" />
              全局去重引擎
              <InfoTip content="默认关闭（原片无水印直发最快）。开启后，设为「继承全局」的窗口将在上传前执行 FFmpeg 视觉去重处理" />
            </h2>
            <label className="inline-flex items-center gap-2 text-[12px] font-medium cursor-pointer">
              <span className="text-[var(--muted)]">
                {form.dedup_enabled ? '已开启' : '默认关闭'}
              </span>
              <input
                type="checkbox"
                className="t2y-switch"
                checked={Boolean(form.dedup_enabled)}
                onChange={(e) => setForm({ ...form, dedup_enabled: e.target.checked })}
              />
            </label>
          </div>
          <div className="panel-body">
            {form.dedup_enabled ? (
              <DedupForm
                value={form.dedup_options || DEFAULT_DEDUP_OPTS}
                onChange={(opts) => setForm({ ...form, dedup_options: opts })}
                pipPresets={ffmpegInfo?.pip_presets}
              />
            ) : (
              <div className="py-8 text-center text-[12.5px] text-[var(--muted)]">
                当前默认关闭，视频将以无水印原片直接上传；如需防重搬运请打开右上角开关
              </div>
            )}
          </div>
        </section>

        {/* Card 4: Publish Metadata & LLM Rewrite (Default OFF) */}
        <section className="panel">
          <div className="panel-head">
            <h2 className="text-[15px] font-semibold flex items-center gap-2">
              <Edit3 className="w-4 h-4 text-[var(--muted)]" />
              发布元数据与 LLM 改写
            </h2>
          </div>
          <div className="panel-body space-y-3.5">
            <div className="grid grid-cols-3 gap-3">
              <div className="space-y-1">
                <label className="text-[12px] font-semibold">默认可见性</label>
                <select
                  value={pub.visibility || 'public'}
                  onChange={(e) => updatePub({ visibility: e.target.value })}
                  className="input-field"
                >
                  <option value="public">公开 (Public)</option>
                  <option value="unlisted">不公开列出</option>
                  <option value="private">私享</option>
                  <option value="schedule">定时发布</option>
                </select>
              </div>
              <div className="space-y-1">
                <label className="text-[12px] font-semibold">标题前缀</label>
                <input
                  value={pub.title_prefix || ''}
                  onChange={(e) => updatePub({ title_prefix: e.target.value })}
                  className="input-field"
                />
              </div>
              <div className="space-y-1">
                <label className="text-[12px] font-semibold">标题后缀</label>
                <input
                  value={pub.title_suffix || ''}
                  onChange={(e) => updatePub({ title_suffix: e.target.value })}
                  className="input-field"
                />
              </div>
            </div>

            {pub.visibility === 'schedule' && (
              <div className="max-w-xs space-y-1">
                <label className="text-[12px] font-semibold">
                  默认定时发布延迟（分钟，最少 15）
                </label>
                <input
                  type="number"
                  min="15"
                  max="43200"
                  value={pub.schedule_delay_minutes ?? 60}
                  onChange={(e) => updatePub({ schedule_delay_minutes: e.target.value })}
                  className="input-field t2y-mono"
                />
              </div>
            )}

            <div className="space-y-1">
              <div className="flex items-center gap-1.5 text-[12px] font-semibold">
                <label>描述模板</label>
                <InfoTip content="可用变量：{origin_title} 原标题、{author} 博主名、{hashtags} 原标签" />
              </div>
              <textarea
                rows={2}
                value={pub.description_template ?? '{origin_title}'}
                onChange={(e) => updatePub({ description_template: e.target.value })}
                className="input-field text-[12.5px]"
              />
            </div>

            <div className="flex flex-wrap gap-x-4 gap-y-2 text-[12px]">
              <label className="inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={Boolean(pub.not_made_for_kids ?? true)}
                  onChange={(e) => updatePub({ not_made_for_kids: e.target.checked })}
                />
                非儿童内容
              </label>
              <label className="inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={Boolean(pub.strip_mentions)}
                  onChange={(e) => updatePub({ strip_mentions: e.target.checked })}
                />
                移除 @提及
              </label>
              <label className="inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={Boolean(pub.append_shorts_tag)}
                  onChange={(e) => updatePub({ append_shorts_tag: e.target.checked })}
                />
                追加 #Shorts
              </label>
              <label className="inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={Boolean(pub.auto_close_window ?? true)}
                  onChange={(e) => updatePub({ auto_close_window: e.target.checked })}
                />
                发布后关闭窗口
              </label>
            </div>

            {/* Sensitive Word Rules */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-[12px]">
                <span className="font-semibold">敏感词替换规则</span>
                <button
                  type="button"
                  onClick={() =>
                    updatePub({
                      sensitive_words: [
                        ...sensitiveWords,
                        { _key: `sw-${++ruleSeqRef.current}`, find: '', replace: '' },
                      ],
                    })
                  }
                  className="btn-ghost btn-compact"
                >
                  <Plus className="w-3.5 h-3.5" />
                  添加规则
                </button>
              </div>
              {sensitiveWords.map((rule, idx) => {
                const ruleKey = getRuleKey(rule);
                return (
                  <div key={ruleKey} className="flex items-center gap-2">
                    <input
                      value={rule.find || ''}
                      onChange={(e) => {
                        const next = [...sensitiveWords];
                        next[idx] = { ...next[idx], _key: ruleKey, find: e.target.value };
                        updatePub({ sensitive_words: next });
                      }}
                      placeholder="原词"
                      className="input-field min-h-[30px] text-[12px]"
                    />
                    <input
                      value={rule.replace || ''}
                      onChange={(e) => {
                        const next = [...sensitiveWords];
                        next[idx] = { ...next[idx], _key: ruleKey, replace: e.target.value };
                        updatePub({ sensitive_words: next });
                      }}
                      placeholder="替换为（留空删除）"
                      className="input-field min-h-[30px] text-[12px]"
                    />
                    <button
                      type="button"
                      onClick={() =>
                        updatePub({
                          sensitive_words: sensitiveWords.filter((_, i) => i !== idx),
                        })
                      }
                      className="icon-btn danger"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                );
              })}
            </div>

            {/* LLM Rewrite Toggle (Default OFF) */}
            <div className="pt-3 border-t border-[var(--line)] space-y-3">
              <div className="flex items-center justify-between">
                <span className="flex items-center gap-1.5 text-[12.5px] font-semibold">
                  <Sparkles className="w-3.5 h-3.5 text-[var(--muted)]" />
                  启用 LLM 改写
                  <InfoTip content="默认关闭。开启后将调用 OpenAI 兼容接口自动改写 Shorts 标题与描述" />
                </span>
                <input
                  type="checkbox"
                  className="t2y-switch"
                  checked={Boolean(llm.enabled)}
                  onChange={(e) => updateLlm({ enabled: e.target.checked })}
                />
              </div>

              {llm.enabled && (
                <div className="space-y-2.5 p-3 rounded-[8px] bg-[var(--soft)] border border-[var(--line)]">
                  <div className="grid grid-cols-2 gap-2.5">
                    <input
                      value={llm.base_url || ''}
                      onChange={(e) => updateLlm({ base_url: e.target.value })}
                      placeholder="API Base URL"
                      className="input-field t2y-mono text-[12px]"
                    />
                    <input
                      value={llm.model || ''}
                      onChange={(e) => updateLlm({ model: e.target.value })}
                      placeholder="模型名称，如 gpt-4o-mini"
                      className="input-field t2y-mono text-[12px]"
                    />
                  </div>
                  <input
                    type="password"
                    value={llm.api_key || ''}
                    onChange={(e) => updateLlm({ api_key: e.target.value })}
                    placeholder="API Key"
                    className="input-field t2y-mono text-[12px]"
                  />
                  <textarea
                    rows={2}
                    value={llm.prompt || ''}
                    onChange={(e) => updateLlm({ prompt: e.target.value })}
                    placeholder="改写提示词"
                    className="input-field text-[12px]"
                  />
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={handleTestLlm}
                      disabled={testingLlm}
                      className="btn-secondary btn-compact"
                    >
                      {testingLlm ? '测试中…' : '测试 LLM 改写'}
                    </button>
                    {llmPreview && (
                      <span className="text-[11.5px] text-[var(--green)] truncate">
                        改写结果：{llmPreview.title}
                      </span>
                    )}
                  </div>
                </div>
              )}
            </div>

            {/* Live Metadata Preview */}
            <div className="p-3 rounded-[8px] bg-[var(--soft)] border border-[var(--line)] space-y-1 text-[12px]">
              <div className="text-[11px] text-[var(--muted)]">标题规则实时预览</div>
              <div className="font-semibold break-all">{preview.title}</div>
              <div className="text-[11px] text-[var(--muted)] pt-1">描述预览</div>
              <div className="text-[var(--muted)] whitespace-pre-wrap break-all">
                {preview.desc}
              </div>
            </div>
          </div>
        </section>
      </div>

      {/* Sticky Save Bar */}
      <div className="sticky bottom-3 z-10 flex items-center justify-between gap-3 px-4 py-2.5 rounded-[10px] border border-[var(--line-strong)] bg-[var(--surface)] shadow-md">
        <span className="text-[12.5px] text-[var(--muted)]">
          {isDirty ? '有未保存的更改' : '当前设置已保存'}
        </span>
        <div className="flex items-center gap-2">
          {isDirty && (
            <button
              type="button"
              onClick={() => setForm(null)}
              disabled={saving}
              className="btn-ghost"
            >
              放弃修改
            </button>
          )}
          <button type="button" onClick={handleSave} disabled={saving} className="btn-primary">
            <Save className="w-4 h-4" />
            {saving ? '保存中…' : '保存设置'}
          </button>
        </div>
      </div>
    </div>
  );
});

export default SettingsView;
