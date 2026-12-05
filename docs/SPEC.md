# TikTok → YouTube Shorts 多账号自动化监控搬运系统（zidongbanyun）需求与技术规格说明书

> **文档用途**：本文档为交付云端 Antigravity 进行端到端开发与打包的完整产品需求（PRD）与技术设计规格（Tech Spec）。请严格按照本文档的功能边界、架构设计、去重算法规范及验收标准进行实现，避免返工。

---

## 1. 项目概述与版本边界

- **项目名称**：`zidongbanyun`（TikTok → YouTube Shorts 自动搬运桌面应用）
- **使用场景**：公司内部多账号短视频矩阵运营使用，**不需要一机一码 / License 授权验证机制**。
- **V1 核心定位**：专注打透 **TikTok → YouTube Shorts** 全链路稳定性（架构上预留多源平台扩展抽象，但 V1 聚焦 TikTok，不分散精力）。
- **交付形态**：**单一现代化 Windows 桌面 EXE 应用**（绿色便携，所有配置、SQLite 数据库、日志、下载缓存均落在运行目录 `data/` 下），整合原多工具工作流的全部能力：
  - 比特浏览器窗口管理与账号登录健康检测
  - TikTok `secUid` 批量获取工具
  - 新视频实时监控 + 历史存量视频可视化勾选与按天定量分发
  - 可选 FFmpeg 二创去重引擎（复刻本地 `quzimu` 项目核心去重方案）
  - YouTube Shorts 全自动上传（CDP 接管比特浏览器）
  - 实时彩色日志面板、任务队列与发布历史记录

---

## 2. 核心业务流程总览

```text
[1. 同步比特浏览器窗口] ──► [检测各窗口 YouTube 账号状态: 正常 / 未登录 / 账号异常]
         │
         ▼
[2. 绑定 TikTok 博主] ◄── [内置 secUid 批量获取工具 (@username → secUid)]
         │
         ├──► 通道 A（实时新视频）：轮询监控发现新作品 ──► 直接入队（高优先级）
         └──► 通道 B（历史存量视频）：拉取历史列表 ──► 人工勾选要发/不发 + 指定目标浏览器账号 ──► 按「每天 N 条」配额定时入队
         │
         ▼
[3. 下载与校验] ──► 走本地代理免费解析下载无水印 MP4（yt-dlp / 公开接口）──► ffprobe 完整性校验
         │
         ▼
[4. 可选二创去重] ──► 默认关闭（直接原片上传）；若启用则执行 6 阶段 FFmpeg 去重引擎
         │
         ▼
[5. 自动发布 Shorts] ──► 调起比特浏览器 API 打开窗口 ──► Playwright CDP 接管 ──► YouTube Studio 自动上传发布 ──► 记录结果 & 自动关窗
```

---

## 3. 详细功能需求规格

### 3.1 指纹浏览器对接与账号健康检测
- **默认对接**：**比特浏览器（BitBrowser）本地 API**（默认地址 `http://127.0.0.1:54345`，支持在系统设置里修改 Host/Port）。
- **可扩展抽象**：设计统一的 `BrowserAdapter` 抽象基类（`list_profiles`, `open_profile`, `close_profile`），V1 完整实现 `BitBrowserAdapter`，后续可平滑扩展 AdsPower / Hubstudio。
- **窗口同步**：一键拉取比特浏览器所有窗口，展示：序号、窗口名称、浏览器 ID、分组、备注、代理信息、绑定 TikTok 博主数、每日配额、去重开关、总启用开关、**账号状态**。
- **手动登录 & 自动状态检测（核心需求）**：
  - 不做账号密码自动登录（避免触发 Google 风控/二次验证），由运营人员在比特浏览器窗口中手动登录 YouTube 账号。
  - 提供**单窗口检测**与**批量一键检测**功能：程序通过 API 静默/快速打开窗口 → CDP 接管访问 `https://studio.youtube.com` → 判定并持久化账号状态：
    - **正常（`normal`）**：成功进入 YouTube Studio 仪表盘，检测到频道信息与上传入口，无封禁/受限警告。
    - **未登录（`not_logged_in`）**：页面重定向至 `accounts.google.com` 登录页或页面提示登录。
    - **账号异常（`abnormal`）**：包含但不限于——账号被停用/封禁、频道无法访问、触发 Google 手机号/验证码验证、上传功能受限、窗口代理不可达/网络超时、比特浏览器启动失败等。需保存具体**异常原因摘要**，鼠标悬浮或点击可查看详情。
  - 支持在软件中右键点击任意窗口：**「在比特浏览器中打开」**，方便人工处理未登录或异常状态。
