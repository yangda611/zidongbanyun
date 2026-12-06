/** Centralized API client and WebSocket helper for zidongbanyun. */

const BASE = '';

async function request(path, options = {}) {
  const res = await fetch(`${BASE}${path}`, {
    headers: {
      'Content-Type': 'application/json',
      ...(options.headers || {}),
    },
    ...options,
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = body.detail || body.message || detail;
    } catch {
      // ignore non-json error
    }
    throw new Error(detail);
  }
  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    return res.json();
  }
  return res.text();
}

export const api = {
  // Dashboard & Scheduler
  getDashboard: () => request('/api/tasks/dashboard'),
  startScheduler: () => request('/api/tasks/scheduler/start', { method: 'POST' }),
  stopScheduler: () => request('/api/tasks/scheduler/stop', { method: 'POST' }),
  pollNow: () => request('/api/tasks/scheduler/poll-now', { method: 'POST' }),
  dispatchBacklog: () => request('/api/tasks/scheduler/dispatch-backlog', { method: 'POST' }),

  // Logs
  clearLogs: () => request('/api/tasks/logs/clear', { method: 'POST' }),
  exportLogsUrl: () => '/api/tasks/logs/export',

  // Profiles
  listProfiles: () => request('/api/profiles'),
  saveProfile: (payload) => request('/api/profiles', { method: 'POST', body: JSON.stringify(payload) }),
  patchProfile: (id, payload) =>
    request(`/api/profiles/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  deleteProfile: (id) => request(`/api/profiles/${id}`, { method: 'DELETE' }),
  syncBitBrowser: () => request('/api/profiles/sync-bitbrowser', { method: 'POST' }),
  openProfile: (id) => request(`/api/profiles/${id}/open`, { method: 'POST' }),
  checkProfileStatus: (id) => request(`/api/profiles/${id}/check-status`, { method: 'POST' }),
  checkBatchStatus: (profileIds = null) =>
    request('/api/profiles/check-status/batch', {
      method: 'POST',
      body: profileIds ? JSON.stringify(profileIds) : null,
    }),
  exportConfig: () => request('/api/profiles/config/export'),
  importConfig: (payload) =>
    request('/api/profiles/config/import', { method: 'POST', body: JSON.stringify(payload) }),

  // TikTok secUid & Backlog
  batchSecUid: (payload) =>
    request('/api/tiktok/secuid/batch', { method: 'POST', body: JSON.stringify(payload) }),
  bindSecUid: (payload) =>
    request('/api/tiktok/secuid/bind', { method: 'POST', body: JSON.stringify(payload) }),
  listCreators: () => request('/api/tiktok/creators'),
  fetchHistory: (payload) =>
    request('/api/tiktok/history/fetch', { method: 'POST', body: JSON.stringify(payload) }),
  listVideos: (params = {}) => {
    const qs = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== '')
    ).toString();
    return request(`/api/tiktok/videos${qs ? `?${qs}` : ''}`);
  },
  batchUpdateVideos: (payload) =>
    request('/api/tiktok/videos/batch-update', { method: 'POST', body: JSON.stringify(payload) }),
  enqueueVideos: (payload) =>
    request('/api/tiktok/videos/enqueue', { method: 'POST', body: JSON.stringify(payload) }),
  dryRunVideo: (videoId, forceDedup = null) =>
    request(`/api/tiktok/videos/${videoId}/dry-run`, {
      method: 'POST',
      body: JSON.stringify({ force_dedup: forceDedup }),
    }),

  // Queue & History
  getQueue: (targetBrowserId = '') =>
    request(`/api/tasks/queue${targetBrowserId ? `?target_browser_id=${encodeURIComponent(targetBrowserId)}` : ''}`),
  getHistory: (targetBrowserId = '') =>
    request(`/api/tasks/history${targetBrowserId ? `?target_browser_id=${encodeURIComponent(targetBrowserId)}` : ''}`),
  retryTask: (id) => request(`/api/tasks/${id}/retry`, { method: 'POST' }),
  cancelTask: (id) => request(`/api/tasks/${id}/cancel`, { method: 'POST' }),
  prioritizeTask: (id) => request(`/api/tasks/${id}/prioritize`, { method: 'POST' }),
  screenshotUrl: (path) => {
    if (typeof path !== 'string') return '';
    const name = path.trim().split(/[\\/]/).pop();
    if (!name || name === '.' || name === '..') return '';
    return `/api/tasks/screenshots/${encodeURIComponent(name)}`;
  },

  // Settings
  getSettings: () => request('/api/settings'),
  updateSettings: (patch) =>
    request('/api/settings', { method: 'PUT', body: JSON.stringify(patch) }),
  getPreflight: () => request('/api/settings/preflight'),
  testBitBrowser: (host, port) =>
    request('/api/settings/test-bitbrowser', {
      method: 'POST',
      body: JSON.stringify({ host, port: Number(port) }),
    }),
  testProxy: (proxyUrl) =>
    request('/api/settings/test-proxy', {
      method: 'POST',
      body: JSON.stringify({ proxy_url: proxyUrl }),
    }),
  testLlm: (payload) =>
    request('/api/settings/test-llm', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  openUrl: (url) =>
    request('/api/settings/open-url', {
      method: 'POST',
      body: JSON.stringify({ url }),
    }),
  uploadCustomPip: async (file) => {
    const fd = new FormData();
    fd.append('file', file);
    const res = await fetch(`${BASE}/api/settings/upload-pip`, { method: 'POST', body: fd });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        detail = body.detail || body.message || detail;
      } catch {
        // ignore
      }
      throw new Error(detail);
    }
    return res.json();
  },
  openDataDir: (target = 'data') =>
    request('/api/settings/open-data-dir', {
      method: 'POST',
      body: JSON.stringify({ target }),
    }),
  getHealth: () => request('/api/health'),
  getFfmpegStatus: () => request('/api/settings/ffmpeg-status'),
  installFfmpeg: () => request('/api/settings/install-ffmpeg', { method: 'POST' }),
  cleanupCache: () => request('/api/settings/cleanup-cache', { method: 'POST' }),
  checkUpdate: (repo = '') => {
    const qs = repo ? `?repo=${encodeURIComponent(repo)}` : '';
    return request(`/api/settings/update/check${qs}`);
  },
  applyUpdate: (payload = {}) =>
    request('/api/settings/update/apply', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
};

export function createEventsSocket(onEvent) {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const url = `${proto}//${window.location.host}/ws/events`;
  let ws = null;
  let closed = false;
  let retryTimer = null;

  function connect() {
    if (closed) return;
    ws = new WebSocket(url);
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        onEvent(msg);
      } catch {
        // ignore malformed frames
      }
    };
    ws.onclose = () => {
      if (!closed) {
        retryTimer = setTimeout(connect, 2500);
      }
    };
    ws.onerror = () => {
      try {
        ws.close();
      } catch {
        // ignore
      }
    };
  }

  connect();
  return () => {
    closed = true;
    if (retryTimer) clearTimeout(retryTimer);
    if (ws) ws.close();
  };
}
