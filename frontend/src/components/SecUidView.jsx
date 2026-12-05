import React, { useState } from 'react';
import { CheckCircle2, Copy, Link2, Search, XCircle } from 'lucide-react';
import { api } from '../api';

export default function SecUidView({ profiles, settings, onRefresh, notify }) {
  const [rawInput, setRawInput] = useState('');
  const [proxyOverride, setProxyOverride] = useState('');
  const [concurrency, setConcurrency] = useState(5);
  const [running, setRunning] = useState(false);
  const [results, setResults] = useState([]);
  const [targetProfileId, setTargetProfileId] = useState('');

  const handleFetch = async () => {
    const lines = rawInput
      .split('\n')
      .map((l) => l.trim())
      .filter(Boolean);
    if (lines.length === 0) {
      notify('请输入至少一个 TikTok 用户名或主页链接', 'warn');
      return;
    }
    setRunning(true);
    try {
      const res = await api.batchSecUid({
        inputs: lines,
        proxy_url: proxyOverride.trim() || null,
        concurrency: Number(concurrency),
      });
      setResults(res.items || []);
      notify(`获取完成：成功 ${res.success_count} / 总计 ${res.total}`, 'success');
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setRunning(false);
    }
  };

  const successItems = results.filter((r) => r.status === 'success' && r.sec_uid);

  const handleCopyAll = async () => {
    if (successItems.length === 0) return;
    const text = successItems.map((r) => r.sec_uid).join('\n');
    try {
      await navigator.clipboard.writeText(text);
      notify(`已复制 ${successItems.length} 条 secUid 到剪贴板`, 'success');
    } catch {
      notify('复制失败，请手动选中复制', 'warn');
    }
  };

  const handleBindToProfile = async () => {
    if (!targetProfileId) {
      notify('请选择目标指纹浏览器窗口', 'warn');
      return;
    }
    if (successItems.length === 0) {
      notify('暂无成功获取的 secUid 可绑定', 'warn');
      return;
    }
    try {
      const res = await api.bindSecUid({
        profile_id: Number(targetProfileId),
        creators: successItems.map((r) => ({
          sec_uid: r.sec_uid,
          username: r.username,
          display_name: r.display_name || '',
          avatar_url: r.avatar_url || '',
          video_count: r.video_count || 0,
        })),
      });
      notify(`绑定成功：新增 ${res.result.added} 个博主，更新 ${res.result.updated} 个`, 'success');
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  return (
    <div className="space-y-4">
      <div className="card p-4 space-y-3">
        <div>
          <h2 className="font-semibold text-base">TikTok secUid 批量获取工具</h2>
          <p className="text-xs text-slate-500 mt-0.5">
            支持批量粘贴纯用户名（gossip.hot94）、带 @ 用户名（@gossip.hot94）或完整主页 URL（https://www.tiktok.com/@gossip.hot94）
          </p>
        </div>

        <textarea
          rows={6}
          value={rawInput}
          onChange={(e) => setRawInput(e.target.value)}
          placeholder={'每行输入一个 TikTok 账号，例如：\ngossip.hot94\n@khaby.lame\nhttps://www.tiktok.com/@mrbeast'}
          className="input-field font-mono text-xs"
        />

        <div className="flex flex-wrap items-center gap-3">
          <div className="flex-1 min-w-[240px]">
            <label className="text-xs text-slate-500">临时代理覆盖（留空则继承全局代理：{settings?.proxy_url || '直连'}）</label>
            <input
              value={proxyOverride}
              onChange={(e) => setProxyOverride(e.target.value)}
              placeholder="例如 http://127.0.0.1:7897 或 socks5://127.0.0.1:10808"
              className="input-field mt-1 text-xs"
            />
          </div>
          <div className="w-36">
            <label className="text-xs text-slate-500">并发线程数 (1-20)</label>
            <input
              type="number"
              min="1"
              max="20"
              value={concurrency}
              onChange={(e) => setConcurrency(e.target.value)}
              className="input-field mt-1 text-xs"
            />
          </div>
          <div className="pt-5">
            <button onClick={handleFetch} disabled={running} className="btn-primary">
              <Search className={`w-4 h-4 ${running ? 'animate-spin' : ''}`} />
              {running ? '批量获取中...' : '开始批量获取'}
            </button>
          </div>
        </div>
      </div>

      {/* Results & Quick Bind Bar */}
      <div className="card overflow-hidden">
        <div className="p-3.5 border-b border-slate-200 dark:border-slate-800 flex flex-wrap items-center justify-between gap-2">
          <div className="text-sm font-semibold">
            获取结果（成功 {successItems.length} / {results.length}）
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              onClick={handleCopyAll}
              disabled={successItems.length === 0}
              className="btn-secondary text-xs py-1.5"
            >
              <Copy className="w-3.5 h-3.5" />
              一键复制全部 secUid
            </button>

            <select
              value={targetProfileId}
              onChange={(e) => setTargetProfileId(e.target.value)}
              className="input-field w-52 py-1.5 text-xs"
            >
              <option value="">选择目标指纹浏览器窗口...</option>
              {profiles.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name || p.browser_id}
                </option>
              ))}
            </select>
            <button
              onClick={handleBindToProfile}
              disabled={!targetProfileId || successItems.length === 0}
              className="btn-success text-xs py-1.5"
            >
              <Link2 className="w-3.5 h-3.5" />
              一键绑定到指定窗口
            </button>
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-50 dark:bg-slate-800/60 text-slate-500 uppercase">
              <tr>
                <th className="px-3 py-2.5">输入内容</th>
                <th className="px-3 py-2.5">标准化用户名</th>
                <th className="px-3 py-2.5">状态</th>
                <th className="px-3 py-2.5 text-center">作品数</th>
                <th className="px-3 py-2.5">secUid</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
              {results.length === 0 ? (
                <tr>
                  <td colSpan={5} className="px-4 py-10 text-center text-slate-400">
                    粘贴 TikTok 账号后点击「开始批量获取」查看结果
                  </td>
                </tr>
              ) : (
                results.map((r, i) => (
                  <tr key={i} className="hover:bg-slate-50 dark:hover:bg-slate-800/40">
                    <td className="px-3 py-2.5 font-mono text-slate-400">{r.raw_input}</td>
                    <td className="px-3 py-2.5 font-medium">@{r.username || '-'}</td>
                    <td className="px-3 py-2.5">
                      {r.status === 'success' ? (
                        <span className="inline-flex items-center gap-1 text-emerald-500 font-medium">
                          <CheckCircle2 className="w-3.5 h-3.5" /> 成功
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1 text-rose-500">
                          <XCircle className="w-3.5 h-3.5" /> {r.error || '失败'}
                        </span>
                      )}
                    </td>
                    <td className="px-3 py-2.5 text-center font-mono">{r.video_count || 0}</td>
                    <td className="px-3 py-2.5 font-mono break-all max-w-md">{r.sec_uid || '-'}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
