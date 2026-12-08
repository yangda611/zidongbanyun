import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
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
  PlayCircle,
  RefreshCw,
  Settings,
  Sun,
  X,
} from 'lucide-react';
import {
  api,
  createEventsSocket,
  getAuthToken,
  openExternalUrl,
  setAuthToken,
  setUnauthorizedHandler,
} from './api';
import { logStore, taskProgressBus } from './liveStores';
import {
  DAILY_UPDATE_CHECK_STORAGE_KEY,
  getLocalDateKey,
  isValidLocalDateKey,
  reconcileUiPrefs,
  reportUiReadyWithRetry,
  shouldRunDailyUpdateCheck,
} from './taskPresentation';
import { TUTORIAL_STEPS, TUTORIAL_STORAGE_KEY, shouldAutoOpenTutorial } from './tutorialTour';
import DashboardView from './components/DashboardView';
import ProfilesView from './components/ProfilesView';
import BacklogView from './components/BacklogView';
import SecUidView from './components/SecUidView';
import QueueHistoryView from './components/QueueHistoryView';
import SettingsView from './components/SettingsView';
import TutorialTour from './components/TutorialTour';

const THEME_STORAGE_KEY = 't2y_theme';

function readLocalUiPrefsSnapshot() {
  try {
    return {
      theme: localStorage.getItem(THEME_STORAGE_KEY) || '',
      tutorialCompleted: localStorage.getItem(TUTORIAL_STORAGE_KEY) === '1',
      lastUpdateCheckDate: localStorage.getItem(DAILY_UPDATE_CHECK_STORAGE_KEY) || '',
    };
  } catch {
    return { theme: '', tutorialCompleted: false, lastUpdateCheckDate: '' };
  }
}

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
  const initialLocalSnapshotRef = useRef(null);
  if (initialLocalSnapshotRef.current === null) {
    initialLocalSnapshotRef.current = readLocalUiPrefsSnapshot();
  }
  const initialLocalPrefs = initialLocalSnapshotRef.current;

  const [activeTab, setActiveTab] = useState('dashboard');
  const [theme, setTheme] = useState(() =>
    initialLocalPrefs.theme === 'light' || initialLocalPrefs.theme === 'dark'
      ? initialLocalPrefs.theme
      : 'dark'
  );
  const [tutorialCompleted, setTutorialCompleted] = useState(
    () => Boolean(initialLocalPrefs.tutorialCompleted)
  );
  const [lastUpdateCheckDate, setLastUpdateCheckDate] = useState(() =>
    isValidLocalDateKey(initialLocalPrefs.lastUpdateCheckDate)
      ? initialLocalPrefs.lastUpdateCheckDate.trim()
      : ''
  );
  const [uiPrefsReady, setUiPrefsReady] = useState(false);
  const [onboardingCompleted, setOnboardingCompleted] = useState(
    () => localStorage.getItem('t2y_onboarding_done') === '1'
  );
  const [wizardOpen, setWizardOpen] = useState(
    () => localStorage.getItem('t2y_onboarding_done') !== '1'
  );

  const [stats, setStats] = useState({});
  const [scheduler, setScheduler] = useState({ running: false, active_workers: 0 });
  const [profiles, setProfiles] = useState([]);
  const [settings, setSettings] = useState(null);
  const [secuidJobUpdate, setSecuidJobUpdate] = useState(null);
  const [wsInitSeq, setWsInitSeq] = useState(0);
  const [ffmpegInstallProgress, setFfmpegInstallProgress] = useState(null);
  const [appVersion, setAppVersion] = useState('1.0.1');
  const [backendAppVersion, setBackendAppVersion] = useState('');
  const reportedUiReadyVersionsRef = useRef(new Set());
  const [updateInfo, setUpdateInfo] = useState(null);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);
  const [updateProgress, setUpdateProgress] = useState(null);
  const [applyingUpdate, setApplyingUpdate] = useState(false);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const autoCheckedRef = useRef(false);
  const [tutorialOpen, setTutorialOpen] = useState(false);
  const tutorialAutoCheckedRef = useRef(false);
  const tutorialReturnTabRef = useRef('dashboard');
  const backlogFilterSeqRef = useRef(0);
  const [backlogBrowserFilter, setBacklogBrowserFilter] = useState({ browserId: '', seq: 0 });
  const [toasts, setToasts] = useState([]);
  const [authStatus, setAuthStatus] = useState('checking'); // checking | ready | pairing | offline
  const [authError, setAuthError] = useState('');
  const [pairCodeInput, setPairCodeInput] = useState('');
  const [pairError, setPairError] = useState('');
  const [pairing, setPairing] = useState(false);
  const prevTabRef = useRef(activeTab);
  const bootstrapSeqRef = useRef(0);

  useEffect(() => {
    const root = document.documentElement;
    root.dataset.theme = theme;
    if (theme === 'dark') root.classList.add('dark');
    else root.classList.remove('dark');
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
      if (health?.version) {
        const ver = String(health.version);
        setAppVersion(ver);
        setBackendAppVersion(ver);
      }
    } catch {
      // Backend may still be booting
    }
  }, []);

  const bootstrapAuth = useCallback(async () => {
    const seq = ++bootstrapSeqRef.current;
    setAuthStatus('checking');
    setAuthError('');
    try {
      const params = new URLSearchParams(window.location.search);
      const bootCode = params.get('boot');
      if (bootCode) {
        window.history.replaceState({}, '', window.location.pathname + window.location.hash);
        try {
          await api.pairSession(bootCode);
          if (seq === bootstrapSeqRef.current) setAuthStatus('ready');
          return;
        } catch (err) {
          if (seq !== bootstrapSeqRef.current) return;
          if (err?.status === 401 || err?.status === 400) {
            setPairError(err.message || '一次性启动码已失效，请输入终端配对码');
            setAuthStatus('pairing');
          } else {
            setAuthError(err?.message || '无法连接到本地后端服务，请确认服务已启动');
            setAuthStatus('offline');
          }
          return;
        }
      }
      const health = await api.getHealth();
      if (seq !== bootstrapSeqRef.current) return;
      if (health?.version) {
        const ver = String(health.version);
        setAppVersion(ver);
        setBackendAppVersion(ver);
      }
      if (!health?.auth_required) {
        setAuthStatus('ready');
        return;
      }
      if (getAuthToken() && health?.data_dir) {
        setAuthStatus('ready');
        return;
      }
      setAuthToken('');
      setAuthStatus('pairing');
    } catch (err) {
      if (seq !== bootstrapSeqRef.current) return;
      setAuthError(err?.message || '无法连接到本地后端服务，请确认服务已启动');
      setAuthStatus('offline');
    }
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setAuthToken('');
      setPairError('本地会话已失效或服务已重启，请重新输入终端配对码');
      setAuthStatus((prev) => (prev === 'pairing' ? prev : 'pairing'));
    });
    return () => setUnauthorizedHandler(null);
  }, []);

  useEffect(() => {
    bootstrapAuth();
    return () => {
      bootstrapSeqRef.current += 1;
    };
  }, [bootstrapAuth]);

  useEffect(() => {
    if (authStatus !== 'ready') return;
    refreshAll();
    const closeSocket = createEventsSocket((msg) => {
      if (msg.type === 'init') {
        logStore.init(msg.data?.logs || []);
        if (msg.data?.stats) setStats(msg.data.stats);
        if (msg.data?.scheduler) setScheduler(msg.data.scheduler);
        setWsInitSeq((seq) => seq + 1);
      } else if (msg.type === 'log') {
        logStore.append(msg.data);
      } else if (msg.type === 'clear') {
        logStore.clear();
      } else if (msg.type === 'stats_update') {
        setStats(msg.data || {});
      } else if (msg.type === 'scheduler_status') {
        setScheduler(msg.data || { running: false, active_workers: 0 });
      } else if (msg.type === 'task_progress') {
        taskProgressBus.emit(msg.data);
      } else if (msg.type === 'secuid_job_progress') {
        setSecuidJobUpdate(msg.data);
      } else if (msg.type === 'ffmpeg_install_progress') {
        setFfmpegInstallProgress(msg.data);
      } else if (msg.type === 'update_progress') {
        setUpdateProgress(msg.data);
      }
    });
    return closeSocket;
  }, [authStatus, refreshAll]);

  useEffect(() => {
    if (authStatus !== 'ready') {
      setUiPrefsReady(false);
      return undefined;
    }
    let cancelled = false;
    async function syncUiPrefs() {
      try {
        const res = await api.getUiPrefs();
        if (cancelled) return;
        const localSnap = initialLocalSnapshotRef.current || readLocalUiPrefsSnapshot();
        const { prefs, migrationPatch, hasMigration } = reconcileUiPrefs(
          res?.ui_prefs || {},
          localSnap
        );
        setTheme(prefs.theme);
        setTutorialCompleted(Boolean(prefs.tutorial_completed));
        setLastUpdateCheckDate(prefs.last_update_check_date || '');
        try {
          localStorage.setItem(THEME_STORAGE_KEY, prefs.theme);
          if (prefs.tutorial_completed) {
            localStorage.setItem(TUTORIAL_STORAGE_KEY, '1');
          } else {
            localStorage.removeItem(TUTORIAL_STORAGE_KEY);
          }
          if (prefs.last_update_check_date) {
            localStorage.setItem(DAILY_UPDATE_CHECK_STORAGE_KEY, prefs.last_update_check_date);
          } else {
            localStorage.removeItem(DAILY_UPDATE_CHECK_STORAGE_KEY);
          }
        } catch {
          // ignore storage quota errors
        }
        if (hasMigration) {
          await api.updateUiPrefs(migrationPatch).catch(() => {});
        }
      } catch {
        // Degrade gracefully to localStorage cache without blocking UI
      } finally {
        if (!cancelled) setUiPrefsReady(true);
      }
    }
    syncUiPrefs();
    return () => {
      cancelled = true;
    };
  }, [authStatus]);

  useEffect(() => {
    if (authStatus !== 'ready' || !backendAppVersion) return undefined;
    if (reportedUiReadyVersionsRef.current.has(backendAppVersion)) return undefined;
    let cancelled = false;
    let timerId = null;
    const sleepFn = (ms) =>
      new Promise((resolve) => {
        timerId = setTimeout(() => {
          timerId = null;
          resolve();
        }, ms);
      });
    reportUiReadyWithRetry(backendAppVersion, api.reportUiReady, {
      sleepFn,
      isCancelled: () => cancelled,
    }).then((result) => {
      if (!cancelled && result?.ok) {
        reportedUiReadyVersionsRef.current.add(backendAppVersion);
      }
    });
    return () => {
      cancelled = true;
      if (timerId !== null) {
        clearTimeout(timerId);
        timerId = null;
      }
    };
  }, [authStatus, backendAppVersion]);

  useEffect(() => {
    if (authStatus !== 'ready') {
      prevTabRef.current = activeTab;
      return;
    }
    if (prevTabRef.current === activeTab) return;
    prevTabRef.current = activeTab;
    if (activeTab === 'dashboard' || activeTab === 'profiles') {
      refreshAll();
    }
  }, [authStatus, activeTab, refreshAll]);

  const handlePairSubmit = async (e) => {
    e.preventDefault();
    const code = pairCodeInput.trim();
    if (!code) return;
    setPairing(true);
    setPairError('');
    try {
      await api.pairSession(code);
      setPairCodeInput('');
      setAuthStatus('ready');
    } catch (err) {
      setPairError(err.message || '配对码无效');
    } finally {
      setPairing(false);
    }
  };

  const handleCheckUpdate = useCallback(
    async ({ silent = false, openModalOnUpdate = !silent, repo = '' } = {}) => {
      setCheckingUpdate(true);
      try {
        const info = await api.checkUpdate(repo);
        if (info?.current_version) {
          const ver = String(info.current_version);
          setAppVersion(ver);
          setBackendAppVersion(ver);
        }
        setUpdateInfo(info);
        if (info?.has_update) {
          if (openModalOnUpdate) setUpdateModalOpen(true);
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

  const hasSettings = settings !== null;
  const autoCheckEnabled = settings?.auto_check_update !== false;

  useEffect(() => {
    if (!uiPrefsReady || !hasSettings || autoCheckedRef.current) return;
    const todayKey = getLocalDateKey();
    if (!shouldRunDailyUpdateCheck(lastUpdateCheckDate, todayKey, autoCheckEnabled)) {
      autoCheckedRef.current = true;
      return;
    }
    const timer = setTimeout(async () => {
      autoCheckedRef.current = true;
      const info = await handleCheckUpdate({ silent: true, openModalOnUpdate: true });
      if (info && todayKey) {
        setLastUpdateCheckDate(todayKey);
        try {
          localStorage.setItem(DAILY_UPDATE_CHECK_STORAGE_KEY, todayKey);
        } catch {
          // ignore storage quota errors
        }
        api.updateUiPrefs({ last_update_check_date: todayKey }).catch(() => {});
      }
    }, 1800);
    return () => clearTimeout(timer);
  }, [uiPrefsReady, hasSettings, lastUpdateCheckDate, autoCheckEnabled, handleCheckUpdate]);

  const handleApplyUpdate = async () => {
    if (!updateInfo) return;
    setApplyingUpdate(true);
    setUpdateProgress({ stage: 'checking', progress: 1, message: '正在核验官方 Release 与校验文件...' });
    try {
      await api.applyUpdate({ repo: updateInfo.repo || '' });
      notify('更新包已校验就绪，T2Y 即将自动关闭并重启至新版本…', 'success');
    } catch (err) {
      notify(err.message, 'error');
      setApplyingUpdate(false);
    }
  };

  const handleOpenTutorial = useCallback(() => {
    tutorialReturnTabRef.current = activeTab;
    setTutorialOpen(true);
  }, [activeTab]);

  const handleCloseTutorial = useCallback(({ stayOnCurrentTab = false } = {}) => {
    setTutorialOpen(false);
    setTutorialCompleted(true);
    try {
      localStorage.setItem(TUTORIAL_STORAGE_KEY, '1');
    } catch {
      // ignore storage quota errors
    }
    api.updateUiPrefs({ tutorial_completed: true }).catch(() => {});
    if (!stayOnCurrentTab && tutorialReturnTabRef.current) {
      setActiveTab(tutorialReturnTabRef.current);
    }
  }, []);

  useEffect(() => {
    if (tutorialAutoCheckedRef.current) return;
    const seenFlag = tutorialCompleted ? '1' : '';
    if (
      !shouldAutoOpenTutorial({
        seenFlag,
        tutorialCompleted,
        authReady: authStatus === 'ready',
        uiPrefsReady,
        hasSettings,
        hasBlockingModal: updateModalOpen,
      })
    ) {
      if (authStatus === 'ready' && uiPrefsReady && hasSettings && tutorialCompleted) {
        tutorialAutoCheckedRef.current = true;
      }
      return;
    }
    const timer = setTimeout(() => {
      tutorialAutoCheckedRef.current = true;
      tutorialReturnTabRef.current = activeTab;
      setTutorialOpen(true);
    }, 600);
    return () => clearTimeout(timer);
  }, [authStatus, uiPrefsReady, hasSettings, tutorialCompleted, updateModalOpen, activeTab]);

  const handleToggleTheme = useCallback(() => {
    const nextTheme = theme === 'dark' ? 'light' : 'dark';
    setTheme(nextTheme);
    try {
      localStorage.setItem(THEME_STORAGE_KEY, nextTheme);
    } catch {
      // ignore storage quota errors
    }
    api.updateUiPrefs({ theme: nextTheme }).catch(() => {});
  }, [theme]);

  const handleOpenBacklogForBrowser = useCallback((browserId) => {
    backlogFilterSeqRef.current += 1;
    setBacklogBrowserFilter({ browserId: browserId || '', seq: backlogFilterSeqRef.current });
    setActiveTab('backlog');
  }, []);

  const handleOnboardingFinished = useCallback(() => {
    if (!onboardingCompleted) {
      try {
        localStorage.setItem('t2y_onboarding_done', '1');
      } catch {
        // ignore storage quota errors
      }
      setOnboardingCompleted(true);
      setWizardOpen(false);
    }
  }, [onboardingCompleted]);

  const handleToggleOnboarding = useCallback(() => {
    setWizardOpen((v) => !v);
  }, []);

  const handleSettingsSaved = useCallback((s) => setSettings(s), []);
  const handleCheckUpdateFromSettings = useCallback(
    (repo) => handleCheckUpdate({ silent: false, repo }),
    [handleCheckUpdate]
  );
  const handleOpenUpdateModal = useCallback(() => setUpdateModalOpen(true), []);

  const handleContactDev = async () => {
    if (tutorialOpen) {
      flushSync(() => {
        handleCloseTutorial({ stayOnCurrentTab: true });
      });
    }
    await openExternalUrl(FEISHU_CONTACT_URL);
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

  if (authStatus !== 'ready') {
    return (
      <div className="h-screen flex items-center justify-center bg-[var(--sidebar)] text-[var(--text)] p-4">
        {authStatus === 'checking' ? (
          <div className="text-[13px] text-[var(--muted)]">正在验证本地实例会话…</div>
        ) : authStatus === 'offline' ? (
          <div className="panel p-6 w-full max-w-sm space-y-4 shadow-md">
            <div className="space-y-1.5">
              <h1 className="text-[17px] font-bold">无法连接到本地服务</h1>
              <p className="text-[12.5px] text-[var(--muted)] leading-relaxed">
                本地后端服务尚未就绪或连接被中断，请确认后端进程仍在运行后重试。
              </p>
              {authError && (
                <div className="text-[12px] text-[var(--red)] bg-[var(--red-bg)] px-3 py-2 rounded-[6px] break-all">
                  {authError}
                </div>
              )}
            </div>
            <button type="button" onClick={bootstrapAuth} className="btn-primary w-full">
              <RefreshCw className="w-4 h-4" />
              重试连接
            </button>
          </div>
        ) : (
          <form onSubmit={handlePairSubmit} className="panel p-6 w-full max-w-sm space-y-4 shadow-md">
            <div className="space-y-1">
              <h1 className="text-[17px] font-bold">T2Y 本地控制台配对</h1>
              <p className="text-[12.5px] text-[var(--muted)] leading-relaxed">
                为防止本机其他端口或进程越权调用，请输入启动终端中显示的配对码（按当前端口 Origin 独立隔离）。
              </p>
            </div>
            <input
              type="password"
              value={pairCodeInput}
              onChange={(e) => setPairCodeInput(e.target.value)}
              placeholder="粘贴配对码…"
              autoComplete="off"
              required
              className="input-field t2y-mono"
            />
            {pairError && <div className="text-[12px] text-[var(--red)]">{pairError}</div>}
            <button type="submit" disabled={pairing} className="btn-primary w-full">
              {pairing ? '验证中…' : '验证并进入'}
            </button>
          </form>
        )}
      </div>
    );
  }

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
                data-tour={`nav-${item.id}`}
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
            onClick={handleOpenTutorial}
            title="动画教程引导"
            aria-label="动画教程引导"
            className="w-full flex items-center justify-center lg:justify-between gap-2 lg:px-2.5 py-2 rounded-[7px] text-[12px] font-medium text-[var(--muted)] hover:bg-[var(--hover)] hover:text-[var(--text)] transition-colors"
          >
            <span className="flex items-center gap-2 truncate">
              <PlayCircle className="w-3.5 h-3.5 shrink-0 text-[var(--blue)]" strokeWidth={1.85} />
              <span className="hidden lg:inline truncate">动画教程</span>
            </span>
            <span className="hidden lg:inline t2y-mono text-[10px] text-[var(--subtle)]">
              {TUTORIAL_STEPS.length}步
            </span>
          </button>

          <button
            type="button"
            data-tour="contact-developer"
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
              onClick={handleToggleTheme}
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
                profiles={profiles}
                onRefresh={refreshAll}
                onNavigate={setActiveTab}
                showOnboarding={wizardOpen}
                onboardingCompleted={onboardingCompleted}
                onOnboardingComplete={handleOnboardingFinished}
                onToggleOnboarding={handleToggleOnboarding}
                onOpenTutorial={handleOpenTutorial}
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
                initialFilter={backlogBrowserFilter}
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
                secuidJobUpdate={secuidJobUpdate}
              />
            </div>
            <div className={activeTab === 'queue' ? '' : 'hidden'}>
              <QueueHistoryView
                isActive={activeTab === 'queue'}
                scheduler={scheduler}
                onRefresh={refreshAll}
                wsInitSeq={wsInitSeq}
                notify={notify}
              />
            </div>
            <div className={activeTab === 'settings' ? '' : 'hidden'}>
              <SettingsView
                settings={settings}
                profiles={profiles}
                onSaved={handleSettingsSaved}
                ffmpegInstallProgress={ffmpegInstallProgress}
                appVersion={appVersion}
                updateInfo={updateInfo}
                checkingUpdate={checkingUpdate}
                onCheckUpdate={handleCheckUpdateFromSettings}
                onOpenUpdateModal={handleOpenUpdateModal}
                notify={notify}
              />
            </div>
          </div>
        </main>
      </div>

      {/* Interactive Spotlight Animated Onboarding Tour */}
      <TutorialTour
        open={tutorialOpen}
        onClose={handleCloseTutorial}
        onNavigate={setActiveTab}
        stats={stats}
        scheduler={scheduler}
        settings={settings}
        pausedByOverlay={updateModalOpen}
      />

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
              <div className="flex flex-wrap items-center gap-2">
                <ArrowDownToLine className="w-4 h-4 text-[var(--blue)] shrink-0" />
                <h3 className="text-[14.5px] font-semibold">发现新版本</h3>
                <span className="chip chip-amber">强烈建议更新</span>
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
              <div className="px-3.5 py-2.5 rounded-[8px] bg-[var(--amber-bg)] text-[var(--amber)] border border-[var(--line)] flex items-start gap-2 text-[12px] leading-relaxed">
                <Info className="w-4 h-4 shrink-0 mt-0.5" />
                <span>
                  新版本包含 TikTok 采集风控适配、稳定性修复与功能优化，<strong>强烈建议立即更新</strong>；如当前暂不方便重启，也可点击「暂不更新」继续使用。
                </span>
              </div>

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
                    onClick={() => openExternalUrl(updateInfo.release_url)}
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
                    暂不更新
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
