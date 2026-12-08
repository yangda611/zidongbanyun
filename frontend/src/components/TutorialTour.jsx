import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Download,
  DownloadCloud,
  Pause,
  Play,
  Radar,
  RefreshCw,
  RotateCcw,
  Send,
  Sparkles,
  Square,
  Terminal,
  X,
} from 'lucide-react';
import { api } from '../api';
import {
  TUTORIAL_STEPS,
  TUTORIAL_STORAGE_KEY,
  clampStepIndex,
  computeCuteBubbleLayout,
  computePopoverLayout,
  evaluateStepCompletion,
  getActivePhaseIndex,
  getNextFocusIndex,
  isRectVisibleInViewport,
  isVerticallyScrollable,
} from '../tutorialTour';

const TYPED_DEMO_URL = 'https://www.tiktok.com/@soulserenader';

function CuteCatSticker() {
  return (
    <svg
      className="ob-cat-sticker"
      viewBox="0 0 96 84"
      width="76"
      height="68"
      fill="none"
      aria-hidden="true"
    >
      <circle cx="48" cy="46" r="32" fill="var(--ob-cat-badge-bg)" />
      <path
        className="ob-cat-spark"
        d="M15 19l1.6 3.4L20 24l-3.4 1.6L15 29l-1.6-3.4L10 24l3.4-1.6L15 19z"
        fill="var(--ob-cute-spark)"
      />
      <path
        className="ob-cat-heart"
        d="M77 25c-4.5-3.2-7-5.6-7-8.4 0-2.1 1.6-3.6 3.6-3.6 1.3 0 2.6.7 3.4 1.8.8-1.1 2.1-1.8 3.4-1.8 2 0 3.6 1.5 3.6 3.6 0 2.8-2.5 5.2-7 8.4z"
        fill="var(--ob-cute-accent)"
      />
      <path
        d="M27 36L29 17c.3-2 2.7-2.8 4.2-1.4L44 26"
        fill="var(--ob-cat-body)"
        stroke="var(--ob-cat-stroke)"
        strokeWidth="2.4"
        strokeLinejoin="round"
      />
      <path
        d="M69 36L67 17c-.3-2-2.7-2.8-4.2-1.4L52 26"
        fill="var(--ob-cat-body)"
        stroke="var(--ob-cat-stroke)"
        strokeWidth="2.4"
        strokeLinejoin="round"
      />
      <path d="M31.5 31l1.2-9 7.3 6.5" fill="var(--ob-cat-blush)" opacity="0.7" />
      <path d="M64.5 31l-1.2-9-7.3 6.5" fill="var(--ob-cat-blush)" opacity="0.7" />
      <ellipse
        cx="48"
        cy="49"
        rx="25"
        ry="21"
        fill="var(--ob-cat-body)"
        stroke="var(--ob-cat-stroke)"
        strokeWidth="2.4"
      />
      <g className="ob-cat-eyes">
        <circle cx="39" cy="46" r="3.2" fill="var(--ob-cat-stroke)" />
        <circle cx="37.8" cy="44.8" r="1.1" fill="#FFFFFF" />
        <circle cx="57" cy="46" r="3.2" fill="var(--ob-cat-stroke)" />
        <circle cx="55.8" cy="44.8" r="1.1" fill="#FFFFFF" />
      </g>
      <ellipse cx="31.5" cy="52" rx="4.2" ry="2.3" fill="var(--ob-cat-blush)" opacity="0.75" />
      <ellipse cx="64.5" cy="52" rx="4.2" ry="2.3" fill="var(--ob-cat-blush)" opacity="0.75" />
      <path
        d="M44 51.5q2 3 4 0 2 3 4 0"
        stroke="var(--ob-cat-stroke)"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <g className="ob-cat-paw">
        <path
          d="M24 58c-6.5-2-9.5-7.5-7-11.5 2-3.2 7-2.2 10 2.5"
          fill="var(--ob-cat-body)"
          stroke="var(--ob-cat-stroke)"
          strokeWidth="2.4"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
        <circle cx="20.5" cy="49.5" r="1.4" fill="var(--ob-cat-blush)" />
      </g>
    </svg>
  );
}

function PointerCursor({ x, y, clicking }) {
  return (
    <div
      className={`t2y-tour-cursor ${clicking ? 'is-clicking' : ''}`}
      style={{ left: `${x}%`, top: `${y}%` }}
    >
      <svg width="20" height="22" viewBox="0 0 20 22" fill="none" aria-hidden="true">
        <path
          d="M2.2 1.8L17.2 11.4L10.3 12.6L6.9 19.2L2.2 1.8Z"
          fill="#151716"
          stroke="#ffffff"
          strokeWidth="1.7"
          strokeLinejoin="round"
        />
      </svg>
    </div>
  );
}

function EnvScene({ phase }) {
  const connected = phase >= 2;
  const testing = phase === 1;
  const installing = phase === 3;
  const ffmpegDone = phase >= 4;
  return (
    <div className="p-2.5 space-y-2 text-[10.5px]">
      <div className="rounded-[7px] border border-[var(--line)] bg-[var(--surface)] p-2 space-y-1.5">
        <div className="flex items-center justify-between gap-2">
          <span className="font-semibold text-[var(--text)]">比特浏览器 API</span>
          <span
            className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-[5px] border text-[9.5px] font-semibold transition-all ${
              connected
                ? 'bg-[var(--green-bg)] text-[var(--green)] border-transparent'
                : testing
                ? 'bg-[var(--blue-bg)] text-[var(--blue)] border-[var(--blue)]/40 scale-95'
                : 'bg-[var(--soft)] text-[var(--text)] border-[var(--line-strong)]'
            }`}
          >
            {connected ? (
              <>
                <Check className="w-2.5 h-2.5" />
                已连通 · 3 窗口
              </>
            ) : (
              <>
                <Radar className={`w-2.5 h-2.5 ${testing ? 'animate-spin' : ''}`} />
                {testing ? '检测中…' : '连接测试'}
              </>
            )}
          </span>
        </div>
        <div className="grid grid-cols-3 gap-1.5 t2y-mono text-[9.5px] text-[var(--muted)]">
          <div className="col-span-2 px-2 py-1 rounded bg-[var(--soft)] border border-[var(--line)]">
            127.0.0.1
          </div>
          <div className="px-2 py-1 rounded bg-[var(--soft)] border border-[var(--line)]">
            54345
          </div>
        </div>
      </div>

      <div className="rounded-[7px] border border-[var(--line)] bg-[var(--surface)] p-2 space-y-1.5">
        <div className="flex items-center justify-between gap-2">
          <div>
            <span className="font-semibold text-[var(--text)]">FFmpeg / ffprobe</span>
            <span className="ml-1.5 text-[9px] text-[var(--subtle)]">（原片校验需 ffprobe，去重需两者）</span>
          </div>
          <span
            className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-[5px] text-[9.5px] font-semibold transition-all ${
              ffmpegDone
                ? 'bg-[var(--green-bg)] text-[var(--green)]'
                : installing
                ? 'bg-[var(--primary)] text-[var(--on-primary)] scale-95'
                : 'bg-[var(--soft)] text-[var(--text)] border border-[var(--line-strong)]'
            }`}
          >
            {ffmpegDone ? (
              <>
                <CheckCircle2 className="w-2.5 h-2.5" />
                已就绪
              </>
            ) : (
              <>
                <Download className="w-2.5 h-2.5" />
                {installing ? '下载安装中…' : '一键安装 FFmpeg'}
              </>
            )}
          </span>
        </div>
        <div className="h-1.5 rounded-full bg-[var(--hover)] overflow-hidden">
          <div
            className="h-full rounded-full transition-all duration-700"
            style={{
              width: ffmpegDone ? '100%' : installing ? '68%' : connected ? '14%' : '0%',
              background: ffmpegDone ? 'var(--green)' : 'var(--blue)',
            }}
          />
        </div>
      </div>
    </div>
  );
}

