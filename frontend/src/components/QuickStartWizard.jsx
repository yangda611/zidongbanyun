import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  ArrowRight,
  CheckCircle2,
  Download,
  PlayCircle,
  RefreshCw,
  Sparkles,
  X,
} from 'lucide-react';
import { api, openExternalUrl } from '../api';
import { summarizePreflightEnv } from '../taskPresentation.js';

export default function QuickStartWizard({
  stats,
  scheduler,
  onNavigate,
  onRefresh,
  notify,
  visible,
  onboardingCompleted,
  onComplete,
  onDismiss,
  onOpenTutorial,
  onReadinessChange,
  ffmpegInstallProgress,
}) {
  const [preflight, setPreflight] = useState(null);
  const [checking, setChecking] = useState(false);
  const [actionBusy, setActionBusy] = useState('');
  const [installingFfmpeg, setInstallingFfmpeg] = useState(false);
  const completedTriggeredRef = useRef(false);
  const preflightSeqRef = useRef(0);

  const runPreflight = useCallback(async () => {
    const reqId = ++preflightSeqRef.current;
    setChecking(true);
    try {
      const res = await api.getPreflight();
      if (reqId !== preflightSeqRef.current) return;
      setPreflight(res);
    } catch {
      // ignore startup race
    } finally {
      if (reqId === preflightSeqRef.current) {
        setChecking(false);
      }
    }
  }, []);

  useEffect(() => {
    if (!visible) return;
    runPreflight();
  }, [
    visible,
    runPreflight,
    stats?.total_profiles,
    stats?.normal_accounts,
    stats?.monitored_creators,
    scheduler?.running,
  ]);

  const envSummary = summarizePreflightEnv(preflight);
  const envOk = envSummary.envOk;
  const profilesOk = (stats?.total_profiles || 0) > 0;
  const accountOk = (stats?.normal_accounts || 0) > 0;
  const creatorOk = (stats?.monitored_creators || 0) > 0;
  const runningOk = Boolean(scheduler?.running) || (stats?.today_published || 0) > 0;

  const doneCount = [envOk, profilesOk, accountOk, creatorOk, runningOk].filter(Boolean).length;

  useEffect(() => {
    if (onReadinessChange) {
      onReadinessChange({ doneCount, total: 5, envOk, preflight });
    }
  }, [doneCount, envOk, preflight, onReadinessChange]);

  // Auto-hide onboarding permanently once all 5 steps succeed on first run
  useEffect(() => {
    if (!onboardingCompleted && doneCount === 5 && preflight && !completedTriggeredRef.current) {
      completedTriggeredRef.current = true;
      notify('首次引导流程已全部完成，教学面板将自动隐藏', 'success');
      if (onComplete) onComplete();
    }
  }, [doneCount, onboardingCompleted, preflight, onComplete, notify]);

  const handleInstallFfmpeg = async () => {
    if (envSummary.isExternalInstallUrl) {
      await openExternalUrl(envSummary.installFfmpegUrl);
      return;
    }
    setInstallingFfmpeg(true);
    try {
      const res = await api.installFfmpeg(envSummary.installFfmpegUrl || undefined);
      notify(`FFmpeg 安装完成（${res.encoder}）`, 'success');
      await runPreflight();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setInstallingFfmpeg(false);
    }
  };

  if (!visible) return null;

  const steps = [
    {
      num: 1,
      title: '环境与比特浏览器',
      done: envOk,
      detail: envSummary.detail,
      actionLabel: envSummary.showSettingsAction ? '系统设置' : null,
      onAction: () => onNavigate('settings'),
      showFfmpegBtn: envSummary.showFfmpegInstall,
      showToolStatus: envSummary.loaded && !envSummary.toolsOk,
    },
    {
      num: 2,
      title: '同步指纹窗口',
      done: profilesOk,
      detail: profilesOk
        ? `已同步 ${stats.total_profiles} 个窗口`
        : '一键导入比特浏览器中的窗口配置',
      actionLabel: actionBusy === 'sync' ? '同步中…' : '一键同步',
      onAction: async () => {
        setActionBusy('sync');
        try {
          const res = await api.syncBitBrowser();
          notify(`同步完成：新增 ${res.summary.added}，更新 ${res.summary.updated}`, 'success');
          await onRefresh();
          await runPreflight();
        } catch (err) {
          notify(err.message, 'error');
        } finally {
          setActionBusy('');
        }
      },
    },
    {
      num: 3,
      title: '检测 YouTube 账号',
      done: accountOk,
      detail: accountOk
        ? `正常可用 ${stats.normal_accounts} 个`
        : '确认至少 1 个窗口已登录 YouTube Studio',
      actionLabel: profilesOk ? (actionBusy === 'check' ? '检测中…' : '批量检测') : '窗口管理',
      onAction: async () => {
        if (!profilesOk) {
          onNavigate('profiles');
          return;
        }
        setActionBusy('check');
        try {
          const res = await api.checkBatchStatus();
          notify(`检测完成：共检查 ${res.checked} 个窗口`, 'success');
          await onRefresh();
          await runPreflight();
        } catch (err) {
          notify(err.message, 'error');
        } finally {
          setActionBusy('');
        }
      },
    },
    {
      num: 4,
      title: '绑定 TikTok 博主',
      done: creatorOk,
      detail: creatorOk
        ? `已监控 ${stats.monitored_creators} 位博主`
        : '粘贴用户名解析 secUid 并绑定到窗口',
      actionLabel: '去获取助手',
      onAction: () => onNavigate('secuid'),
    },
    {
      num: 5,
      title: '启动全自动搬运',
      done: runningOk,
      detail: runningOk ? '引擎已运行或已有发布记录' : '开启定时监控与存量调度',
      actionLabel: actionBusy === 'start' ? '启动中…' : '立即启动',
      onAction: async () => {
        setActionBusy('start');
        try {
          await api.startScheduler();
          notify('全自动监控与搬运引擎已启动', 'success');
          await onRefresh();
        } catch (err) {
          notify(err.message, 'error');
        } finally {
          setActionBusy('');
        }
      },
    },
  ];

  return (
    <section className="panel t2y-enter overflow-hidden">
      <div className="panel-head">
        <div className="flex items-center gap-2.5">
          <span className="w-7 h-7 rounded-[7px] bg-[var(--soft)] border border-[var(--line)] flex items-center justify-center text-[var(--text)]">
            <Sparkles className="w-3.5 h-3.5" />
          </span>
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-[14px] font-semibold">首次使用引导</h2>
              <span className="chip t2y-mono">{doneCount} / 5</span>
            </div>
            <p className="text-[11.5px] text-[var(--muted)]">
              按顺序完成以下 5 步即可跑通全自动搬运，全部走通后将自动隐藏
            </p>
          </div>
        </div>
        <div className="flex items-center gap-1.5">
          {onOpenTutorial && (
            <button
              type="button"
              onClick={onOpenTutorial}
              className="btn-secondary btn-compact"
            >
              <PlayCircle className="w-3.5 h-3.5 text-[var(--blue)]" />
              动画教程
            </button>
          )}
          <button
            type="button"
            onClick={runPreflight}
            disabled={checking}
            className="btn-secondary btn-compact"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${checking ? 'animate-spin' : ''}`} />
            重新检测
          </button>
          {onDismiss && (
            <button
              type="button"
              onClick={onDismiss}
              className="icon-btn"
              aria-label="收起引导"
            >
              <X className="w-4 h-4" />
            </button>
          )}
        </div>
      </div>

      <div className="panel-body">
        <div className="grid grid-cols-1 md:grid-cols-5 gap-2.5">
          {steps.map((s) => (
            <div
              key={s.num}
              className={`rounded-[8px] border p-3 flex flex-col justify-between gap-2.5 transition-colors ${
                s.done
                  ? 'border-[var(--line)] bg-[var(--soft)]'
                  : 'border-[var(--line-strong)] bg-[var(--surface)]'
              }`}
            >
              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-1.5">
                  <span className="t2y-mono text-[11px] font-semibold text-[var(--muted)]">
                    0{s.num}
                  </span>
                  {s.done ? (
                    <span className="chip chip-green">
                      <CheckCircle2 className="w-3 h-3" />
                      已完成
                    </span>
                  ) : (
                    <span className="chip">待完成</span>
                  )}
                </div>
                <div className="text-[13px] font-semibold leading-snug">{s.title}</div>
                <div className="text-[11.5px] text-[var(--muted)] leading-relaxed">{s.detail}</div>
                {s.showToolStatus && (
                  <div className="space-y-1 pt-0.5 text-[10.5px] leading-snug">
                    <div className="flex flex-wrap items-center gap-1">
                      <span className={`chip ${envSummary.ffmpegOk ? 'chip-green' : 'chip-red'}`}>
                        FFmpeg {envSummary.ffmpegOk ? '就绪' : '缺失'}
                      </span>
                      <span className={`chip ${envSummary.ffprobeOk ? 'chip-green' : 'chip-red'}`}>
                        ffprobe {envSummary.ffprobeOk ? '就绪' : '缺失'}
                      </span>
                    </div>
                    <div className="text-[var(--muted)]">
                      {envSummary.impactMessage}
                      {`（原片上传：${envSummary.originalUploadOk ? '可用' : '需 ffprobe'}；去重：${
                        envSummary.dedupOk ? '可用' : '需 FFmpeg + ffprobe'
                      }）`}
                    </div>
                  </div>
                )}
              </div>

              <div className="flex flex-col gap-1.5 pt-1">
                {s.showFfmpegBtn && (
                  <button
                    type="button"
                    onClick={handleInstallFfmpeg}
                    disabled={installingFfmpeg}
                    className="btn-primary btn-compact w-full"
                  >
                    <Download className="w-3.5 h-3.5" />
                    {installingFfmpeg
                      ? `安装中 ${Math.round(ffmpegInstallProgress?.progress || 0)}%`
                      : envSummary.isExternalInstallUrl
                      ? '前往安装 FFmpeg'
                      : '一键安装 FFmpeg'}
                  </button>
                )}
                {!s.done && s.actionLabel && (
                  <button
                    type="button"
                    onClick={s.onAction}
                    disabled={Boolean(actionBusy)}
                    className="btn-secondary btn-compact w-full justify-between"
                  >
                    <span>{s.actionLabel}</span>
                    <ArrowRight className="w-3.5 h-3.5 opacity-70" />
                  </button>
                )}
              </div>
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}
