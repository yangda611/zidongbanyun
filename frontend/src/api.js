/** Centralized API client and WebSocket helper for zidongbanyun. */

const BASE = '';
const AUTH_STORAGE_KEY = 't2y_instance_token';

export function getAuthToken() {
  try {
    return typeof sessionStorage !== 'undefined' ? sessionStorage.getItem(AUTH_STORAGE_KEY) || '' : '';
  } catch {
    return '';
  }
}

export function setAuthToken(token) {
  try {
    if (typeof sessionStorage === 'undefined') return;
    if (token) sessionStorage.setItem(AUTH_STORAGE_KEY, token);
    else sessionStorage.removeItem(AUTH_STORAGE_KEY);
  } catch {
    // ignore storage errors
  }
}

function authHeaders() {
  const token = getAuthToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export function formatApiErrorDetail(body, fallback) {
  const detail = body?.detail ?? body?.message;
  if (typeof detail === 'string' && detail.trim()) return detail.trim();
  if (Array.isArray(detail) && detail.length > 0) {
    const parts = detail
      .map((item) => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object') {
          const loc = Array.isArray(item.loc)
            ? item.loc.filter((seg) => seg !== 'body' && seg !== 'query').join('.')
            : '';
          const msg = item.msg || item.message || JSON.stringify(item);
          return loc ? `${loc}: ${msg}` : msg;
        }
        return '';
      })
      .filter(Boolean);
    if (parts.length > 0) return parts.join('；');
  }
  if (detail && typeof detail === 'object') {
    return detail.message || JSON.stringify(detail);
  }
  return fallback;
}

async function request(path, options = {}) {
  const res = await fetch(`${BASE}${path}`, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...authHeaders(),
      ...(options.headers || {}),
    },
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = formatApiErrorDetail(body, detail);
    } catch {
      // ignore non-json error
    }
    const err = new Error(detail);
    err.status = res.status;
    throw err;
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
  saveProfile: (payload, { createOnly = false } = {}) =>
    request(`/api/profiles${createOnly ? '?create_only=true' : ''}`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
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
  createSecUidJob: (payload) =>
    request('/api/tiktok/secuid/jobs', { method: 'POST', body: JSON.stringify(payload) }),
  getSecUidJob: (jobId) =>
    request(`/api/tiktok/secuid/jobs/${encodeURIComponent(jobId)}`),
  cancelSecUidJob: (jobId) =>
    request(`/api/tiktok/secuid/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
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
  prepareVideoMedia: (videoId) =>
    request(`/api/tiktok/videos/${videoId}/prepare-media`, { method: 'POST' }),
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
  retryTask: (id, confirmUncertain = false) =>
    request(`/api/tasks/${id}/retry`, {
      method: 'POST',
      body: JSON.stringify({ confirm_uncertain: Boolean(confirmUncertain) }),
    }),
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
  testTikTokAccess: (payload = {}) =>
    request('/api/settings/test-tiktok-access', {
      method: 'POST',
      body: JSON.stringify(payload),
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
    const res = await fetch(`${BASE}/api/settings/upload-pip`, {
      method: 'POST',
      headers: authHeaders(),
      body: fd,
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        detail = formatApiErrorDetail(body, detail);
      } catch {
        // ignore
      }
      const err = new Error(detail);
      err.status = res.status;
      throw err;
    }
    return res.json();
  },
  fetchBlobUrl: async (path) => {
    const res = await fetch(`${BASE}${path}`, { headers: authHeaders() });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    return URL.createObjectURL(blob);
  },
  pairSession: async (code) => {
    const res = await request('/api/auth/pair', {
      method: 'POST',
      body: JSON.stringify({ code }),
    });
    if (res?.token) setAuthToken(res.token);
    return res;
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
  issueWsTicket: () => request('/api/auth/ws-ticket', { method: 'POST' }),
  applyUpdate: (payload = {}) =>
    request('/api/settings/update/apply', {
      method: 'POST',
      body: JSON.stringify({ repo: payload?.repo || '' }),
    }),
};

export function createEventsSocket(onEvent) {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const baseUrl = `${proto}//${window.location.host}/ws/events`;
  let ws = null;
  let closed = false;
  let retryTimer = null;

  function scheduleReconnect() {
    if (!closed && !retryTimer) {
      retryTimer = setTimeout(() => {
        retryTimer = null;
        connect();
      }, 2500);
    }
  }

  async function connect() {
    if (closed) return;
    let url = baseUrl;
    try {
      const ticketRes = await api.issueWsTicket();
      if (closed) return;
      if (ticketRes?.ticket) {
        url = `${baseUrl}?ticket=${encodeURIComponent(ticketRes.ticket)}`;
      }
    } catch {
      scheduleReconnect();
      return;
    }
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
      scheduleReconnect();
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
    if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (ws) ws.close();
  };
}
