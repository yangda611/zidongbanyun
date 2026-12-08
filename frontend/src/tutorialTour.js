export const TUTORIAL_STORAGE_KEY = 't2y_tutorial_seen_v1';

export const TUTORIAL_STEPS = [
  {
    id: 'env',
    num: 1,
    tab: 'settings',
    tabLabel: '系统设置',
    target: 'settings-bitbrowser',
    fallbackTarget: 'nav-settings',
    stageTitle: '系统设置 · 比特浏览器与环境',
    durationMs: 6600,
    badge: '环境准备',
    title: '启动比特浏览器并检测连接',
    summary:
      '先在电脑上打开比特浏览器客户端，确认本地 API 端口（默认 54345）后点击「连接测试」；再一键安装 FFmpeg 与 ffprobe（原片上传与视频校验需要 ffprobe，视频去重需要 FFmpeg + ffprobe）。',
    bullets: [
      '使用期间保持比特浏览器客户端在后台运行',
      '点击右上角「连接测试」确认显示已连通',
      '原片上传与视频校验需要 ffprobe，视频去重需要 FFmpeg + ffprobe（可一键安装）',
    ],
    phases: [
      { at: 0, cursor: { x: 18, y: 52 }, caption: '① 保持比特浏览器运行，核对默认端口 54345' },
      { at: 1600, cursor: { x: 80, y: 24 }, click: true, caption: '② 点击「连接测试」验证本地 API 连通性' },
      { at: 2800, cursor: { x: 80, y: 24 }, caption: '③ 连接成功！已检测到比特浏览器指纹窗口' },
      { at: 4300, cursor: { x: 74, y: 74 }, click: true, caption: '④ 点击「一键安装 FFmpeg」补齐 FFmpeg 与 ffprobe' },
      { at: 5500, cursor: { x: 74, y: 74 }, caption: '⑤ 环境全部就绪，进入下一步同步窗口' },
    ],
  },
  {
    id: 'profiles',
    num: 2,
    tab: 'profiles',
    tabLabel: '窗口与账号',
    target: 'profiles-actions',
    fallbackTarget: 'nav-profiles',
    stageTitle: '窗口与账号 · 同步与登录检测',
    durationMs: 6600,
    badge: '账号同步',
    title: '同步指纹窗口 & 检测 YouTube 状态',
    summary:
      '一键导入比特浏览器中的窗口列表，然后批量检测各窗口的 YouTube Studio 登录是否正常。',
    bullets: [
      '点击「同步比特浏览器」导入全部指纹窗口',
      '未登录账号可点行内「打开」手动登录一次 YouTube',
      '点击「一键批量检测」，确认状态变为绿色「正常」',
    ],
    phases: [
      { at: 0, cursor: { x: 34, y: 22 }, caption: '① 进入「窗口与账号」页面准备导入窗口' },
      { at: 1300, cursor: { x: 40, y: 22 }, click: true, caption: '② 点击「同步比特浏览器」一键拉取窗口列表' },
      { at: 2600, cursor: { x: 64, y: 22 }, caption: '③ 已同步窗口配置（含代理与名称）' },
      { at: 3700, cursor: { x: 67, y: 22 }, click: true, caption: '④ 点击「一键批量检测」验证 YouTube 登录状态' },
      { at: 5100, cursor: { x: 78, y: 58 }, caption: '⑤ 账号状态变为绿色「正常」，可正常发布 Shorts' },
    ],
  },
  {
    id: 'collector',
    num: 3,
    tab: 'settings',
    tabLabel: '系统设置',
    target: 'settings-collector',
    fallbackTarget: 'nav-settings',
    stageTitle: '系统设置 · TikTok 采集专用窗口',
    durationMs: 7000,
    badge: '采集通道',
    title: '指定 TikTok 采集窗口 & 轮询频率',
    summary:
      '选定 1 个海外节点干净的窗口作为全局采集通道，所有 YouTube 账号共用它免登录高速采集，并设置自动爬取间隔。',
    bullets: [
      '选择「TikTok 采集专用窗口」，可同时填备用全局代理',
      '点「一键检测 TikTok 采集」确认通道与 msToken 就绪',
      '默认每 12 ± 3 分钟轮询（20+ 博主建议调至 20–30 分钟）',
    ],
    phases: [
      { at: 0, cursor: { x: 42, y: 36 }, caption: '① 展开「TikTok 采集专用窗口」下拉框' },
      { at: 1200, cursor: { x: 42, y: 36 }, click: true, caption: '② 选择节点干净的指纹窗口（全局共用）' },
      { at: 2500, cursor: { x: 42, y: 58 }, click: true, caption: '③ 确认默认轮询间隔 12 分钟 · 抖动 3 分钟' },
      { at: 3900, cursor: { x: 80, y: 21 }, click: true, caption: '④ 点击「一键检测 TikTok 采集」验证连通性' },
      { at: 5300, cursor: { x: 50, y: 78 }, caption: '⑤ 检测通过！可免登录稳定解析与拉取作品' },
    ],
  },
  {
    id: 'secuid',
    num: 4,
    tab: 'secuid',
    tabLabel: 'TikTok获取助手',
    target: 'secuid-input',
    fallbackTarget: 'nav-secuid',
    stageTitle: 'TikTok获取助手 · 批量解析与绑定',
    durationMs: 7200,
    badge: '绑定博主',
    title: '解析 TikTok 博主并一键绑定窗口',
    summary:
      '粘贴 @用户名 或 TikTok 主页链接批量解析 secUid，选好目标 YouTube 窗口后一键绑定即可纳入监控。',
    bullets: [
      '支持一次粘贴多行 @username 或完整主页链接',
      '走比特浏览器主通道，通常 1–3 秒返回作品数与 secUid',
      '在下方选择目标发布窗口，点「一键绑定」完成关联',
    ],
    phases: [
      { at: 0, cursor: { x: 30, y: 31 }, click: true, caption: '① 粘贴 TikTok 博主主页链接或 @用户名' },
      { at: 1700, cursor: { x: 81, y: 45 }, click: true, caption: '② 点击「开始批量获取」解析 secUid' },
      { at: 2900, cursor: { x: 52, y: 63 }, caption: '③ 比特浏览器主通道解析中… 仅需约 1 秒' },
      { at: 4300, cursor: { x: 82, y: 78 }, click: true, caption: '④ 选好目标窗口，点击「一键绑定」' },
      { at: 5700, cursor: { x: 52, y: 78 }, caption: '⑤ 绑定成功！该博主已自动加入监控名单' },
    ],
  },
  {
    id: 'backlog',
    num: 5,
    tab: 'backlog',
    tabLabel: '历史存量库',
    target: 'backlog-fetch',
    fallbackTarget: 'nav-backlog',
    stageTitle: '历史存量视频库 · 预览、下载与排期',
    durationMs: 7600,
    badge: '预览与排期',
    title: '拉取历史视频 · 点击预览与下载',
    summary:
      '拉取博主历史短视频后，点击封面或标题即可在线播放和下载无水印 MP4；右上角勾选框用于批量排期或立即发布。',
    bullets: [
      '点击「拉取历史视频」导入作品，可按时长/播放量筛选',
      '点击封面或标题 → 打开弹窗在线播放与下载无水印 MP4',
      '勾选右上角复选框 → 底部批量「加入待发」或「立即发布」',
    ],
    phases: [
      { at: 0, cursor: { x: 81, y: 19 }, click: true, caption: '① 点击「拉取历史视频」批量导入博主作品' },
      { at: 1500, cursor: { x: 24, y: 54 }, caption: '② 悬停视频封面可看到播放图标' },
      { at: 2600, cursor: { x: 24, y: 54 }, click: true, caption: '③ 点击封面打开「预览与下载」弹窗' },
      { at: 4100, cursor: { x: 67, y: 66 }, click: true, caption: '④ 支持在线播放与一键「下载无水印 MP4」' },
      { at: 5600, cursor: { x: 58, y: 36 }, click: true, caption: '⑤ 勾选右上角复选框可批量加入待发或立即发布' },
    ],
  },
  {
    id: 'engine',
    num: 6,
    tab: 'dashboard',
    tabLabel: '总览',
    target: 'dashboard-engine',
    fallbackTarget: 'nav-dashboard',
    stageTitle: '总览 · 启动引擎与实时运行日志',
    durationMs: 7000,
    badge: '自动运行',
    title: '启动全自动监控 & 查看实时日志',
    summary:
      '点击「启动全自动任务」后，软件会先建立监控基线，之后博主每发新视频都会按计划自动下载并发布到 YouTube Shorts。',
    bullets: [
      '首次轮询只建基线，绝不会误发博主历史老视频',
      '所有轮询、下载、发布与更新操作都会实时打印日志',
      '日志默认保留 7 天并每 6 小时自动清理（上限 50 MB）',
    ],
    phases: [
      { at: 0, cursor: { x: 78, y: 22 }, caption: '① 回到「总览」页，准备开启全自动引擎' },
      { at: 1200, cursor: { x: 78, y: 22 }, click: true, caption: '② 点击「启动全自动任务」，引擎进入运行中' },
      { at: 2500, cursor: { x: 44, y: 54 }, caption: '③ 自动为新博主建立基线，跳过历史存量' },
      { at: 4000, cursor: { x: 44, y: 68 }, caption: '④ 每 12 ± 3 分钟自动轮询，发现新作品高优入队' },
      { at: 5400, cursor: { x: 44, y: 80 }, caption: '⑤ 自动下载无水印成片并发布 Shorts，全程可追溯' },
    ],
  },
  {
    id: 'contact',
    num: 7,
    kind: 'cute-contact',
    tab: 'dashboard',
    tabLabel: '总览',
    target: 'contact-developer',
    fallbackTarget: null,
    stageTitle: '随时反馈 · 联系开发人员',
    durationMs: 6000,
    badge: '贴心反馈',
    title: '有问题？随时来戳开发者',
    summary: '使用中遇到任何问题或好点子，点击左下角「联系开发人员」就能直接反馈，我们会火速赶来～',
    fallbackSummary: '使用中遇到任何问题或好点子，打开左下角菜单找到「联系开发人员」就能随时反馈哦～',
    ctaLabel: '好哒，开始使用！',
    bullets: [],
    phases: [],
  },
];

