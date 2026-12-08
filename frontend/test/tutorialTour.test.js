import assert from 'node:assert/strict';
import { test } from 'node:test';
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
  shouldAutoOpenTutorial,
} from '../src/tutorialTour.js';

const VALID_TABS = new Set(['dashboard', 'profiles', 'secuid', 'backlog', 'queue', 'settings']);

test('TUTORIAL_STEPS defines 7 well-formed steps ending with cute contact feedback step', () => {
  assert.equal(TUTORIAL_STEPS.length, 7);
  assert.equal(typeof TUTORIAL_STORAGE_KEY, 'string');
  assert.ok(TUTORIAL_STORAGE_KEY.length > 0);

  const ids = new Set();
  TUTORIAL_STEPS.forEach((step, idx) => {
    assert.equal(step.num, idx + 1);
    assert.ok(!ids.has(step.id), `duplicate step id: ${step.id}`);
    ids.add(step.id);
    assert.ok(VALID_TABS.has(step.tab), `invalid tab: ${step.tab}`);
    assert.ok(step.target && step.title && step.summary);

    if (step.kind === 'cute-contact') {
      assert.equal(step.id, 'contact');
      assert.equal(step.num, 7);
      assert.equal(step.tab, 'dashboard');
      assert.equal(step.target, 'contact-developer');
      assert.equal(step.fallbackTarget, null);
      assert.equal(step.title, '有问题？随时来戳开发者');
      assert.equal(step.ctaLabel, '好哒，开始使用！');
      assert.ok(step.summary.includes('联系开发人员'));
      assert.ok(step.fallbackSummary.includes('联系开发人员'));
      return;
    }

    assert.ok(step.fallbackTarget);
    assert.ok(step.bullets.length >= 3);
    assert.ok(step.durationMs >= 3000);
    assert.ok(Array.isArray(step.phases) && step.phases.length >= 3);

    let prevAt = -1;
    for (const p of step.phases) {
      assert.ok(p.at > prevAt, `non-monotonic phase in ${step.id}`);
      assert.ok(p.at < step.durationMs, `phase exceeds duration in ${step.id}`);
      assert.ok(p.cursor.x >= 0 && p.cursor.x <= 100);
      assert.ok(p.cursor.y >= 0 && p.cursor.y <= 100);
      assert.ok(typeof p.caption === 'string' && p.caption.length > 0);
      prevAt = p.at;
    }
  });
});

test('shouldAutoOpenTutorial opens only once when auth ready, uiPrefsReady, settings loaded, and no blocking modal', () => {
  assert.equal(
    shouldAutoOpenTutorial({ seenFlag: '', authReady: true, uiPrefsReady: true, hasSettings: true, hasBlockingModal: false }),
    true
  );
  assert.equal(
    shouldAutoOpenTutorial({ seenFlag: '', authReady: true, uiPrefsReady: false, hasSettings: true, hasBlockingModal: false }),
    false
  );
  assert.equal(
    shouldAutoOpenTutorial({ seenFlag: '', tutorialCompleted: true, authReady: true, uiPrefsReady: true, hasSettings: true, hasBlockingModal: false }),
    false
  );
  assert.equal(
    shouldAutoOpenTutorial({ seenFlag: '1', authReady: true, hasSettings: true, hasBlockingModal: false }),
    false
  );
  assert.equal(
    shouldAutoOpenTutorial({ seenFlag: ' 1 ', authReady: true, hasSettings: true, hasBlockingModal: false }),
    false
  );
  assert.equal(
    shouldAutoOpenTutorial({ seenFlag: '', authReady: false, hasSettings: true, hasBlockingModal: false }),
    false
  );
  assert.equal(
    shouldAutoOpenTutorial({ seenFlag: '', authReady: true, hasSettings: false, hasBlockingModal: false }),
    false
  );
  assert.equal(
    shouldAutoOpenTutorial({ seenFlag: '', authReady: true, hasSettings: true, hasBlockingModal: true }),
    false
  );
});

test('TUTORIAL_STEPS step 1 accurately describes ffprobe and FFmpeg requirements without misleading bypass claims', () => {
  const step1 = TUTORIAL_STEPS[0];
  assert.equal(step1.id, 'env');
  const combined = [step1.summary, ...step1.bullets, ...step1.phases.map((p) => p.caption)].join('\n');
  assert.ok(combined.includes('ffprobe'));
  assert.ok(combined.includes('FFmpeg'));
  assert.equal(combined.includes('仅在开启去重时需要'), false);
  assert.equal(combined.includes('跳过 FFmpeg'), false);
});

