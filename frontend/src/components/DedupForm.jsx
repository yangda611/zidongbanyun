import React from 'react';
import { InfoTip } from './Tooltip';

export const DEFAULT_DEDUP_OPTS = {
  pip: { enabled: true, opacity: 2, preset: 'auto' },
  frame_drop: { enabled: true, interval: 45 },
  watermark: { enabled: false, text: '', opacity: 20, size: 28, direction: 'tl_br' },
  sweep: { enabled: false, interval: 4.0, intensity: 30 },
  transitions: { enabled: true, interval: 5.0, duration: 0.12 },
  sharpen: { enabled: true, strength: 20 },
  mirror: { enabled: false },
};

export default function DedupForm({
  value,
  onChange,
  pipPresets = ['auto', 'meadow_sky', 'ocean_sunset', 'alpine_mist'],
}) {
  const opts = {
    pip: { ...DEFAULT_DEDUP_OPTS.pip, ...(value?.pip || {}) },
    frame_drop: { ...DEFAULT_DEDUP_OPTS.frame_drop, ...(value?.frame_drop || {}) },
    watermark: { ...DEFAULT_DEDUP_OPTS.watermark, ...(value?.watermark || {}) },
    sweep: { ...DEFAULT_DEDUP_OPTS.sweep, ...(value?.sweep || {}) },
    transitions: { ...DEFAULT_DEDUP_OPTS.transitions, ...(value?.transitions || {}) },
    sharpen: { ...DEFAULT_DEDUP_OPTS.sharpen, ...(value?.sharpen || {}) },
    mirror: { ...DEFAULT_DEDUP_OPTS.mirror, ...(value?.mirror || {}) },
  };

  const update = (section, patch) => {
    onChange({
      ...opts,
      [section]: { ...opts[section], ...patch },
    });
  };

  const applyPreset = (kind) => {
    if (kind === 'light') {
      onChange({ ...DEFAULT_DEDUP_OPTS, watermark: opts.watermark });
    } else if (kind === 'strong') {
      onChange({
        pip: { enabled: true, opacity: 3, preset: 'auto' },
        frame_drop: { enabled: true, interval: 30 },
        watermark: opts.watermark,
        sweep: { enabled: true, interval: 4.0, intensity: 28 },
        transitions: { enabled: true, interval: 4.0, duration: 0.14 },
        sharpen: { enabled: true, strength: 25 },
        mirror: { enabled: true },
      });
    } else if (kind === 'minimal') {
      onChange({
        pip: { enabled: false, opacity: 2, preset: 'auto' },
        frame_drop: { enabled: false, interval: 45 },
        watermark: { ...opts.watermark, enabled: false },
        sweep: { enabled: false, interval: 4.0, intensity: 30 },
        transitions: { enabled: false, interval: 5.0, duration: 0.12 },
        sharpen: { enabled: true, strength: 12 },
        mirror: { enabled: false },
      });
    }
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-1.5 text-[12px]">
        <span className="text-[var(--muted)] mr-1">快捷预设</span>
        <button
          type="button"
          onClick={() => applyPreset('light')}
          className="btn-secondary btn-compact"
        >
          轻度无感（推荐）
        </button>
        <button
          type="button"
          onClick={() => applyPreset('strong')}
          className="btn-secondary btn-compact"
        >
          深度去重
        </button>
        <button
          type="button"
          onClick={() => applyPreset('minimal')}
          className="btn-secondary btn-compact"
        >
          仅轻量重编码
        </button>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5 text-[12.5px]">
        {/* 1. Sharpen & Mirror */}
        <div className="p-3 rounded-[8px] border border-[var(--line)] bg-[var(--soft)] space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold">锐化微调</span>
            <input
              type="checkbox"
              className="t2y-switch"
              checked={opts.sharpen.enabled}
              onChange={(e) => update('sharpen', { enabled: e.target.checked })}
            />
          </div>
          {opts.sharpen.enabled && (
            <div className="flex items-center gap-2.5">
              <span className="text-[11.5px] text-[var(--muted)] shrink-0">强度</span>
              <input
                type="range"
                min="5"
                max="50"
                value={opts.sharpen.strength}
                onChange={(e) => update('sharpen', { strength: Number(e.target.value) })}
                className="flex-1 accent-[var(--primary)]"
              />
              <span className="t2y-mono text-[11.5px] w-7 text-right">{opts.sharpen.strength}</span>
            </div>
          )}
          <div className="flex items-center justify-between gap-2 pt-2 border-t border-[var(--line)]">
            <span className="font-semibold">水平镜像翻转</span>
            <input
              type="checkbox"
              className="t2y-switch"
              checked={opts.mirror.enabled}
              onChange={(e) => update('mirror', { enabled: e.target.checked })}
            />
          </div>
        </div>

        {/* 2. Frame Drop */}
        <div className="p-3 rounded-[8px] border border-[var(--line)] bg-[var(--soft)] space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-1 font-semibold">
              精准抽帧
              <InfoTip content="按固定帧间隔抽取 1 帧并自动匹配 atempo 音频变速，保持音画同步" />
            </span>
            <input
              type="checkbox"
              className="t2y-switch"
              checked={opts.frame_drop.enabled}
              onChange={(e) => update('frame_drop', { enabled: e.target.checked })}
            />
          </div>
          {opts.frame_drop.enabled && (
            <div className="flex items-center gap-2.5">
              <span className="text-[11.5px] text-[var(--muted)] shrink-0">每 N 帧抽 1</span>
              <input
                type="range"
                min="20"
                max="120"
                value={opts.frame_drop.interval}
                onChange={(e) => update('frame_drop', { interval: Number(e.target.value) })}
                className="flex-1 accent-[var(--primary)]"
              />
              <span className="t2y-mono text-[11.5px] w-8 text-right">
                {opts.frame_drop.interval}
              </span>
            </div>
          )}
        </div>

        {/* 3. Transitions */}
        <div className="p-3 rounded-[8px] border border-[var(--line)] bg-[var(--soft)] space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-1 font-semibold">
              分段叠化转场
              <InfoTip content="按设定秒数切分并插入极短 xfade 叠化，降低画面指纹重复率" />
            </span>
            <input
              type="checkbox"
              className="t2y-switch"
              checked={opts.transitions.enabled}
              onChange={(e) => update('transitions', { enabled: e.target.checked })}
            />
          </div>
          {opts.transitions.enabled && (
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="text-[11px] text-[var(--muted)]">间隔 (2–15s)</label>
                <input
                  type="number"
                  step="0.5"
                  min="2"
                  max="15"
                  value={opts.transitions.interval}
                  onChange={(e) => update('transitions', { interval: Number(e.target.value) })}
                  className="input-field t2y-mono mt-1 min-h-[30px] text-[12px]"
                />
              </div>
              <div>
                <label className="text-[11px] text-[var(--muted)]">时长 (0.08–0.28s)</label>
                <input
                  type="number"
                  step="0.02"
                  min="0.08"
                  max="0.28"
                  value={opts.transitions.duration}
                  onChange={(e) => update('transitions', { duration: Number(e.target.value) })}
                  className="input-field t2y-mono mt-1 min-h-[30px] text-[12px]"
                />
              </div>
            </div>
          )}
        </div>

        {/* 4. Scenic PIP */}
        <div className="p-3 rounded-[8px] border border-[var(--line)] bg-[var(--soft)] space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="flex items-center gap-1 font-semibold">
              超低透明画中画
              <InfoTip content="叠加 1–5% 极低透明度的风景视频层，肉眼几乎不可见但可有效改变画面特征" />
            </span>
            <input
              type="checkbox"
              className="t2y-switch"
              checked={opts.pip.enabled}
              onChange={(e) => update('pip', { enabled: e.target.checked })}
            />
          </div>
          {opts.pip.enabled && (
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="text-[11px] text-[var(--muted)]">透明度 (1–5%)</label>
                <input
                  type="number"
                  min="1"
                  max="5"
                  value={opts.pip.opacity}
                  onChange={(e) => update('pip', { opacity: Number(e.target.value) })}
                  className="input-field t2y-mono mt-1 min-h-[30px] text-[12px]"
                />
              </div>
              <div>
                <label className="text-[11px] text-[var(--muted)]">素材预设</label>
                <select
                  value={opts.pip.preset}
                  onChange={(e) => update('pip', { preset: e.target.value })}
                  className="input-field mt-1 min-h-[30px] text-[12px]"
                >
                  {pipPresets.map((p) => (
                    <option key={p} value={p}>
                      {p === 'auto' ? '自动随机' : p}
                    </option>
                  ))}
                </select>
              </div>
            </div>
          )}
        </div>

        {/* 5. Diagonal Sweep */}
        <div className="p-3 rounded-[8px] border border-[var(--line)] bg-[var(--soft)] space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold">斜向柔和扫光</span>
            <input
              type="checkbox"
              className="t2y-switch"
              checked={opts.sweep.enabled}
              onChange={(e) => update('sweep', { enabled: e.target.checked })}
            />
          </div>
          {opts.sweep.enabled && (
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="text-[11px] text-[var(--muted)]">周期 (2–10s)</label>
                <input
                  type="number"
                  step="0.5"
                  min="2"
                  max="10"
                  value={opts.sweep.interval}
                  onChange={(e) => update('sweep', { interval: Number(e.target.value) })}
                  className="input-field t2y-mono mt-1 min-h-[30px] text-[12px]"
                />
              </div>
              <div>
                <label className="text-[11px] text-[var(--muted)]">强度 (10–80%)</label>
                <input
                  type="number"
                  min="10"
                  max="80"
                  value={opts.sweep.intensity}
                  onChange={(e) => update('sweep', { intensity: Number(e.target.value) })}
                  className="input-field t2y-mono mt-1 min-h-[30px] text-[12px]"
                />
              </div>
            </div>
          )}
        </div>

        {/* 6. Moving Watermark */}
        <div className="p-3 rounded-[8px] border border-[var(--line)] bg-[var(--soft)] space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <span className="font-semibold">动态移动水印</span>
            <input
              type="checkbox"
              className="t2y-switch"
              checked={opts.watermark.enabled}
              onChange={(e) => update('watermark', { enabled: e.target.checked })}
            />
          </div>
          {opts.watermark.enabled && (
            <div className="space-y-2">
              <input
                type="text"
                maxLength={40}
                placeholder="水印文本（支持中文，最多 40 字）"
                value={opts.watermark.text}
                onChange={(e) => update('watermark', { text: e.target.value })}
                className="input-field min-h-[30px] text-[12px]"
              />
              <div className="grid grid-cols-3 gap-2">
                <div>
                  <label className="text-[11px] text-[var(--muted)]">透明度%</label>
                  <input
                    type="number"
                    min="5"
                    max="60"
                    value={opts.watermark.opacity}
                    onChange={(e) => update('watermark', { opacity: Number(e.target.value) })}
                    className="input-field t2y-mono mt-0.5 min-h-[28px] text-[12px]"
                  />
                </div>
                <div>
                  <label className="text-[11px] text-[var(--muted)]">字号</label>
                  <input
                    type="number"
                    min="16"
                    max="64"
                    value={opts.watermark.size}
                    onChange={(e) => update('watermark', { size: Number(e.target.value) })}
                    className="input-field t2y-mono mt-0.5 min-h-[28px] text-[12px]"
                  />
                </div>
                <div>
                  <label className="text-[11px] text-[var(--muted)]">轨迹</label>
                  <select
                    value={opts.watermark.direction}
                    onChange={(e) => update('watermark', { direction: e.target.value })}
                    className="input-field mt-0.5 min-h-[28px] text-[12px]"
                  >
                    <option value="tl_br">左上→右下</option>
                    <option value="tr_bl">右上→左下</option>
                    <option value="drift">平滑漂浮</option>
                  </select>
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