export function shouldAutoOpenTutorial({
  seenFlag = '',
  tutorialCompleted = false,
  authReady = false,
  uiPrefsReady = true,
  hasSettings = false,
  hasBlockingModal = false,
} = {}) {
  if (!authReady || !uiPrefsReady || !hasSettings || hasBlockingModal) return false;
  if (tutorialCompleted === true) return false;
  return String(seenFlag || '').trim() !== '1';
}

export function clampStepIndex(index, total = TUTORIAL_STEPS.length) {
  if (total <= 0) return 0;
  const n = Math.trunc(Number(index) || 0);
  if (n < 0) return 0;
  if (n >= total) return total - 1;
  return n;
}

export function getActivePhaseIndex(phases, elapsedMs) {
  if (!Array.isArray(phases) || phases.length === 0) return 0;
  const t = Math.max(0, Number(elapsedMs) || 0);
  let active = 0;
  for (let i = 0; i < phases.length; i += 1) {
    if (t >= Number(phases[i]?.at || 0)) {
      active = i;
    } else {
      break;
    }
  }
  return active;
}

export function evaluateStepCompletion({ stats = {}, scheduler = {}, settings = {}, preflight = null } = {}) {
  return {
    env: Boolean(preflight?.bitbrowser?.ok),
    profiles: Number(stats?.normal_accounts || 0) > 0,
    collector: Boolean(
      String(settings?.tiktok_collector_browser_id || '').trim() ||
        String(settings?.proxy_url || '').trim()
    ),
    secuid: Number(stats?.monitored_creators || 0) > 0,
    backlog:
      Number(stats?.total_videos || 0) > 0 ||
      Number(stats?.backlog_queued_videos || 0) > 0,
    engine: Boolean(scheduler?.running) || Number(stats?.today_published || 0) > 0,
  };
}