- **配置管理**：支持右键/工具栏操作——添加/编辑/删除窗口搬运配置、启用/禁用、**导出/导入配置（JSON 格式）**，方便公司多台电脑备份与迁移。

### 3.2 TikTok `secUid` 批量获取工具（内置标签页）
- **输入区**：支持多行批量粘贴，兼容：
  - 纯用户名（如 `gossip.hot94`）
  - 带 `@` 用户名（如 `@gossip.hot94`）
  - 主页 URL（如 `https://www.tiktok.com/@gossip.hot94`）
- **参数**：默认继承全局代理（支持临时覆盖），支持设置并发线程数（默认 5~10）。
- **结果表格**：展示 `输入内容`、`标准化用户名`、`状态（成功/失败原因）`、`作品数`、`secUid`。
- **快捷操作**：
  - 一键复制所有成功的 `secUid` 到剪贴板
  - **一键绑定到指定指纹浏览器窗口**（无需手动复制再切页面粘贴）

### 3.3 TikTok 视频抓取与无水印下载（方案 A：本地代理免费解析）
- **网络与代理**：
  - 支持全局配置 HTTP / SOCKS5 代理（如 `http://127.0.0.1:7897`），提供「测试代理连通性」按钮。
  - 支持可选填写 TikTok 浏览器 Cookie（`msToken` / `ttwid` 等，纯可选），用于在 TikTok 风控加严时提升主页列表抓取成功率。
- **抓取策略（主备结合，保证方案 A 稳定性）**：
  1. **博主作品列表获取**：优先采用 `yt-dlp`（`extract_flat` / TikTok User extractor）或 TikTok Web 公开接口（带 UA/Referer/代理与随机延迟、失败退避重试）；若接口受限时支持通过浏览器无头/Playwright 渲染主页兜底提取作品元数据（`video_id`, `title`, `create_time`, `duration`, `play_count`, `digg_count`, `cover_url`, `video_url`）。
  2. **无水印单视频下载**：参考本地 `quzimu/source_worker.py` 与 `quzimu/media.py` 的 `yt-dlp` 选流逻辑：
     - 过滤掉 `format_id` 含 `download` 或 `format_note` 含 `watermark` / `unplayable` 的流，只保留 `ext == "mp4"` 且含音视频轨的格式。
     - 优先级排序：分辨率在 1080p 以内（`width * height <= 2_211_840`）> 编码为 H.264/AVC（`avc`/`h264`）> `format_id` 含 `play` > 分辨率最高 > 码率最高。
     - 大小上限保护（默认 ≤ 256 MiB），下载完成后使用 `ffprobe` 验证视频流、音频流及封装完整性。
- **Shorts 适配过滤（可配置）**：
  - 可配置时长上限（默认 ≤ 180 秒，兼容最新 YouTube Shorts 3 分钟规则，可手动改回 60 秒）与是否仅抓取竖屏/方形视频（默认开启或提示）。

### 3.4 双模式内容调度：新视频实时监控 + 历史存量精细勾选与定量搬运
这是本项目区别于普通脚本的核心亮点，必须设计清晰、操作顺畅：

1. **新视频实时监控（自动流）**
   - 后台按可配置的轮询周期（如每 15~60 分钟，带随机抖动防止请求集中）检查已启用博主的最新作品。
   - **基线机制**：首次添加博主时记录当前最新视频时间/ID 作为监控基线（避免把历史几百条视频误当成新视频瞬间全发出去）。
   - 基线之后发现的新视频，自动进入发布队列，**无需人工勾选，直接按所属浏览器窗口配置执行搬运**（优先级高于历史存量）。

