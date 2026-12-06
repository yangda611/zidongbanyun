import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Archive,
  ArrowDownToLine,
  ArrowLeftRight,
  CheckCircle2,
  ChevronRight,
  ExternalLink,
  FolderOpen,
  Info,
  KeyRound,
  LayoutGrid,
  ListVideo,
  MessageCircle,
  Monitor,
  Moon,
  RefreshCw,
  Settings,
  Sun,
  X,
} from 'lucide-react';
import { api, createEventsSocket } from './api';
import DashboardView from './components/DashboardView';
import ProfilesView from './components/ProfilesView';
import BacklogView from './components/BacklogView';
import SecUidView from './components/SecUidView';
import QueueHistoryView from './components/QueueHistoryView';
import SettingsView from './components/SettingsView';

const FEISHU_CONTACT_URL =
  'https://www.feishu.cn/invitation/page/add_contact/?token=be0jfdee-efbf-4d3b-bbe0-9faf007d6dce&unique_id=7LBM8he5exzd-W1Em7DW5w==';

const NAV_ITEMS = [
  { id: 'dashboard', label: '总览', title: '总览与实时监控', icon: LayoutGrid },
  { id: 'profiles', label: '窗口与账号', title: '窗口与账号配置', icon: Monitor },
  { id: 'secuid', label: 'TikTok获取助手', title: 'TikTok获取助手', icon: KeyRound },
  { id: 'backlog', label: '历史存量库', title: '历史存量视频库', icon: Archive },
  { id: 'queue', label: '队列与记录', title: '任务队列与记录', icon: ListVideo },
  { id: 'settings', label: '系统设置', title: '系统设置', icon: Settings },
];

