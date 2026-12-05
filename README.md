# zidongbanyun · TikTok → YouTube Shorts 多账号自动化监控搬运桌面应用

> 公司内部多账号短视频矩阵自动化运营桌面软件：**无授权锁、绿色便携、单一现代化 Windows EXE**，整合比特浏览器管理、YouTube 账号健康检测、TikTok `secUid` 批量获取、新视频实时监控 + 历史存量可视化勾选定量分发、可选 6 阶段 FFmpeg 二创去重与 YouTube Shorts 自动上传全链路。

---

## 核心特性

1. **绿色便携 & 无授权锁**
   - 双击 EXE 即开即用，无需激活码或联网授权验证。
   - 所有配置、SQLite 数据库（`zidongbanyun.db`）、每日日志、下载与去重缓存、错误截图均自动保存在运行目录同级 `data/` 下。

2. **比特浏览器联动与 YouTube 账号健康检测**
   - 默认对接 **比特浏览器（BitBrowser）本地 API**（默认 `http://127.0.0.1:54345`），并抽象 `BrowserAdapter` 适配层，方便后续扩展 AdsPower / Hubstudio。
   - 手动登录防风控，支持**单窗口检测**与**批量一键检测** YouTube Studio 状态，准确区分：
     - **正常（绿）**：成功进入 YouTube Studio 仪表盘并检测到上传入口与频道名称；
     - **未登录（灰）**：页面重定向至 Google 登录页；
     - **账号异常（红）**：停用/封禁、触发安全验证/验证码、上传受限、代理不可达/超时等，并保存具体异常原因摘要。
   - 支持右键「在比特浏览器中打开」人工处理，以及**配置 JSON 一键导入导出**。

3. **内置 TikTok `secUid` 批量获取与无水印采集**
   - 批量粘贴纯用户名（`gossip.hot94`）、`@username` 或主页链接，走本地 HTTP/SOCKS5 代理（及可选 TikTok Cookie）并发解析 `secUid` 与作品数，支持一键复制或**一键绑定到指定指纹浏览器窗口**。
   - 下载严格复用经过验证的无水印 MP4 选流策略（过滤 `download` / `watermark` / `unplayable` 流，优先 ≤1080p H.264 `play` 流，体积上限 256 MiB），并通过 `ffprobe` + 解码校验完整性。

4. **双模式内容调度 + 数据库唯一防重**
   - **通道 A（实时新视频）**：首次轮询自动建立监控基线（避免历史视频泛洪），后续发现新作品自动高优先级入队搬运。
   - **通道 B（历史存量精细勾选 & 每日 N 条配额）**：支持拉取历史视频列表，带封面缩略图网格/列表可视化勾选「要发 / 不发」，支持**单条或批量修改目标指纹浏览器账号**（实现 1 个博主拆分发往多个 YouTube 账号），严格按每个窗口的「每日存量条数 N + 每日总上限 + 允许发布时间窗 + 最小发布间隔±抖动」定量分发。
   - SQLite `published_guard(target_browser_id, tiktok_video_id)` 联合主键防重；**上传失败绝不误标为已发布**，支持自动重试与人工一键重试。

5. **可选 6 阶段 FFmpeg 二创去重引擎（默认关闭）**
   - **默认关闭**（下载无水印原片直传）；可在全局或单个窗口开启，完整支持：
     1. 偶数分辨率归一化 + 锐化/对比度/饱和度微调 + 可选水平镜像
     2. 精准抽帧 + `atempo` 毫秒级音画同步
     3. 分段叠化转场（`xfade` + `acrossfade`）
     4. 超低透明度风景画中画（程序内置 3 套无缝循环风景素材，支持自定义 MP4）
     5. 可选斜向柔和扫光（`screen` 混合）
     6. 可选动态移动中文水印（Pillow 渲染阴影透明 PNG，`tl_br` / `tr_bl` / `drift`）
   - 自动 `-map_metadata -1` 清除原文件元数据改 MD5；启动探测 **NVIDIA NVENC (`h264_nvenc`)** 硬件加速，不可用或失败时自动无缝回退 `libx264`；Windows 下使用 Job Object 管理子进程，彻底杜绝僵尸 `ffmpeg.exe`。