function clamp(val, min, max) {
  if (max < min) return min;
  return Math.max(min, Math.min(max, val));
}

function overlapArea(a, b) {
  const x = Math.max(0, Math.min(a.left + a.width, b.left + b.width) - Math.max(a.left, b.left));
  const y = Math.max(0, Math.min(a.top + a.height, b.top + b.height) - Math.max(a.top, b.top));
  return x * y;
}

/**
 * Compute an optimal clamped viewport position for the floating Spotlight tour card
 * so it stays fully visible and avoids covering the highlighted target element.
 */
export function computePopoverLayout({
  targetRect = null,
  viewport = { width: 1280, height: 800 },
  cardWidth = 448,
  cardHeight = 470,
  padding = 16,
  gap = 16,
} = {}) {
  const vw = Math.max(320, Number(viewport?.width || 1280));
  const vh = Math.max(320, Number(viewport?.height || 800));
  const cw = Math.min(cardWidth, vw - padding * 2);
  const ch = Math.min(cardHeight, vh - padding * 2);

  const centerLayout = {
    placement: 'center',
    top: Math.round(clamp((vh - ch) / 2, padding, vh - ch - padding)),
    left: Math.round(clamp((vw - cw) / 2, padding, vw - cw - padding)),
    width: Math.round(cw),
  };

  if (
    !targetRect ||
    Number(targetRect.width || 0) <= 0 ||
    Number(targetRect.height || 0) <= 0 ||
    vw < 640
  ) {
    return centerLayout;
  }

  const target = {
    top: Number(targetRect.top || 0),
    left: Number(targetRect.left || 0),
    width: Number(targetRect.width || 0),
    height: Number(targetRect.height || 0),
  };
  const targetRight = target.left + target.width;
  const targetBottom = target.top + target.height;
  const targetCenterX = target.left + target.width / 2;
  const targetCenterY = target.top + target.height / 2;

  const candidates = [
    {
      placement: 'bottom',
      fits: vh - targetBottom - gap - padding >= ch,
      clearance: vh - targetBottom - gap - padding,
      top: targetBottom + gap,
      left: clamp(targetCenterX - cw / 2, padding, vw - cw - padding),
    },
    {
      placement: 'right',
      fits: vw - targetRight - gap - padding >= cw,
      clearance: vw - targetRight - gap - padding,
      top: clamp(targetCenterY - ch / 2, padding, vh - ch - padding),
      left: targetRight + gap,
    },
    {
      placement: 'top',
      fits: target.top - gap - padding >= ch,
      clearance: target.top - gap - padding,
      top: target.top - gap - ch,
      left: clamp(targetCenterX - cw / 2, padding, vw - cw - padding),
    },
    {
      placement: 'left',
      fits: target.left - gap - padding >= cw,
      clearance: target.left - gap - padding,
      top: clamp(targetCenterY - ch / 2, padding, vh - ch - padding),
      left: target.left - gap - cw,
    },
  ];

  const fitting = candidates.filter((c) => c.fits);
  if (fitting.length > 0) {
    // Prefer bottom / right when available, breaking ties by clearance
    const chosen = fitting.sort((a, b) => {
      const rank = { bottom: 0, right: 1, top: 2, left: 3 };
      const diff = (rank[a.placement] ?? 9) - (rank[b.placement] ?? 9);
      return diff !== 0 ? diff : b.clearance - a.clearance;
    })[0];
    return {
      placement: chosen.placement,
      top: Math.round(clamp(chosen.top, padding, vh - ch - padding)),
      left: Math.round(clamp(chosen.left, padding, vw - cw - padding)),
      width: Math.round(cw),
    };
  }

  // Fallback for very large targets / short viewports: pick corner with minimal overlap
  const corners = [
    { placement: 'corner-br', top: vh - ch - padding, left: vw - cw - padding },
    { placement: 'corner-tr', top: padding + 52, left: vw - cw - padding },
    { placement: 'corner-bl', top: vh - ch - padding, left: padding },
    centerLayout,
  ];
  let best = corners[0];
  let minOverlap = Infinity;
  for (const c of corners) {
    const box = {
      top: clamp(c.top, padding, vh - ch - padding),
      left: clamp(c.left, padding, vw - cw - padding),
      width: cw,
      height: ch,
    };
    const area = overlapArea(box, target);
    if (area < minOverlap) {
      minOverlap = area;
      best = {
        placement: c.placement,
        top: Math.round(box.top),
        left: Math.round(box.left),
        width: Math.round(cw),
      };
    }
  }
  return best;
}