function ProfilesScene({ phase }) {
  const synced = phase >= 2;
  const syncing = phase === 1;
  const checking = phase === 3;
  const verified = phase >= 4;
  return (
    <div className="p-2.5 space-y-2 text-[10.5px]">
      <div className="flex items-center justify-between gap-1.5">
        <span className="font-semibold text-[var(--text)]">浏览器窗口</span>
        <div className="flex items-center gap-1.5">
          <span
            className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-[5px] border text-[9.5px] font-semibold transition-transform ${
              syncing
                ? 'bg-[var(--blue-bg)] text-[var(--blue)] border-[var(--blue)]/40 scale-95'
                : 'bg-[var(--surface)] text-[var(--text)] border-[var(--line-strong)]'
            }`}
          >
            <RefreshCw className={`w-2.5 h-2.5 ${syncing ? 'animate-spin' : ''}`} />
            同步比特浏览器
          </span>
          <span
            className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-[5px] border text-[9.5px] font-semibold transition-transform ${
              checking
                ? 'bg-[var(--blue-bg)] text-[var(--blue)] border-[var(--blue)]/40 scale-95'
                : 'bg-[var(--surface)] text-[var(--text)] border-[var(--line-strong)]'
            }`}
          >
            <Radar className={`w-2.5 h-2.5 ${checking ? 'animate-spin' : ''}`} />
            一键批量检测
          </span>
        </div>
      </div>

      <div className="rounded-[7px] border border-[var(--line)] bg-[var(--surface)] divide-y divide-[var(--line)] overflow-hidden min-h-[82px]">
        {!synced ? (
          <div className="h-[82px] flex items-center justify-center text-[10px] text-[var(--subtle)]">
            {syncing ? '正在从比特浏览器同步窗口配置…' : '暂无窗口，点击「同步比特浏览器」导入'}
          </div>
        ) : (
          [
            { name: 'youtebe测试1', proxy: 'socks5://72.1.145.***:5506', id: '#02053cbf' },
            { name: 'Shorts矩阵2', proxy: 'socks5://45.82.19.***:8080', id: '#9a71c4de' },
          ].map((row) => (
            <div
              key={row.id}
              className="t2y-tour-pop px-2.5 py-2 flex items-center justify-between gap-2"
            >
              <div className="min-w-0">
                <div className="font-semibold text-[var(--text)] truncate">
                  {row.name}{' '}
                  <span className="t2y-mono text-[9px] text-[var(--subtle)]">{row.id}</span>
                </div>
                <div className="t2y-mono text-[9px] text-[var(--muted)] truncate">{row.proxy}</div>
              </div>
              <span
                className={`px-2 py-0.5 rounded-full text-[9px] font-semibold shrink-0 transition-colors ${
                  verified
                    ? 'bg-[var(--green-bg)] text-[var(--green)]'
                    : checking
                    ? 'bg-[var(--blue-bg)] text-[var(--blue)]'
                    : 'bg-[var(--soft)] text-[var(--muted)]'
                }`}
              >
                {verified ? '正常 · 已登录' : checking ? '检测中…' : '待检测'}
              </span>
            </div>
          ))
        )}
      </div>
    </div>
  );
}

function CollectorScene({ phase }) {
  const dropdownOpen = phase === 1;
  const selected = phase >= 2;
  const probing = phase === 3;
  const probeOk = phase >= 4;
  return (
    <div className="p-2.5 space-y-2 text-[10.5px]">
      <div className="rounded-[7px] border border-[var(--line)] bg-[var(--surface)] p-2 space-y-1.5 relative">
        <div className="flex items-center justify-between">
          <span className="font-semibold text-[var(--text)]">TikTok 采集专用窗口</span>
          <span
            className={`text-[9.5px] font-semibold transition-colors ${
              probing ? 'text-[var(--blue)]' : 'text-[var(--muted)]'
            }`}
          >
            {probing ? '检测中…' : '一键检测 TikTok 采集'}
          </span>
        </div>
        <div
          className={`px-2 py-1 rounded-[5px] border t2y-mono text-[9.5px] flex items-center justify-between transition-colors ${
            dropdownOpen
              ? 'border-[var(--blue)] bg-[var(--blue-bg)]/40 text-[var(--text)]'
              : 'border-[var(--line)] bg-[var(--soft)] text-[var(--text)]'
          }`}
        >
          <span className="truncate">
            {selected ? 'youtebe测试1 · #02053cbf · socks5://***' : '自动选择（优先复用已打开窗口）'}
          </span>
          <span className="opacity-60 ml-1">▾</span>
        </div>
        {dropdownOpen && (
          <div className="t2y-tour-pop absolute left-2 right-2 top-[52px] z-20 rounded-[6px] border border-[var(--line-strong)] bg-[var(--surface)] shadow-md p-1 space-y-0.5 text-[9.5px] t2y-mono">
            <div className="px-1.5 py-0.5 rounded text-[var(--muted)]">自动选择</div>
            <div className="px-1.5 py-0.5 rounded bg-[var(--blue-bg)] text-[var(--blue)] font-semibold">
              ✓ youtebe测试1 · #02053cbf
            </div>
          </div>
        )}
        <div className="grid grid-cols-2 gap-1.5 pt-0.5 text-[9.5px]">
          <div
            className={`px-2 py-1 rounded border flex items-center justify-between transition-colors ${
              phase === 2
                ? 'border-[var(--blue)] bg-[var(--blue-bg)]/50'
                : 'border-[var(--line)] bg-[var(--soft)]'
            }`}
          >
            <span className="text-[var(--muted)]">轮询间隔</span>
            <strong className="t2y-mono text-[var(--text)]">12 分钟</strong>
          </div>
          <div
            className={`px-2 py-1 rounded border flex items-center justify-between transition-colors ${
              phase === 2
                ? 'border-[var(--blue)] bg-[var(--blue-bg)]/50'
                : 'border-[var(--line)] bg-[var(--soft)]'
            }`}
          >
            <span className="text-[var(--muted)]">随机抖动</span>
            <strong className="t2y-mono text-[var(--text)]">± 3 分钟</strong>
          </div>
        </div>
      </div>

      {probeOk && (
        <div className="t2y-tour-pop rounded-[6px] border border-[var(--line)] bg-[var(--green-bg)] text-[var(--green)] px-2.5 py-1.5 flex items-center justify-between text-[9.5px] font-semibold">
          <span>✓ 可免登录采集 · 比特浏览器</span>
          <span className="t2y-mono">msToken 144位 (OK)</span>
        </div>
      )}
    </div>
  );
}

function SecUidScene({ phase, typedLen }) {
  const text = phase === 0 ? TYPED_DEMO_URL.slice(0, typedLen) : TYPED_DEMO_URL;
  const parsing = phase === 1 || phase === 2;
  const done = phase >= 2;
  const bound = phase >= 4;
  return (
    <div className="p-2.5 space-y-1.5 text-[10px]">
      <div className="rounded-[7px] border border-[var(--line)] bg-[var(--surface)] p-2 space-y-1.5">
        <div className="px-2 py-1 rounded bg-[var(--soft)] border border-[var(--line)] t2y-mono text-[9.5px] text-[var(--text)] min-h-[24px] flex items-center">
          <span className="truncate">{text}</span>
          {phase === 0 && (
            <span className="inline-block w-[1.5px] h-3 bg-[var(--blue)] ml-0.5 animate-pulse" />
          )}
        </div>
        <div className="flex items-center justify-between gap-2">
          <span className="px-1.5 py-0.5 rounded-full bg-[var(--blue-bg)] text-[var(--blue)] text-[8.5px] font-semibold">
            主通道 · 比特浏览器
          </span>
          <span
            className={`px-2 py-0.5 rounded-[5px] bg-[var(--primary)] text-[var(--on-primary)] text-[9.5px] font-semibold transition-transform ${
              phase === 1 ? 'scale-95' : ''
            }`}
          >
            {phase === 1 ? '解析中…' : '开始批量获取'}
          </span>
        </div>
      </div>

      <div className="rounded-[7px] border border-[var(--line)] bg-[var(--surface)] p-2 space-y-1.5">
        <div className="h-1 rounded-full bg-[var(--hover)] overflow-hidden">
          <div
            className="h-full rounded-full transition-all duration-500"
            style={{
              width: done ? '100%' : parsing ? '55%' : '0%',
              background: done ? 'var(--green)' : 'var(--blue)',
            }}
          />
        </div>
        <div className="flex items-center justify-between gap-1.5">
          <div className="min-w-0 t2y-mono text-[9px]">
            {done ? (
              <span className="text-[var(--text)] font-semibold">
                @soulserenader · <span className="text-[var(--green)]">50 作品</span>
              </span>
            ) : (
              <span className="text-[var(--subtle)]">等待解析结果…</span>
            )}
          </div>
          <span
            className={`px-2 py-0.5 rounded-[5px] text-[9px] font-semibold shrink-0 transition-all ${
              bound
                ? 'bg-[var(--green-bg)] text-[var(--green)]'
                : done
                ? 'bg-[var(--primary)] text-[var(--on-primary)]'
                : 'bg-[var(--soft)] text-[var(--subtle)]'
            } ${phase === 3 ? 'scale-95' : ''}`}
          >
            {bound ? '✓ 已绑定 youtebe测试1' : '一键绑定'}
          </span>
        </div>
      </div>
    </div>
  );
}

