import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  TUTORIAL_STEPS,
  TUTORIAL_STORAGE_KEY,
  clampStepIndex,
  computePopoverLayout,
  evaluateStepCompletion,
  getActivePhaseIndex,
  shouldAutoOpenTutorial,
} from '../src/tutorialTour.js';

const VALID_TABS = new Set(['dashboard', 'profiles', 'secuid', 'backlog', 'queue', 'settings']);

test('TUTORIAL_STEPS defines 6 well-formed steps with monotonic phase timestamps', () => {
  assert.equal(TUTORIAL_STEPS.length, 6);
  assert.equal(typeof TUTORIAL_STORAGE_KEY, 'string');
  assert.ok(TUTORIAL_STORAGE_KEY.length > 0);

  const ids = new Set();
  TUTORIAL_STEPS.forEach((step, idx) => {
    assert.equal(step.num, idx + 1);
    assert.ok(!ids.has(step.id), `duplicate step id: ${step.id}`);
    ids.add(step.id);
    assert.ok(VALID_TABS.has(step.tab), `invalid tab: ${step.tab}`);
    assert.ok(step.target && step.fallbackTarget);
    assert.ok(step.title && step.summary && step.bullets.length >= 3);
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

test('shouldAutoOpenTutorial opens only once when auth ready, settings loaded, and no blocking modal', () => {
  assert.equal(
    shouldAutoOpenTutorial({ seenFlag: '', authReady: true, hasSettings: true, hasBlockingModal: false }),
    true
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

test('clampStepIndex and getActivePhaseIndex handle boundaries safely', () => {
  assert.equal(clampStepIndex(-3, 6), 0);
  assert.equal(clampStepIndex(0, 6), 0);
  assert.equal(clampStepIndex(2.9, 6), 2);
  assert.equal(clampStepIndex(99, 6), 5);
  assert.equal(clampStepIndex('bad', 6), 0);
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
