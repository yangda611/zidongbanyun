import assert from 'node:assert/strict';
import { test } from 'node:test';
import { api } from '../src/api.js';
import {
  formatCollectorProfileOption,
  formatTikTokAccessProbe,
} from '../src/taskPresentation.js';

test('api.testTikTokAccess posts JSON payload to /api/settings/test-tiktok-access', async (t) => {
  const expected = { ok: true, mode_used: 'bitbrowser', ms_token_len: 152, ms_token_ok: true };
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.equal(path, '/api/settings/test-tiktok-access');
    assert.equal(options.method, 'POST');
    assert.deepEqual(JSON.parse(options.body), {
      mode: 'auto',
      browser_id: 'bid_1234567890',
      proxy_url: '',
      sample_username: 'tiktok',
    });
    return Response.json(expected);
  });

  const res = await api.testTikTokAccess({
    mode: 'auto',
    browser_id: 'bid_1234567890',
    proxy_url: '',
    sample_username: 'tiktok',
  });
  assert.deepEqual(res, expected);
});

test('formatCollectorProfileOption formats name, short id, and masks proxy credentials', () => {
  assert.equal(formatCollectorProfileOption(null), '');
  assert.equal(
    formatCollectorProfileOption({
      browser_id: 'abcdef1234567890',
      name: '采集专用窗',
      proxy_info: 'socks5://alice:secret@127.0.0.1:10808',
    }),
    '采集专用窗 · #abcdef12 · socks5://***@127.0.0.1:10808'
  );
  assert.equal(
    formatCollectorProfileOption({ browser_id: 'abcdef1234567890', name: '' }),
    'abcdef1234567890'
  );
});

test('formatTikTokAccessProbe formats bitbrowser ok, short msToken warn, risk_control, and proxy masking', () => {
  assert.equal(formatTikTokAccessProbe(null), null);

  const ok = formatTikTokAccessProbe({
    ok: true,
    mode_used: 'bitbrowser',
    category: 'ok',
    browser_id: 'abcdef1234567890',
    profile_name: '采集窗1',
    ms_token_len: 152,
    ms_token_ok: true,
    latency_ms: 842.4,
    message: '就绪',
    advice: '可免登录使用',
  });
  assert.equal(ok.tone, 'ok');
  assert.equal(ok.statusLabel, '可免登录采集');
  assert.equal(ok.channelLabel, '比特浏览器 · 采集窗1');
  assert.equal(ok.msTokenLabel, 'msToken 152位 (OK)');
  assert.equal(ok.latencyLabel, '842ms');

  const shortTok = formatTikTokAccessProbe({
    ok: true,
    mode_used: 'bitbrowser',
    category: 'ok',
    browser_id: 'abcdef1234567890',
    ms_token_len: 128,
    ms_token_ok: false,
    latency_ms: 1200,
    message: 'ok',
  });
  assert.equal(shortTok.tone, 'warn');
  assert.equal(shortTok.msTokenLabel, 'msToken 128位 (偏短)');
  assert.equal(shortTok.channelLabel, '比特浏览器 · abcdef12');

  const risk = formatTikTokAccessProbe({
    ok: false,
    mode_used: 'proxy',
    category: 'risk_control',
    proxy_display: 'http://user:pw@127.0.0.1:7897',
    latency_ms: 510,
    message: '触发登录跳转',
    advice: '请换节点',
  });
  assert.equal(risk.tone, 'warn');
  assert.equal(risk.statusLabel, '触发风控/验证');
  assert.equal(risk.channelLabel, '代理 · http://***@127.0.0.1:7897');
  assert.equal(risk.msTokenLabel, '');

  const netErr = formatTikTokAccessProbe({
    ok: false,
    mode_used: 'direct',
    category: 'network_error',
    latency_ms: 10000,
    message: '超时',
  });
  assert.equal(netErr.tone, 'error');
  assert.equal(netErr.statusLabel, '网络/连接异常');
  assert.equal(netErr.channelLabel, '直连');

  // null / empty string latency_ms must NOT render as "0ms"
  assert.equal(formatTikTokAccessProbe({ ok: false, latency_ms: null }).latencyLabel, '');
  assert.equal(formatTikTokAccessProbe({ ok: false, latency_ms: '' }).latencyLabel, '');
  assert.equal(formatTikTokAccessProbe({ ok: true, latency_ms: 0 }).latencyLabel, '0ms');
});