6. **YouTube Shorts 自动上传 & 错误现场截图**
   - **默认行为**：沿用 TikTok 原标题（清理换行并截断 ≤100 字符）、**直接公开（Public）**、勾选**「否，内容并非面向儿童」**。
   - 全部高级选项可配：移除 `@提及`、追加 `#Shorts`、前后缀、敏感词替换、描述模板（`{origin_title}`, `{author}`, `{hashtags}`）、可选 OpenAI 兼容大模型改写（默认关闭）、不公开/私享/定时发布、AI 创作声明、固定标签、本地文件夹自动上传、最大并发窗口数（默认 2）、自动关窗与缓存清理。
   - 上传失败或页面变更时自动截取现场页面保存到 `data/error_screenshots/`，可在界面直接点击查看。

---

## 目录结构

```text
zidongbanyun/
├── docs/
│   ├── SPEC.md                    # 产品需求与技术规格说明书
│   └── reference_dedup.py         # 去重算法与无水印选流参考实现
├── backend/
│   ├── main.py                    # 桌面应用入口（FastAPI + PyWebView）
│   ├── app.py                     # FastAPI 应用工厂与静态前端托管
│   ├── config.py                  # 便携数据目录与默认配置
│   ├── db/
│   │   ├── database.py            # SQLite 持久化与唯一防重约束
│   │   └── models.py              # Pydantic 数据模型
│   ├── adapters/
│   │   ├── browser_base.py        # 指纹浏览器抽象基类
│   │   └── bitbrowser.py          # 比特浏览器本地 API 适配器
│   ├── services/
│   │   ├── tiktok_service.py      # secUid 批量获取、作品抓取、无水印下载
│   │   ├── dedup_engine.py        # 6 阶段 FFmpeg 去重引擎 + NVENC 回退
│   │   ├── youtube_uploader.py    # Playwright CDP 账号检测 & Shorts 上传
│   │   ├── scheduler.py           # 实时监控 + 每日存量配额调度 + 并发池
│   │   ├── llm_rewriter.py        # 可选 OpenAI 兼容标题/描述改写
│   │   └── log_bus.py             # 实时彩色日志与 WebSocket 广播
│   └── api/                       # REST API 与 WebSocket 路由
├── frontend/                      # React 18 + TailwindCSS + Vite 桌面 UI
├── scripts/
│   └── build.ps1                  # Windows 一键构建前端与打包 EXE 脚本
├── tests/                         # pytest 单元与集成测试套件
└── requirements.txt
```

---

## 纯小白 3 分钟极速上手指南