test('clampStepIndex and getActivePhaseIndex handle boundaries safely', () => {
  assert.equal(clampStepIndex(-3, 7), 0);
  assert.equal(clampStepIndex(0, 7), 0);
  assert.equal(clampStepIndex(2.9, 7), 2);
  assert.equal(clampStepIndex(99, 7), 6);
  assert.equal(clampStepIndex('bad', 7), 0);
  assert.equal(clampStepIndex(1, 0), 0);

  const phases = [{ at: 0 }, { at: 1500 }, { at: 3200 }];
  assert.equal(getActivePhaseIndex(phases, -100), 0);
  assert.equal(getActivePhaseIndex(phases, 0), 0);
  assert.equal(getActivePhaseIndex(phases, 1499), 0);
  assert.equal(getActivePhaseIndex(phases, 1500), 1);
  assert.equal(getActivePhaseIndex(phases, 9999), 2);
  assert.equal(getActivePhaseIndex([], 1000), 0);
});

test('evaluateStepCompletion maps live app readiness into per-step booleans', () => {
  assert.deepEqual(evaluateStepCompletion({}), {
    env: false,
    profiles: false,
    collector: false,
    secuid: false,
    backlog: false,
    engine: false,
  });

  assert.deepEqual(
    evaluateStepCompletion({
      preflight: { bitbrowser: { ok: true } },
      stats: { normal_accounts: 1, monitored_creators: 5, total_videos: 120, today_published: 0 },
      settings: { tiktok_collector_browser_id: 'bid_0205' },
      scheduler: { running: true },
    }),
    {
      env: true,
      profiles: true,
      collector: true,
      secuid: true,
      backlog: true,
      engine: true,
    }
  );

  // Proxy alone or prior published videos also count as configured/run
  const alt = evaluateStepCompletion({
    settings: { proxy_url: 'http://127.0.0.1:10808' },
    stats: { backlog_queued_videos: 3, today_published: 2 },
    scheduler: { running: false },
  });
  assert.equal(alt.collector, true);
  assert.equal(alt.backlog, true);
  assert.equal(alt.engine, true);
});

test('computePopoverLayout centers on missing/narrow targets and avoids covering visible targets', () => {
  const centered = computePopoverLayout({
    targetRect: null,
    viewport: { width: 1280, height: 800 },
    cardWidth: 440,
    cardHeight: 460,
  });
  assert.equal(centered.placement, 'center');
  assert.equal(centered.left, 420);
  assert.equal(centered.top, 170);

  const narrow = computePopoverLayout({
    targetRect: { top: 80, left: 20, width: 300, height: 100 },
    viewport: { width: 500, height: 700 },
    cardWidth: 440,
    cardHeight: 460,
    padding: 16,
  });
  assert.equal(narrow.placement, 'center');
  assert.ok(narrow.left >= 16);
  assert.ok(narrow.left + narrow.width <= 484);

  // Target near top -> chooses bottom with no overlap
  const below = computePopoverLayout({
    targetRect: { top: 80, left: 260, width: 600, height: 110 },
    viewport: { width: 1440, height: 900 },
    cardWidth: 440,
    cardHeight: 460,
    padding: 16,
    gap: 16,
  });
  assert.equal(below.placement, 'bottom');
  assert.ok(below.top >= 80 + 110 + 16);

  // Target tall on left side -> chooses right with no overlap
  const right = computePopoverLayout({
    targetRect: { top: 100, left: 240, width: 420, height: 620 },
    viewport: { width: 1440, height: 820 },
    cardWidth: 440,
    cardHeight: 460,
    padding: 16,
    gap: 16,
  });
  assert.equal(right.placement, 'right');
  assert.ok(right.left >= 240 + 420 + 16);

  // Huge full-screen target -> falls back to clamped corner inside viewport
  const huge = computePopoverLayout({
    targetRect: { top: 60, left: 220, width: 1020, height: 680 },
    viewport: { width: 1280, height: 760 },
    cardWidth: 440,
    cardHeight: 460,
    padding: 14,
    gap: 14,
  });
  assert.ok(huge.top >= 14 && huge.left >= 14);
  assert.ok(huge.left + huge.width <= 1280 - 14);
  assert.ok(huge.top + 460 <= 760 - 14);
});