export function isRectVisibleInViewport(rect, viewport = { width: 1280, height: 800 }) {
  if (!rect) return false;
  const width = Number(rect.width || 0);
  const height = Number(rect.height || 0);
  if (width <= 0 || height <= 0) return false;
  const top = Number(rect.top || 0);
  const left = Number(rect.left || 0);
  const vw = Math.max(1, Number(viewport?.width || 1280));
  const vh = Math.max(1, Number(viewport?.height || 800));
  return left + width > 0 && top + height > 0 && left < vw && top < vh;
}

export function getNextFocusIndex({ currentIndex = -1, total = 0, shiftKey = false } = {}) {
  const count = Math.trunc(Number(total) || 0);
  if (count <= 0) return -1;
  const idx = Math.trunc(Number(currentIndex));
  if (!Number.isFinite(idx) || idx < 0 || idx >= count) {
    return shiftKey ? count - 1 : 0;
  }
  return shiftKey ? (idx - 1 + count) % count : (idx + 1) % count;
}

export function isVerticallyScrollable(scrollHeight, clientHeight) {
  const sh = Number(scrollHeight) || 0;
  const ch = Number(clientHeight) || 0;
  return ch > 0 && sh > ch + 1;
}

/**
 * Compute position, maxHeight, compact flags, and arrow anchor for the cute Step 7
 * feedback bubble card. Decouples target visibility from card fit so visible targets
 * always keep their cutout + normal copy while never overlapping the target or clipping CTA.
 */
