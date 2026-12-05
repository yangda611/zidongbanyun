import React, { useEffect, useState } from 'react';
import { CheckCircle2, Cpu, PlugZap, Save, Trash2, Wifi } from 'lucide-react';
import { api } from '../api';
import DedupForm, { DEFAULT_DEDUP_OPTS } from './DedupForm';

export default function SettingsView({ settings, onSaved, notify }) {
  const [form, setForm] = useState(null);
  const [ffmpegInfo, setFfmpegInfo] = useState(null);
  const [saving, setSaving] = useState(false);
  const [testingBit, setTestingBit] = useState(false);
  const [testingProxy, setTestingProxy] = useState(false);

  useEffect(() => {
    if (settings) {
      setForm(JSON.parse(JSON.stringify(settings)));
    }
  }, [settings]);

  const loadFfmpeg = async () => {
    try {
      const info = await api.getFfmpegStatus();
      setFfmpegInfo(info);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    loadFfmpeg();
  }, []);

  if (!form) return null;

  const pub = form.publish_options || {};
  const llm = form.llm || {};

  const updatePub = (patch) => setForm({ ...form, publish_options: { ...pub, ...patch } });
  const updateLlm = (patch) => setForm({ ...form, llm: { ...llm, ...patch } });

  const handleSave = async () => {
    setSaving(true);
    try {
      const res = await api.updateSettings(form);
      onSaved(res.settings);
      notify('全部系统设置已保存生效', 'success');
      await loadFfmpeg();
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setSaving(false);
    }
  };

  const handleTestBit = async () => {
    setTestingBit(true);
    try {
      const res = await api.testBitBrowser(form.bitbrowser_host, form.bitbrowser_port);
      notify(
        res.ok ? `比特浏览器连接成功！共检测到 ${res.total_profiles} 个窗口` : res.message,
        res.ok ? 'success' : 'error'
      );
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setTestingBit(false);
    }
  };

  const handleTestProxy = async () => {
    setTestingProxy(true);
    try {
      const res = await api.testProxy(form.proxy_url);
      notify(res.message, res.ok ? 'success' : 'warn');
    } catch (err) {
      notify(err.message, 'error');
    } finally {
      setTestingProxy(false);
    }
  };

  const handleCleanup = async () => {
    try {
      const res = await api.cleanupCache();
      notify(`缓存清理完成：删除 ${res.removed_files} 个文件，释放 ${res.freed_mb} MB`, 'success');
    } catch (err) {
      notify(err.message, 'error');
    }
  };

  return (
    <div className="space-y-5 pb-8">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-base font-semibold">系统全局设置</h2>
          <p className="text-xs text-slate-500">
            所有数据自动保存在运行目录 data/ 下，绿色便携、无授权锁
          </p>
        </div>
        <button onClick={handleSave} disabled={saving} className="btn-primary">
          <Save className="w-4 h-4" />
          {saving ? '保存中...' : '保存全部设置'}
        </button>
      </div>

      {/* 1. BitBrowser & Network Proxy */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="card p-4 space-y-3">
          <h3 className="font-semibold text-sm">比特浏览器本地 API</h3>
          <div className="grid grid-cols-3 gap-2.5">
            <div className="col-span-2">
              <label className="text-xs text-slate-500">API 主机地址</label>
              <input
                value={form.bitbrowser_host}
                onChange={(e) => setForm({ ...form, bitbrowser_host: e.target.value })}
                className="input-field mt-1 text-xs"
              />
            </div>
            <div>
              <label className="text-xs text-slate-500">端口 (默认 54345)</label>
              <input
                type="number"
                value={form.bitbrowser_port}
                onChange={(e) => setForm({ ...form, bitbrowser_port: Number(e.target.value) })}
                className="input-field mt-1 text-xs"
              />
            </div>
          </div>
          <button onClick={handleTestBit} disabled={testingBit} className="btn-secondary text-xs">
            <PlugZap className="w-3.5 h-3.5 text-emerald-500" />
            {testingBit ? '测试中...' : '测试比特浏览器连接'}
          </button>
        </div>

        <div className="card p-4 space-y-3">
          <h3 className="font-semibold text-sm">全局网络代理与 TikTok 采集配置</h3>
          <div className="flex gap-2">
            <input
              value={form.proxy_url}
              onChange={(e) => setForm({ ...form, proxy_url: e.target.value })}
              placeholder="HTTP/SOCKS5 代理，如 http://127.0.0.1:7897"
              className="input-field text-xs flex-1"
            />
            <button onClick={handleTestProxy} disabled={testingProxy} className="btn-secondary text-xs shrink-0">
              <Wifi className="w-3.5 h-3.5 text-sky-500" />
              {testingProxy ? '测试中...' : '测试连通性'}
            </button>
          </div>
          <div>
            <label className="text-xs text-slate-500">可选 TikTok Cookie（风控加严时填写，留空即可）</label>
            <input
              value={form.tiktok_cookie}
              onChange={(e) => setForm({ ...form, tiktok_cookie: e.target.value })}
              placeholder="msToken=...; ttwid=..."
              className="input-field mt-1 text-xs font-mono"
            />
          </div>
          <div className="flex flex-wrap items-center gap-4 text-xs">
            <div className="flex items-center gap-2">
              <span className="text-slate-500">Shorts 时长上限(秒):</span>
              <input
                type="number"
                value={form.shorts_max_duration}
                onChange={(e) => setForm({ ...form, shorts_max_duration: Number(e.target.value) })}
                className="input-field w-20 py-1 text-xs"
              />
            </div>
            <label className="flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={form.shorts_vertical_only}
                onChange={(e) => setForm({ ...form, shorts_vertical_only: e.target.checked })}
                className="accent-indigo-600"
              />
              仅抓取竖屏 / 方形视频
            </label>
          </div>
        </div>
      </div>

      {/* 2. Global Dedup Engine (Default OFF) */}
      <div className="card p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="font-semibold text-sm">全局默认视频二创去重引擎（6 阶段 FFmpeg）</h3>
            <p className="text-xs text-slate-500">
              默认关闭（直接上传无水印原片）；开启后执行画中画、抽帧音画同步、叠化转场、锐化、清除元数据等处理
            </p>
          </div>
          <label className="inline-flex items-center gap-2 cursor-pointer px-3 py-1.5 rounded-lg bg-slate-100 dark:bg-slate-800 text-xs font-medium">
            <input
              type="checkbox"
              checked={Boolean(form.dedup_enabled)}
              onChange={(e) => setForm({ ...form, dedup_enabled: e.target.checked })}
              className="h-4 w-4 accent-indigo-600"
            />
            {form.dedup_enabled ? '全局已开启去重' : '全局关闭（原片直传）'}
          </label>
        </div>

        <DedupForm
          value={form.dedup_options || DEFAULT_DEDUP_OPTS}
          onChange={(next) => setForm({ ...form, dedup_options: next })}
          pipPresets={ffmpegInfo?.pip_presets}
        />
      </div>

      {/* 3. Global YouTube Shorts Publish Defaults + Optional OpenAI Rewriter */}
      <div className="card p-4 space-y-4">
        <h3 className="font-semibold text-sm">全局默认 YouTube Shorts 发布参数</h3>
        <div className="grid grid-cols-1 md:grid-cols-4 gap-3 text-xs">
          <div>
            <label className="text-slate-500">默认可见性</label>
            <select
              value={pub.visibility || 'public'}
              onChange={(e) => updatePub({ visibility: e.target.value })}
              className="input-field mt-1 text-xs"
            >
              <option value="public">直接公开 (Public - 默认)</option>
              <option value="unlisted">不公开列出 (Unlisted)</option>
              <option value="private">私享 (Private)</option>
              <option value="schedule">定时发布 (Schedule)</option>
            </select>
          </div>
          <div>
            <label className="text-slate-500">标题前缀</label>
            <input
              value={pub.title_prefix || ''}
              onChange={(e) => updatePub({ title_prefix: e.target.value })}
              className="input-field mt-1 text-xs"
            />
          </div>
          <div>
            <label className="text-slate-500">标题后缀</label>
            <input
              value={pub.title_suffix || ''}
              onChange={(e) => updatePub({ title_suffix: e.target.value })}
              className="input-field mt-1 text-xs"
            />
          </div>
          <div>
            <label className="text-slate-500">固定标签（逗号分隔）</label>
            <input
              value={(pub.tags || []).join(',')}
              onChange={(e) =>
                updatePub({
                  tags: e.target.value
                    .split(',')
                    .map((s) => s.trim())
                    .filter(Boolean),
                })
              }
              placeholder="shorts,viral,tiktok"
              className="input-field mt-1 text-xs"
            />
          </div>
        </div>

        <div>
          <label className="text-xs text-slate-500">
            描述模板（支持变量 {'{origin_title}'}, {'{author}'}, {'{hashtags}'}）
          </label>
          <textarea
            rows={2}
            value={pub.description_template || '{origin_title}'}
            onChange={(e) => updatePub({ description_template: e.target.value })}
            className="input-field mt-1 text-xs"
          />
        </div>

        <div className="flex flex-wrap gap-5 text-xs">
          <label className="flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={pub.not_made_for_kids !== false}
              onChange={(e) => updatePub({ not_made_for_kids: e.target.checked })}
              className="accent-indigo-600"
            />
            默认勾选「非面向儿童」
          </label>
          <label className="flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={Boolean(pub.strip_mentions)}
              onChange={(e) => updatePub({ strip_mentions: e.target.checked })}
              className="accent-indigo-600"
            />
            自动移除原 @提及
          </label>
          <label className="flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={Boolean(pub.append_shorts_tag)}
              onChange={(e) => updatePub({ append_shorts_tag: e.target.checked })}
              className="accent-indigo-600"
            />
            自动追加 #Shorts
          </label>
          <label className="flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={Boolean(pub.altered_content)}
              onChange={(e) => updatePub({ altered_content: e.target.checked })}
              className="accent-indigo-600"
            />
            勾选 AI 创作 / 经过修改内容声明
          </label>
          <label className="flex items-center gap-1.5">
            <input
              type="checkbox"
              checked={pub.auto_close_window !== false}
              onChange={(e) => updatePub({ auto_close_window: e.target.checked })}
              className="accent-indigo-600"
            />
            上传完成后自动关闭比特浏览器窗口
          </label>
        </div>

        {/* Optional OpenAI Rewriter */}
        <div className="pt-3 border-t border-slate-200 dark:border-slate-800 space-y-3">
          <label className="flex items-center gap-2 text-xs font-semibold">
            <input
              type="checkbox"
              checked={Boolean(llm.enabled)}
              onChange={(e) => updateLlm({ enabled: e.target.checked })}
              className="accent-indigo-600"
            />
            启用可选 OpenAI 兼容大模型改写/翻译标题与描述（默认关闭）
          </label>
          {llm.enabled && (
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-xs">
              <div>
                <label className="text-slate-500">Base URL</label>
                <input
                  value={llm.base_url || ''}
                  onChange={(e) => updateLlm({ base_url: e.target.value })}
                  className="input-field mt-1 text-xs"
                />
              </div>
              <div>
                <label className="text-slate-500">API Key</label>
                <input
                  type="password"
                  value={llm.api_key || ''}
                  onChange={(e) => updateLlm({ api_key: e.target.value })}
                  className="input-field mt-1 text-xs"
                />
              </div>
              <div>
                <label className="text-slate-500">Model</label>
                <input
                  value={llm.model || ''}
                  onChange={(e) => updateLlm({ model: e.target.value })}
                  className="input-field mt-1 text-xs"
                />
              </div>
              <div className="md:col-span-3">
                <label className="text-slate-500">自定义改写 Prompt</label>
                <textarea
                  rows={2}
                  value={llm.prompt || ''}
                  onChange={(e) => updateLlm({ prompt: e.target.value })}
                  className="input-field mt-1 text-xs"
                />
              </div>
            </div>
          )}
        </div>
      </div>

      {/* 4. Concurrency, Polling, FFmpeg & Cache */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="card p-4 space-y-3 text-xs">
          <h3 className="font-semibold text-sm">调度并发与重试策略</h3>
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="text-slate-500">最大并发上传窗口数 (1-10)</label>
              <input
                type="number"
                min="1"
                max="10"
                value={form.max_concurrent_browsers}
                onChange={(e) => setForm({ ...form, max_concurrent_browsers: Number(e.target.value) })}
                className="input-field mt-1 text-xs"
              />
            </div>
            <div>
              <label className="text-slate-500">新视频轮询间隔 (分钟)</label>
              <input
                type="number"
                min="1"
                value={form.poll_interval_minutes}
                onChange={(e) => setForm({ ...form, poll_interval_minutes: Number(e.target.value) })}
                className="input-field mt-1 text-xs"
              />
            </div>
            <div>
              <label className="text-slate-500">失败最大自动重试次数</label>
              <input
                type="number"
                min="0"
                max="10"
                value={form.max_retries}
                onChange={(e) => setForm({ ...form, max_retries: Number(e.target.value) })}
                className="input-field mt-1 text-xs"
              />
            </div>
            <div>
              <label className="text-slate-500">缓存保留天数</label>
              <input
                type="number"
                min="0"
                value={form.cache_retention_days}
                onChange={(e) => setForm({ ...form, cache_retention_days: Number(e.target.value) })}
                className="input-field mt-1 text-xs"
              />
            </div>
          </div>
          <label className="flex items-center gap-2 pt-1">
            <input
              type="checkbox"
              checked={Boolean(form.auto_cleanup_after_upload)}
              onChange={(e) => setForm({ ...form, auto_cleanup_after_upload: e.target.checked })}
              className="accent-indigo-600"
            />
            上传成功后自动清理本地下载与去重临时文件
          </label>
        </div>

        <div className="card p-4 space-y-3 text-xs">
          <h3 className="font-semibold text-sm flex items-center gap-2">
            <Cpu className="w-4 h-4 text-indigo-400" />
            FFmpeg 环境检测与缓存管理
          </h3>
          <div>
            <label className="text-slate-500">自定义 FFmpeg 目录（留空则自动探测系统 PATH 或 tools/ffmpeg/bin）</label>
            <input
              value={form.ffmpeg_path || ''}
              onChange={(e) => setForm({ ...form, ffmpeg_path: e.target.value })}
              placeholder="例如 C:\\ffmpeg\\bin"
              className="input-field mt-1 text-xs font-mono"
            />
          </div>
          {ffmpegInfo && (
            <div className="p-2.5 rounded-lg bg-slate-100 dark:bg-slate-950 space-y-1 font-mono text-[11px]">
              <div className="flex items-center gap-1.5">
                <CheckCircle2
                  className={`w-3.5 h-3.5 ${ffmpegInfo.ffmpeg_found ? 'text-emerald-500' : 'text-rose-500'}`}
                />
                FFmpeg: {ffmpegInfo.ffmpeg_found ? ffmpegInfo.ffmpeg_path : '未检测到'}
              </div>
              <div>
                编码加速模式：
                <span className={ffmpegInfo.nvenc_available ? 'text-emerald-400 font-semibold' : 'text-sky-400'}>
                  {ffmpegInfo.nvenc_available ? 'NVIDIA NVENC 硬件加速 (h264_nvenc)' : 'CPU 软件编码 (libx264 自动回退)'}
                </span>
              </div>
            </div>
          )}
          <div className="flex gap-2">
            <button onClick={loadFfmpeg} className="btn-secondary text-xs">
              重新检测 FFmpeg
            </button>
            <button onClick={handleCleanup} className="btn-secondary text-xs text-amber-500">
              <Trash2 className="w-3.5 h-3.5" />
              清理过期缓存
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
