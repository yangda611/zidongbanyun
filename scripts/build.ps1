<#
.SYNOPSIS
    一键构建 zidongbanyun 前端并打包为现代化 Windows 桌面 EXE（无需授权锁、便携 data/ 目录）。

.DESCRIPTION
    1. 自动构建 React + Vite + TailwindCSS 前端产物到 frontend/dist
    2. 检查并安装 Python 依赖与 PyInstaller（不下载也不打包 Playwright 浏览器内核，显著减小体积）
    3. 使用 PyInstaller 打包输出到 dist/zidongbanyun.exe（默认单文件模式；可传 -OneDir 切换单目录模式）
    4. 若存在 tools/ffmpeg/，自动同步到输出目录以便离线便携运行

.EXAMPLE
    .\scripts\build.ps1
    .\scripts\build.ps1 -OneDir
    .\scripts\build.ps1 -SkipFrontend
#>

[CmdletBinding()]
param(
    [switch]$OneDir,
    [switch]$SkipFrontend,
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  zidongbanyun Windows EXE 一键构建脚本" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# 1. Build React Frontend
if (-not $SkipFrontend) {
    Write-Host "`n[1/4] 正在编译 React 前端 (frontend/dist)..." -ForegroundColor Yellow
    Push-Location (Join-Path $RepoRoot "frontend")
    try {
        if (-not (Test-Path "node_modules")) {
            npm ci
            if ($LASTEXITCODE -ne 0) { npm install }
        }
        npm run build
        if ($LASTEXITCODE -ne 0) {
            throw "前端构建失败，请检查 Node.js (>= 18) 环境。"
        }
    }
    finally {
        Pop-Location
    }
}

$FrontendDist = Join-Path $RepoRoot "frontend\dist"
if (-not (Test-Path (Join-Path $FrontendDist "index.html"))) {
    throw "未找到 frontend/dist/index.html，请先构建前端。"
}

# 2. Prepare Python venv & PyInstaller
Write-Host "`n[2/4] 正在检查 Python 环境与依赖..." -ForegroundColor Yellow
$VenvDir = Join-Path $RepoRoot ".venv_build"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$VenvPip = Join-Path $VenvDir "Scripts\pip.exe"

if (-not (Test-Path $VenvPy)) {
    & $PythonExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "创建 Python 虚拟环境失败。" }
}

& $VenvPy -m pip install --upgrade pip -q
& $VenvPip install -r (Join-Path $RepoRoot "requirements.txt") -q
& $VenvPip install pyinstaller -q
if ($LASTEXITCODE -ne 0) { throw "安装 Python 依赖或 PyInstaller 失败。" }

# 3. Run PyInstaller (without Playwright bundled browsers)
Write-Host "`n[3/4] 正在使用 PyInstaller 打包 Windows 桌面应用..." -ForegroundColor Yellow
$ModeFlag = if ($OneDir) { "--onedir" } else { "--onefile" }

$PyInstallerArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--windowed",
    $ModeFlag,
    "--name", "zidongbanyun",
    "--add-data", "$FrontendDist;frontend/dist",
    "--hidden-import", "uvicorn.logging",
    "--hidden-import", "uvicorn.loops",
    "--hidden-import", "uvicorn.loops.auto",
    "--hidden-import", "uvicorn.protocols",
    "--hidden-import", "uvicorn.protocols.http",
    "--hidden-import", "uvicorn.protocols.http.auto",
    "--hidden-import", "uvicorn.protocols.websockets",
    "--hidden-import", "uvicorn.protocols.websockets.auto",
    "--hidden-import", "uvicorn.lifespan",
    "--hidden-import", "uvicorn.lifespan.on",
    "--hidden-import", "playwright.async_api",
    "--hidden-import", "webview",
    "--collect-submodules", "yt_dlp",
    "--exclude-module", "tkinter",
    "--exclude-module", "matplotlib",
    "--exclude-module", "scipy",
    (Join-Path $RepoRoot "backend\main.py")
)

& $VenvPy @PyInstallerArgs
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败。" }

# 4. Copy optional local FFmpeg binaries if present
Write-Host "`n[4/4] 正在整理输出目录..." -ForegroundColor Yellow
$OutBase = if ($OneDir) { Join-Path $RepoRoot "dist\zidongbanyun" } else { Join-Path $RepoRoot "dist" }
$LocalFfmpeg = Join-Path $RepoRoot "tools\ffmpeg"
if (Test-Path $LocalFfmpeg) {
    $TargetFfmpeg = Join-Path $OutBase "tools\ffmpeg"
    New-Item -ItemType Directory -Force -Path $TargetFfmpeg | Out-Null
    Copy-Item -Recurse -Force (Join-Path $LocalFfmpeg "*") $TargetFfmpeg
    Write-Host "已将内置 tools/ffmpeg 复制到输出目录。" -ForegroundColor Green
}

$ExePath = if ($OneDir) { Join-Path $OutBase "zidongbanyun.exe" } else { Join-Path $OutBase "zidongbanyun.exe" }
Write-Host "`n============================================================" -ForegroundColor Green
Write-Host "  打包完成！输出文件: $ExePath" -ForegroundColor Green
Write-Host "  首次双击运行后，所有数据库/日志/缓存将自动生成在同级 data/ 目录。" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Green