2. **历史存量视频库 & 精细勾选（半自动/排期流）**
   - 用户可在「历史视频库」中对任意博主点击**「拉取历史视频」**（支持设置拉取数量，如最近 50 / 100 / 200 条或全量分页拉取）。
   - **可视化筛选与勾选界面**：
     - 展示每条历史视频的：**封面缩略图**、标题、时长、发布日期、播放量、点赞数、当前状态（未勾选 / 待发布队列 / 已发布 / 已跳过）、**目标指纹浏览器账号**。
     - 支持按关键词、发布时间范围、时长、播放量排序/过滤，支持**单条勾选、全选、反选、批量设为「要发」或「不发」**。
     - **目标账号灵活指定**：默认继承该博主绑定的指纹浏览器窗口，但允许用户在勾选历史视频时，**单条或批量修改目标发布的指纹浏览器账号**（实现：1 个优质 TikTok 博主的历史视频拆分分发到多个不同 YouTube 账号）。
   - **按天限量慢慢搬（配额调度器）**：
     - 每个浏览器窗口可独立配置：
       - **历史存量每日发布条数 `N`**（例如每天发 3 条，设为 0 则不自动消耗历史队列）
       - **单账号每日总发布上限**（含新视频 + 历史存量，防止触发 YouTube 每日上传限额）
       - **允许发布时间段**（例如 `08:00 - 23:00`）与**两条视频最小间隔时间**（例如 90 分钟 ± 15 分钟随机抖动）
     - 调度器自动在配额内按顺序（支持按「从新到旧」或「从旧到新」或「按播放量高到低」）提取已勾选的历史视频入队发布。

3. **严格防重与断点续传**
   - SQLite 持久化记录所有视频与任务状态，以 `(target_browser_id, tiktok_video_id)` 为唯一约束，确保同一 YouTube 账号绝不重复上传同一条视频。
   - 失败任务支持自动重试（可配重试次数，默认 3 次）和人工一键重试；**上传失败时绝不标记为「已发布」**。

### 3.5 可选视频二创去重引擎（复刻本地 `quzimu` 实现）
> **直接参考代码**：已将本地 `quzimu` 项目经过生产验证的完整去重代码与 `yt-dlp` 无水印选流函数提取至仓库中的 `docs/reference_dedup.py`，请直接参考并复用其滤镜链与参数规范，确保音画同步与 NVENC 自动回退行为完全一致。

- **开关控制**：
  - 支持全局默认配置 + 单浏览器窗口覆盖；
  - **默认关闭（即默认下载无水印原片直接上传）**；用户勾选启用去重后，自动在下载完成后、上传前执行去重流水线。
- **完整复用 `quzimu/dedup.py` 的 6 阶段 FFmpeg 去重管线与默认参数**：

```json
{
  "pip":         { "enabled": true,  "opacity": 2,    "preset": "auto" },
  "frame_drop":  { "enabled": true,  "interval": 45 },
  "watermark":   { "enabled": false, "text": "", "opacity": 20, "size": 28, "direction": "tl_br" },
  "sweep":       { "enabled": false, "interval": 4.0, "intensity": 30 },
  "transitions": { "enabled": true,  "interval": 5.0, "duration": 0.12 },
  "sharpen":     { "enabled": true,  "strength": 20 },
  "mirror":      { "enabled": false }
}
```