export default function App() {
  const [activeTab, setActiveTab] = useState('dashboard');
  const [theme, setTheme] = useState(() => localStorage.getItem('t2y_theme') || 'light');
  const [onboardingCompleted, setOnboardingCompleted] = useState(
    () => localStorage.getItem('t2y_onboarding_done') === '1'
  );
  const [wizardOpenManual, setWizardOpenManual] = useState(false);

  const [stats, setStats] = useState({});
  const [scheduler, setScheduler] = useState({ running: false, active_workers: 0 });
  const [profiles, setProfiles] = useState([]);
  const [settings, setSettings] = useState(null);
  const [logs, setLogs] = useState([]);
  const [liveTaskUpdate, setLiveTaskUpdate] = useState(null);
  const [ffmpegInstallProgress, setFfmpegInstallProgress] = useState(null);
  const [appVersion, setAppVersion] = useState('1.0.0');
  const [updateInfo, setUpdateInfo] = useState(null);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);
  const [updateProgress, setUpdateProgress] = useState(null);
  const [applyingUpdate, setApplyingUpdate] = useState(false);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const autoCheckedRef = useRef(false);
  const [backlogBrowserFilter, setBacklogBrowserFilter] = useState('');
  const [toasts, setToasts] = useState([]);

  useEffect(() => {
    const root = document.documentElement;
    root.dataset.theme = theme;
    if (theme === 'dark') root.classList.add('dark');
    else root.classList.remove('dark');
    localStorage.setItem('t2y_theme', theme);
  }, [theme]);

  const notify = useCallback((message, type = 'info') => {
    const id = Date.now() + Math.random();
    setToasts((prev) => [...prev.slice(-2), { id, message, type }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 3400);
  }, []);

  const refreshAll = useCallback(async () => {
    try {
      const [dash, profs, setRes, health] = await Promise.all([
        api.getDashboard(),
        api.listProfiles(),
        api.getSettings(),
        api.getHealth().catch(() => null),
      ]);
      setStats(dash.stats || {});
      setScheduler(dash.scheduler || { running: false, active_workers: 0 });
      setProfiles(profs.items || []);
      setSettings(setRes.settings || null);
      if (health?.version) setAppVersion(health.version);
    } catch {
      // Backend may still be booting
    }
  }, []);

  useEffect(() => {
    refreshAll();
    const closeSocket = createEventsSocket((msg) => {
      if (msg.type === 'init') {
        setLogs(msg.data?.logs || []);
        if (msg.data?.stats) setStats(msg.data.stats);
        if (msg.data?.scheduler) setScheduler(msg.data.scheduler);
      } else if (msg.type === 'log') {
        setLogs((prev) => [...prev.slice(-1500), msg.data]);
      } else if (msg.type === 'stats_update') {
        setStats(msg.data || {});
      } else if (msg.type === 'scheduler_status') {
        setScheduler(msg.data || { running: false, active_workers: 0 });
      } else if (msg.type === 'task_progress') {
        setLiveTaskUpdate(msg.data);
      } else if (msg.type === 'ffmpeg_install_progress') {
        setFfmpegInstallProgress(msg.data);
      } else if (msg.type === 'update_progress') {
        setUpdateProgress(msg.data);
      }
    });
    return closeSocket;
  }, [refreshAll]);

  useEffect(() => {
    if (activeTab === 'dashboard' || activeTab === 'profiles') {
      refreshAll();
    }
  }, [activeTab, refreshAll]);

  const handleCheckUpdate = useCallback(
    async ({ silent = false, repo = '' } = {}) => {
      setCheckingUpdate(true);
      try {
        const info = await api.checkUpdate(repo);
        if (info?.current_version) setAppVersion(info.current_version);
        setUpdateInfo(info);
        if (info?.has_update) {
          if (!silent) setUpdateModalOpen(true);
        } else if (!silent) {
          notify(info?.message || `当前已是最新版本 v${info?.current_version || appVersion}`, 'success');
        }
        return info;
      } catch (err) {
        if (!silent) notify(err.message, 'error');
        return null;
      } finally {
        setCheckingUpdate(false);
      }
    },
    [appVersion, notify]
  );

  useEffect(() => {
    if (!settings || autoCheckedRef.current) return;
    if (settings.auto_check_update === false) {
      autoCheckedRef.current = true;
      return;
    }
    autoCheckedRef.current = true;
    const timer = setTimeout(() => {
      handleCheckUpdate({ silent: true });
    }, 1800);
    return () => clearTimeout(timer);
  }, [settings, handleCheckUpdate]);

  const handleApplyUpdate = async () => {
    if (!updateInfo) return;
    setApplyingUpdate(true);
    setUpdateProgress({ stage: 'downloading', progress: 2, message: '正在准备下载更新包...' });
    try {
      await api.applyUpdate({
        download_url: updateInfo.download_url || '',
        asset_name: updateInfo.asset_name || '',
        sha256_url: updateInfo.sha256_url || '',
        repo: updateInfo.repo || '',
      });
      notify('更新包已就绪，T2Y 即将自动关闭并重启至新版本…', 'success');
    } catch (err) {
      notify(err.message, 'error');
      setApplyingUpdate(false);
    }
  };

  const handleOpenBacklogForBrowser = (browserId) => {
    setBacklogBrowserFilter(browserId);
    setActiveTab('backlog');
  };

  const handleOnboardingFinished = useCallback(() => {
    if (!onboardingCompleted) {
      localStorage.setItem('t2y_onboarding_done', '1');
      setOnboardingCompleted(true);
      setWizardOpenManual(false);
    }
  }, [onboardingCompleted]);

  const handleContactDev = async () => {
    try {
      const res = await api.openUrl(FEISHU_CONTACT_URL);
      if (!res?.ok) window.open(FEISHU_CONTACT_URL, '_blank', 'noopener,noreferrer');
    } catch {
      window.open(FEISHU_CONTACT_URL, '_blank', 'noopener,noreferrer');
    }
  };

  const handleOpenDataDir = async () => {
    try {
      const res = await api.openDataDir('data');
      if (!res.ok) notify(res.message || `数据目录: ${res.path}`, 'info');
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const currentNav = useMemo(
    () => NAV_ITEMS.find((n) => n.id === activeTab) || NAV_ITEMS[0],
    [activeTab]
  );

  const todayLabel = useMemo(() => {
    try {
      return new Intl.DateTimeFormat('zh-CN', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        weekday: 'short',
      }).format(new Date());
    } catch {
      return '';
    }
  }, []);

  const showOnboardingCard = !onboardingCompleted || wizardOpenManual;

  return (
    <div className="h-screen grid grid-cols-[60px_minmax(0,1fr)] lg:grid-cols-[216px_minmax(0,1fr)] bg-[var(--canvas)] text-[var(--text)] overflow-hidden">
      {/* Sidebar */}
      <aside className="min-h-0 overflow-y-auto bg-[var(--sidebar)] border-r border-[var(--line)] flex flex-col px-2 lg:px-3 pt-6 pb-4 select-none">
        {/* Brand */}
        <div className="flex items-center justify-center lg:justify-start gap-2.5 lg:mx-1.5 mb-6 lg:mb-8">
          <div className="w-9 h-9 rounded-[9px] bg-[var(--primary)] text-[var(--on-primary)] flex items-center justify-center shrink-0">
            <ArrowLeftRight className="w-[19px] h-[19px]" strokeWidth={1.85} />
          </div>
          <div className="hidden lg:block min-w-0 leading-tight">
            <div className="text-[15px] font-bold tracking-tight truncate">T2Y</div>
            <div className="text-[11px] text-[var(--muted)] truncate mt-0.5">自动搬运控制台</div>
          </div>
        </div>

        {/* Navigation */}
        <div className="hidden lg:block px-2.5 pb-2 text-[11px] font-semibold text-[var(--subtle)]">工作台</div>
        <nav className="flex-1 space-y-1" aria-label="工作台">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = activeTab === item.id;
            const queueCount = item.id === 'queue' ? stats.active_queue || 0 : 0;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setActiveTab(item.id)}
                title={item.label}
                aria-label={item.label}
                aria-current={active ? 'page' : undefined}
                className={`w-full flex items-center justify-center lg:justify-start gap-2.5 min-h-[38px] lg:px-2.5 rounded-[6px] text-[13px] border transition-colors ${
                  active
                    ? 'bg-[var(--surface)] text-[var(--text)] border-[var(--line)] font-semibold'
                    : 'bg-transparent text-[var(--muted)] border-transparent hover:bg-[var(--hover)] hover:text-[var(--text)] font-medium'
                }`}
              >
                <Icon className="w-4 h-4 shrink-0" strokeWidth={1.75} />
                <span className="hidden lg:inline truncate">{item.label}</span>
                {queueCount > 0 && (
                  <span className="hidden lg:inline ml-auto t2y-mono text-[11px] text-[var(--subtle)]">
                    {queueCount}
                  </span>
                )}
              </button>
            );
          })}
        </nav>

        {/* Bottom Workspace & Contact Developer */}
        <div className="mt-auto pt-3 border-t border-[var(--line)] space-y-1.5">
          <button
            type="button"
            onClick={handleOpenDataDir}
            title="打开数据目录"
            aria-label="打开数据目录"
            className="w-full flex items-center justify-center lg:justify-start gap-2.5 lg:px-2 py-2 rounded-[7px] hover:bg-[var(--hover)] transition-colors text-left"
          >
            <span className="w-8 h-8 rounded-[6px] border border-[var(--line)] bg-[var(--surface)] flex items-center justify-center shrink-0 text-[var(--muted)]">
              <FolderOpen className="w-4 h-4" strokeWidth={1.75} />
            </span>
            <span className="hidden lg:block min-w-0 leading-tight">
              <span className="block text-[12px] font-semibold text-[var(--text)] truncate">
                本地工作区
              </span>
              <span className="flex items-center gap-1.5 text-[11px] text-[var(--muted)] mt-0.5">
                <i
                  className={`live-dot ${scheduler.running ? 'running text-[var(--green)]' : 'text-[var(--subtle)]'}`}
                />
                {scheduler.running ? '引擎运行中' : '打开数据目录'}
              </span>
            </span>
          </button>

          <button
            type="button"
            onClick={handleContactDev}
            title="联系开发人员"
            aria-label="联系开发人员"
            className="w-full flex items-center justify-center lg:justify-between gap-2 lg:px-2.5 py-2 rounded-[7px] text-[12px] font-medium text-[var(--muted)] hover:bg-[var(--hover)] hover:text-[var(--text)] transition-colors"
          >
            <span className="flex items-center gap-2 truncate">
              <MessageCircle className="w-3.5 h-3.5 shrink-0" strokeWidth={1.8} />
              <span className="hidden lg:inline truncate">联系开发人员</span>
            </span>
            <ExternalLink className="hidden lg:block w-3 h-3 shrink-0 opacity-60" />
          </button>
        </div>
      </aside>

      {/* Right Surface */}
      <div className="min-w-0 min-h-0 flex flex-col">
        {/* Topbar */}
        <header className="h-[56px] shrink-0 px-3 sm:px-4 lg:px-6 xl:px-8 border-b border-[var(--line)] bg-[var(--canvas)] flex items-center justify-between gap-4">
          <div className="flex items-center gap-1.5 text-[13px] text-[var(--muted)] min-w-0">
            <span>工作台</span>
            <ChevronRight className="w-3.5 h-3.5 opacity-60 shrink-0" />
            <strong className="font-semibold text-[var(--text)] truncate">{currentNav.label}</strong>
          </div>

          <div className="flex items-center gap-2.5 shrink-0">
            {updateInfo?.has_update && (
              <button
                type="button"
                onClick={() => setUpdateModalOpen(true)}
                className="inline-flex items-center gap-1.5 h-8 px-3 rounded-[7px] bg-[var(--blue-bg)] text-[var(--blue)] border border-[var(--blue)]/30 text-[12px] font-semibold hover:opacity-90 transition-opacity"
              >
                <ArrowDownToLine className="w-3.5 h-3.5 shrink-0" />
                <span>发现新版本 v{updateInfo.latest_version} · 更新</span>
              </button>
            )}
            {todayLabel && (
              <span className="t2y-mono text-[11px] text-[var(--muted)] hidden sm:inline">
                {todayLabel}
              </span>
            )}
            <button
              type="button"
              onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}
              className="icon-btn"
              aria-label={theme === 'dark' ? '切换至浅色' : '切换至深色'}
            >
              {theme === 'dark' ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
            </button>
          </div>
        </header>

        {/* Scrollable Content — keep views mounted so switching tabs never loses form input or in-flight results */}
        <main className="flex-1 min-h-0 overflow-y-auto">
          <div className="max-w-[1440px] mx-auto px-3 sm:px-4 lg:px-6 xl:px-8 py-7">
            <div className={activeTab === 'dashboard' ? '' : 'hidden'}>
              <DashboardView
                stats={stats}
                scheduler={scheduler}
                logs={logs}
                profiles={profiles}
                onRefresh={refreshAll}
                onClearLogs={() => setLogs([])}
                onNavigate={setActiveTab}
                showOnboarding={showOnboardingCard}
                onboardingCompleted={onboardingCompleted}
                onOnboardingComplete={handleOnboardingFinished}
                onToggleOnboarding={() => setWizardOpenManual((v) => !v)}
                ffmpegInstallProgress={ffmpegInstallProgress}
                notify={notify}
              />
            </div>
            <div className={activeTab === 'profiles' ? '' : 'hidden'}>
              <ProfilesView
                profiles={profiles}
                settings={settings}
                onRefresh={refreshAll}
                onOpenBacklog={handleOpenBacklogForBrowser}
                onNavigate={setActiveTab}
                notify={notify}
              />
            </div>
            <div className={activeTab === 'backlog' ? '' : 'hidden'}>
              <BacklogView
                isActive={activeTab === 'backlog'}
                profiles={profiles}
                initialBrowserId={backlogBrowserFilter}
                onNavigate={setActiveTab}
                notify={notify}
              />
            </div>
            <div className={activeTab === 'secuid' ? '' : 'hidden'}>
              <SecUidView
                profiles={profiles}
                settings={settings}
                onRefresh={refreshAll}
                onNavigate={setActiveTab}
                notify={notify}
              />
            </div>
            <div className={activeTab === 'queue' ? '' : 'hidden'}>
              <QueueHistoryView
                isActive={activeTab === 'queue'}
                scheduler={scheduler}
                onRefresh={refreshAll}
                liveTaskUpdates={liveTaskUpdate}
                notify={notify}
              />
            </div>
            <div className={activeTab === 'settings' ? '' : 'hidden'}>
              <SettingsView
                settings={settings}
                onSaved={(s) => setSettings(s)}
                ffmpegInstallProgress={ffmpegInstallProgress}
                appVersion={appVersion}
                updateInfo={updateInfo}
                checkingUpdate={checkingUpdate}
                onCheckUpdate={(repo) => handleCheckUpdate({ silent: false, repo })}
                onOpenUpdateModal={() => setUpdateModalOpen(true)}
                notify={notify}
              />
            </div>
          </div>
        </main>
      </div>

      {/* v2rayN-style In-App Update Modal */}
      {updateModalOpen && updateInfo && (
        <div
          className="t2y-backdrop"
          onClick={() => !applyingUpdate && setUpdateModalOpen(false)}
        >
          <div
            className="t2y-modal w-full max-w-lg overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="px-5 py-3.5 border-b border-[var(--line)] flex items-center justify-between">
              <div className="flex items-center gap-2">
                <ArrowDownToLine className="w-4 h-4 text-[var(--blue)]" />
                <h3 className="text-[14.5px] font-semibold">发现新版本</h3>
                <span className="chip chip-blue t2y-mono">
                  v{updateInfo.current_version} → v{updateInfo.latest_version}
                </span>
              </div>
              {!applyingUpdate && (
                <button
                  type="button"
                  onClick={() => setUpdateModalOpen(false)}
                  className="icon-btn"
                  aria-label="关闭"
                >
                  <X className="w-4 h-4" />
                </button>
              )}
            </div>

            <div className="p-5 space-y-4 text-[13px]">
              <div className="flex flex-wrap items-center justify-between gap-2 text-[12px] text-[var(--muted)]">
                <span className="font-medium text-[var(--text)]">
                  {updateInfo.release_name || `v${updateInfo.latest_version}`}
                </span>
                {updateInfo.asset_size > 0 && (
                  <span className="t2y-mono">
                    安装包 {(updateInfo.asset_size / 1024 / 1024).toFixed(1)} MB
                  </span>
                )}
              </div>

              <div className="p-3.5 rounded-[8px] border border-[var(--line)] bg-[var(--soft)] max-h-52 overflow-y-auto whitespace-pre-wrap text-[12.5px] leading-relaxed text-[var(--muted)]">
                {updateInfo.release_notes || '包含稳定性修复与功能优化。'}
              </div>

              <div className="text-[12px] text-[var(--muted)] flex items-center gap-1.5">
                <CheckCircle2 className="w-3.5 h-3.5 shrink-0 text-[var(--green)]" />
                <span>更新会自动完整保留本地数据库 data/、配置与 FFmpeg，完成后自动重启应用</span>
              </div>

              {updateProgress && (
                <div className="space-y-1.5 pt-1">
                  <div className="flex items-center justify-between text-[12px]">
                    <span className="text-[var(--text)] font-medium truncate">
                      {updateProgress.message}
                    </span>
                    <span className="t2y-mono text-[var(--muted)]">
                      {Math.round(Number(updateProgress.progress || 0))}%
                    </span>
                  </div>
                  <div className="t2y-progress h-2">
                    <div
                      className="t2y-progress-fill"
                      style={{
                        width: `${Math.max(0, Math.min(100, Number(updateProgress.progress || 0)))}%`,
                        background:
                          updateProgress.stage === 'error'
                            ? 'var(--red)'
                            : updateProgress.stage === 'restarting'
                            ? 'var(--green)'
                            : 'var(--blue)',
                      }}
                    />
                  </div>
                </div>
              )}

              <div className="flex items-center justify-end gap-2 pt-2 border-t border-[var(--line)]">
                {updateInfo.release_url && (
                  <button
                    type="button"
                    onClick={() =>
                      api
                        .openUrl(updateInfo.release_url)
                        .catch(() => window.open(updateInfo.release_url, '_blank', 'noopener,noreferrer'))
                    }
                    className="btn-ghost btn-compact"
                  >
                    <ExternalLink className="w-3.5 h-3.5" />
                    查看 Release
                  </button>
                )}
                {!applyingUpdate && (
                  <button
                    type="button"
                    onClick={() => setUpdateModalOpen(false)}
                    className="btn-secondary"
                  >
                    稍后再说
                  </button>
                )}
                <button
                  type="button"
                  onClick={handleApplyUpdate}
                  disabled={applyingUpdate || !updateInfo.download_url}
                  className="btn-primary"
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${applyingUpdate ? 'animate-spin' : ''}`} />
                  {applyingUpdate ? '正在更新并重启…' : '立即更新并重启'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Subtle Apple/OpenDesign Floating Toasts */}
      <div className="fixed bottom-4 right-5 z-50 space-y-2 max-w-sm pointer-events-none">
        {toasts.map((t) => (
          <div
            key={t.id}
            className="t2y-enter pointer-events-auto flex items-center gap-2 px-3.5 py-2.5 rounded-[10px] border border-[var(--line-strong)] bg-[var(--surface)] text-[var(--text)] text-[12.5px] font-medium shadow-md"
          >
            {t.type === 'success' ? (
              <CheckCircle2 className="w-4 h-4 shrink-0 text-[var(--green)]" />
            ) : (
              <Info
                className={`w-4 h-4 shrink-0 ${
                  t.type === 'error'
                    ? 'text-[var(--red)]'
                    : t.type === 'warn'
                    ? 'text-[var(--amber)]'
                    : 'text-[var(--blue)]'
                }`}
              />
            )}
            <span>{t.message}</span>
          </div>
        ))}
      </div>
    </div>
  );
}
