import React, { useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  Edit3,
  ExternalLink,
  Film,
  HelpCircle,
  Plus,
  RefreshCw,
  ShieldCheck,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { api } from '../api';
import DedupForm, { DEFAULT_DEDUP_OPTS } from './DedupForm';

function StatusBadge({ profile, onShowDetail }) {
  const status = profile.account_status || 'unknown';
  if (status === 'normal') {
    return (
      <button
        onClick={() => onShowDetail(profile)}
        title={profile.account_status_detail || '账号正常'}
        className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-500/15 text-emerald-500 border border-emerald-500/30 hover:bg-emerald-500/25"
      >
        <CheckCircle2 className="w-3.5 h-3.5" />
        正常
      </button>
    );
  }
  if (status === 'not_logged_in') {
    return (
      <button
        onClick={() => onShowDetail(profile)}
        title={profile.account_status_detail || '未登录，请在比特浏览器中手动登录'}
        className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs font-medium bg-slate-500/15 text-slate-400 border border-slate-500/30 hover:bg-slate-500/25"
      >
        <HelpCircle className="w-3.5 h-3.5" />
        未登录
      </button>
    );
  }
  if (status === 'abnormal') {
    return (
      <button
        onClick={() => onShowDetail(profile)}
        title={profile.account_status_detail || '账号异常'}
        className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs font-medium bg-rose-500/15 text-rose-500 border border-rose-500/30 hover:bg-rose-500/25"
      >
        <AlertTriangle className="w-3.5 h-3.5" />
        账号异常
      </button>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs bg-slate-100 dark:bg-slate-800 text-slate-400">
      未检测
    </span>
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
  daily_total_limit: 10,
  publish_window_start: '08:00',
  publish_window_end: '23:00',
  min_interval_minutes: 90,
  interval_jitter_minutes: 15,
  backlog_sort_order: 'newest_first',
  dedup_mode: 'inherit', // inherit | on | off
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

export default function ProfilesView({ profiles, settings, onRefresh, onOpenBacklog, notify }) {
  const [busy, setBusy] = useState(false);
  const [checkingId, setCheckingId] = useState(null);
  const [editing, setEditing] = useState(null);
  const [detailProfile, setDetailProfile] = useState(null);
  const [ctxMenu, setCtxMenu] = useState(null);
  const fileInputRef = useRef(null);

  const openEditModal = (profile = null) => {
    if (!profile) {
      setEditing({ ...EMPTY_PROFILE });
      return;
    }
    const lines = (profile.creators || []).map((c) =>
      c.username ? `${c.sec_uid} | ${c.username}` : c.sec_uid
    );
    setEditing({
      ...EMPTY_PROFILE,
      ...profile,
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

    const payload = {
      browser_id: editing.browser_id.trim(),
      name: editing.name,
      group_name: editing.group_name,
      remark: editing.remark,
      proxy_info: editing.proxy_info,
      enabled: editing.enabled,
      daily_backlog_quota: Number(editing.daily_backlog_quota),
      daily_total_limit: Number(editing.daily_total_limit),
      publish_window_start: editing.publish_window_start,
      publish_window_end: editing.publish_window_end,
      min_interval_minutes: Number(editing.min_interval_minutes),
      interval_jitter_minutes: Number(editing.interval_jitter_minutes),
      backlog_sort_order: editing.backlog_sort_order,
      dedup_enabled:
        editing.dedup_mode === 'inherit' ? null : editing.dedup_mode === 'on',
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
      notify(`批量账号检测完成，共检测 ${res.checked} 个窗口`, 'success');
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
        `[${profile.name || profile.browser_id}] 检测结果：${st} (${res.check_result?.detail || ''})`,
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
      notify(`已在比特浏览器中打开窗口 [${profile.name || profile.browser_id}]`, 'info');
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleToggleEnabled = async (profile) => {
    try {
      await api.patchProfile(profile.id, { enabled: !profile.enabled });
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleDelete = async (profile) => {
    if (!window.confirm(`确认删除窗口配置「${profile.name || profile.browser_id}」？`)) return;
    try {
      await api.deleteProfile(profile.id);
      notify('已删除窗口配置', 'warn');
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
      a.download = `zidongbanyun_config_${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      URL.revokeObjectURL(url);
      notify('配置 JSON 已导出', 'success');
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  const handleImportFile = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const text = await file.text();
      const parsed = JSON.parse(text);
      const res = await api.importConfig(parsed);
      notify(`配置导入成功：共导入 ${res.summary.imported_profiles} 个窗口`, 'success');
      await onRefresh();
    } catch (err) {
      notify(`导入失败: ${err.message}`, 'error');
    } finally {
      e.target.value = '';
    }
  };

  return (
    <div className="space-y-4" onClick={() => ctxMenu && setCtxMenu(null)}>
      {/* Toolbar */}
      <div className="card p-3.5 flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <button onClick={handleSync} disabled={busy} className="btn-primary">
            <RefreshCw className={`w-4 h-4 ${busy ? 'animate-spin' : ''}`} />
            同步比特浏览器窗口
          </button>
          <button onClick={handleBatchCheck} disabled={busy || profiles.length === 0} className="btn-success">
            <ShieldCheck className="w-4 h-4" />
            批量检测账号状态
          </button>
          <button onClick={() => openEditModal(null)} className="btn-secondary">
            <Plus className="w-4 h-4" />
            手动添加窗口
          </button>
        </div>
        <div className="flex items-center gap-2">
          <input
            ref={fileInputRef}
            type="file"
            accept=".json,application/json"
            onChange={handleImportFile}
            className="hidden"
          />
          <button onClick={() => fileInputRef.current?.click()} className="btn-secondary">
            <Upload className="w-4 h-4" />
            导入配置 JSON
          </button>
          <button onClick={handleExport} className="btn-secondary">
            <Download className="w-4 h-4" />
            导出配置 JSON
          </button>
        </div>
      </div>

      {/* Profiles Table */}
      <div className="card overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead className="bg-slate-50 dark:bg-slate-800/60 text-xs text-slate-500 uppercase">
            <tr>
              <th className="px-3 py-3 w-12">#</th>
              <th className="px-3 py-3">窗口名称 / ID</th>
              <th className="px-3 py-3">分组 / 备注</th>
              <th className="px-3 py-3">YouTube 账号状态</th>
              <th className="px-3 py-3 text-center">绑定博主</th>
              <th className="px-3 py-3">每日配额 (存量/总限)</th>
              <th className="px-3 py-3 text-center">去重</th>
              <th className="px-3 py-3 text-center">启用</th>
              <th className="px-3 py-3 text-right">快捷操作</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
            {profiles.length === 0 ? (
              <tr>
                <td colSpan={9} className="px-4 py-12 text-center text-slate-400">
                  暂无指纹浏览器窗口，请点击上方「同步比特浏览器窗口」或「手动添加窗口」。
                </td>
              </tr>
            ) : (
              profiles.map((p, idx) => {
                const effectiveDedup =
                  p.dedup_enabled === null || p.dedup_enabled === undefined
                    ? Boolean(settings?.dedup_enabled)
                    : Boolean(p.dedup_enabled);
                return (
                  <tr
                    key={p.id}
                    onContextMenu={(e) => {
                      e.preventDefault();
                      setCtxMenu({ x: e.clientX, y: e.clientY, profile: p });
                    }}
                    className="hover:bg-slate-50 dark:hover:bg-slate-800/40 transition-colors"
                  >
                    <td className="px-3 py-3 text-slate-400 font-mono text-xs">{idx + 1}</td>
                    <td className="px-3 py-3">
                      <div className="font-medium text-slate-900 dark:text-slate-100">
                        {p.name || '未命名窗口'}
                      </div>
                      <div className="text-xs text-slate-400 font-mono">{p.browser_id}</div>
                      {p.account_channel_name && (
                        <div className="text-[11px] text-indigo-400">频道: {p.account_channel_name}</div>
                      )}
                    </td>
                    <td className="px-3 py-3 text-xs text-slate-500">
                      <div>{p.group_name || '-'}</div>
                      {p.remark && <div className="text-slate-400 truncate max-w-[160px]">{p.remark}</div>}
                    </td>
                    <td className="px-3 py-3">
                      <StatusBadge profile={p} onShowDetail={setDetailProfile} />
                      {p.account_status === 'abnormal' && p.account_status_detail && (
                        <div className="text-[11px] text-rose-400 mt-1 max-w-[180px] truncate">
                          {p.account_status_detail}
                        </div>
                      )}
                    </td>
                    <td className="px-3 py-3 text-center">
                      <span className="px-2 py-0.5 rounded bg-indigo-500/15 text-indigo-400 font-semibold text-xs">
                        {p.creator_count || 0}
                      </span>
                    </td>
                    <td className="px-3 py-3 text-xs">
                      <div className="font-mono">
                        存量 {p.daily_usage?.published_backlog || 0}/{p.daily_backlog_quota} · 总计{' '}
                        {p.daily_usage?.published_total || 0}/{p.daily_total_limit}
                      </div>
                      <div className="text-[11px] text-slate-400">
                        {p.publish_window_start}-{p.publish_window_end} · 间隔 {p.min_interval_minutes}m
                      </div>
                    </td>
                    <td className="px-3 py-3 text-center">
                      <span
                        className={`text-xs px-2 py-0.5 rounded ${
                          effectiveDedup
                            ? 'bg-violet-500/15 text-violet-400'
                            : 'bg-slate-500/15 text-slate-400'
                        }`}
                      >
                        {effectiveDedup ? '已开启' : '关闭'}
                      </span>
                    </td>
                    <td className="px-3 py-3 text-center">
                      <input
                        type="checkbox"
                        checked={p.enabled}
                        onChange={() => handleToggleEnabled(p)}
                        className="h-4 w-4 accent-indigo-600 cursor-pointer"
                      />
                    </td>
                    <td className="px-3 py-3 text-right">
                      <div className="inline-flex items-center gap-1">
                        <button
                          onClick={() => handleSingleCheck(p)}
                          disabled={checkingId === p.id}
                          className="p-1.5 rounded hover:bg-slate-200 dark:hover:bg-slate-700 text-emerald-500"
                          title="检测账号状态"
                        >
                          <ShieldCheck className={`w-4 h-4 ${checkingId === p.id ? 'animate-spin' : ''}`} />
                        </button>
                        <button
                          onClick={() => handleOpenBrowser(p)}
                          className="p-1.5 rounded hover:bg-slate-200 dark:hover:bg-slate-700 text-sky-500"
                          title="在比特浏览器中打开"
                        >
                          <ExternalLink className="w-4 h-4" />
                        </button>
                        <button
                          onClick={() => onOpenBacklog(p.browser_id)}
                          className="p-1.5 rounded hover:bg-slate-200 dark:hover:bg-slate-700 text-amber-500"
                          title="查看该账号历史存量视频"
                        >
                          <Film className="w-4 h-4" />
                        </button>
                        <button
                          onClick={() => openEditModal(p)}
                          className="p-1.5 rounded hover:bg-slate-200 dark:hover:bg-slate-700 text-indigo-400"
                          title="编辑配置"
                        >
                          <Edit3 className="w-4 h-4" />
                        </button>
                        <button
                          onClick={() => handleDelete(p)}
                          className="p-1.5 rounded hover:bg-slate-200 dark:hover:bg-slate-700 text-rose-500"
                          title="删除"
                        >
                          <Trash2 className="w-4 h-4" />
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {/* Right-Click Context Menu */}
      {ctxMenu && (
        <div
          style={{ top: ctxMenu.y, left: ctxMenu.x }}
          className="fixed z-50 w-48 card py-1.5 shadow-xl text-sm"
        >
          <button
            onClick={() => {
              openEditModal(ctxMenu.profile);
              setCtxMenu(null);
            }}
            className="w-full px-3.5 py-2 text-left hover:bg-slate-100 dark:hover:bg-slate-800 flex items-center gap-2"
          >
            <Edit3 className="w-4 h-4" /> 编辑窗口配置
          </button>
          <button
            onClick={() => {
              handleSingleCheck(ctxMenu.profile);
              setCtxMenu(null);
            }}
            className="w-full px-3.5 py-2 text-left hover:bg-slate-100 dark:hover:bg-slate-800 flex items-center gap-2 text-emerald-500"
          >
            <ShieldCheck className="w-4 h-4" /> 检测账号状态
          </button>
          <button
            onClick={() => {
              handleOpenBrowser(ctxMenu.profile);
              setCtxMenu(null);
            }}
            className="w-full px-3.5 py-2 text-left hover:bg-slate-100 dark:hover:bg-slate-800 flex items-center gap-2 text-sky-500"
          >
            <ExternalLink className="w-4 h-4" /> 在比特浏览器中打开
          </button>
          <button
            onClick={() => {
              onOpenBacklog(ctxMenu.profile.browser_id);
              setCtxMenu(null);
            }}
            className="w-full px-3.5 py-2 text-left hover:bg-slate-100 dark:hover:bg-slate-800 flex items-center gap-2 text-amber-500"
          >
            <Film className="w-4 h-4" /> 查看历史视频
          </button>
          <div className="my-1 border-t border-slate-200 dark:border-slate-800" />
          <button
            onClick={() => {
              handleDelete(ctxMenu.profile);
              setCtxMenu(null);
            }}
            className="w-full px-3.5 py-2 text-left hover:bg-rose-500/10 text-rose-500 flex items-center gap-2"
          >
            <Trash2 className="w-4 h-4" /> 删除配置
          </button>
        </div>
      )}

      {/* Account Status Detail Modal */}
      {detailProfile && (
        <div className="fixed inset-0 z-50 bg-black/60 flex items-center justify-center p-4">
          <div className="card max-w-md w-full p-5 space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="font-semibold">账号状态详情</h3>
              <button onClick={() => setDetailProfile(null)} className="text-slate-400 hover:text-white">
                <X className="w-5 h-5" />
              </button>
            </div>
            <div className="text-sm space-y-2">
              <div>
                <span className="text-slate-400">窗口名称：</span>
                {detailProfile.name} ({detailProfile.browser_id})
              </div>
              <div>
                <span className="text-slate-400">检测状态：</span>
                <span className="font-semibold">{detailProfile.account_status}</span>
              </div>
              {detailProfile.account_channel_name && (
                <div>
                  <span className="text-slate-400">YouTube 频道：</span>
                  {detailProfile.account_channel_name}
                </div>
              )}
              <div>
                <span className="text-slate-400">原因/摘要：</span>
                <p className="mt-1 p-2.5 rounded bg-slate-100 dark:bg-slate-950 text-xs">
                  {detailProfile.account_status_detail || '暂无详细说明'}
                </p>
              </div>
              <div className="text-xs text-slate-400">
                上次检测时间：{detailProfile.account_checked_at || '从未检测'}
              </div>
            </div>
            <div className="flex justify-end gap-2 pt-2">
              <button
                onClick={() => {
                  handleOpenBrowser(detailProfile);
                  setDetailProfile(null);
                }}
                className="btn-primary"
              >
                <ExternalLink className="w-4 h-4" /> 在比特浏览器中打开处理
              </button>
              <button onClick={() => setDetailProfile(null)} className="btn-secondary">
                关闭
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Profile Edit Modal */}
      {editing && (
        <div className="fixed inset-0 z-50 bg-black/65 flex items-center justify-center p-4 overflow-y-auto">
          <form
            onSubmit={handleSave}
            className="card max-w-3xl w-full max-h-[90vh] flex flex-col overflow-hidden"
          >
            <div className="px-5 py-3.5 border-b border-slate-200 dark:border-slate-800 flex items-center justify-between">
              <h3 className="font-semibold text-base">
                {editing.id ? `编辑窗口配置 · ${editing.name || editing.browser_id}` : '新增窗口配置'}
              </h3>
              <button type="button" onClick={() => setEditing(null)} className="text-slate-400 hover:text-white">
                <X className="w-5 h-5" />
              </button>
            </div>

            <div className="p-5 overflow-y-auto space-y-5 text-sm">
              {/* Basic Info */}
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                <div>
                  <label className="text-xs text-slate-500">比特浏览器窗口 ID *</label>
                  <input
                    required
                    value={editing.browser_id}
                    onChange={(e) => setEditing({ ...editing, browser_id: e.target.value })}
                    className="input-field mt-1"
                    placeholder="如 b8e4a123..."
                  />
                </div>
                <div>
                  <label className="text-xs text-slate-500">窗口名称</label>
                  <input
                    value={editing.name}
                    onChange={(e) => setEditing({ ...editing, name: e.target.value })}
                    className="input-field mt-1"
                    placeholder="如 YT矩阵-美区01"
                  />
                </div>
                <div>
                  <label className="text-xs text-slate-500">分组</label>
                  <input
                    value={editing.group_name}
                    onChange={(e) => setEditing({ ...editing, group_name: e.target.value })}
                    className="input-field mt-1"
                  />
                </div>
                <div>
                  <label className="text-xs text-slate-500">备注</label>
                  <input
                    value={editing.remark}
                    onChange={(e) => setEditing({ ...editing, remark: e.target.value })}
                    className="input-field mt-1"
                  />
                </div>
              </div>

              {/* TikTok Creators */}
              <div>
                <label className="text-xs text-slate-500 block mb-1">
                  绑定的 TikTok 博主（每行一个 secUid，可选用 `secUid | username` 格式）
                </label>
                <textarea
                  rows={4}
                  value={editing.creators_text}
                  onChange={(e) => setEditing({ ...editing, creators_text: e.target.value })}
                  placeholder="MS4wLjABAAAA... | gossip.hot94"
                  className="input-field font-mono text-xs"
                />
              </div>

              {/* Quota & Window */}
              <div className="space-y-2">
                <h4 className="font-semibold text-xs uppercase tracking-wider text-slate-400">
                  存量定量搬运配额与时间窗
                </h4>
                <div className="grid grid-cols-2 md:grid-cols-3 gap-3">
                  <div>
                    <label className="text-xs text-slate-500">历史存量每日条数 (N)</label>
                    <input
                      type="number"
                      min="0"
                      value={editing.daily_backlog_quota}
                      onChange={(e) => setEditing({ ...editing, daily_backlog_quota: e.target.value })}
                      className="input-field mt-1"
                    />
                  </div>
                  <div>
                    <label className="text-xs text-slate-500">单日总发布上限</label>
                    <input
                      type="number"
                      min="1"
                      value={editing.daily_total_limit}
                      onChange={(e) => setEditing({ ...editing, daily_total_limit: e.target.value })}
                      className="input-field mt-1"
                    />
                  </div>
                  <div>
                    <label className="text-xs text-slate-500">存量抽取排序</label>
                    <select
                      value={editing.backlog_sort_order}
                      onChange={(e) => setEditing({ ...editing, backlog_sort_order: e.target.value })}
                      className="input-field mt-1"
                    >
                      <option value="newest_first">从新到旧</option>
                      <option value="oldest_first">从旧到新</option>
                      <option value="most_played">按播放量高到低</option>
                    </select>
                  </div>
                  <div>
                    <label className="text-xs text-slate-500">允许发布开始时间</label>
                    <input
                      type="time"
                      value={editing.publish_window_start}
                      onChange={(e) => setEditing({ ...editing, publish_window_start: e.target.value })}
                      className="input-field mt-1"
                    />
                  </div>
                  <div>
                    <label className="text-xs text-slate-500">允许发布结束时间</label>
                    <input
                      type="time"
                      value={editing.publish_window_end}
                      onChange={(e) => setEditing({ ...editing, publish_window_end: e.target.value })}
                      className="input-field mt-1"
                    />
                  </div>
                  <div>
                    <label className="text-xs text-slate-500">最小间隔(分钟) ± 抖动</label>
                    <div className="flex gap-1.5 mt-1">
                      <input
                        type="number"
                        min="0"
                        value={editing.min_interval_minutes}
                        onChange={(e) => setEditing({ ...editing, min_interval_minutes: e.target.value })}
                        className="input-field"
                      />
                      <input
                        type="number"
                        min="0"
                        value={editing.interval_jitter_minutes}
                        onChange={(e) => setEditing({ ...editing, interval_jitter_minutes: e.target.value })}
                        className="input-field w-20"
                      />
                    </div>
                  </div>
                </div>
              </div>

              {/* Dedup Override */}
              <div className="space-y-2.5">
                <div className="flex items-center justify-between">
                  <h4 className="font-semibold text-xs uppercase tracking-wider text-slate-400">
                    视频二创去重策略
                  </h4>
                  <select
                    value={editing.dedup_mode}
                    onChange={(e) => setEditing({ ...editing, dedup_mode: e.target.value })}
                    className="input-field w-56 py-1 text-xs"
                  >
                    <option value="inherit">
                      跟随全局设置（当前全局：{settings?.dedup_enabled ? '开启' : '关闭'}）
                    </option>
                    <option value="off">强制关闭（原片直传）</option>
                    <option value="on">本窗口独立开启去重</option>
                  </select>
                </div>
                {editing.dedup_mode === 'on' && (
                  <DedupForm
                    value={editing.dedup_options}
                    onChange={(next) => setEditing({ ...editing, dedup_options: next })}
                  />
                )}
              </div>

              {/* YouTube Publish Overrides */}
              <div className="space-y-2.5">
                <h4 className="font-semibold text-xs uppercase tracking-wider text-slate-400">
                  YouTube Shorts 发布参数（本窗口覆盖）
                </h4>
                <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                  <div>
                    <label className="text-xs text-slate-500">可见性</label>
                    <select
                      value={editing.publish_options.visibility}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: { ...editing.publish_options, visibility: e.target.value },
                        })
                      }
                      className="input-field mt-1"
                    >
                      <option value="public">直接公开 (Public)</option>
                      <option value="unlisted">不公开列出 (Unlisted)</option>
                      <option value="private">私享 (Private)</option>
                      <option value="schedule">定时发布 (Schedule)</option>
                    </select>
                  </div>
                  <div>
                    <label className="text-xs text-slate-500">标题前缀</label>
                    <input
                      value={editing.publish_options.title_prefix || ''}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: { ...editing.publish_options, title_prefix: e.target.value },
                        })
                      }
                      className="input-field mt-1"
                    />
                  </div>
                  <div>
                    <label className="text-xs text-slate-500">标题后缀</label>
                    <input
                      value={editing.publish_options.title_suffix || ''}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: { ...editing.publish_options, title_suffix: e.target.value },
                        })
                      }
                      className="input-field mt-1"
                    />
                  </div>
                </div>
                <div className="flex flex-wrap gap-4 text-xs pt-1">
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={editing.publish_options.not_made_for_kids}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: { ...editing.publish_options, not_made_for_kids: e.target.checked },
                        })
                      }
                      className="accent-indigo-600"
                    />
                    非面向儿童 (默认勾选)
                  </label>
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={editing.publish_options.strip_mentions}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: { ...editing.publish_options, strip_mentions: e.target.checked },
                        })
                      }
                      className="accent-indigo-600"
                    />
                    自动移除 @提及
                  </label>
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={editing.publish_options.append_shorts_tag}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: { ...editing.publish_options, append_shorts_tag: e.target.checked },
                        })
                      }
                      className="accent-indigo-600"
                    />
                    自动追加 #Shorts
                  </label>
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={editing.publish_options.altered_content}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: { ...editing.publish_options, altered_content: e.target.checked },
                        })
                      }
                      className="accent-indigo-600"
                    />
                    AI 创作声明
                  </label>
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={editing.publish_options.llm_rewrite_enabled}
                      onChange={(e) =>
                        setEditing({
                          ...editing,
                          publish_options: { ...editing.publish_options, llm_rewrite_enabled: e.target.checked },
                        })
                      }
                      className="accent-indigo-600"
                    />
                    启用 AI 改写标题
                  </label>
                </div>
              </div>

              {/* Local folder upload */}
              <div className="p-3 rounded-lg border border-slate-200 dark:border-slate-800 space-y-2">
                <label className="flex items-center gap-2 font-medium text-xs">
                  <input
                    type="checkbox"
                    checked={editing.local_upload_enabled}
                    onChange={(e) => setEditing({ ...editing, local_upload_enabled: e.target.checked })}
                    className="accent-indigo-600"
                  />
                  启用本地视频文件夹自动上传（可选扩展）
                </label>
                {editing.local_upload_enabled && (
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-1">
                    <input
                      value={editing.local_upload_dir}
                      onChange={(e) => setEditing({ ...editing, local_upload_dir: e.target.value })}
                      placeholder="本地视频文件夹路径，如 D:\\videos\\account1"
                      className="input-field text-xs"
                    />
                    <label className="flex items-center gap-2 text-xs">
                      <input
                        type="checkbox"
                        checked={editing.local_delete_after_upload}
                        onChange={(e) =>
                          setEditing({ ...editing, local_delete_after_upload: e.target.checked })
                        }
                        className="accent-indigo-600"
                      />
                      上传成功后自动删除本地文件
                    </label>
                  </div>
                )}
              </div>
            </div>

            <div className="px-5 py-3 border-t border-slate-200 dark:border-slate-800 flex justify-end gap-2">
              <button type="button" onClick={() => setEditing(null)} className="btn-secondary">
                取消
              </button>
              <button type="submit" disabled={busy} className="btn-primary">
                保存配置
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