test('isRectVisibleInViewport rejects missing, zero-sized, or offscreen rects', () => {
  const vp = { width: 1280, height: 800 };
  assert.equal(isRectVisibleInViewport(null, vp), false);
  assert.equal(isRectVisibleInViewport({ top: 10, left: 10, width: 0, height: 32 }, vp), false);
  assert.equal(isRectVisibleInViewport({ top: 10, left: 10, width: 120, height: 0 }, vp), false);
  assert.equal(isRectVisibleInViewport({ top: 820, left: 10, width: 120, height: 32 }, vp), false);
  assert.equal(isRectVisibleInViewport({ top: -40, left: 10, width: 120, height: 32 }, vp), false);
  assert.equal(isRectVisibleInViewport({ top: 740, left: 12, width: 192, height: 36 }, vp), true);
});

function rectsOverlap(a, b) {
  const x = Math.max(0, Math.min(a.left + a.width, b.left + b.width) - Math.max(a.left, b.left));
  const y = Math.max(0, Math.min(a.top + a.height, b.top + b.height) - Math.max(a.top, b.top));
  return x * y > 0;
}

function relativeLuminance(hex) {
  const raw = hex.replace('#', '');
  const [r, g, b] = [0, 2, 4].map((i) => {
    const v = parseInt(raw.slice(i, i + 2), 16) / 255;
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrastRatio(fgHex, bgHex) {
  const l1 = relativeLuminance(fgHex);
  const l2 = relativeLuminance(bgHex);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

test('computeCuteBubbleLayout satisfies 312px desktop cap, extreme viewports (1280x170, 390x210, 250x260), zero overlap, and invisible fallback', () => {
  // 1. Default desktop 1280x800: width strictly 312px, sits above button + cutout, arrow points down
  const desktopTarget = { top: 740, left: 12, width: 192, height: 36 };
  const above = computeCuteBubbleLayout({
    targetRect: desktopTarget,
    viewport: { width: 1280, height: 800 },
    cardWidth: 312,
    cardHeight: 248,
    padding: 12,
    gap: 16,
    cutoutPadding: 6,
  });
  assert.equal(above.targetVisible, true);
  assert.equal(above.mode, 'anchored');
  assert.equal(above.placement, 'top');
  assert.equal(above.width, 312);
  assert.equal(above.bottom, 800 - (740 - 6 - 16));
  assert.equal(above.left, 12);
  assert.equal(above.showArrow, true);
  assert.equal(above.arrowSide, 'bottom');
  assert.equal(rectsOverlap({ ...above, height: Math.min(248, above.maxHeight) }, above.cutoutRect), false);

  // 2. QA Repro 1280x170 (extremely short desktop): flips right, maxHeight keeps CTA inside viewport, zero overlap
  const shortDesktopTarget = { top: 120, left: 8, width: 192, height: 36 };
  const shortDesktop = computeCuteBubbleLayout({
    targetRect: shortDesktopTarget,
    viewport: { width: 1280, height: 170 },
    cardWidth: 312,
    cardHeight: 248,
    padding: 12,
    gap: 16,
    cutoutPadding: 6,
  });
  assert.equal(shortDesktop.targetVisible, true);
  assert.equal(shortDesktop.mode, 'anchored');
  assert.equal(shortDesktop.placement, 'right');
  assert.equal(shortDesktop.compact, true);
  assert.equal(shortDesktop.ultraCompact, true);
  assert.ok(shortDesktop.top >= 8);
  assert.ok(shortDesktop.top + shortDesktop.maxHeight <= 170 - 8);
  assert.ok(shortDesktop.left + shortDesktop.width <= 1280 - 8);
  assert.equal(
    rectsOverlap({ ...shortDesktop, height: shortDesktop.maxHeight }, shortDesktop.cutoutRect),
    false
  );

  // 3. QA Repro 390x210 (narrow + short): flips right, never clips CTA, zero overlap
  const narrowShortTarget = { top: 156, left: 8, width: 44, height: 36 };
  const narrowShort = computeCuteBubbleLayout({
    targetRect: narrowShortTarget,
    viewport: { width: 390, height: 210 },
    cardWidth: 312,
    cardHeight: 248,
    padding: 12,
    gap: 16,
    cutoutPadding: 6,
  });
  assert.equal(narrowShort.targetVisible, true);
  assert.equal(narrowShort.mode, 'anchored');
  assert.equal(narrowShort.placement, 'right');
  assert.ok(narrowShort.top >= 8);
  assert.ok(narrowShort.top + narrowShort.maxHeight <= 210 - 8);
  assert.ok(narrowShort.left + narrowShort.width <= 390 - 8);
  assert.equal(
    rectsOverlap({ ...narrowShort, height: narrowShort.maxHeight }, narrowShort.cutoutRect),
    false
  );

  // 4. QA Repro 250x260 (sidebar scrolled to bottom, target at x=8..44, y=214..244):
  // stays targetVisible=true, places above target with zero overlap & stays inside 250px width
  const tinyTarget = { top: 214, left: 8, width: 36, height: 30 };
  const tiny = computeCuteBubbleLayout({
    targetRect: tinyTarget,
    viewport: { width: 250, height: 260 },
    cardWidth: 312,
    cardHeight: 248,
    padding: 12,
    gap: 16,
    cutoutPadding: 6,
  });
  assert.equal(tiny.targetVisible, true);
  assert.equal(tiny.mode, 'anchored');
  assert.equal(tiny.placement, 'top');
  assert.ok(tiny.left >= 8 && tiny.left + tiny.width <= 250 - 8);
  assert.ok(tiny.top >= 8 && tiny.top + tiny.maxHeight <= tiny.cutoutRect.top);
  assert.equal(rectsOverlap({ ...tiny, height: tiny.maxHeight }, tiny.cutoutRect), false);
  assert.equal(rectsOverlap({ ...tiny, height: tiny.maxHeight }, tinyTarget), false);

  // 5. Invisible or missing target: falls back to centered modal without arrow
  const centered = computeCuteBubbleLayout({
    targetRect: { top: 0, left: 0, width: 0, height: 0 },
    viewport: { width: 1280, height: 800 },
    cardWidth: 312,
    cardHeight: 248,
  });
  assert.equal(centered.targetVisible, false);
  assert.equal(centered.mode, 'center');
  assert.equal(centered.placement, 'center');
  assert.equal(centered.showArrow, false);
  assert.equal(centered.cutoutRect, null);
  assert.equal(centered.left, (1280 - 312) / 2);
  assert.equal(centered.top, (800 - 248) / 2);
});

test('getNextFocusIndex traps Tab and Shift+Tab cleanly within focusable controls', () => {
  assert.equal(getNextFocusIndex({ currentIndex: 0, total: 4, shiftKey: false }), 1);
  assert.equal(getNextFocusIndex({ currentIndex: 3, total: 4, shiftKey: false }), 0);
  assert.equal(getNextFocusIndex({ currentIndex: 0, total: 4, shiftKey: true }), 3);
  assert.equal(getNextFocusIndex({ currentIndex: 2, total: 4, shiftKey: true }), 1);
  assert.equal(getNextFocusIndex({ currentIndex: -1, total: 4, shiftKey: false }), 0);
  assert.equal(getNextFocusIndex({ currentIndex: -1, total: 4, shiftKey: true }), 3);
  assert.equal(getNextFocusIndex({ currentIndex: 99, total: 4, shiftKey: false }), 0);
  assert.equal(getNextFocusIndex({ currentIndex: 0, total: 0, shiftKey: false }), -1);
});

test('Step 7 badge and CTA tokens satisfy WCAG AA (>= 4.5:1) contrast in light and dark themes', () => {
  assert.ok(contrastRatio('#9E1C3D', '#FDE8EC') >= 4.5);
  assert.ok(contrastRatio('#FFB3C1', '#3A2735') >= 4.5);
  assert.ok(contrastRatio('#FFFFFF', '#C93B5B') >= 4.5);
  assert.ok(contrastRatio('#261319', '#FF8FA3') >= 4.5);
});

test('isVerticallyScrollable detects overflow (74 vs 42) and ignores 1px subpixel jitter or zero height', () => {
  assert.equal(isVerticallyScrollable(74, 42), true);
  assert.equal(isVerticallyScrollable(120, 80), true);
  assert.equal(isVerticallyScrollable(74, 74), false);
  assert.equal(isVerticallyScrollable(75, 74), false);
  assert.equal(isVerticallyScrollable(70, 90), false);
  assert.equal(isVerticallyScrollable(74, 0), false);
  assert.equal(isVerticallyScrollable(0, 0), false);
});
