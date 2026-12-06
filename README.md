# T2Y · 自动搬运控制台

TikTok → YouTube Shorts 多账号自动化监控与搬运 Windows 桌面应用（绿色便携、无授权锁、内置 GitHub Releases 自动更新）。

---

## 核心特性

1. **绿色便携 & 应用内自动更新**
   - 所有配置、SQLite 数据库（`zidongbanyun.db`）、日志、缓存与错误截图统一保存在程序同级 `data/`；便携 FFmpeg 保存在 `tools/ffmpeg/`。
   - 支持类似 v2rayN 的 **GitHub Releases 自动检查更新 + 一键下载、SHA-256 校验、静默替换并自动重启**（严格保留 `data/` 和 `tools/`）。
2. **比特浏览器联动 & 无头常驻复用**
   - 默认对接 **比特浏览器（BitBrowser）本地 API**（`http://127.0.0.1:54345`），自动同步窗口并检测 YouTube Studio 账号状态（正常 / 未登录 / 异常）。
   - 默认开启**无头静默运行（`--headless=new`）**并常驻复用后台会话，日常轮询与发布每天仅消耗 1 次打开额度；需要人工登录时点击「打开浏览器」仍会弹出可见窗口。
3. **TikTok 批量解析、历史存量与实时监控**
   - 内置 **TikTok 获取助手**：支持用户名 / `@username` / 主页链接批量解析 `secUid` 并一键绑定窗口。
   - **双通道调度**：实时监控自动建基线防泛洪（自动爬取间隔可配，默认 30 分钟）；历史存量库支持多维度筛选、试跑演练（Dry-Run 本地预览不上传）与按窗口配额定量错峰发布。
   - SQLite `published_guard` 联合主键严格防重；优先复用本地已校验原片缓存，失败绝不误标已发布。
4. **突破 50 MB 限制的 YouTube Shorts 自动上传**
   - 通过 CDP `DOM.setFileInputFiles` 直接注入本地视频文件路径，支持大体积 4K 短片直接上传；
   - 支持公开 / 不公开列出 / 私享 / 定时发布、标题模板、敏感词替换、可选 LLM 改写（默认关闭）、可选 6 阶段 FFmpeg 二创去重（默认关闭，支持 NVENC 加速与自动回退 `libx264`）以及失败现场截图查看。

---

## 目录结构

```text
zidongbanyun/
├── .github/workflows/release.yml   # GitHub Actions 自动构建与发布 Release
├── assets/app.ico                  # 应用图标
├── backend/
│   ├── main.py                     # 桌面入口（FastAPI + PyWebView + 系统托盘）
│   ├── app.py                      # FastAPI 应用工厂与前端托管
│   ├── config.py                   # 便携路径与默认设置
│   ├── version.py                  # 应用版本号与 Release 仓库配置
│   ├── adapters/                   # 比特浏览器本地 API 适配器
│   ├── api/                        # REST API 与 WebSocket 日志流
│   ├── db/                         # SQLite 持久化、防重与数据模型
│   └── services/                   # TikTok 采集、FFmpeg 去重、YouTube 上传、调度器、自动更新
├── frontend/                       # React 18 + TailwindCSS + Vite 桌面 UI
├── scripts/                        # 本地开发与 Windows 打包脚本
├── tests/                          # pytest 自动化测试套件
├── zidongbanyun.spec               # PyInstaller 打包配置
└── requirements.txt
```

---

## 本地开发与测试

```powershell
# 1. 创建虚拟环境并安装后端依赖
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 2. 构建前端
cd frontend
npm.cmd ci
npm.cmd test
npm.cmd run build
cd ..

# 3. 运行测试与启动应用
pytest -q
python -m backend.main
```

或直接双击 [scripts/run_dev.bat](scripts/run_dev.bat) 一键本地运行。

---

## 打包与发布新版本（GitHub Releases）

- **自动发布（推荐）**：提交并推送代码后打版本标签即可自动构建并发布 Release，所有已安装的 T2Y 客户端打开会自动提示更新：
  ```powershell
  git tag v1.0.1
  git push origin v1.0.1
  ```
  也可在 GitHub 仓库 **Actions → Build & Release Windows Desktop App → Run workflow** 中手动填入版本号一键发版。
- **本地打包**：双击 [scripts/build.bat](scripts/build.bat) 或运行 `pyinstaller --noconfirm --clean zidongbanyun.spec`。