function BacklogScene({ phase }) {
  const modalOpen = phase === 2 || phase === 3;
  const downloaded = phase === 3;
  const batchSelected = phase >= 4;
  const cards = [
    { id: 1, dur: '1:09', plays: '12.4K', bg: 'linear-gradient(145deg,#334e68,#102a43)' },
    { id: 2, dur: '0:48', plays: '97.8K', bg: 'linear-gradient(145deg,#4c3556,#1f1626)' },
    { id: 3, dur: '0:34', plays: '154K', bg: 'linear-gradient(145deg,#2d4c3e,#14241d)' },
  ];
  return (
    <div className="p-2.5 space-y-1.5 text-[10px] relative h-[126px]">
      <div className="flex items-center justify-between">
        <span className="text-[9.5px] text-[var(--muted)]">50 条作品 · 点击封面预览/下载</span>
        <span
          className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-[5px] bg-[var(--primary)] text-[var(--on-primary)] text-[9px] font-semibold ${
            phase === 0 ? 'scale-95' : ''
          }`}
        >
          <DownloadCloud className="w-2.5 h-2.5" />
          拉取历史视频
        </span>
      </div>

      <div className="grid grid-cols-3 gap-2">
        {cards.map((c, idx) => {
          const checked = batchSelected && idx < 2;
          const hovered = phase === 1 && idx === 0;
          return (
            <div
              key={c.id}
              className={`rounded-[6px] overflow-hidden border transition-all ${
                checked
                  ? 'border-[var(--blue)] ring-1 ring-[var(--blue)]'
                  : 'border-[var(--line)]'
              }`}
            >
              <div
                className="relative h-[68px] flex items-center justify-center text-white"
                style={{ background: c.bg }}
              >
                <span
                  className={`absolute top-1 right-1 w-3 h-3 rounded-[3px] border flex items-center justify-center text-[8px] ${
                    checked
                      ? 'bg-[var(--blue)] border-[var(--blue)] text-white'
                      : 'bg-white/90 border-black/20'
                  }`}
                >
                  {checked && <Check className="w-2 h-2" strokeWidth={3} />}
                </span>
                <span
                  className={`w-6 h-6 rounded-full bg-black/65 flex items-center justify-center transition-opacity ${
                    hovered ? 'opacity-100 scale-105' : 'opacity-45'
                  }`}
                >
                  <Play className="w-3 h-3 fill-current ml-0.5" />
                </span>
                <span className="absolute bottom-1 left-1 px-1 rounded bg-black/70 t2y-mono text-[8px]">
                  {c.dur} · {c.plays}
                </span>
              </div>
              <div className="bg-[var(--surface)] px-1.5 py-1 text-[8.5px] font-medium truncate text-[var(--text)]">
                Short #{c.id}
              </div>
            </div>
          );
        })}
      </div>

      {modalOpen && (
        <div className="t2y-tour-pop absolute inset-x-4 top-3 bottom-1 z-20 rounded-[8px] border border-[var(--line-strong)] bg-[var(--surface)] shadow-xl p-2 flex gap-2 items-center">
          <div
            className="w-14 h-full rounded-[6px] shrink-0 relative flex items-center justify-center text-white"
            style={{ background: 'linear-gradient(145deg,#334e68,#102a43)' }}
          >
            <Play className="w-4 h-4 fill-current opacity-85" />
            <div className="absolute bottom-1 inset-x-1 h-1 rounded bg-white/25 overflow-hidden">
              <div className="h-full w-2/3 bg-white rounded" />
            </div>
          </div>
          <div className="flex-1 min-w-0 space-y-1.5">
            <div className="flex items-center justify-between gap-1">
              <span className="font-semibold text-[10px] truncate">视频预览与下载</span>
              <span className="px-1.5 py-0.5 rounded-full bg-[var(--green-bg)] text-[var(--green)] text-[8px] font-semibold leading-none">
                无水印
              </span>
            </div>
            <div className="t2y-mono text-[8.5px] text-[var(--muted)]">
              1080×1920 · 6.4 MB · 1:09
            </div>
            <div className="flex items-center gap-1">
              <span
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-[5px] text-[8.5px] font-semibold transition-all ${
                  downloaded
                    ? 'bg-[var(--green-bg)] text-[var(--green)]'
                    : 'bg-[var(--primary)] text-[var(--on-primary)]'
                }`}
              >
                {downloaded ? (
                  <>
                    <Check className="w-2.5 h-2.5" />
                    已下载 MP4
                  </>
                ) : (
                  <>
                    <Download className="w-2.5 h-2.5" />
                    下载无水印 MP4
                  </>
                )}
              </span>
            </div>
          </div>
        </div>
      )}

      {batchSelected && (
        <div className="t2y-tour-slide-up absolute bottom-0.5 inset-x-6 z-20 rounded-full border border-[var(--line-strong)] bg-[var(--surface)] shadow-md px-2.5 py-1 flex items-center justify-between text-[8.5px]">
          <strong className="t2y-mono">已选 2 条</strong>
          <div className="flex items-center gap-1">
            <span className="px-1.5 py-0.5 rounded bg-[var(--soft)] border border-[var(--line)] font-semibold">
              加入待发
            </span>
            <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-[var(--primary)] text-[var(--on-primary)] font-semibold">
              <Send className="w-2 h-2" />
              立即发布
            </span>
          </div>
        </div>
      )}
    </div>
  );
}

