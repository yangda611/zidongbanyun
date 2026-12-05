import React from 'react';

export const DEFAULT_DEDUP_OPTS = {
  pip: { enabled: true, opacity: 2, preset: 'auto' },
  frame_drop: { enabled: true, interval: 45 },
  watermark: { enabled: false, text: '', opacity: 20, size: 28, direction: 'tl_br' },
  sweep: { enabled: false, interval: 4.0, intensity: 30 },
  transitions: { enabled: true, interval: 5.0, duration: 0.12 },
  sharpen: { enabled: true, strength: 20 },
  mirror: { enabled: false },
};

export default function DedupForm({ value, onChange, pipPresets = ['auto', 'meadow_sky', 'ocean_sunset', 'alpine_mist'] }) {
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

  return (
    <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-sm">
      {/* Stage 1: Sharpen & Mirror */}
      <div className="p-3 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 space-y-2.5">
        <div className="flex items-center justify-between">
          <span className="font-medium">1. 锐化微调 (Sharpen)</span>
          <input
            type="checkbox"
            checked={opts.sharpen.enabled}
            onChange={(e) => update('sharpen', { enabled: e.target.checked })}
            className="h-4 w-4 accent-indigo-600"
          />
        </div>
        {opts.sharpen.enabled && (
          <div className="flex items-center gap-3">
            <span className="text-xs text-slate-500 w-20">强度 (5-50)</span>
            <input
              type="range"
              min="5"
              max="50"
              value={opts.sharpen.strength}
              onChange={(e) => update('sharpen', { strength: Number(e.target.value) })}
              className="flex-1 accent-indigo-600"
            />
            <span className="w-8 text-right font-mono text-xs">{opts.sharpen.strength}</span>
          </div>
        )}
        <div className="flex items-center justify-between pt-1 border-t border-slate-200 dark:border-slate-800">
          <span className="font-medium">水平镜像翻转 (Mirror)</span>
          <input
            type="checkbox"
            checked={opts.mirror.enabled}
            onChange={(e) => update('mirror', { enabled: e.target.checked })}
            className="h-4 w-4 accent-indigo-600"
          />
        </div>
      </div>

      {/* Stage 2: Frame Drop */}
      <div className="p-3 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 space-y-2.5">
        <div className="flex items-center justify-between">
          <span className="font-medium">2. 精准抽帧 + 音画同步</span>
          <input
            type="checkbox"
            checked={opts.frame_drop.enabled}
            onChange={(e) => update('frame_drop', { enabled: e.target.checked })}
            className="h-4 w-4 accent-indigo-600"
          />
        </div>
        {opts.frame_drop.enabled && (
          <div className="flex items-center gap-3">
            <span className="text-xs text-slate-500 w-24">每隔 N 帧抽 1 帧</span>
            <input
              type="range"
              min="20"
              max="120"
              value={opts.frame_drop.interval}
              onChange={(e) => update('frame_drop', { interval: Number(e.target.value) })}
              className="flex-1 accent-indigo-600"
            />
            <span className="w-10 text-right font-mono text-xs">{opts.frame_drop.interval}</span>
          </div>
        )}
        <p className="text-[11px] text-slate-500">自动匹配 atempo 变速，保障毫秒级音画同步</p>
      </div>

      {/* Stage 3: Transitions */}
      <div className="p-3 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 space-y-2.5">
        <div className="flex items-center justify-between">
          <span className="font-medium">3. 分段叠化转场 (xfade)</span>
          <input
            type="checkbox"
            checked={opts.transitions.enabled}
            onChange={(e) => update('transitions', { enabled: e.target.checked })}
            className="h-4 w-4 accent-indigo-600"
          />
        </div>
        {opts.transitions.enabled && (
          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="text-xs text-slate-500">分段间隔 (2-15s)</label>
              <input
                type="number"
                step="0.5"
                min="2"
                max="15"
                value={opts.transitions.interval}
                onChange={(e) => update('transitions', { interval: Number(e.target.value) })}
                className="input-field mt-1 py-1 text-xs"
              />
            </div>
            <div>
              <label className="text-xs text-slate-500">转场时长 (0.08-0.28s)</label>
              <input
                type="number"
                step="0.02"
                min="0.08"
                max="0.28"
                value={opts.transitions.duration}
                onChange={(e) => update('transitions', { duration: Number(e.target.value) })}
                className="input-field mt-1 py-1 text-xs"
              />
            </div>
          </div>
        )}
      </div>

      {/* Stage 4: Scenic PIP */}
      <div className="p-3 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 space-y-2.5">
        <div className="flex items-center justify-between">
          <span className="font-medium">4. 超低透明度风景画中画</span>
          <input
            type="checkbox"
            checked={opts.pip.enabled}
            onChange={(e) => update('pip', { enabled: e.target.checked })}
            className="h-4 w-4 accent-indigo-600"
          />
        </div>
        {opts.pip.enabled && (
          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="text-xs text-slate-500">透明度 (1-5%)</label>
              <input
                type="number"
                min="1"
                max="5"
                value={opts.pip.opacity}
                onChange={(e) => update('pip', { opacity: Number(e.target.value) })}
                className="input-field mt-1 py-1 text-xs"
              />
            </div>
            <div>
              <label className="text-xs text-slate-500">风景预设素材</label>
              <select
                value={opts.pip.preset}
                onChange={(e) => update('pip', { preset: e.target.value })}
                className="input-field mt-1 py-1 text-xs"
              >
                {pipPresets.map((p) => (
                  <option key={p} value={p}>
                    {p === 'auto' ? '自动随机 (auto)' : p}
                  </option>
                ))}
              </select>
            </div>
          </div>
        )}
      </div>

      {/* Stage 5: Diagonal Sweep */}
      <div className="p-3 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 space-y-2.5">
        <div className="flex items-center justify-between">
          <span className="font-medium">5. 斜向柔和扫光 (Sweep)</span>
          <input
            type="checkbox"
            checked={opts.sweep.enabled}
            onChange={(e) => update('sweep', { enabled: e.target.checked })}
            className="h-4 w-4 accent-indigo-600"
          />
        </div>
        {opts.sweep.enabled && (
          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="text-xs text-slate-500">周期 (2-10s)</label>
              <input
                type="number"
                step="0.5"
                min="2"
                max="10"
                value={opts.sweep.interval}
                onChange={(e) => update('sweep', { interval: Number(e.target.value) })}
                className="input-field mt-1 py-1 text-xs"
              />
            </div>
            <div>
              <label className="text-xs text-slate-500">强度 (10-80%)</label>
              <input
                type="number"
                min="10"
                max="80"
                value={opts.sweep.intensity}
                onChange={(e) => update('sweep', { intensity: Number(e.target.value) })}
                className="input-field mt-1 py-1 text-xs"
              />
            </div>
          </div>
        )}
      </div>

      {/* Stage 6: Moving Watermark */}
      <div className="p-3 rounded-lg border border-slate-200 dark:border-slate-800 bg-slate-50/70 dark:bg-slate-950/60 space-y-2.5">
        <div className="flex items-center justify-between">
          <span className="font-medium">6. 动态移动中文水印</span>
          <input
            type="checkbox"
            checked={opts.watermark.enabled}
            onChange={(e) => update('watermark', { enabled: e.target.checked })}
            className="h-4 w-4 accent-indigo-600"
          />
        </div>
        {opts.watermark.enabled && (
          <div className="space-y-2">
            <input
              type="text"
              maxLength={40}
              placeholder="水印文本（支持中文，最多40字）"
              value={opts.watermark.text}
              onChange={(e) => update('watermark', { text: e.target.value })}
              className="input-field py-1 text-xs"
            />
            <div className="grid grid-cols-3 gap-2">
              <div>
                <label className="text-[11px] text-slate-500">透明度%</label>
                <input
                  type="number"
                  min="5"
                  max="60"
                  value={opts.watermark.opacity}
                  onChange={(e) => update('watermark', { opacity: Number(e.target.value) })}
                  className="input-field mt-0.5 py-1 text-xs"
                />
              </div>
              <div>
                <label className="text-[11px] text-slate-500">字号</label>
                <input
                  type="number"
                  min="16"
                  max="64"
                  value={opts.watermark.size}
                  onChange={(e) => update('watermark', { size: Number(e.target.value) })}
                  className="input-field mt-0.5 py-1 text-xs"
                />
              </div>
              <div>
                <label className="text-[11px] text-slate-500">轨迹</label>
                <select
                  value={opts.watermark.direction}
                  onChange={(e) => update('watermark', { direction: e.target.value })}
                  className="input-field mt-0.5 py-1 text-xs"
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
  );
}
