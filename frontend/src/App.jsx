import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Archive,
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
  Settings,
  Sun,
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
      const [dash, profs, setRes] = await Promise.all([
        api.getDashboard(),
        api.listProfiles(),
        api.getSettings(),
      ]);
      setStats(dash.stats || {});
      setScheduler(dash.scheduler || { running: false, active_workers: 0 });
      setProfiles(profs.items || []);
      setSettings(setRes.settings || null);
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
      }
    });
    return closeSocket;
  }, [refreshAll]);

  useEffect(() => {
    if (activeTab === 'dashboard' || activeTab === 'profiles') {
      refreshAll();
    }
  }, [activeTab, refreshAll]);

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
    <div className="h-screen grid grid-cols-[216px_minmax(0,1fr)] bg-[var(--canvas)] text-[var(--text)] overflow-hidden">
      {/* Sidebar */}
      <aside className="bg-[var(--sidebar)] border-r border-[var(--line)] flex flex-col px-3 pt-6 pb-4 select-none">
        {/* Brand */}
        <div className="flex items-center gap-2.5 mx-1.5 mb-8">
          <div className="w-9 h-9 rounded-[9px] bg-[var(--primary)] text-[var(--on-primary)] flex items-center justify-center shrink-0">
            <ArrowLeftRight className="w-[19px] h-[19px]" strokeWidth={1.85} />
          </div>
          <div className="min-w-0 leading-tight">
            <div className="text-[15px] font-bold tracking-tight truncate">T2Y</div>
            <div className="text-[11px] text-[var(--muted)] truncate mt-0.5">自动搬运控制台</div>
          </div>
        </div>

        {/* Navigation */}
        <div className="px-2.5 pb-2 text-[11px] font-semibold text-[var(--subtle)]">工作台</div>
        <nav className="flex-1 space-y-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = activeTab === item.id;
            const queueCount = item.id === 'queue' ? stats.active_queue || 0 : 0;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setActiveTab(item.id)}
                className={`w-full flex items-center gap-2.5 min-h-[38px] px-2.5 rounded-[6px] text-[13px] border transition-colors ${
                  active
                    ? 'bg-[var(--surface)] text-[var(--text)] border-[var(--line)] font-semibold'
                    : 'bg-transparent text-[var(--muted)] border-transparent hover:bg-[var(--hover)] hover:text-[var(--text)] font-medium'
                }`}
              >
                <Icon className="w-4 h-4 shrink-0" strokeWidth={1.75} />
                <span className="truncate">{item.label}</span>
                {queueCount > 0 && (
                  <span className="ml-auto t2y-mono text-[11px] text-[var(--subtle)]">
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
            className="w-full flex items-center gap-2.5 px-2 py-2 rounded-[7px] hover:bg-[var(--hover)] transition-colors text-left"
          >
            <span className="w-8 h-8 rounded-[6px] border border-[var(--line)] bg-[var(--surface)] flex items-center justify-center shrink-0 text-[var(--muted)]">
              <FolderOpen className="w-4 h-4" strokeWidth={1.75} />
            </span>
            <span className="min-w-0 leading-tight">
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
            className="w-full flex items-center justify-between gap-2 px-2.5 py-2 rounded-[7px] text-[12px] font-medium text-[var(--muted)] hover:bg-[var(--hover)] hover:text-[var(--text)] transition-colors"
          >
            <span className="flex items-center gap-2 truncate">
              <MessageCircle className="w-3.5 h-3.5 shrink-0" strokeWidth={1.8} />
              <span className="truncate">联系开发人员</span>
            </span>
            <ExternalLink className="w-3 h-3 shrink-0 opacity-60" />
          </button>
        </div>
      </aside>

      {/* Right Surface */}
      <div className="min-w-0 min-h-0 flex flex-col">
        {/* Topbar */}
        <header className="h-[56px] shrink-0 px-8 border-b border-[var(--line)] bg-[var(--canvas)] flex items-center justify-between gap-4">
          <div className="flex items-center gap-1.5 text-[13px] text-[var(--muted)] min-w-0">
            <span>工作台</span>
            <ChevronRight className="w-3.5 h-3.5 opacity-60 shrink-0" />
            <strong className="font-semibold text-[var(--text)] truncate">{currentNav.label}</strong>
          </div>

          <div className="flex items-center gap-2.5 shrink-0">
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
          <div className="max-w-[1440px] mx-auto px-8 py-7">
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
                liveTaskUpdates={liveTaskUpdate}
                notify={notify}
              />
            </div>
            <div className={activeTab === 'settings' ? '' : 'hidden'}>
              <SettingsView
                settings={settings}
                onSaved={(s) => setSettings(s)}
                ffmpegInstallProgress={ffmpegInstallProgress}
                notify={notify}
              />
            </div>
          </div>
        </main>
      </div>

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