export function computeCuteBubbleLayout({
  targetRect = null,
  viewport = { width: 1280, height: 800 },
  cardWidth = 312,
  cardHeight = 248,
  padding = 12,
  gap = 16,
  cutoutPadding = 6,
} = {}) {
  const vw = Math.max(120, Number(viewport?.width || 1280));
  const vh = Math.max(120, Number(viewport?.height || 800));
  const margin = vw < 300 || vh <= 260 ? 8 : padding;
  const cw = Math.max(100, Math.min(cardWidth, vw - margin * 2));
  const targetVisible = isRectVisibleInViewport(targetRect, { width: vw, height: vh });

  const buildCenterFallback = () => {
    const maxHeight = Math.max(80, vh - margin * 2);
    const ch = Math.min(cardHeight, maxHeight);
    const compact = maxHeight <= 240 || vh <= 320;
    const ultraCompact = maxHeight <= 185 || vh <= 260;
    const top = Math.round(clamp((vh - ch) / 2, margin, vh - ch - margin));
    const boundedMaxH = Math.round(Math.max(80, vh - top - margin));
    return {
      targetVisible: false,
      mode: 'center',
      placement: 'center',
      top,
      bottom: null,
      left: Math.round(clamp((vw - cw) / 2, margin, vw - cw - margin)),
      width: Math.round(cw),
      maxHeight: boundedMaxH,
      compact,
      ultraCompact,
      showArrow: false,
      arrowSide: null,
      arrowOffset: 0,
      arrow: { show: false, side: null, offset: 0 },
      cutoutRect: null,
    };
  };

  if (!targetVisible) {
    return buildCenterFallback();
  }

  const target = {
    top: Number(targetRect.top || 0),
    left: Number(targetRect.left || 0),
    width: Number(targetRect.width || 0),
    height: Number(targetRect.height || 0),
  };
  const cTop = Math.max(0, target.top - cutoutPadding);
  const cLeft = Math.max(0, target.left - cutoutPadding);
  const cRight = Math.min(vw, target.left + target.width + cutoutPadding);
  const cBottom = Math.min(vh, target.top + target.height + cutoutPadding);
  const cutoutRect = {
    top: Math.round(cTop),
    left: Math.round(cLeft),
    width: Math.round(Math.max(0, cRight - cLeft)),
    height: Math.round(Math.max(0, cBottom - cTop)),
  };

  const targetCenterX = target.left + target.width / 2;
  const targetCenterY = target.top + target.height / 2;

  const makeTopLayout = (usedGap) => {
    const maxHeight = Math.max(80, Math.round(cTop - usedGap - margin));
    const ch = Math.min(cardHeight, maxHeight);
    const left = Math.round(clamp(cLeft, margin, vw - cw - margin));
    const top = Math.round(Math.max(margin, cTop - usedGap - ch));
    const bottom = Math.round(vh - (cTop - usedGap));
    const compact = maxHeight <= 240 || vh <= 320;
    const ultraCompact = maxHeight <= 185 || vh <= 260;
    const showArrow = usedGap >= 12 && maxHeight >= 150;
    const arrowOffset = Math.round(clamp(targetCenterX - left, 18, cw - 18));
    return {
      targetVisible: true,
      mode: 'anchored',
      placement: 'top',
      top,
      bottom,
      left,
      width: Math.round(cw),
      maxHeight,
      compact,
      ultraCompact,
      showArrow,
      arrowSide: showArrow ? 'bottom' : null,
      arrowOffset: showArrow ? arrowOffset : 0,
      arrow: { show: showArrow, side: showArrow ? 'bottom' : null, offset: showArrow ? arrowOffset : 0 },
      cutoutRect,
    };
  };

  const makeRightLayout = (usedGap) => {
    const availRightW = vw - cRight - usedGap - margin;
    const width = Math.round(Math.min(cw, Math.max(100, availRightW)));
    const left = Math.round(cRight + usedGap);
    const availH = Math.max(80, vh - margin * 2);
    const effectiveH = Math.min(cardHeight, availH);
    const top = Math.round(clamp(targetCenterY - effectiveH / 2, margin, vh - effectiveH - margin));
    const maxHeight = Math.round(Math.max(80, vh - top - margin));
    const compact = maxHeight <= 240 || vh <= 320;
    const ultraCompact = maxHeight <= 185 || vh <= 260;
    const showArrow = usedGap >= 12 && maxHeight >= 150;
    const arrowOffset = Math.round(clamp(targetCenterY - top, 18, Math.min(effectiveH, maxHeight) - 18));
    return {
      targetVisible: true,
      mode: 'anchored',
      placement: 'right',
      top,
      bottom: null,
      left,
      width,
      maxHeight,
      compact,
      ultraCompact,
      showArrow,
      arrowSide: showArrow ? 'left' : null,
      arrowOffset: showArrow ? arrowOffset : 0,
      arrow: { show: showArrow, side: showArrow ? 'left' : null, offset: showArrow ? arrowOffset : 0 },
      cutoutRect,
    };
  };

  // 1. Standard spacious desktop: fits cleanly above the button with normal gap
  const normalTopAvail = cTop - gap - margin;
  if (normalTopAvail >= cardHeight) {
    return makeTopLayout(gap);
  }

  // 2. Tight/short/narrow viewports: compare compact top vs right without ever overlapping target
  const tightGap = 8;
  const rightGap = vw - cRight - margin >= cw + 12 ? 12 : tightGap;
  const availTop = cTop - tightGap - margin;
  const availRightW = vw - cRight - rightGap - margin;

  if (availRightW >= 180 && (availTop < 150 || availRightW >= 240)) {
    return makeRightLayout(rightGap);
  }

  if (availTop >= 110) {
    return makeTopLayout(tightGap);
  }

  if (availRightW >= 120) {
    return makeRightLayout(rightGap);
  }

  // 3. Fallback if target sits near top-left on an extreme tiny screen: below or above whichever is larger
  const availBottom = vh - (cBottom + tightGap) - margin;
  if (availBottom >= availTop && availBottom >= 80) {
    const top = Math.round(cBottom + tightGap);
    const maxHeight = Math.round(Math.max(80, vh - top - margin));
    const left = Math.round(clamp(cLeft, margin, vw - cw - margin));
    return {
      targetVisible: true,
      mode: 'anchored',
      placement: 'top',
      top,
      bottom: null,
      left,
      width: Math.round(cw),
      maxHeight,
      compact: true,
      ultraCompact: maxHeight <= 185 || vh <= 260,
      showArrow: false,
      arrowSide: null,
      arrowOffset: 0,
      arrow: { show: false, side: null, offset: 0 },
      cutoutRect,
    };
  }

  return makeTopLayout(tightGap);
}