- **各阶段精确技术实现要求（与 `quzimu/dedup.py` 保持一致）**：
  1. **Stage 1 — 基础归一化 + 镜像 + 锐化微调**：
     - 偶数宽高对齐：`out_w = width - (width % 2)`，`out_h = height - (height % 2)`，`scale=out_w:out_h,setsar=1,format=yuv420p`。
     - `mirror`（可选，默认关）：追加 `hflip`。
     - `sharpen`（默认开，强度 `s ∈ [5, 50]`，默认 `20`）：
       - `luma = round(0.25 + (s / 50.0) * 1.15, 3)`
       - `contrast = round(1.0 + s * 0.0015, 4)`
       - `sat = round(1.0 + s * 0.002, 4)`
       - 滤镜：`unsharp=5:5:{luma}:5:5:0.0,eq=contrast={contrast}:saturation={sat}`
  2. **Stage 2 — 精准抽帧 + 毫秒级音画同步（`frame_drop`）**：
     - 默认开，间隔 `interval ∈ [20, 120]`（默认 `45`）；若视频总帧数小于 `interval` 但 ≥ 24 帧，自适应降为 `max(15, total_frames // 2)`。
     - 视频滤镜：`select='mod(n+1,{eff_interval})',setpts=N/({fps:.6f}*TB),fps={fps:.6f}`
     - 音频滤镜（如有音轨）：`tempo = clamp(total_frames / kept, 0.5, 2.0)`，使用 `atempo={tempo:.6f}` 保证音画完全同步。
     - 同步更新有效时长 `eff_duration = duration * (kept / total_frames)`。
  3. **Stage 3 — 分段叠化转场（`transitions`）**：
     - 默认开，`eff_duration >= 1.4s` 时触发；分段间隔 `interval ∈ [2.0, 15.0]`（默认 `5.0s`），转场时长 `duration ∈ [0.08, 0.28]`（默认 `0.12s`，且不超过 `eff_duration * 0.15`），段数 `n_segs ∈ [2, 12]`。
     - 将视频/音频分别 `split` / `asplit` 切段后 `trim` / `atrim`，段间依次应用：
       - 视频：`xfade=transition=fade:duration={fade_dur:.4f}:offset={offset:.4f}`
       - 音频：`acrossfade=d={fade_dur:.4f}:c1=tri:c2=tri`
  4. **Stage 4 — 超低透明度风景画中画（`pip`）**：
     - 默认开，透明度 `opacity ∈ [1, 5]`（默认 `2%`，即 `alpha = opacity / 100.0`）。
     - 程序内置自动素材生成逻辑（无需外部大素材包）：首次运行时通过 `numpy + ffmpeg` 程序化合成 3 个 480×270 / 24fps / 72 帧无缝循环风景视频并缓存到 `data/assets/pip/`（`meadow_sky.mp4`、`ocean_sunset.mp4`、`alpine_mist.mp4`），同时支持用户放入自定义 MP4 素材目录；`preset == "auto"` 时随机抽取一个。
     - 输入加 `-stream_loop -1`，滤镜：`fps={fps},scale={out_w}:{out_h}:force_original_aspect_ratio=increase,crop={out_w}:{out_h},setsar=1,format=rgba,colorchannelmixer=aa={alpha:.4f}`，随后 `overlay=0:0:shortest=1:format=auto,format=yuv420p`。
  5. **Stage 5 — 斜向柔和扫光叠加（`sweep`）**：
     - 默认关，间隔 `interval ∈ [2.0, 10.0]`（默认 `4.0s`），强度 `intensity ∈ [10, 80]`（默认 `30%`）。
     - 按 `interval` 程序化合成并缓存纯黑底斜向柔和光束循环视频到 `data/assets/sweep/sweep_{interval*10}.mp4`。
     - 统一时基 `settb=1/90000,setpts=PTS-STARTPTS` 后应用 `blend=all_mode=screen:all_opacity={intensity/100.0}:shortest=1`。
  6. **Stage 6 — 动态移动文字水印（`watermark`）**：
     - 默认关，文本 ≤ 40 字符，透明度 `5-60%`（默认 `20%`），字号 `16-64`（默认 `28`，按 `min(out_w, out_h) / 720` 等比缩放），方向支持：
       - `tl_br`（左上到右下线性移动）
       - `tr_bl`（右上到左下线性移动）
       - `drift`（正弦余弦平滑漂浮）
     - 使用 `Pillow` 加载 Windows 中文字体（如 `msyh.ttc` / `simhei.ttf`）渲染带半透明阴影的抗锯齿 RGBA PNG，通过 `-loop 1` 与 `overlay` 叠加。
  7. **封装清洗、编码加速与输出校验**：
     - 输出强制加 `-map_metadata -1`（清除原文件元数据与指纹）和 `-movflags +faststart`，音频统一 `aac 128k`。
     - **NVENC 自动探测与回退**：启动时测试 `h264_nvenc` 是否可用；可用时优先使用 `h264_nvenc -preset p4 -rc vbr -cq 21 -b:v 0`，若失败自动无缝回退 `libx264 -preset fast -crf 20`。
     - 通过 FFmpeg `-progress pipe:1` 实时汇报进度；处理完成后做 `ffprobe` + 解码完整性校验；在 Windows 下使用 Job Object 管理子进程，确保软件关闭或取消任务时不残留僵尸 `ffmpeg.exe`。