1. **打开比特浏览器**：先启动 [比特浏览器（BitBrowser）](https://www.bitbrowser.cn/) 客户端，并保持在后台运行。
2. **启动本软件**：双击打包好的 `zidongbanyun.exe`（或开发模式下直接双击 [scripts/run_dev.bat](scripts/run_dev.bat)）。
3. **跟着首页「新手 5 步快速上手向导」点完即可**：
   - **第 1 步（环境体检）**：在「系统设置」填入本地代理（支持一键填入 Clash `7897` / v2rayN `10809`），并确认 FFmpeg 已就绪（将 `ffmpeg.exe` 与 `ffprobe.exe` 放到程序同级 `tools/ffmpeg/bin/` 目录或安装到系统 PATH）。
   - **第 2 步（同步窗口）**：点「一键同步窗口」，自动拉取比特浏览器里的所有账号窗口。
   - **第 3 步（登录检测）**：对灰色「未登录」的窗口，点右侧「在比特浏览器中打开」手动登录 YouTube，再点「批量检测账号状态」变绿即可。
   - **第 4 步（绑定博主）**：打开「secUid 获取工具」，直接粘贴 TikTok 用户名（如 `@khaby.lame`）或主页链接，点获取后「一键绑定到指定窗口」。
   - **第 5 步（开始搬运）**：
     - 想**自动追新**：直接回首页点「启动全自动任务」（首次会自动记录基线，绝不把老视频一股脑全发出去）。
     - 想**慢慢搬老视频**：打开「历史存量视频库」拉取历史作品，看封面勾选「要发」，系统会严格按每个账号的每日配额和时间窗自动错峰发布。

---

## 本地开发与运行

### 1. 环境准备
- Python 3.11+（支持 3.13）
- Node.js 18+
- **FFmpeg & FFprobe（必需）**：无水印下载校验与视频去重均依赖它。请加入系统 `PATH`，或将 `ffmpeg.exe` + `ffprobe.exe` 放到仓库根目录 `tools/ffmpeg/bin/`，或在软件「系统设置」中手动指定。
- Windows 运行环境需安装 [比特浏览器（BitBrowser）](https://www.bitbrowser.cn/) 并保持客户端运行（WebView2 在 Win10/Win11 已内置）。

### 2. 一键本地运行（推荐小白）

直接双击仓库里的 `scripts\run_dev.bat`，脚本会自动创建虚拟环境、安装依赖、构建前端并启动桌面窗口。

或手动命令行执行：

```bash
# 安装后端依赖（注意：无需运行 playwright install，程序仅通过 CDP 接管比特浏览器）
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -i https://mirrors.aliyun.com/pypi/simple -r requirements.txt

# 构建前端静态资源（Windows PowerShell 如遇策略限制请用 npm.cmd）
cd frontend
npm.cmd ci
npm.cmd run build
cd ..
```

### 3. 启动应用

```bash
# 桌面窗口模式（Windows 推荐，启动原生 WebView2 窗体）
python -m backend.main

# 或纯 Web 服务模式（浏览器访问 http://127.0.0.1:18765）
python -m backend.main --web-only --port 18765
```

---

## Windows 一键打包 EXE

- **最简单方式（推荐纯小白）**：直接双击仓库里的 `scripts\build.bat`（自动绕过 Windows PowerShell 执行策略并使用国内镜像加速）。
- **PowerShell 命令行方式**：

```powershell
# 默认打包为单文件 dist\zidongbanyun.exe
powershell -ExecutionPolicy Bypass -File .\scripts\build.ps1 -PipIndexUrl https://mirrors.aliyun.com/pypi/simple

# 或打包为单目录模式（启动更快）
powershell -ExecutionPolicy Bypass -File .\scripts\build.ps1 -OneDir -PipIndexUrl https://mirrors.aliyun.com/pypi/simple
```

> **提示**：为了实现真正的“复制给同事双击即用”，打包前请将 Windows 版 `ffmpeg.exe` 与 `ffprobe.exe` 放入仓库根目录 `tools/ffmpeg/bin/`，脚本会自动随包复制至 `dist/tools/ffmpeg/bin/`。

---

## 运行自动化测试

```bash
pytest -v
```

测试套件涵盖：
- 6 阶段 FFmpeg 去重参数规范化、滤镜链构建、NVENC 回退，以及**真实 FFmpeg 端到端视频生成 → 去重 → 音画同步与元数据清除校验**
- TikTok 无水印流选择算法（`playback_format`）、用户名解析与 Shorts 过滤
- SQLite `published_guard` 严格防重、失败不误标已发布、JSON 导入导出
- 实时监控基线防泛洪、历史存量每日 N 条配额 / 时间窗 / 最小间隔 / 跨账号分配调度
- YouTube Studio 账号 3 种状态判定、标题元数据规则、FastAPI REST 与 WebSocket 全流程集成测试
