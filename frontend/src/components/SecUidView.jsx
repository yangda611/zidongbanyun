import React, { useEffect, useState } from 'react';
import { ArrowRight, CheckCircle2, Copy, Link2, Plus, Radar, XCircle } from 'lucide-react';
import { api } from '../api';
import { InfoTip } from './Tooltip';

export default function SecUidView({ profiles, settings, onRefresh, onNavigate, notify }) {
  const [rawInput, setRawInput] = useState('');
  const [proxyOverride, setProxyOverride] = useState('');
  const [concurrency, setConcurrency] = useState(5);
  const [running, setRunning] = useState(false);
  const [binding, setBinding] = useState(false);
  const [results, setResults] = useState([]);
  const [targetProfileId, setTargetProfileId] = useState('');
  const [lastBoundInfo, setLastBoundInfo] = useState(null);

  useEffect(() => {
    if (profiles.length === 0) {
      setTargetProfileId('');
      return;
    }
    const stillExists = profiles.some((p) => String(p.id) === String(targetProfileId));
    if (!targetProfileId || !stillExists) {
      setTargetProfileId(String(profiles[0].id));
    }
  }, [profiles, targetProfileId]);

  const handleFetch = async () => {
    const lines = rawInput
      .split('\n')
      .map((l) => l.trim())
      .filter(Boolean);
    if (lines.length === 0) {
      notify('请输入至少一个 TikTok 用户名或主页链接', 'warn');
      return;
    }
    const parsedConc = Math.round(Number(concurrency));
    const safeConc = Number.isFinite(parsedConc) && parsedConc >= 1 ? Math.min(20, parsedConc) : 5;
    if (safeConc !== Number(concurrency)) {
      setConcurrency(safeConc);
    }
    setRunning(true);
    setLastBoundInfo(null);
    try {
      const res = await api.batchSecUid({
        inputs: lines,
        proxy_url: proxyOverride.trim() || null,
        concurrency: safeConc,
      });
      setResults(res.items || []);
      notify(
        res.success_count > 0
          ? `解析完成：成功 ${res.success_count} / ${res.total}，点击「一键绑定」即可绑定至窗口`
          : `解析完成：成功 0 / ${res.total}，请查看下方失败原因`,
        res.success_count > 0 ? 'success' : 'warn'
      );
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setRunning(false);
    }
  };

  const successItems = results.filter((r) => r.status === 'success' && r.sec_uid);

  const handleCopyText = async (text, label) => {
    try {
      await navigator.clipboard.writeText(text);
      notify(label, 'success');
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
    setBinding(true);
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
      const prof = profiles.find((p) => String(p.id) === String(targetProfileId));
      setLastBoundInfo({
        profileName: prof?.name || prof?.browser_id || `窗口 #${targetProfileId}`,
        added: res.result.added,
        updated: res.result.updated,
      });
      notify(`绑定成功：新增 ${res.result.added} 个博主，更新 ${res.result.updated} 个`, 'success');
      await onRefresh();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setBinding(false);
    }
  };

  return (
    <div className="space-y-5">
      {/* Page Header */}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-[28px] font-bold tracking-tight leading-tight">TikTok获取助手</h1>
          <p className="text-[13px] text-[var(--muted)] mt-1">TikTok 账号解析与窗口绑定</p>
        </div>
        {profiles.length === 0 && onNavigate && (
          <button
            type="button"
            onClick={() => onNavigate('profiles')}
            className="btn-secondary btn-compact"
          >
            先去同步窗口
          </button>
        )}
      </div>

      {/* Batch Input Panel */}
      <section className="panel">
        <div className="panel-head">
          <h2 className="text-[15px] font-semibold">批量输入</h2>
          <button
            type="button"
            onClick={() =>
              setRawInput('@ridhztempesto\nhttps://www.tiktok.com/@mrbeast\nkhaby.lame')
            }
            className="btn-ghost btn-compact"
          >
            <Plus className="w-3.5 h-3.5" />
            填入示例
          </button>
        </div>
        <div className="panel-body space-y-4">
          <div className="space-y-1.5">
            <div className="flex items-center gap-1.5 text-[12px] font-semibold">
              <label htmlFor="secuid-input">用户名或 TikTok 主页链接</label>
              <InfoTip content="每行输入一条，支持纯用户名、@用户名或完整主页链接；保持比特浏览器运行时会自动借用访客会话完成解析" />
            </div>
            <textarea
              id="secuid-input"
              rows={5}
              value={rawInput}
              onChange={(e) => setRawInput(e.target.value)}
              placeholder={'每行一条，例如：\n@ridhztempesto\nhttps://www.tiktok.com/@mrbeast'}
              className="input-field t2y-mono text-[12.5px] leading-relaxed"
            />
          </div>

          <div className="flex flex-wrap items-end gap-3">
            <div className="flex-1 min-w-[220px] space-y-1">
              <div className="flex items-center gap-1.5 text-[12px] font-semibold text-[var(--muted)]">
                <label htmlFor="secuid-proxy" className="text-[var(--text)]">
                  临时代理
                </label>
                <InfoTip
                  content={`仅本次查询生效，留空则沿用全局代理（当前：${settings?.proxy_url || '直连'}）`}
                />
              </div>
              <input
                id="secuid-proxy"
                value={proxyOverride}
                onChange={(e) => setProxyOverride(e.target.value)}
                placeholder="socks5://127.0.0.1:10808（留空使用全局设置）"
                className="input-field t2y-mono text-[12.5px]"
              />
            </div>

            <div className="w-28 space-y-1">
              <div className="flex items-center gap-1.5 text-[12px] font-semibold text-[var(--muted)]">
                <label htmlFor="secuid-conc" className="text-[var(--text)]">
                  并发数
                </label>
                <InfoTip content="同时发起解析的线程数，允许 1–20" />
              </div>
              <input
                id="secuid-conc"
                type="number"
                min="1"
                max="20"
                value={concurrency}
                onChange={(e) => setConcurrency(e.target.value)}
                className="input-field t2y-mono"
              />
            </div>

            <button
              type="button"
              onClick={handleFetch}
              disabled={running}
              className="btn-primary"
            >
              <Radar className={`w-4 h-4 ${running ? 'animate-spin' : ''}`} />
              {running ? '正在解析…' : '开始批量获取'}
            </button>
          </div>
        </div>
      </section>

      {/* Results & Quick Bind Panel */}
      <section className="panel overflow-hidden">
        <div className="panel-head flex-wrap gap-3">
          <div className="flex items-center gap-2 shrink-0">
            <h2 className="text-[15px] font-semibold">获取结果</h2>
            {results.length > 0 && (
              <span className="chip t2y-mono">
                成功 {successItems.length} / {results.length}
              </span>
            )}
          </div>

          <div className="flex items-center gap-2 flex-nowrap">
            <select
              value={targetProfileId}
              onChange={(e) => setTargetProfileId(e.target.value)}
              className="input-field w-44"
            >
              <option value="">选择目标窗口…</option>
              {profiles.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name || p.browser_id}
                </option>
              ))}
            </select>

            <button
              type="button"
              onClick={() =>
                handleCopyText(
                  successItems.map((r) => r.sec_uid).join('\n'),
                  `已复制 ${successItems.length} 条 secUid`
                )
              }
              disabled={successItems.length === 0}
              className="btn-secondary shrink-0 whitespace-nowrap"
            >
              <Copy className="w-3.5 h-3.5" />
              复制全部
            </button>

            <button
              type="button"
              onClick={handleBindToProfile}
              disabled={!targetProfileId || successItems.length === 0 || binding}
              className="btn-primary shrink-0 whitespace-nowrap"
            >
              <Link2 className="w-3.5 h-3.5" />
              {binding ? '绑定中…' : '一键绑定'}
            </button>
          </div>
        </div>

        {lastBoundInfo && (
          <div className="px-5 py-2.5 bg-[var(--green-bg)] border-b border-[var(--line)] flex flex-wrap items-center justify-between gap-2 text-[12.5px]">
            <span className="text-[var(--green)] font-medium flex items-center gap-1.5">
              <CheckCircle2 className="w-4 h-4 shrink-0" />
              已绑定到「{lastBoundInfo.profileName}」（新增 {lastBoundInfo.added} / 更新 {lastBoundInfo.updated}）
            </span>
            {onNavigate && (
              <button
                type="button"
                onClick={() => onNavigate('backlog')}
                className="btn-secondary btn-compact"
              >
                前往历史存量库拉取视频
                <ArrowRight className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        )}

        <div className="overflow-x-auto">
          {results.length === 0 ? (
            <div className="py-12 text-center text-[13px] text-[var(--muted)]">
              {running ? '正在解析账号并汇总结果…' : '暂无结果，点击「开始批量获取」后将展示在这里'}
            </div>
          ) : (
            <table className="t2y-table">
              <thead>
                <tr>
                  <th>标准化用户名</th>
                  <th>状态</th>
                  <th>作品数</th>
                  <th>secUid</th>
                </tr>
              </thead>
              <tbody>
                {results.map((r, i) => (
                  <tr key={i}>
                    <td>
                      <div className="font-semibold">
                        {r.username ? `@${r.username}` : r.raw_input}
                      </div>
                      {r.display_name && (
                        <div className="text-[11px] text-[var(--muted)]">{r.display_name}</div>
                      )}
                    </td>
                    <td>
                      {r.status === 'success' ? (
                        <span className="chip chip-green">
                          <CheckCircle2 className="w-3 h-3" />
                          成功
                        </span>
                      ) : (
                        <span className="inline-flex items-center gap-1 text-[var(--red)] text-[12px]">
                          <XCircle className="w-3.5 h-3.5 shrink-0" />
                          {r.error || '失败'}
                        </span>
                      )}
                    </td>
                    <td className="t2y-mono">{r.video_count || 0}</td>
                    <td>
                      {r.sec_uid ? (
                        <button
                          type="button"
                          onClick={() => handleCopyText(r.sec_uid, '已复制该条 secUid')}
                          className="t2y-mono text-[11.5px] text-left break-all max-w-md px-1.5 py-0.5 rounded hover:bg-[var(--hover)] transition-colors"
                        >
                          {r.sec_uid}
                        </button>
                      ) : (
                        <span className="text-[var(--subtle)]">—</span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </section>
    </div>
  );
}