### 3.6 YouTube Shorts 自动上传与可配置参数
- **接管机制**：
  - 调用比特浏览器 API 打开窗口，取得 `ws`（WebSocket CDP endpoint）或 `http` 调试地址。
  - 使用 **Playwright（`playwright.chromium.connect_over_cdp`）** 连接该运行中的指纹浏览器实例（**无需打包 Playwright 自带的浏览器二进制，极大减小 EXE 体积**）。
  - 在窗口中打开 `https://studio.youtube.com`，检测登录/异常状态；若正常则点击创建/上传按钮，通过 `set_input_files` 注入视频文件，等待上传与版权/标清处理完成。
- **默认发布行为（用户明确要求）**：
  - **标题**：默认沿用 TikTok 原标题（自动清理换行与超长截断至 100 字符内）。
  - **可见性**：默认**直接公开（Public）**。
  - **受众**：默认勾选**「否，内容并非面向儿童（Not made for kids）」**。
- **全部可配置的高级设置（支持全局默认 + 单浏览器窗口覆盖）**：
  - **标题/描述处理**：
    - 可配置是否自动移除原 `@提及`、是否自动追加 `#Shorts`、自定义前缀/后缀、敏感词过滤/替换规则、自定义固定描述模板（支持 `{origin_title}`, `{author}`, `{hashtags}` 变量）。
    - 可选接入 **OpenAI 兼容大模型 API**（Base URL / API Key / Model / 自定义改写 Prompt）进行标题/描述改写或翻译，**默认关闭**。
  - **发布选项**：
    - 可见性切换：`公开 (Public)` / `不公开列出 (Unlisted)` / `私享 (Private)` / `定时发布 (Schedule)`。
    - 可选勾选「经过修改的内容 / AI 创作声明」。
    - 可选指定固定标签（Tags）、播放列表、评论策略、分类/语言。
  - **本地视频上传（可选扩展）**：
    - 保留单窗口「本地视频文件夹自动上传」开关及「上传后自动删除本地文件」开关。
  - **并发与资源保护**：
    - 全局最大同时运行的上传浏览器窗口数（默认 `2`，可配 `1~10`），避免电脑内存/CPU 过载。
    - 上传完成后自动关闭比特浏览器窗口（可配是否保留）。
    - 上传成功后可选自动清理本地原始下载与去重临时文件（或保留最近 N 天）。
    - 遇到 YouTube Studio 页面改版、上传卡住或错误时，**自动截取页面截图保存到 `data/error_screenshots/`** 并在历史记录与日志中给出排查路径。

---

## 4. 桌面应用界面设计规范（单 EXE）

采用**现代化桌面 UI**（推荐侧边栏导航 + 卡片式布局 + 深色/浅色主题切换），共 6 个核心模块：

1. **总览与实时监控（Dashboard & Live Logs）**
   - 顶部一键控制栏：`启动全自动任务` / `暂停/停止` / `立即检测一次新视频`
   - 状态指标卡：已启用窗口数、正常/未登录/异常账号数、监控博主数、今日已发布数、待发队列数
   - **实时彩色日志控制台**：支持按级别（INFO/SUCCESS/WARN/ERROR）、按浏览器窗口过滤、关键词搜索、自动滚屏开关、清空/导出日志文件
