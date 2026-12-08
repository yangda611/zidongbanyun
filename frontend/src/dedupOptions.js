/** Shared dedup options defaults, numeric bounds, and draft normalization helpers. */

export const DEFAULT_DEDUP_OPTS = {
  pip: { enabled: true, opacity: 2, preset: 'auto' },
  frame_drop: { enabled: true, interval: 45 },
  watermark: { enabled: false, text: '', opacity: 20, size: 28, direction: 'tl_br' },
  sweep: { enabled: false, interval: 4.0, intensity: 30 },
  transitions: { enabled: true, interval: 5.0, duration: 0.12 },
  sharpen: { enabled: true, strength: 20 },
  mirror: { enabled: false },
};

export const DEDUP_NUMBER_BOUNDS = {
  'pip.opacity': { min: 1, max: 5, fallback: 2, integer: true },
  'frame_drop.interval': { min: 20, max: 120, fallback: 45, integer: true },
  'watermark.opacity': { min: 5, max: 60, fallback: 20, integer: true },
  'watermark.size': { min: 16, max: 64, fallback: 28, integer: true },
  'sweep.interval': { min: 2, max: 10, fallback: 4.0, integer: false, precision: 2 },
  'sweep.intensity': { min: 10, max: 80, fallback: 30, integer: true },
  'transitions.interval': { min: 2, max: 15, fallback: 5.0, integer: false, precision: 2 },
  'transitions.duration': { min: 0.08, max: 0.28, fallback: 0.12, integer: false, precision: 2 },
  'sharpen.strength': { min: 5, max: 50, fallback: 20, integer: true },
};

const VALID_WATERMARK_DIRECTIONS = new Set(['tl_br', 'tr_bl', 'drift']);

export function clampDedupField(fieldPath, rawValue) {
  const spec = DEDUP_NUMBER_BOUNDS[fieldPath];
  if (!spec) return rawValue;
  if (rawValue === '' || rawValue === null || rawValue === undefined) {
    return spec.fallback;
  }
  const trimmed = typeof rawValue === 'string' ? rawValue.trim() : rawValue;
  if (trimmed === '') return spec.fallback;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) {
    return spec.fallback;
  }
  const clamped = Math.max(spec.min, Math.min(spec.max, parsed));
  if (spec.integer) {
    return Math.round(clamped);
  }
  return spec.precision != null ? Number(clamped.toFixed(spec.precision)) : clamped;
}

export function mergeDedupOptionsWithDefaults(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  return {
    pip: { ...DEFAULT_DEDUP_OPTS.pip, ...(src.pip || {}) },
    frame_drop: { ...DEFAULT_DEDUP_OPTS.frame_drop, ...(src.frame_drop || {}) },
    watermark: { ...DEFAULT_DEDUP_OPTS.watermark, ...(src.watermark || {}) },
    sweep: { ...DEFAULT_DEDUP_OPTS.sweep, ...(src.sweep || {}) },
    transitions: { ...DEFAULT_DEDUP_OPTS.transitions, ...(src.transitions || {}) },
    sharpen: { ...DEFAULT_DEDUP_OPTS.sharpen, ...(src.sharpen || {}) },
    mirror: { ...DEFAULT_DEDUP_OPTS.mirror, ...(src.mirror || {}) },
  };
}

export function normalizeDedupOptionsDraft(raw) {
  const merged = mergeDedupOptionsWithDefaults(raw);
  const direction = VALID_WATERMARK_DIRECTIONS.has(merged.watermark.direction)
    ? merged.watermark.direction
    : DEFAULT_DEDUP_OPTS.watermark.direction;
  const preset =
    typeof merged.pip.preset === 'string' && merged.pip.preset.trim()
      ? merged.pip.preset.trim()
      : DEFAULT_DEDUP_OPTS.pip.preset;

  return {
    pip: {
      enabled: Boolean(merged.pip.enabled),
      opacity: clampDedupField('pip.opacity', merged.pip.opacity),
      preset,
    },
    frame_drop: {
      enabled: Boolean(merged.frame_drop.enabled),
      interval: clampDedupField('frame_drop.interval', merged.frame_drop.interval),
    },
    watermark: {
      enabled: Boolean(merged.watermark.enabled),
      text: typeof merged.watermark.text === 'string' ? merged.watermark.text.slice(0, 40) : '',
      opacity: clampDedupField('watermark.opacity', merged.watermark.opacity),
      size: clampDedupField('watermark.size', merged.watermark.size),
      direction,
    },
    sweep: {
      enabled: Boolean(merged.sweep.enabled),
      interval: clampDedupField('sweep.interval', merged.sweep.interval),
      intensity: clampDedupField('sweep.intensity', merged.sweep.intensity),
    },
    transitions: {
      enabled: Boolean(merged.transitions.enabled),
      interval: clampDedupField('transitions.interval', merged.transitions.interval),
      duration: clampDedupField('transitions.duration', merged.transitions.duration),
    },
    sharpen: {
      enabled: Boolean(merged.sharpen.enabled),
      strength: clampDedupField('sharpen.strength', merged.sharpen.strength),
    },
    mirror: {
      enabled: Boolean(merged.mirror.enabled),
    },
  };
}