function EngineScene({ phase }) {
  const running = phase >= 1;
  const lines = [
    { min: 1, lvl: 'SUCCESS', color: '#a9dbb3', text: '全自动监控与搬运引擎已启动' },
    { min: 2, lvl: 'INFO', color: '#a7c7e9', text: '已为 @soulserenader 建立监控基线，跳过历史存量' },
    { min: 3, lvl: 'SUCCESS', color: '#a9dbb3', text: '发现新作品 [77164...] → 已高优先级入队' },
    { min: 4, lvl: 'SUCCESS', color: '#a9dbb3', text: 'YouTube Shorts 发布成功（日志 7 天自动清理）' },
  ].filter((l) => phase >= l.min);

  return (
    <div className="p-2.5 space-y-1.5 text-[10px]">
      <div className="rounded-[7px] border border-[var(--line)] bg-[var(--surface)] px-2.5 py-1.5 flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <span className="font-semibold text-[var(--text)]">自动任务引擎</span>
          <span
            className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded-full text-[8.5px] font-semibold ${
              running
                ? 'bg-[var(--green-bg)] text-[var(--green)]'
                : 'bg-[var(--soft)] text-[var(--muted)]'
            }`}
          >
            <i className={`live-dot ${running ? 'running' : ''}`} />
            {running ? '运行中' : '已暂停'}
          </span>
        </div>
        <span
          className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-[5px] text-[9px] font-semibold transition-all ${
            running
              ? 'bg-[var(--red-bg)] text-[var(--red)]'
              : 'bg-[var(--primary)] text-[var(--on-primary)]'
          } ${phase === 1 ? 'scale-95' : ''}`}
        >
          {running ? <Square className="w-2.5 h-2.5" /> : <Play className="w-2.5 h-2.5" />}
          {running ? '停止全自动任务' : '启动全自动任务'}
        </span>
      </div>

      <div className="rounded-[7px] bg-[#161917] border border-[#2a2f2b] p-2 h-[74px] overflow-hidden t2y-mono text-[8.7px] leading-[1.55] space-y-0.5">
        <div className="flex items-center justify-between text-[#88918a] text-[8px] pb-0.5 border-b border-white/10">
          <span className="inline-flex items-center gap-1">
            <Terminal className="w-2.5 h-2.5" />
            实时运行日志
          </span>
          <span>12 ± 3 min 轮询</span>
        </div>
        {lines.length === 0 ? (
          <div className="text-[#6e7770] pt-1">等待启动全自动监控引擎…</div>
        ) : (
          lines.map((line, i) => (
            <div key={i} className="t2y-tour-pop truncate text-[#e7eae6]">
              <span style={{ color: line.color }} className="font-semibold mr-1.5">
                [{line.lvl}]
              </span>
              {line.text}
            </div>
          ))
        )}
      </div>
    </div>
  );
}