2. **窗口与账号配置（Browser Profiles）**
   - 表格展示所有绑定的比特浏览器配置：序号、窗口名称/ID、分组/备注、**YouTube 账号状态徽章（绿: 正常 / 灰: 未登录 / 红: 账号异常+原因提示）**、绑定博主数、每日配额、去重开关、启用开关、快捷操作
   - 工具栏：`同步比特浏览器窗口`、`批量检测账号状态`、`导入配置`、`导出配置`
   - 右键菜单：编辑配置、检测状态、在比特浏览器中打开、查看历史视频、启用/禁用、删除
   - 编辑弹窗：基础信息、TikTok 博主列表（`secUid` 每行一个）、配额设置、去重独立开关与参数、YouTube 发布选项覆盖
3. **历史存量视频库（Backlog Manager）**
   - 左侧/顶部筛选：选择 TikTok 博主或浏览器窗口 + `拉取/刷新历史视频` 按钮
   - 列表/卡片视图：视频封面缩略图、标题、时长、发布时间、播放/点赞数据、状态、目标浏览器账号下拉框
   - 批量操作栏：全选/反选、按播放量/时长/时间筛选、批量勾选「加入发布队列」/「跳过不发」、批量修改「目标发布账号」
4. **TikTok `secUid` 获取工具**
   - 批量输入框 + 代理/并发配置 + 开始获取 + 结果表 + 「一键复制全部」+「一键添加到指定窗口」
5. **任务队列与发布历史（Queue & History）**
   - Tab 1（实时队列）：排队中、下载中（进度条）、去重中（进度条）、上传中、失败任务（支持一键重试/取消/插队）
   - Tab 2（发布记录）：发布时间、源 TikTok 视频链接、目标窗口/频道、发布后的 YouTube Shorts 链接、是否启用去重、状态、错误原因与错误截图查看
6. **系统设置（Settings）**
   - 比特浏览器 API 地址与连接测试
   - 全局代理设置与连通性测试、可选 TikTok Cookie
   - 全局默认去重参数（画中画/抽帧/转场/锐化/镜像/扫光/移动水印）
   - 全局默认 YouTube 发布选项与可选 OpenAI 改写配置
   - 并发窗口数、监控轮询间隔、FFmpeg 路径检测、缓存清理策略

---

## 5. 推荐技术栈与项目架构

为了让界面高度现代美观（尤其支持历史视频缩略图网格筛选与彩色实时日志流）、同时又能轻松打包为单一 Windows EXE，推荐采用以下成熟架构：

- **推荐技术方案**：
  - **后端核心**：Python 3.11+（`FastAPI` + `Uvicorn` + `WebSocket` 实时推送日志与任务进度 + `SQLite` + `APScheduler` / 异步调度器）
  - **桌面外壳**：`pywebview`（调用 Windows 原生 WebView2 渲染，包体极轻、无 Electron 百兆冗余，单窗口桌面体验，支持最小化托盘/原生弹窗）
  - **前端界面**：现代轻量单页应用（React + TailwindCSS + Vite 编译产物内嵌进 EXE，或原生 ESM + Tailwind；样式精致、响应式流畅）
  - **浏览器自动化**：`playwright`（仅使用 `connect_over_cdp` 连接比特浏览器已打开的 Chrome 实例，**不下载也不打包 Playwright 浏览器二进制**）
  - **视频采集**：`yt-dlp` + `httpx`（支持 HTTP/SOCKS5 代理）+ Playwright 兜底解析
  - **视频去重**：`FFmpeg` / `FFprobe` + `numpy` + `Pillow`（支持随包携带精简 `ffmpeg.exe`/`ffprobe.exe` 或自动检测系统/同级 `tools/ffmpeg/bin/` 目录）
  - **EXE 打包**：`PyInstaller`（提供 `scripts/build.ps1` 一键编译前端并打包输出到 `dist/`，支持单目录/单文件模式）

> 注：如果云端开发更偏好 `PySide6 + QFluentWidgets` 纯桌面框架也可以，但必须保证「历史视频封面网格批量勾选、实时彩色日志流、现代化美观交互」的体验不打折扣。整体更推荐 **Python + FastAPI + React/Tailwind + PyWebView**，研发效率高且界面质感最好。

