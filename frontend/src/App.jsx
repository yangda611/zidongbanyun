import React, { useCallback, useEffect, useState } from 'react';
import {
  Activity,
  Film,
  Hash,
  Layers,
  ListVideo,
  Moon,
  Settings,
  Sun,
  Zap,
} from 'lucide-react';
import { api, createEventsSocket } from './api';
import DashboardView from './components/DashboardView';
import ProfilesView from './components/ProfilesView';
import BacklogView from './components/BacklogView';
import SecUidView from './components/SecUidView';
import QueueHistoryView from './components/QueueHistoryView';
import SettingsView from './components/SettingsView';

const NAV_ITEMS = [
  { id: 'dashboard', label: '总览与实时监控', icon: Activity },
  { id: 'profiles', label: '窗口与账号配置', icon: Layers },
  { id: 'backlog', label: '历史存量视频库', icon: Film },
  { id: 'secuid', label: 'secUid 获取工具', icon: Hash },
  { id: 'queue', label: '任务队列与记录', icon: ListVideo },
  { id: 'settings', label: '系统设置', icon: Settings },
];

export default function App() {
  const [activeTab, setActiveTab] = useState('dashboard');
  const [theme, setTheme] = useState(() => localStorage.getItem('zdb_theme') || 'dark');
  const [stats, setStats] = useState({});
  const [scheduler, setScheduler] = useState({ running: false, active_workers: 0 });
  const [profiles, setProfiles] = useState([]);
  const [settings, setSettings] = useState(null);
  const [logs, setLogs] = useState([]);
  const [liveTaskUpdate, setLiveTaskUpdate] = useState(null);
  const [backlogBrowserFilter, setBacklogBrowserFilter] = useState('');
  const [toasts, setToasts] = useState([]);

  useEffect(() => {
    const root = document.documentElement;
    if (theme === 'dark') root.classList.add('dark');
    else root.classList.remove('dark');
    localStorage.setItem('zdb_theme', theme);
  }, [theme]);

  const notify = useCallback((message, type = 'info') => {
    const id = Date.now() + Math.random();
    setToasts((prev) => [...prev.slice(-3), { id, message, type }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 3800);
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
      // Backend might still be starting up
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
      }
    });
    return closeSocket;
  }, [refreshAll]);

  const handleOpenBacklogForBrowser = (browserId) => {
    setBacklogBrowserFilter(browserId);
    setActiveTab('backlog');
  };

  return (
    <div className="min-h-screen flex bg-slate-100 dark:bg-slate-950 text-slate-900 dark:text-slate-100">
      {/* Sidebar */}
      <aside className="w-60 shrink-0 border-r border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 flex flex-col">
        <div className="px-4 py-4 border-b border-slate-200 dark:border-slate-800 flex items-center gap-2.5">
          <div className="h-9 w-9 rounded-xl bg-gradient-to-br from-indigo-500 to-violet-600 flex items-center justify-center text-white shadow">
            <Zap className="w-5 h-5" />
          </div>
          <div className="min-w-0">
            <div className="font-bold text-sm tracking-tight truncate">zidongbanyun</div>
            <div className="text-[11px] text-slate-400 truncate">TikTok → YT Shorts</div>
          </div>
        </div>

        <nav className="flex-1 p-2.5 space-y-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = activeTab === item.id;
            return (
              <button
                key={item.id}
                onClick={() => setActiveTab(item.id)}
                className={`w-full flex items-center justify-between px-3 py-2.5 rounded-lg text-sm font-medium transition-colors ${
                  active
                    ? 'bg-indigo-600 text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
                }`}
              >
                <span className="flex items-center gap-2.5">
                  <Icon className="w-4 h-4" />
                  {item.label}
                </span>
                {item.id === 'queue' && (stats.active_queue || 0) > 0 && (
                  <span
                    className={`text-[11px] px-1.5 py-0.5 rounded-full font-mono ${
                      active ? 'bg-white/20 text-white' : 'bg-indigo-500/15 text-indigo-400'
                    }`}
                  >
                    {stats.active_queue}
                  </span>
                )}
              </button>
            );
          })}
        </nav>

        <div className="p-3 border-t border-slate-200 dark:border-slate-800 flex items-center justify-between text-xs text-slate-400">
          <div className="flex items-center gap-1.5">
            <span
              className={`h-2 w-2 rounded-full ${
                scheduler.running ? 'bg-emerald-500 animate-pulse' : 'bg-slate-500'
              }`}
            />
            <span>{scheduler.running ? '监控运行中' : '监控已暂停'}</span>
          </div>
          <button
            onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}
            className="p-1.5 rounded-lg hover:bg-slate-100 dark:hover:bg-slate-800 text-slate-500 dark:text-slate-300"
            title="切换深色/浅色主题"
          >
            {theme === 'dark' ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
          </button>
        </div>
      </aside>

      {/* Main Content */}
      <main className="flex-1 min-w-0 p-5 overflow-y-auto h-screen">
        {activeTab === 'dashboard' && (
          <DashboardView
            stats={stats}
            scheduler={scheduler}
            logs={logs}
            profiles={profiles}
            onRefresh={refreshAll}
            onClearLogs={() => setLogs([])}
            notify={notify}
          />
        )}
        {activeTab === 'profiles' && (
          <ProfilesView
            profiles={profiles}
            settings={settings}
            onRefresh={refreshAll}
            onOpenBacklog={handleOpenBacklogForBrowser}
            notify={notify}
          />
        )}
        {activeTab === 'backlog' && (
          <BacklogView
            profiles={profiles}
            initialBrowserId={backlogBrowserFilter}
            notify={notify}
          />
        )}
        {activeTab === 'secuid' && (
          <SecUidView
            profiles={profiles}
            settings={settings}
            onRefresh={refreshAll}
            notify={notify}
          />
        )}
        {activeTab === 'queue' && (
          <QueueHistoryView liveTaskUpdates={liveTaskUpdate} notify={notify} />
        )}
        {activeTab === 'settings' && (
          <SettingsView
            settings={settings}
            onSaved={(s) => setSettings(s)}
            notify={notify}
          />
        )}
      </main>

      {/* Toast Notifications */}
      <div className="fixed bottom-4 right-4 z-50 space-y-2 max-w-sm">
        {toasts.map((t) => (
          <div
            key={t.id}
            className={`px-4 py-2.5 rounded-lg shadow-lg text-xs font-medium text-white ${
              t.type === 'success'
                ? 'bg-emerald-600'
                : t.type === 'error'
                ? 'bg-rose-600'
                : t.type === 'warn'
                ? 'bg-amber-600'
                : 'bg-slate-800'
            }`}
          >
            {t.message}
          </div>
        ))}
      </div>
    </div>
  );
}
