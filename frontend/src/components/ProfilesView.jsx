import React, { useEffect, useRef, useState } from 'react';
import {
  Archive,
  Download,
  Edit3,
  ExternalLink,
  Plus,
  Radar,
  RefreshCw,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { api } from '../api';
import DedupForm, { DEFAULT_DEDUP_OPTS } from './DedupForm';
import { InfoTip, Tooltip } from './Tooltip';

function StatusChip({ profile, onShowDetail }) {
  const status = profile.account_status || 'unknown';
  const meta =
    status === 'normal'
      ? { label: '正常', cls: 'chip-green' }
      : status === 'not_logged_in'
      ? { label: '未登录', cls: 'chip-amber' }
      : status === 'abnormal'
      ? { label: '异常', cls: 'chip-red' }
      : { label: '未检测', cls: '' };

  const tip = [
    profile.channel_name ? `频道：${profile.channel_name}` : null,
    profile.account_status_detail || '点击查看详情',
  ]
    .filter(Boolean)
    .join(' · ');

  return (
    <Tooltip content={tip}>
      <button
        type="button"
        onClick={() => onShowDetail(profile)}
        className={`chip ${meta.cls} cursor-pointer hover:opacity-85 transition-opacity`}
      >
        <i className="live-dot" />
        {meta.label}
      </button>
    </Tooltip>
  );
}

const EMPTY_PROFILE = {
  id: null,
  browser_id: '',
  name: '',
  group_name: '',
  remark: '',
  proxy_info: '',
  enabled: true,
  daily_backlog_quota: 3,
  daily_total_limit: '', // 空字符串 = 不限制
  publish_window_start: '08:00',
  publish_window_end: '23:00',
  min_interval_minutes: 90,
  interval_jitter_minutes: 15,
  backlog_sort_order: 'newest_first',
  dedup_mode: 'inherit',
  dedup_options: DEFAULT_DEDUP_OPTS,
  publish_options: {
    visibility: 'public',
    not_made_for_kids: true,
    strip_mentions: false,
    append_shorts_tag: false,
    title_prefix: '',
    title_suffix: '',
    description_template: '{origin_title}',
    altered_content: false,
    llm_rewrite_enabled: false,
    auto_close_window: true,
  },
  local_upload_enabled: false,
  local_upload_dir: '',
  local_delete_after_upload: false,
  creators_text: '',
};

export default function ProfilesView({
  profiles,
  settings,
  onRefresh,
  onOpenBacklog,
  notify,
}) {
  const [busy, setBusy] = useState(false);
  const [checkingId, setCheckingId] = useState(null);
  const [editing, setEditing] = useState(null);
  const [detailProfile, setDetailProfile] = useState(null);
  const [pipPresets, setPipPresets] = useState(['auto', 'meadow_sky', 'ocean_sunset', 'alpine_mist']);
  const fileInputRef = useRef(null);

  useEffect(() => {
    api
      .getFfmpegStatus()
      .then((info) => {
        if (Array.isArray(info?.pip_presets) && info.pip_presets.length > 0) {
          setPipPresets(info.pip_presets);
        }
      })
      .catch(() => {});
  }, []);

  const openEditModal = (profile = null) => {
    if (!profile) {
      setEditing({ ...EMPTY_PROFILE });
      return;
    }
    const lines = (profile.creators || []).map((c) =>
      c.username ? `${c.sec_uid} | ${c.username}` : c.sec_uid
    );
    const rawLimit = Number(profile.daily_total_limit || 0);
    setEditing({
      ...EMPTY_PROFILE,
      ...profile,
      daily_total_limit: rawLimit > 0 ? String(rawLimit) : '',
      dedup_mode:
        profile.dedup_enabled === null || profile.dedup_enabled === undefined
          ? 'inherit'
          : profile.dedup_enabled
          ? 'on'
          : 'off',
      dedup_options: profile.dedup_options || settings?.dedup_options || DEFAULT_DEDUP_OPTS,
      publish_options: {
        ...EMPTY_PROFILE.publish_options,
        ...(settings?.publish_options || {}),
        ...(profile.publish_options || {}),
      },
      creators_text: lines.join('\n'),
    });
  };

  const handleSave = async (e) => {
    e.preventDefault();
    if (!editing.browser_id.trim()) {
      notify('请填写比特浏览器窗口 ID', 'warn');
      return;
    }
    const creators = editing.creators_text
      .split('\n')
      .map((l) => l.trim())
      .filter(Boolean)
      .map((line) => {
        const [sec, uname] = line.split('|').map((s) => s.trim());
        return { sec_uid: sec, username: uname || '' };
      });

    const parsedLimit =
      String(editing.daily_total_limit ?? '').trim() === ''
        ? 0
        : Math.max(0, Number(editing.daily_total_limit) || 0);

    const payload = {
      browser_id: editing.browser_id.trim(),
      name: editing.name,
      group_name: editing.group_name,
      remark: editing.remark,
      proxy_info: editing.proxy_info,
      enabled: editing.enabled,
      daily_backlog_quota: Number(editing.daily_backlog_quota || 0),
      daily_total_limit: parsedLimit,
      publish_window_start: editing.publish_window_start,
      publish_window_end: editing.publish_window_end,
      min_interval_minutes: Number(editing.min_interval_minutes || 0),
      interval_jitter_minutes: Number(editing.interval_jitter_minutes || 0),
      backlog_sort_order: editing.backlog_sort_order,
      dedup_enabled: editing.dedup_mode === 'inherit' ? null : editing.dedup_mode === 'on',
      dedup_options: editing.dedup_mode === 'on' ? editing.dedup_options : null,
      publish_options: editing.publish_options,
      local_upload_enabled: editing.local_upload_enabled,
      local_upload_dir: editing.local_upload_dir,
      local_delete_after_upload: editing.local_delete_after_upload,
      creators,
    };

    setBusy(true);
    try {
      await api.saveProfile(payload);
      notify('窗口配置已保存', 'success');
      setEditing(null);
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setBusy(false);
    }
  };

  const handleSync = async () => {
    setBusy(true);
    try {
      const res = await api.syncBitBrowser();
      notify(`同步成功：新增 ${res.summary.added} 个，更新 ${res.summary.updated} 个`, 'success');
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setBusy(false);
    }
  };

  const handleBatchCheck = async () => {
    setBusy(true);
    try {
      const res = await api.checkBatchStatus();
      notify(`批量检测完成，共检测 ${res.checked} 个窗口`, 'success');
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setBusy(false);
    }
  };

  const handleSingleCheck = async (profile) => {
    setCheckingId(profile.id);
    try {
      const res = await api.checkProfileStatus(profile.id);
      const st = res.check_result?.status;
      notify(
        `[${profile.name || profile.browser_id}] ${res.check_result?.detail || st}`,
        st === 'normal' ? 'success' : st === 'not_logged_in' ? 'warn' : 'error'
      );
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setCheckingId(null);
    }
  };

  const handleOpenBrowser = async (profile) => {
    try {
      await api.openProfile(profile.id);
      notify(`已打开窗口 [${profile.name || profile.browser_id}]`, 'info');
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleToggleEnable = async (profile) => {
    try {
      await api.patchProfile(profile.id, { enabled: !profile.enabled });
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleDelete = async (profile) => {
    if (!window.confirm(`确定移除窗口「${profile.name || profile.browser_id}」的配置吗？`)) return;
    try {
      await api.deleteProfile(profile.id);
      notify('已移除窗口配置', 'warn');
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleExport = async () => {
    try {
      const data = await api.exportConfig();
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `t2y_profiles_${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      URL.revokeObjectURL(url);
      notify('配置 JSON 导出成功', 'success');
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleImportFile = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const text = await file.text();
      const json = JSON.parse(text);
      const res = await api.importConfig(json);
      notify(`导入成功：共导入 ${res.summary.imported_profiles} 个窗口`, 'success');
      await onRefresh();
    } catch (err) {
      notify(`导入失败: ${err.message}`, 'error');
    } finally {
      e.target.value = '';
    }
  };

  const enabledCount = profiles.filter((p) => p.enabled).length;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-[28px] font-bold tracking-tight leading-tight">窗口与账号配置</h1>
          <p className="text-[13px] text-[var(--muted)] mt-1">
            {profiles.length} 个窗口 · {enabledCount} 个已启用
          </p>
        </div>
      </div>

      <section className="panel overflow-hidden">
        <div className="panel-head">
          <h2 className="text-[15px] font-semibold">浏览器窗口</h2>
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" onClick={handleSync} disabled={busy} className="btn-secondary">
              <RefreshCw className={`w-3.5 h-3.5 ${busy ? 'animate-spin' : ''}`} />
              同步比特浏览器
            </button>
            <button
              type="button"
              onClick={handleBatchCheck}
              disabled={busy || profiles.length === 0}
              className="btn-secondary"
            >
              <Radar className="w-3.5 h-3.5" />
              一键批量检测
            </button>
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              className="btn-secondary"
            >
              <Upload className="w-3.5 h-3.5" />
              导入
            </button>
            <input
              ref={fileInputRef}
              type="file"
              accept=".json,application/json"
              className="hidden"
              onChange={handleImportFile}
            />
            <button type="button" onClick={handleExport} className="btn-secondary">
              <Download className="w-3.5 h-3.5" />
              导出
            </button>
            <button type="button" onClick={() => openEditModal(null)} className="btn-primary">
              <Plus className="w-3.5 h-3.5" />
              新建窗口
            </button>
          </div>
        </div>

        <div className="overflow-x-auto">
          {profiles.length === 0 ? (
            <div className="py-14 text-center text-[13px] text-[var(--muted)]">
              暂无窗口配置，请点击「同步比特浏览器」或「新建窗口」
            </div>
          ) : (
            <table className="t2y-table">
              <thead>
                <tr>
                  <th>窗口名称 / ID</th>
                  <th>网络代理</th>
                  <th>YouTube 状态</th>
                  <th>绑定博主</th>
                  <th>今日发布</th>
                  <th>去重模式</th>
                  <th>启用</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {profiles.map((p) => {
                  const used = p.daily_usage?.committed_total || 0;
                  const limit = Number(p.daily_total_limit || 0);
                  const creators = p.creators || [];
                  const dedupLabel =
                    p.dedup_enabled === null || p.dedup_enabled === undefined
                      ? '继承全局'
                      : p.dedup_enabled
                      ? '独立开启'
                      : '关闭';
                  return (
                    <tr key={p.id}>
                      <td>
                        <div className="font-semibold">{p.name || '未命名窗口'}</div>
                        <div className="t2y-mono text-[11px] text-[var(--muted)]">
                          {p.browser_id}
                          {p.channel_name ? ` · ${p.channel_name}` : ''}
                        </div>
                      </td>
                      <td className="t2y-mono text-[11.5px] text-[var(--muted)]">
                        {p.proxy_info
                          ? p.proxy_info.replace(/:\/\/[^/@]+@/, '://•••@')
                          : '直连'}
                      </td>
                      <td>
                        <StatusChip profile={p} onShowDetail={setDetailProfile} />
                      </td>
                      <td>
                        <Tooltip
                          content={
                            creators.length > 0
                              ? creators.map((c) => (c.username ? `@${c.username}` : c.sec_uid)).join('、')
                              : '尚未绑定 TikTok 博主'
                          }
                        >
                          <span className="t2y-mono font-medium cursor-default">
                            {creators.length}
                          </span>
                        </Tooltip>
                      </td>
                      <td>
                        {limit > 0 ? (
                          <div className="min-w-[74px] space-y-1">
                            <div className="t2y-mono text-[11.5px]">
                              {used} / {limit}
                            </div>
                            <div className="t2y-progress">
                              <div
                                className="t2y-progress-fill"
                                style={{
                                  width: `${Math.min(100, Math.round((used / limit) * 100))}%`,
                                  background: used >= limit ? 'var(--amber)' : 'var(--green)',
                                }}
                              />
                            </div>
                          </div>
                        ) : (
                          <span className="t2y-mono text-[11.5px] text-[var(--muted)]">
                            {used} · 不限
                          </span>
                        )}
                      </td>
                      <td>
                        <span className="chip">{dedupLabel}</span>
                      </td>
                      <td>
                        <input
                          type="checkbox"
                          className="t2y-switch"
                          checked={Boolean(p.enabled)}
                          onChange={() => handleToggleEnable(p)}
                          aria-label={`启用 ${p.name || p.browser_id}`}
                        />
                      </td>
                      <td>
                        <div className="flex items-center gap-0.5">
                          <Tooltip content="检测此窗口 YouTube 登录状态">
                            <button
                              type="button"
                              onClick={() => handleSingleCheck(p)}
                              disabled={checkingId === p.id}
                              className="icon-btn"
                              aria-label="检测窗口"
                            >
                              <Radar
                                className={`w-3.5 h-3.5 ${checkingId === p.id ? 'animate-spin' : ''}`}
                              />
                            </button>
                          </Tooltip>
                          <button
                            type="button"
                            onClick={() => handleOpenBrowser(p)}
                            className="icon-btn"
                            aria-label="打开比特浏览器窗口"
                          >
                            <ExternalLink className="w-3.5 h-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => onOpenBacklog(p.browser_id)}
                            className="icon-btn"
                            aria-label="进入存量库"
                          >
                            <Archive className="w-3.5 h-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => openEditModal(p)}
                            className="icon-btn"
                            aria-label="编辑配置"
                          >
                            <Edit3 className="w-3.5 h-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => handleDelete(p)}
                            className="icon-btn danger"
                            aria-label="删除窗口"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      </section>

      {/* Account Detail Dialog */}
      {detailProfile && (
        <div className="t2y-backdrop" onClick={() => setDetailProfile(null)}>
          <div
            className="t2y-modal w-full max-w-md overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="px-4 py-3 border-b border-[var(--line)] flex items-center justify-between">
              <h3 className="text-[14px] font-semibold">
                账号检测详情 · {detailProfile.name || detailProfile.browser_id}
              </h3>
              <button
                type="button"
                onClick={() => setDetailProfile(null)}
                className="icon-btn"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="p-4 space-y-2.5 text-[13px]">
              <div className="flex justify-between">
                <span className="text-[var(--muted)]">窗口 ID</span>
                <span className="t2y-mono">{detailProfile.browser_id}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-[var(--muted)]">频道名称</span>
                <span className="font-medium">{detailProfile.channel_name || '—'}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-[var(--muted)]">最近检测</span>
                <span className="t2y-mono text-[12px]">
                  {detailProfile.account_checked_at?.replace('T', ' ').slice(0, 19) || '—'}
                </span>
              </div>
              <div className="pt-2 border-t border-[var(--line)]">
                <div className="text-[12px] text-[var(--muted)] mb-1">检测结果说明</div>
                <div className="text-[12.5px] p-2.5 rounded-[6px] bg-[var(--soft)] border border-[var(--line)] break-all">
                  {detailProfile.account_status_detail || '暂无详细记录'}
                </div>
              </div>
            </div>
            <div className="px-4 py-3 border-t border-[var(--line)] flex justify-end gap-2">
              <button
                type="button"
                onClick={() => {
                  const target = detailProfile;
                  setDetailProfile(null);
                  handleOpenBrowser(target);
                }}
                className="btn-secondary"
              >
                打开窗口
              </button>
              <button
                type="button"
                onClick={() => setDetailProfile(null)}
                className="btn-primary"
              >
                关闭
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Edit / Create Profile Modal */}
      {editing && (
        <div className="t2y-backdrop" onClick={() => setEditing(null)}>
          <form
            onSubmit={handleSave}
            onClick={(e) => e.stopPropagation()}
            className="t2y-modal w-full max-w-2xl max-h-[88vh] flex flex-col overflow-hidden"
          >
            <div className="px-5 py-3.5 border-b border-[var(--line)] flex items-center justify-between">
              <h3 className="text-[15px] font-semibold">
                {editing.id ? `编辑窗口 · ${editing.name || editing.browser_id}` : '新建窗口配置'}
              </h3>
              <button type="button" onClick={() => setEditing(null)} className="icon-btn">
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="p-5 overflow-y-auto space-y-5 text-[13px]">
              {/* Basic Info */}
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                <div className="space-y-1">
                  <label className="text-[12px] font-semibold">比特浏览器窗口 ID *</label>
                  <input
                    required
                    value={editing.browser_id}
                    onChange={(e) => setEditing({ ...editing, browser_id: e.target.value })}
                    className="input-field t2y-mono"
                    placeholder="例如 02053cbfcca44ab..."
                  />
                </div>
                <div className="space-y-1">
                  <label className="text-[12px] font-semibold">窗口备注名称</label>
                  <input
                    value={editing.name}
                    onChange={(e) => setEditing({ ...editing, name: e.target.value })}
                    className="input-field"
                    placeholder="例如 US Shorts 01"
                  />
                </div>
                <div className="space-y-1">
                  <label className="text-[12px] font-semibold">分组</label>
                  <input
                    value={editing.group_name}
                    onChange={(e) => setEditing({ ...editing, group_name: e.target.value })}
                    className="input-field"
                  />
                </div>
                <div className="space-y-1">
                  <label className="text-[12px] font-semibold">窗口代理信息</label>
                  <input
                    value={editing.proxy_info}
                    onChange={(e) => setEditing({ ...editing, proxy_info: e.target.value })}
                    className="input-field t2y-mono"
                    placeholder="留空则直连"
                  />
                </div>
              </div>

              {/* Bound Creators */}
              <div className="space-y-1.5">
                <div className="flex items-center gap-1.5 text-[12px] font-semibold">
                  <label>绑定的 TikTok 博主</label>
                  <InfoTip content="每行一条，格式：secUid | 用户名（也可在「TikTok获取助手」中一键绑定）" />
                </div>
                <textarea
                  rows={3}
                  value={editing.creators_text}
                  onChange={(e) => setEditing({ ...editing, creators_text: e.target.value })}
                  placeholder="MS4wLjABAAAA... | ridhztempesto"
                  className="input-field t2y-mono text-[12px]"
                />
              </div>

              {/* Quota & Schedule */}
              <div className="pt-3 border-t border-[var(--line)] space-y-3">
                <div className="text-[12px] font-semibold text-[var(--muted)]">发布节奏与配额</div>
                <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                  <div className="space-y-1">
                    <div className="flex items-center gap-1 text-[12px] font-semibold">
                      <label>每日总发布上限</label>
                      <InfoTip content="留空表示不限制；输入正整数后，当天累计发布达上限将暂停调度至次日" />
                    </div>
                    <input
                      type="number"
                      min="0"
                      max="500"
                      value={editing.daily_total_limit}
                      onChange={(e) =>
                        setEditing({ ...editing, daily_total_limit: e.target.value })
                      }
                      placeholder="不限制"
                      className="input-field t2y-mono"
                    />
                  </div>
                  <div className="space-y-1">
                    <div className="flex items-center gap-1 text-[12px] font-semibold">
                      <label>每日存量配额</label>
                      <InfoTip content="每天从历史存量库待发视频中匀速派发的最大条数" />
                    </div>
                    <input
                      type="number"
                      min="0"
                      max="500"
                      value={editing.daily_backlog_quota}
                      onChange={(e) =>
                        setEditing({ ...editing, daily_backlog_quota: e.target.value })
                      }
                      className="input-field t2y-mono"
                    />
                  </div>
                  <div className="space-y-1">
                    <label className="text-[12px] font-semibold">开始时间</label>
                    <input
                      type="time"
                      value={editing.publish_window_start}
                      onChange={(e) =>
                        setEditing({ ...editing, publish_window_start: e.target.value })
                      }
                      className="input-field t2y-mono"
                    />
                  </div>
                  <div className="space-y-1">
                    <label className="text-[12px] font-semibold">结束时间</label>
                    <input
                      type="time"
                      value={editing.publish_window_end}
                      onChange={(e) =>
                        setEditing({ ...editing, publish_window_end: e.target.value })
                      }
                      className="input-field t2y-mono"
                    />
                  </div>
                  <div className="space-y-1">
                    <div className="flex items-center gap-1 text-[12px] font-semibold">
                      <label>最小间隔 (分)</label>
                      <InfoTip content="相邻两条存量视频发布之间的最短间隔分钟数" />
                    </div>
                    <input
                      type="number"
                      min="0"
                      max="1440"
                      value={editing.min_interval_minutes}
                      onChange={(e) =>
                        setEditing({ ...editing, min_interval_minutes: e.target.value })
                      }
                      className="input-field t2y-mono"
                    />
                  </div>
                  <div className="space-y-1">
                    <div className="flex items-center gap-1 text-[12px] font-semibold">
                      <label>随机抖动 (分)</label>
                      <InfoTip content="在最小间隔基础上随机增减的分钟范围，模拟真实人工节奏" />
                    </div>
                    <input
                      type="number"
                      min="0"
                      max="240"
                      value={editing.interval_jitter_minutes}
                      onChange={(e) =>
                        setEditing({ ...editing, interval_jitter_minutes: e.target.value })
                      }
                      className="input-field t2y-mono"
                    />
                  </div>
                  <div className="col-span-2 space-y-1">
                    <label className="text-[12px] font-semibold">存量视频发布顺序</label>
                    <select
                      value={editing.backlog_sort_order}
                      onChange={(e) =>
                        setEditing({ ...editing, backlog_sort_order: e.target.value })
                      }
                      className="input-field"
                    >
                      <option value="newest_first">最新优先</option>
                      <option value="oldest_first">最早优先</option>
                      <option value="most_played">最高播放优先</option>
                    </select>
                  </div>
                </div>
              </div>

              {/* Dedup Override */}
              <div className="pt-3 border-t border-[var(--line)] space-y-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[12px] font-semibold text-[var(--muted)]">
                    窗口级去重策略
                  </span>
                  <div className="segment">
                    {[
                      ['inherit', '继承全局'],
                      ['on', '独立开启'],
                      ['off', '强制关闭'],
                    ].map(([k, label]) => (
                      <button
                        key={k}
                        type="button"
                        data-active={editing.dedup_mode === k}
                        onClick={() => setEditing({ ...editing, dedup_mode: k })}
                        className="segment-btn"
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                </div>
                {editing.dedup_mode === 'on' && (
                  <DedupForm
                    value={editing.dedup_options}
                    onChange={(opts) => setEditing({ ...editing, dedup_options: opts })}
                    pipPresets={pipPresets}
                  />
                )}
              </div>

              {/* Publish & Local Folder */}
              <div className="pt-3 border-t border-[var(--line)] space-y-3">
                <div className="text-[12px] font-semibold text-[var(--muted)]">
                  发布选项与本地目录监控
                </div>
                <div className="grid grid-cols-2 md:grid-cols-3 gap-3">
                  <div className="space-y-1">
                    <label className="text-[12px] font-semibold">可见性</label>
                    <select
                      value={editing.publish_options.visibility}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: {
                            ...editing.publish_options,
                            visibility: e.target.value,
                          },
                        })
                      }
                      className="input-field"
                    >
                      <option value="public">公开 (Public)</option>
                      <option value="unlisted">不公开列出 (Unlisted)</option>
                      <option value="private">私享 (Private)</option>
                      <option value="schedule">定时发布</option>
                    </select>
                  </div>
                  <div className="space-y-1">
                    <label className="text-[12px] font-semibold">标题前缀</label>
                    <input
                      value={editing.publish_options.title_prefix || ''}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: {
                            ...editing.publish_options,
                            title_prefix: e.target.value,
                          },
                        })
                      }
                      className="input-field"
                    />
                  </div>
                  <div className="space-y-1">
                    <label className="text-[12px] font-semibold">标题后缀</label>
                    <input
                      value={editing.publish_options.title_suffix || ''}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: {
                            ...editing.publish_options,
                            title_suffix: e.target.value,
                          },
                        })
                      }
                      className="input-field"
                    />
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-4 text-[12px]">
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={Boolean(editing.publish_options.auto_close_window)}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: {
                            ...editing.publish_options,
                            auto_close_window: e.target.checked,
                          },
                        })
                      }
                    />
                    发布后自动关闭窗口
                  </label>
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={Boolean(editing.publish_options.append_shorts_tag)}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: {
                            ...editing.publish_options,
                            append_shorts_tag: e.target.checked,
                          },
                        })
                      }
                    />
                    标题追加 #Shorts
                  </label>
                  <label className="inline-flex items-center gap-1.5 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={Boolean(editing.local_upload_enabled)}
                      onChange={(e) =>
                        setEditing({ ...editing, local_upload_enabled: e.target.checked })
                      }
                    />
                    启用本地文件夹自动上传
                  </label>
                </div>

                {editing.local_upload_enabled && (
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3 items-center">
                    <input
                      value={editing.local_upload_dir || ''}
                      onChange={(e) =>
                        setEditing({ ...editing, local_upload_dir: e.target.value })
                      }
                      placeholder="本地视频目录路径，例如 D:\Videos\ChannelA"
                      className="input-field md:col-span-2 t2y-mono text-[12px]"
                    />
                    <label className="inline-flex items-center gap-1.5 text-[12px] cursor-pointer">
                      <input
                        type="checkbox"
                        checked={Boolean(editing.local_delete_after_upload)}
                        onChange={(e) =>
                          setEditing({
                            ...editing,
                            local_delete_after_upload: e.target.checked,
                          })
                        }
                      />
                      发布后删除源文件
                    </label>
                  </div>
                )}
              </div>
            </div>

            <div className="px-5 py-3.5 border-t border-[var(--line)] flex justify-end gap-2">
              <button type="button" onClick={() => setEditing(null)} className="btn-secondary">
                取消
              </button>
              <button type="submit" disabled={busy} className="btn-primary">
                {busy ? '保存中…' : '保存配置'}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