### 推荐目录结构
```text
zidongbanyun/
├── docs/
│   ├── SPEC.md                  # 本规格说明书
│   └── reference_dedup.py       # 提取自本地 quzimu 的去重引擎 & 无水印选流参考代码
├── backend/
│   ├── main.py                  # 应用入口（启动本地 FastAPI + PyWebView 桌面窗体）
│   ├── config.py                # 路径与全局默认配置
│   ├── db/
│   │   ├── database.py          # SQLite 初始化与迁移
│   │   └── models.py            # 窗口配置、博主、视频、任务队列、历史记录模型
│   ├── adapters/
│   │   ├── browser_base.py      # 指纹浏览器抽象基类
│   │   └── bitbrowser.py        # 比特浏览器本地 API 封装
│   ├── services/
│   │   ├── tiktok_service.py    # secUid 批量获取、作品列表抓取、无水印下载
│   │   ├── dedup_engine.py      # 复刻 quzimu 的 6 阶段 FFmpeg 去重引擎
│   │   ├── youtube_uploader.py  # Playwright CDP 接管：账号状态检测 + Shorts 自动上传
│   │   ├── scheduler.py         # 实时监控轮询 + 历史存量每日 N 条配额调度 + 并发池
│   │   └── llm_rewriter.py      # 可选 OpenAI 兼容标题/描述改写服务
│   └── api/
│       ├── routes_profiles.py   # 窗口管理、导入导出、账号状态检测 API
│       ├── routes_tiktok.py     # secUid 获取、历史视频拉取与勾选分发 API
│       ├── routes_tasks.py      # 监控启停、任务队列、历史记录 API
│       ├── routes_settings.py   # 系统设置与连通性测试 API
│       └── ws_logs.py           # WebSocket 实时彩色日志与进度推送
├── frontend/                    # React + Vite + TailwindCSS 现代化界面
├── scripts/
│   └── build.ps1                # 一键构建前端 + PyInstaller 打包 Windows EXE
├── tests/                       # 单元测试（去重参数与滤镜、配额调度、防重约束、API）
└── requirements.txt
```

---

## 6. 关键工程与验收标准

开发完成后需满足以下验收清单：

1. **无授权锁 & 便携运行**：双击生成的 EXE 直接打开现代化桌面界面，无任何授权码弹窗；所有数据自动读写同级 `data/` 目录。
2. **比特浏览器联动与状态检测准确**：
   - 能成功拉取本地比特浏览器窗口列表并绑定配置。
   - 能正确区分并展示 `正常`、`未登录`、`账号异常` 三种状态，并记录具体异常信息。
3. **`secUid` 获取可用**：通过本地代理批量输入 TikTok 用户名能稳定返回 `secUid` 和作品数，并支持一键绑定到窗口。
4. **双模式搬运准确无重复**：
   - 新视频实时监控自动触发下载并上传，不重复搬运历史视频。
   - 历史视频可加载封面与元数据、支持批量勾选要发/不发、支持指定目标浏览器账号、严格遵守「每日 N 条」存量配额与时间窗口。
   - 同一账号对同一视频有数据库唯一性防重；失败任务不误标为已发布。
5. **去重引擎可开关且音画同步**：
   - 默认关闭（原片直传）；开启后完整支持 `quzimu` 的 6 项去重能力，NVENC 失败自动回退 `libx264`，输出视频音画同步、元数据已清除、无僵尸 FFmpeg 进程残留。
6. **YouTube Shorts 上传稳定可靠**：
   - 默认沿用原标题、直接公开、默认勾选「非面向儿童」；所有扩展选项可配置生效。
   - 上传失败自动保留页面截图并记录明确报错日志。
7. **自动化测试与构建验证**：
   - 核心模块（SQLite 防重、配额调度器、去重滤镜生成、配置导入导出、BitBrowser/YouTube mock 流程）具备完整 `pytest` 单元测试并通过。
   - 提供完整可用的 `scripts/build.ps1` 打包脚本与 `README.md` 使用说明。