export default function TutorialTour({
  open,
  onClose,
  onNavigate,
  stats,
  scheduler,
  settings,
  pausedByOverlay = false,
}) {
  const [stepIndex, setStepIndex] = useState(0);
  const [autoPlay, setAutoPlay] = useState(true);
  const [finished, setFinished] = useState(false);
  const [phaseIndex, setPhaseIndex] = useState(0);
  const [typedLen, setTypedLen] = useState(0);
  const [isClicking, setIsClicking] = useState(false);
  const [ripple, setRipple] = useState(null);
  const [targetRect, setTargetRect] = useState(null);
  const [viewport, setViewport] = useState(() => ({
    width: typeof window !== 'undefined' ? window.innerWidth : 1280,
    height: typeof window !== 'undefined' ? window.innerHeight : 800,
  }));
  const [cardSize, setCardSize] = useState({ width: 452, height: 486 });
  const [cuteCardSize, setCuteCardSize] = useState({ width: 312, height: 248 });
  const [preflight, setPreflight] = useState(null);
  const [videoTotal, setVideoTotal] = useState(0);
  const [isClosing, setIsClosing] = useState(false);
  const [isCuteBodyScrollable, setIsCuteBodyScrollable] = useState(false);

  const dialogRef = useRef(null);
  const cardRef = useRef(null);
  const cuteCardRef = useRef(null);
  const cuteBodyRef = useRef(null);
  const cuteCtaRef = useRef(null);
  const progressBarRef = useRef(null);
  const elapsedRef = useRef(0);
  const lastFrameRef = useRef(0);
  const lastPhaseRef = useRef(-1);
  const clickTimerRef = useRef(null);
  const closeTimerRef = useRef(null);
  const openerRef = useRef(null);
  const prevOpenRef = useRef(false);
  const internalCloseRef = useRef(false);
  const isClosingRef = useRef(false);

  const step = TUTORIAL_STEPS[clampStepIndex(stepIndex)] || TUTORIAL_STEPS[0];
  const isLastStep = stepIndex === TUTORIAL_STEPS.length - 1;
  const isCuteContactStep = step.kind === 'cute-contact' || step.id === 'contact';

  const completionMap = useMemo(
    () =>
      evaluateStepCompletion({
        stats: { ...(stats || {}), total_videos: Number(stats?.total_videos || videoTotal || 0) },
        scheduler,
        settings,
        preflight,
      }),
    [stats, videoTotal, scheduler, settings, preflight]
  );

  const restoreOpenerFocus = useCallback(() => {
    const opener = openerRef.current;
    openerRef.current = null;
    if (opener && opener.isConnected && typeof opener.focus === 'function') {
      opener.focus();
      return;
    }
    const fallback =
      document.querySelector('button[aria-label="动画教程引导"]') ||
      document.querySelector('[data-tour="nav-dashboard"]') ||
      document.querySelector('main');
    if (fallback && typeof fallback.focus === 'function') {
      if (fallback.tagName === 'MAIN' && !fallback.hasAttribute('tabindex')) {
        fallback.setAttribute('tabindex', '-1');
      }
      fallback.focus();
    }
  }, []);

  // Track open transitions to save/restore focus cleanly without interfering with external unmount
  useEffect(() => {
    const wasOpen = prevOpenRef.current;
    prevOpenRef.current = open;

    if (!wasOpen && open) {
      internalCloseRef.current = false;
      isClosingRef.current = false;
      setIsClosing(false);
      setIsCuteBodyScrollable(false);
      const active = document.activeElement;
      if (active && active !== document.body && active !== document.documentElement) {
        openerRef.current = active;
      } else {
        openerRef.current = null;
      }
    } else if (wasOpen && !open) {
      if (closeTimerRef.current) {
        clearTimeout(closeTimerRef.current);
        closeTimerRef.current = null;
      }
      isClosingRef.current = false;
      setIsClosing(false);
      setIsCuteBodyScrollable(false);
      if (internalCloseRef.current) {
        internalCloseRef.current = false;
        requestAnimationFrame(() => restoreOpenerFocus());
      } else {
        openerRef.current = null;
      }
    }
  }, [open, restoreOpenerFocus]);

  useEffect(() => {
    if (!pausedByOverlay) return;
    if (closeTimerRef.current) {
      clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    if (isClosingRef.current) {
      isClosingRef.current = false;
      setIsClosing(false);
    }
  }, [pausedByOverlay]);

  useEffect(
    () => () => {
      isClosingRef.current = false;
      if (closeTimerRef.current) {
        clearTimeout(closeTimerRef.current);
        closeTimerRef.current = null;
      }
    },
    []
  );

  // Reset to step 0 when newly opened & fetch live preflight status for Step 1 badge
  useEffect(() => {
    if (!open) return undefined;
    isClosingRef.current = false;
    setStepIndex(0);
    setAutoPlay(true);
    setFinished(false);
    setIsClosing(false);
    elapsedRef.current = 0;
    lastPhaseRef.current = -1;
    setPhaseIndex(0);
    setTypedLen(0);
    let cancelled = false;
    api
      .getPreflight()
      .then((res) => {
        if (!cancelled) setPreflight(res);
      })
      .catch(() => {
        // ignore preflight errors inside tutorial
      });
    api
      .listVideos({ limit: 1 })
      .then((res) => {
        if (!cancelled) setVideoTotal(Number(res?.total || 0));
      })
      .catch(() => {
        // ignore video count errors inside tutorial
      });
    return () => {
      cancelled = true;
      if (clickTimerRef.current) {
        clearTimeout(clickTimerRef.current);
        clickTimerRef.current = null;
      }
    };
  }, [open]);

  const resetStepAnimation = useCallback(() => {
    elapsedRef.current = 0;
    lastPhaseRef.current = -1;
    setPhaseIndex(0);
    setTypedLen(0);
    setFinished(false);
    if (progressBarRef.current) {
      progressBarRef.current.style.width = '0%';
    }
  }, []);

  const goToStep = useCallback(
    (nextIdx) => {
      if (isClosingRef.current) return;
      const clamped = clampStepIndex(nextIdx);
      setStepIndex(clamped);
      resetStepAnimation();
    },
    [resetStepAnimation]
  );

  const handleClose = useCallback(
    (stayOnCurrentTab = false) => {
      if (clickTimerRef.current) {
        clearTimeout(clickTimerRef.current);
        clickTimerRef.current = null;
      }
      if (isClosingRef.current || isClosing) return;

      try {
        localStorage.setItem(TUTORIAL_STORAGE_KEY, '1');
      } catch {
        // ignore storage quota errors
      }

      const reducedMotion =
        typeof window !== 'undefined' &&
        typeof window.matchMedia === 'function' &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;

      isClosingRef.current = true;

      if (isCuteContactStep && !reducedMotion) {
        setIsClosing(true);
        closeTimerRef.current = setTimeout(() => {
          closeTimerRef.current = null;
          isClosingRef.current = false;
          setIsClosing(false);
          internalCloseRef.current = true;
          onClose({ stayOnCurrentTab, tab: step.tab });
        }, 180);
        return;
      }

      internalCloseRef.current = true;
      onClose({ stayOnCurrentTab, tab: step.tab });
    },
    [isClosing, isCuteContactStep, onClose, step.tab]
  );

  // Switch active app tab to match the current tutorial step
  useEffect(() => {
    if (!open || pausedByOverlay) return;
    if (onNavigate && step?.tab) {
      onNavigate(step.tab);
    }
  }, [open, pausedByOverlay, step?.tab, onNavigate]);

  // Measure real target element rect & scroll into view smoothly
  useEffect(() => {
    if (!open || pausedByOverlay) return undefined;

    const findVisibleTarget = () => {
      const checkVisible = (node) => {
        if (!node) return false;
        const r = node.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const style = window.getComputedStyle(node);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
          return false;
        }
        if (isCuteContactStep) {
          return isRectVisibleInViewport(r, { width: window.innerWidth, height: window.innerHeight });
        }
        return true;
      };
      const primary = document.querySelector(`[data-tour="${step.target}"]`);
      if (checkVisible(primary)) return primary;
      if (step.fallbackTarget) {
        const fb = document.querySelector(`[data-tour="${step.fallbackTarget}"]`);
        if (checkVisible(fb)) return fb;
      }
      return null;
    };

    const measure = () => {
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      setViewport({ width: vw, height: vh });
      if (cardRef.current) {
        const cr = cardRef.current.getBoundingClientRect();
        if (cr.width > 0 && cr.height > 0) {
          setCardSize((prev) =>
            Math.abs(prev.width - cr.width) > 2 || Math.abs(prev.height - cr.height) > 2
              ? { width: cr.width, height: cr.height }
              : prev
          );
        }
      }
      if (cuteCardRef.current) {
        const ccr = cuteCardRef.current.getBoundingClientRect();
        if (ccr.width > 0 && ccr.height > 0) {
          setCuteCardSize((prev) =>
            Math.abs(prev.width - ccr.width) > 2 || Math.abs(prev.height - ccr.height) > 2
              ? { width: ccr.width, height: ccr.height }
              : prev
          );
        }
      }
      const el = findVisibleTarget();
      if (!el) {
        setTargetRect(null);
      } else {
        const r = el.getBoundingClientRect();
        setTargetRect({ top: r.top, left: r.left, width: r.width, height: r.height });
      }
      if (cuteBodyRef.current && isCuteContactStep) {
        const scrollable = isVerticallyScrollable(
          cuteBodyRef.current.scrollHeight,
          cuteBodyRef.current.clientHeight
        );
        setIsCuteBodyScrollable((prev) => (prev === scrollable ? prev : scrollable));
      } else {
        setIsCuteBodyScrollable((prev) => (prev ? false : prev));
      }
    };

    let ro = null;
    const bindResizeObserver = (targetEl) => {
      if (typeof ResizeObserver === 'undefined') return;
      if (ro) ro.disconnect();
      ro = new ResizeObserver(measure);
      if (targetEl) ro.observe(targetEl);
      if (cardRef.current) ro.observe(cardRef.current);
      if (cuteCardRef.current) ro.observe(cuteCardRef.current);
      if (cuteBodyRef.current) {
        ro.observe(cuteBodyRef.current);
        if (cuteBodyRef.current.firstElementChild) {
          ro.observe(cuteBodyRef.current.firstElementChild);
        }
      }
    };

    let raf2 = 0;
    const raf1 = requestAnimationFrame(() => {
      const el = document.querySelector(`[data-tour="${step.target}"]`);
      if (el) {
        const r = el.getBoundingClientRect();
        const outOfView = isCuteContactStep
          ? r.top < 0 || r.bottom > window.innerHeight || r.left < 0 || r.right > window.innerWidth
          : r.top < 64 || r.bottom > window.innerHeight - 24;
        if (outOfView) {
          try {
            el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' });
          } catch {
            el.scrollIntoView();
          }
        }
      }
      raf2 = requestAnimationFrame(() => {
        measure();
        bindResizeObserver(findVisibleTarget());
      });
    });

    const t1 = setTimeout(measure, 160);
    const t2 = setTimeout(measure, 380);
    window.addEventListener('resize', measure);
    window.addEventListener('scroll', measure, true);

    return () => {
      cancelAnimationFrame(raf1);
      if (raf2) cancelAnimationFrame(raf2);
      clearTimeout(t1);
      clearTimeout(t2);
      window.removeEventListener('resize', measure);
      window.removeEventListener('scroll', measure, true);
      if (ro) ro.disconnect();
    };
  }, [open, pausedByOverlay, step.target, step.fallbackTarget, stepIndex, isCuteContactStep]);

  // Trigger cursor click bounce + ripple ring when entering a click phase
  useEffect(() => {
    if (!open || pausedByOverlay || isCuteContactStep) return undefined;
    const activePhase = step.phases?.[phaseIndex];
    if (!activePhase?.click) return undefined;
    const key = `${step.id}-${phaseIndex}-${Date.now()}`;
    setIsClicking(true);
    setRipple({ key, x: activePhase.cursor.x, y: activePhase.cursor.y });
    if (clickTimerRef.current) clearTimeout(clickTimerRef.current);
    clickTimerRef.current = setTimeout(() => {
      setIsClicking(false);
    }, 220);
    return undefined;
  }, [open, pausedByOverlay, isCuteContactStep, step.id, step.phases, phaseIndex]);

  // Smooth 60fps progress bar + phase scheduler (pauses cleanly when paused or hidden behind update modal)
  useEffect(() => {
    if (!open || pausedByOverlay || !autoPlay || finished || isCuteContactStep) return undefined;

    lastFrameRef.current = performance.now();
    let rafId = 0;

    const tick = (now) => {
      const dt = Math.min(120, Math.max(0, now - lastFrameRef.current));
      lastFrameRef.current = now;
      elapsedRef.current += dt;

      const dur = step.durationMs || 6500;
      const pct = Math.min(100, (elapsedRef.current / dur) * 100);
      if (progressBarRef.current) {
        progressBarRef.current.style.width = `${pct.toFixed(2)}%`;
      }

      const nextPhase = getActivePhaseIndex(step.phases, elapsedRef.current);
      if (nextPhase !== lastPhaseRef.current) {
        lastPhaseRef.current = nextPhase;
        setPhaseIndex(nextPhase);
      }

      if (step.id === 'secuid' && elapsedRef.current <= 1550) {
        const chars = Math.min(
          TYPED_DEMO_URL.length,
          Math.floor((elapsedRef.current / 1400) * TYPED_DEMO_URL.length)
        );
        setTypedLen((prev) => (prev === chars ? prev : chars));
      }

      if (elapsedRef.current >= dur) {
        if (isClosingRef.current) return;
        if (stepIndex < TUTORIAL_STEPS.length - 1) {
          elapsedRef.current = 0;
          lastPhaseRef.current = -1;
          setPhaseIndex(0);
          setTypedLen(0);
          setStepIndex((prev) => clampStepIndex(prev + 1));
          return;
        }
        setFinished(true);
        setAutoPlay(false);
        return;
      }

      rafId = requestAnimationFrame(tick);
    };

    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, [open, pausedByOverlay, autoPlay, finished, step, stepIndex]);

  const spotlightRect = useMemo(() => {
    if (!targetRect || isCuteContactStep) return null;
    const pad = 8;
    const top = Math.max(4, targetRect.top - pad);
    const left = Math.max(4, targetRect.left - pad);
    const width = Math.min(viewport.width - left - 4, targetRect.width + pad * 2);
    const height = Math.min(viewport.height - top - 4, targetRect.height + pad * 2);
    return { top, left, width, height };
  }, [targetRect, isCuteContactStep, viewport.width, viewport.height]);

  const popover = useMemo(
    () =>
      computePopoverLayout({
        targetRect: spotlightRect,
        viewport,
        cardWidth: 452,
        cardHeight: cardSize.height || 486,
        padding: 14,
        gap: 14,
      }),
    [spotlightRect, viewport, cardSize.height]
  );

  const cuteLayout = useMemo(
    () =>
      computeCuteBubbleLayout({
        targetRect,
        viewport,
        cardWidth: 312,
        cardHeight: Math.min(260, cuteCardSize.height || 248),
        padding: 12,
        gap: 16,
        cutoutPadding: 6,
      }),
    [targetRect, viewport, cuteCardSize.height]
  );

  // Sync scrollable state for .ob-cute-body whenever cuteLayout dimensions or visibility change
  useEffect(() => {
    if (!open || pausedByOverlay || !isCuteContactStep) {
      setIsCuteBodyScrollable(false);
      return undefined;
    }
    const checkScrollable = () => {
      const bodyEl = cuteBodyRef.current;
      if (!bodyEl) return;
      const next = isVerticallyScrollable(bodyEl.scrollHeight, bodyEl.clientHeight);
      setIsCuteBodyScrollable((prev) => (prev === next ? prev : next));
    };
    const raf = requestAnimationFrame(checkScrollable);
    return () => cancelAnimationFrame(raf);
  }, [
    open,
    pausedByOverlay,
    isCuteContactStep,
    cuteLayout.maxHeight,
    cuteLayout.width,
    cuteLayout.compact,
    cuteLayout.ultraCompact,
    cuteLayout.targetVisible,
  ]);

  const getFocusableElements = useCallback(() => {
    const dialog = dialogRef.current;
    if (!dialog) return [];
    const isElementFocusable = (el) => {
      if (!el || el.disabled) return false;
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    };
    const list = Array.from(
      dialog.querySelectorAll(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      )
    ).filter(isElementFocusable);

    if (isCuteContactStep && cuteLayout.targetVisible) {
      const contactEl = document.querySelector('[data-tour="contact-developer"]');
      if (contactEl && isElementFocusable(contactEl) && !list.includes(contactEl)) {
        list.push(contactEl);
      }
    }
    return list;
  }, [isCuteContactStep, cuteLayout.targetVisible]);

  // Keep keyboard focus inside the active tutorial dialog whenever opening or switching steps
  useEffect(() => {
    if (!open || pausedByOverlay || isClosing) return undefined;
    const raf = requestAnimationFrame(() => {
      const dialog = dialogRef.current;
      if (!dialog) return;
      const active = document.activeElement;
      const contactEl = isCuteContactStep
        ? document.querySelector('[data-tour="contact-developer"]')
        : null;
      const insideDialog = dialog.contains(active) || (contactEl && active === contactEl);
      if (!insideDialog || active === document.body) {
        if (isCuteContactStep && cuteCtaRef.current) {
          cuteCtaRef.current.focus();
        } else {
          const focusables = getFocusableElements();
          if (focusables.length > 0) {
            focusables[0].focus();
          } else {
            dialog.focus();
          }
        }
      }
    });
    return () => cancelAnimationFrame(raf);
  }, [open, pausedByOverlay, isClosing, stepIndex, isCuteContactStep, getFocusableElements]);

  // Keyboard shortcuts: Tab (focus trap) / Left / Right / Space / Escape
  useEffect(() => {
    if (!open || pausedByOverlay) return undefined;
    const onKeyDown = (e) => {
      if (isClosingRef.current) {
        if (
          e.key === 'Tab' ||
          e.key === 'Escape' ||
          e.key === 'ArrowRight' ||
          e.key === 'ArrowLeft' ||
          e.key === ' ' ||
          e.key === 'Enter'
        ) {
          e.preventDefault();
          e.stopPropagation();
        }
        return;
      }
      if (e.key === 'Tab') {
        const focusables = getFocusableElements();
        e.preventDefault();
        if (focusables.length > 0) {
          const currentIndex = focusables.indexOf(document.activeElement);
          const nextIdx = getNextFocusIndex({
            currentIndex,
            total: focusables.length,
            shiftKey: e.shiftKey,
          });
          focusables[nextIdx]?.focus();
        } else {
          dialogRef.current?.focus();
        }
      } else if (e.key === 'Escape') {
        e.preventDefault();
        handleClose(false);
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        if (stepIndex < TUTORIAL_STEPS.length - 1) goToStep(stepIndex + 1);
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        if (stepIndex > 0) goToStep(stepIndex - 1);
      } else if (e.key === ' ') {
        if (isCuteContactStep) return;
        const activeEl = document.activeElement;
        if (
          activeEl &&
          typeof activeEl.matches === 'function' &&
          activeEl.matches('button, a, input, select, textarea, [role="button"]')
        ) {
          return;
        }
        e.preventDefault();
        if (finished) {
          goToStep(0);
          setAutoPlay(true);
        } else {
          setAutoPlay((v) => !v);
        }
      }
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [
    open,
    pausedByOverlay,
    isCuteContactStep,
    stepIndex,
    finished,
    goToStep,
    handleClose,
    getFocusableElements,
  ]);

  if (!open || pausedByOverlay) return null;

  const activePhase = step.phases?.[phaseIndex] || step.phases?.[0];
  const stepDone = Boolean(completionMap[step.id]);
  const configTotal = Object.keys(completionMap).length;
  const completedCount = Object.values(completionMap).filter(Boolean).length;

  if (isCuteContactStep) {
    const cutout = cuteLayout.cutoutRect;
    const cutoutVisible = cuteLayout.targetVisible && cutout && cutout.width > 0 && cutout.height > 0;
    const cutoutTop = cutoutVisible ? cutout.top : 0;
    const cutoutLeft = cutoutVisible ? cutout.left : 0;
    const cutoutRight = cutoutVisible ? cutout.left + cutout.width : 0;
    const cutoutBottom = cutoutVisible ? cutout.top + cutout.height : 0;
    const cutoutWidth = cutoutVisible ? cutout.width : 0;
    const cutoutHeight = cutoutVisible ? cutout.height : 0;

    const exitClass = isClosing ? 'ob-cute-exiting' : '';
    const cardStateClasses = [
      'ob-cute-card z-[58]',
      cuteLayout.compact ? 'is-compact' : '',
      cuteLayout.ultraCompact ? 'is-ultra-compact' : '',
      exitClass,
    ]
      .filter(Boolean)
      .join(' ');

    const cardPositionStyle =
      cuteLayout.placement === 'top' && cuteLayout.bottom !== null
        ? {
            bottom: `${cuteLayout.bottom}px`,
            left: `${cuteLayout.left}px`,
            width: `${cuteLayout.width}px`,
            maxHeight: `${cuteLayout.maxHeight}px`,
          }
        : {
            top: `${cuteLayout.top}px`,
            left: `${cuteLayout.left}px`,
            width: `${cuteLayout.width}px`,
            maxHeight: `${cuteLayout.maxHeight}px`,
          };

    return (
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="fixed inset-0 z-[55] pointer-events-none"
        role="dialog"
        aria-modal="true"
        aria-labelledby="ob-cute-title"
        aria-describedby="ob-cute-desc"
      >
        {cutoutVisible ? (
          <>
            {/* 4-strip cutout mask: allows real pointer clicks through to [data-tour="contact-developer"] */}
            <div
              className={`ob-cute-mask-strip ${exitClass}`}
              style={{ top: 0, left: 0, right: 0, height: `${cutoutTop}px` }}
              aria-hidden="true"
            />
            <div
              className={`ob-cute-mask-strip ${exitClass}`}
              style={{ top: `${cutoutBottom}px`, left: 0, right: 0, bottom: 0 }}
              aria-hidden="true"
            />
            <div
              className={`ob-cute-mask-strip ${exitClass}`}
              style={{
                top: `${cutoutTop}px`,
                left: 0,
                width: `${cutoutLeft}px`,
                height: `${cutoutHeight}px`,
              }}
              aria-hidden="true"
            />
            <div
              className={`ob-cute-mask-strip ${exitClass}`}
              style={{
                top: `${cutoutTop}px`,
                left: `${cutoutRight}px`,
                right: 0,
                height: `${cutoutHeight}px`,
              }}
              aria-hidden="true"
            />
            {/* Non-blocking cute dashed highlight & breathing halo */}
            <div
              className={`ob-cute-highlight z-[56] ${exitClass}`}
              style={{
                top: `${cutoutTop}px`,
                left: `${cutoutLeft}px`,
                width: `${cutoutWidth}px`,
                height: `${cutoutHeight}px`,
              }}
              aria-hidden="true"
            />
          </>
        ) : (
          <div
            className={`fixed inset-0 pointer-events-auto ${exitClass}`}
            style={{ background: 'var(--ob-mask-bg)' }}
            aria-hidden="true"
          />
        )}

        {/* Cute Feedback Bubble Card */}
        <div ref={cuteCardRef} className={cardStateClasses} style={cardPositionStyle}>
          {cuteLayout.showArrow && cuteLayout.arrowSide === 'bottom' && (
            <div
              aria-hidden="true"
              className="absolute -bottom-[7px] w-3 h-3 rotate-45 pointer-events-none"
              style={{
                left: `${Math.max(14, cuteLayout.arrowOffset - 6)}px`,
                background: 'var(--ob-card-bg)',
                borderRight: '1px solid var(--ob-card-border)',
                borderBottom: '1px solid var(--ob-card-border)',
              }}
            />
          )}
          {cuteLayout.showArrow && cuteLayout.arrowSide === 'left' && (
            <div
              aria-hidden="true"
              className="absolute -left-[7px] w-3 h-3 rotate-45 pointer-events-none"
              style={{
                top: `${Math.max(14, cuteLayout.arrowOffset - 6)}px`,
                background: 'var(--ob-card-bg)',
                borderLeft: '1px solid var(--ob-card-border)',
                borderBottom: '1px solid var(--ob-card-border)',
              }}
            />
          )}

          {/* Header: Step Badge + Close */}
          <div className="ob-cute-header">
            <span className="ob-cute-badge t2y-mono">
              最后一步 · {step.num}/{TUTORIAL_STEPS.length}
            </span>
            <button
              type="button"
              onClick={() => handleClose(false)}
              disabled={isClosing}
              className="w-7 h-7 rounded-full flex items-center justify-center transition-colors hover:bg-[var(--ob-cute-accent-soft)] cursor-pointer shrink-0"
              style={{ color: 'var(--ob-text-secondary)' }}
              aria-label="关闭并完成引导"
              title="关闭并完成引导（Esc）"
            >
              <X className="w-4 h-4" />
            </button>
          </div>

          {/* Cute Cat Sticker + Copy (Scrollable inside flex container when viewport is short) */}
          <div
            ref={cuteBodyRef}
            className="ob-cute-body"
            {...(isCuteBodyScrollable
              ? { tabIndex: 0, role: 'region', 'aria-label': '引导说明内容' }
              : {})}
          >
            <div className="flex items-start gap-3">
              <CuteCatSticker />
              <div className="min-w-0 flex-1 space-y-1.5 pt-0.5">
                <h3
                  id="ob-cute-title"
                  className="ob-cute-title text-[15.5px] font-bold leading-snug tracking-tight"
                  style={{ color: 'var(--ob-text-primary)' }}
                >
                  {step.title}
                </h3>
                <p
                  id="ob-cute-desc"
                  className="ob-cute-desc text-[12.5px] leading-relaxed"
                  style={{ color: 'var(--ob-text-secondary)' }}
                >
                  {cuteLayout.targetVisible ? (
                    <>
                      使用中遇到任何问题或好点子，点击左下角「
                      <strong className="font-bold" style={{ color: 'var(--ob-text-primary)' }}>
                        联系开发人员
                      </strong>
                      」就能直接反馈，我们会火速赶来～
                    </>
                  ) : (
                    <>
                      使用中遇到任何问题或好点子，打开左下角菜单找到「
                      <strong className="font-bold" style={{ color: 'var(--ob-text-primary)' }}>
                        联系开发人员
                      </strong>
                      」就能随时反馈哦～
                    </>
                  )}
                </p>
              </div>
            </div>
          </div>

          {/* Footer Actions (Pinned, never clipped) */}
          <div className="ob-cute-footer">
            <button
              type="button"
              onClick={() => goToStep(stepIndex - 1)}
              disabled={isClosing}
              className="ob-cute-secondary"
              title="上一步（←）"
            >
              <ChevronLeft className="w-3.5 h-3.5" />
              上一步
            </button>
            <button
              ref={cuteCtaRef}
              type="button"
              onClick={() => handleClose(true)}
              disabled={isClosing}
              className="ob-cute-cta"
            >
              {step.ctaLabel || '好哒，开始使用！'}
            </button>
          </div>
        </div>

        {isClosing && (
          <div
            className="ob-cute-closing-shield z-[59]"
            aria-hidden="true"
            onPointerDown={(e) => {
              e.preventDefault();
              e.stopPropagation();
            }}
            onMouseDown={(e) => {
              e.preventDefault();
              e.stopPropagation();
            }}
            onClick={(e) => {
              e.preventDefault();
              e.stopPropagation();
            }}
          />
        )}
      </div>
    );
  }

  const renderScene = () => {
    switch (step.id) {
      case 'env':
        return <EnvScene phase={phaseIndex} />;
      case 'profiles':
        return <ProfilesScene phase={phaseIndex} />;
      case 'collector':
        return <CollectorScene phase={phaseIndex} />;
      case 'secuid':
        return <SecUidScene phase={phaseIndex} typedLen={typedLen} />;
      case 'backlog':
        return <BacklogScene phase={phaseIndex} />;
      case 'engine':
        return <EngineScene phase={phaseIndex} />;
      default:
        return null;
    }
  };

  return (
    <div
      ref={dialogRef}
      tabIndex={-1}
      className="fixed inset-0 z-[55]"
      role="dialog"
      aria-modal="true"
      aria-label={`新手引导教程：${step.title}`}
    >
      {/* Click-blocking backdrop (transparent when spotlight box-shadow provides dimming) */}
      <div
        className="fixed inset-0"
        style={{
          background: spotlightRect ? 'transparent' : 'rgba(13, 15, 14, 0.56)',
        }}
      />

      {/* Animated Spotlight Cutout over Real App Element */}
      {spotlightRect && (
        <>
          <div
            className="t2y-tour-spotlight"
            style={{
              top: `${spotlightRect.top}px`,
              left: `${spotlightRect.left}px`,
              width: `${spotlightRect.width}px`,
              height: `${spotlightRect.height}px`,
            }}
          />
          <div
            className="fixed z-[56] pointer-events-none px-2.5 py-1 rounded-full bg-[#151816]/90 text-white text-[11px] font-medium border border-white/20 shadow-md flex items-center gap-1.5 whitespace-nowrap"
            style={{
              top: `${spotlightRect.top > 40 ? spotlightRect.top - 32 : spotlightRect.top + spotlightRect.height + 8}px`,
              left: `${Math.max(12, Math.min(viewport.width - 210, spotlightRect.left))}px`,
            }}
          >
            <span className="w-1.5 h-1.5 rounded-full bg-[#60a5fa]" />
            <span>
              当前页面：{step.tabLabel} · 步骤 {step.num}/{TUTORIAL_STEPS.length}
            </span>
          </div>
        </>
      )}

      {/* Floating Tour Card */}
      <div
        ref={cardRef}
        className="t2y-tour-card z-[58] overflow-hidden flex flex-col max-h-[calc(100vh-24px)]"
        style={{
          top: `${popover.top}px`,
          left: `${popover.left}px`,
          width: `${popover.width}px`,
        }}
      >
        {/* Top Bar */}
        <div className="px-4 py-3 border-b border-[var(--line)] flex items-center justify-between gap-2 shrink-0">
          <div className="flex items-center gap-2 min-w-0">
            <span className="w-6 h-6 rounded-[6px] bg-[var(--blue-bg)] text-[var(--blue)] flex items-center justify-center shrink-0">
              <Sparkles className="w-3.5 h-3.5" />
            </span>
            <span className="t2y-mono text-[11.5px] font-bold text-[var(--text)]">
              {step.num} / {TUTORIAL_STEPS.length}
            </span>
            <span className="chip chip-blue">{step.badge}</span>
            {stepDone && (
              <span className="chip chip-green">
                <Check className="w-3 h-3" />
                已完成
              </span>
            )}
          </div>
          <div className="flex items-center gap-1.5 shrink-0">
            <span className="t2y-mono text-[10.5px] text-[var(--subtle)] hidden sm:inline">
              就绪 {completedCount}/{configTotal}
            </span>
            <button
              type="button"
              onClick={() => handleClose(false)}
              className="icon-btn"
              aria-label="关闭教程"
              title="关闭教程（Esc）"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* Scrollable Body */}
        <div className="p-4 space-y-3.5 overflow-y-auto">
          {/* Interactive Stepper Pills */}
          <div
            className="grid gap-1.5"
            style={{ gridTemplateColumns: `repeat(${TUTORIAL_STEPS.length}, minmax(0, 1fr))` }}
            aria-label="教程步骤导航"
          >
            {TUTORIAL_STEPS.map((item, idx) => {
              const active = idx === stepIndex;
              const done = Boolean(completionMap[item.id]);
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => goToStep(idx)}
                  title={`第 ${item.num} 步：${item.title}`}
                  className={`group flex flex-col items-center gap-1 py-1 px-1 rounded-[6px] border text-[10px] transition-all cursor-pointer ${
                    active
                      ? 'border-[var(--blue)] bg-[var(--blue-bg)] text-[var(--blue)] font-semibold'
                      : done
                      ? 'border-[var(--line)] bg-[var(--soft)] text-[var(--green)] hover:border-[var(--line-strong)]'
                      : 'border-transparent bg-[var(--soft)] text-[var(--muted)] hover:border-[var(--line)] hover:text-[var(--text)]'
                  }`}
                >
                  <span className="t2y-mono leading-none flex items-center gap-0.5">
                    {done && !active ? <Check className="w-2.5 h-2.5" /> : `0${item.num}`}
                  </span>
                </button>
              );
            })}
          </div>

          {/* Animated Miniature UI Stage */}
          <div className="t2y-tour-stage">
            {/* Mini Window Chrome */}
            <div className="h-[26px] px-2.5 border-b border-[var(--line)] bg-[var(--soft)] flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 min-w-0">
                <span className="w-2 h-2 rounded-full bg-[#e57373]/70 shrink-0" />
                <span className="w-2 h-2 rounded-full bg-[#f5c26b]/75 shrink-0" />
                <span className="w-2 h-2 rounded-full bg-[#7bc98d]/75 shrink-0" />
                <span className="text-[10px] text-[var(--muted)] truncate ml-1">
                  {step.stageTitle}
                </span>
              </div>
              <button
                type="button"
                onClick={() => {
                  resetStepAnimation();
                  setAutoPlay(true);
                }}
                className="inline-flex items-center gap-0.5 text-[9.5px] text-[var(--muted)] hover:text-[var(--text)] shrink-0 cursor-pointer"
                title="重播本步动画"
              >
                <RotateCcw className="w-2.5 h-2.5" />
                重播
              </button>
            </div>

            {/* Scene Canvas + Simulated Cursor */}
            <div className="relative h-[132px]" aria-hidden="true">
              {renderScene()}
              {ripple && (
                <div
                  key={ripple.key}
                  className="t2y-tour-ripple"
                  style={{ left: `${ripple.x}%`, top: `${ripple.y}%` }}
                />
              )}
              <PointerCursor
                x={activePhase.cursor.x}
                y={activePhase.cursor.y}
                clicking={isClicking}
              />
            </div>

            {/* Live Action Caption Bar */}
            <div className="h-[28px] px-2.5 border-t border-[var(--line)] bg-[var(--surface)]/95 flex items-center justify-between gap-2 text-[10.5px]">
              <span className="truncate font-medium text-[var(--text)]">
                {activePhase.caption}
              </span>
              <span className="t2y-mono text-[9.5px] text-[var(--subtle)] shrink-0">
                {finished ? '演示完成' : autoPlay ? '自动演示中' : '已暂停'}
              </span>
            </div>

            {/* Smooth 60fps Step Progress Line */}
            <div className="absolute bottom-0 inset-x-0 h-[2.5px] bg-[var(--hover)]">
              <div
                ref={progressBarRef}
                className="h-full bg-[var(--blue)]"
                style={{ width: finished ? '100%' : '0%' }}
              />
            </div>
          </div>

          {/* Step Copy & Key Action Bullets */}
          <div className="space-y-2">
            <h3 className="text-[16px] font-bold tracking-tight leading-snug">{step.title}</h3>
            <p className="text-[12.5px] text-[var(--muted)] leading-relaxed">{step.summary}</p>
            <ul className="space-y-1.5 pt-0.5">
              {step.bullets.map((line, i) => (
                <li
                  key={i}
                  className="flex items-start gap-2 text-[12px] text-[var(--text)] leading-snug"
                >
                  <span className="w-4 h-4 rounded-full bg-[var(--soft)] border border-[var(--line)] text-[var(--muted)] t2y-mono text-[10px] font-semibold flex items-center justify-center shrink-0 mt-0.5">
                    {i + 1}
                  </span>
                  <span>{line}</span>
                </li>
              ))}
            </ul>
          </div>
        </div>

        {/* Footer Controls */}
        <div className="px-4 py-3 border-t border-[var(--line)] bg-[var(--soft)]/60 flex flex-wrap items-center justify-between gap-2 shrink-0">
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => {
                if (finished) {
                  goToStep(0);
                  setAutoPlay(true);
                } else {
                  setAutoPlay((v) => !v);
                }
              }}
              className="btn-secondary btn-compact"
              title="播放 / 暂停（空格键）"
            >
              {finished ? (
                <>
                  <RotateCcw className="w-3.5 h-3.5" />
                  重看全部
                </>
              ) : autoPlay ? (
                <>
                  <Pause className="w-3.5 h-3.5" />
                  暂停
                </>
              ) : (
                <>
                  <Play className="w-3.5 h-3.5" />
                  继续播放
                </>
              )}
            </button>
            <button
              type="button"
              onClick={() => handleClose(true)}
              className="btn-ghost btn-compact"
              title="关闭引导并停留在当前页面直接操作"
            >
              {isLastStep ? '跳过' : '停在此页操作'}
            </button>
          </div>

          <div className="flex items-center gap-1.5">
            {stepIndex > 0 && (
              <button
                type="button"
                onClick={() => goToStep(stepIndex - 1)}
                className="btn-secondary btn-compact"
                title="上一步（←）"
              >
                <ChevronLeft className="w-3.5 h-3.5" />
                上一步
              </button>
            )}
            {isLastStep ? (
              <button
                type="button"
                onClick={() => handleClose(true)}
                className="btn-primary btn-compact"
              >
                <CheckCircle2 className="w-3.5 h-3.5" />
                开始使用
              </button>
            ) : (
              <button
                type="button"
                onClick={() => goToStep(stepIndex + 1)}
                className="btn-primary btn-compact"
                title="下一步（→）"
              >
                下一步
                <ChevronRight className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
