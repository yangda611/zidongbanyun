<#
.SYNOPSIS
    一键构建 T2Y 前端并打包为 Windows 桌面应用（便携 data/ 目录，支持自动检查更新）。

.DESCRIPTION
    1. 自动使用 npm.cmd 构建 React + Vite + TailwindCSS 前端产物到 frontend/dist
    2. 检查并安装 Python 依赖与 PyInstaller（不下载也不打包 Playwright 浏览器内核，显著减小体积）
    3. 默认使用仓库根目录下便携的 zidongbanyun.spec 打包单目录版 dist/zidongbanyun/zidongbanyun.exe（支持应用内自动更新且绝不污染 .spec）；可传 -OneFile 切换单文件模式
    4. 重建前自动备份并恢复已有 dist/zidongbanyun/data 与 tools，绝不误删本地数据库与 FFmpeg

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\build.ps1
    powershell -ExecutionPolicy Bypass -File .\scripts\build.ps1 -OneFile
    powershell -ExecutionPolicy Bypass -File .\scripts\build.ps1 -PipIndexUrl https://mirrors.aliyun.com/pypi/simple
#>

[CmdletBinding()]
param(
    [switch]$OneDir,
    [switch]$OneFile,
    [switch]$SkipFrontend,
    [string]$PythonExe = "python",
    [string]$PipIndexUrl = ""
)

if ($OneDir -and $OneFile) {
    throw "不能同时指定 -OneDir 和 -OneFile。"
}

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  T2Y (zidongbanyun) Windows 桌面版一键构建脚本" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# 1. Build React Frontend (use npm.cmd to avoid ExecutionPolicy blocking npm.ps1)
if (-not $SkipFrontend) {
    Write-Host "`n[1/4] 正在编译 React 前端 (frontend/dist)..." -ForegroundColor Yellow
    $NpmCmd = if (Get-Command "npm.cmd" -ErrorAction SilentlyContinue) { "npm.cmd" } else { "npm" }
    Push-Location (Join-Path $RepoRoot "frontend")
    try {
        if (-not (Test-Path "node_modules")) {
            & $NpmCmd ci
            if ($LASTEXITCODE -ne 0) { & $NpmCmd install }
        }
        & $NpmCmd run build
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

$PipMirrorArgs = @()
if ($PipIndexUrl -and $PipIndexUrl.Trim()) {
    $PipMirrorArgs = @("-i", $PipIndexUrl.Trim())
    Write-Host "使用自定义 PyPI 镜像源: $PipIndexUrl" -ForegroundColor DarkCyan
}

& $VenvPy -m pip install --upgrade pip -q @PipMirrorArgs
if ($LASTEXITCODE -ne 0) { throw "升级 pip 失败。国内网络可传 -PipIndexUrl https://mirrors.aliyun.com/pypi/simple" }
& $VenvPip install -r (Join-Path $RepoRoot "requirements.txt") -q @PipMirrorArgs
if ($LASTEXITCODE -ne 0) { throw "安装 requirements.txt 依赖失败。国内网络可传 -PipIndexUrl https://mirrors.aliyun.com/pypi/simple" }
& $VenvPip install pyinstaller -q @PipMirrorArgs
if ($LASTEXITCODE -ne 0) { throw "安装 PyInstaller 失败。国内网络可传 -PipIndexUrl https://mirrors.aliyun.com/pypi/simple" }

# 3. Acquire cross-process mutex on output root, preserve data/ & tools inside try/finally, run PyInstaller
Write-Host "`n[3/4] 正在使用 PyInstaller 打包 Windows 桌面应用..." -ForegroundColor Yellow
$OutBase = if ($OneFile) { Join-Path $RepoRoot "dist" } else { Join-Path $RepoRoot "dist\zidongbanyun" }
$DistDir = Join-Path $RepoRoot "dist"
$BackupTag = (Get-Date -Format "yyyyMMdd_HHmmss") + "_" + [Guid]::NewGuid().ToString("N").Substring(0, 6)
$PreserveBackup = Join-Path $DistDir "_preserve_backup_$BackupTag"
$MovedSubdirs = New-Object System.Collections.Generic.List[string]

$sha = [System.Security.Cryptography.SHA256]::Create()
$hashBytes = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($DistDir.ToLowerInvariant()))
$hashHex = ([System.BitConverter]::ToString($hashBytes) -replace '-', '').Substring(0, 20)
$sha.Dispose()
$BuildMutex = New-Object System.Threading.Mutex($false, "Local\T2Y_Build_$hashHex")
$HasBuildMutex = $false
try {
    $HasBuildMutex = $BuildMutex.WaitOne(0)
    if (-not $HasBuildMutex) {
        throw "检测到另一个打包进程正在操作 $DistDir，请等待其完成后重试（已中止以防并发损坏数据库）。"
    }

    if (-not $OneFile -and (Test-Path -LiteralPath $DistDir)) {
        $staleBackups = @(Get-ChildItem -LiteralPath $DistDir -Directory -Filter "_preserve_backup*" -ErrorAction SilentlyContinue)
        if ($staleBackups.Count -gt 0) {
            $names = ($staleBackups | ForEach-Object { $_.FullName }) -join "; "
            throw "检测到上次中断遗留的保护备份目录（绝不会自动删除以防丢失数据库）: $names。请先人工核对并恢复后再重建。"
        }
    }

    if (-not $OneFile -and (Test-Path -LiteralPath $OutBase)) {
        foreach ($sub in @("data", "tools")) {
            $src = Join-Path $OutBase $sub
            if (Test-Path -LiteralPath $src) {
                if (-not (Test-Path -LiteralPath $PreserveBackup)) {
                    New-Item -ItemType Directory -Force -Path $PreserveBackup | Out-Null
                }
                Move-Item -LiteralPath $src -Destination (Join-Path $PreserveBackup $sub)
                $MovedSubdirs.Add($sub)
                Write-Host "已保护现有目录: $src -> $PreserveBackup\$sub" -ForegroundColor DarkCyan
            }
        }
    }

    if (-not $OneFile) {
        $SpecPath = Join-Path $RepoRoot "zidongbanyun.spec"
        if (-not (Test-Path -LiteralPath $SpecPath)) {
            throw "未找到 $SpecPath"
        }
        & $VenvPy -m PyInstaller --noconfirm --clean $SpecPath
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败。" }
        $DotNetCfg = Join-Path $RepoRoot "assets\zidongbanyun.exe.config"
        if (-not (Test-Path -LiteralPath $DotNetCfg)) {
            throw "缺少 .NET 宿主配置文件: $DotNetCfg"
        }
        Copy-Item -LiteralPath $DotNetCfg -Destination (Join-Path $OutBase "zidongbanyun.exe.config") -Force
    } else {
        $IconPath = Join-Path $RepoRoot "assets\app.ico"
        $PyInstallerArgs = @(
            "-m", "PyInstaller",
            "--noconfirm",
            "--clean",
            "--windowed",
            "--onefile",
            "--specpath", $env:TEMP,
            "--name", "zidongbanyun",
            "--paths", $RepoRoot,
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
            "--hidden-import", "pystray._win32",
            "--collect-submodules", "yt_dlp",
            "--exclude-module", "tkinter",
            "--exclude-module", "matplotlib",
            "--exclude-module", "scipy"
        )
        if (Test-Path -LiteralPath $IconPath) {
            $PyInstallerArgs += @("--icon", $IconPath, "--add-data", "$IconPath;assets")
        }
        $PyInstallerArgs += (Join-Path $RepoRoot "backend\main.py")
        & $VenvPy @PyInstallerArgs
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败。" }
        $DotNetCfg = Join-Path $RepoRoot "assets\zidongbanyun.exe.config"
        if (Test-Path -LiteralPath $DotNetCfg) {
            Copy-Item -LiteralPath $DotNetCfg -Destination (Join-Path $RepoRoot "dist\zidongbanyun.exe.config") -Force
        }
    }
}
finally {
    if (-not $OneFile -and $MovedSubdirs.Count -gt 0 -and (Test-Path -LiteralPath $PreserveBackup)) {
        if (-not (Test-Path -LiteralPath $OutBase)) { New-Item -ItemType Directory -Force -Path $OutBase | Out-Null }
        $allRestored = $true
        foreach ($sub in $MovedSubdirs) {
            $bak = Join-Path $PreserveBackup $sub
            if (Test-Path -LiteralPath $bak) {
                $dst = Join-Path $OutBase $sub
                try {
                    if (Test-Path -LiteralPath $dst) { Remove-Item -LiteralPath $dst -Recurse -Force }
                    Move-Item -LiteralPath $bak -Destination $dst
                } catch {
                    $allRestored = $false
                    Write-Warning "恢复 $bak 到 $dst 失败，已保留备份目录: $($_.Exception.Message)"
                }
            }
        }
        if ($allRestored -and @(Get-ChildItem -LiteralPath $PreserveBackup -Force).Count -eq 0) {
            Remove-Item -LiteralPath $PreserveBackup -Force -ErrorAction SilentlyContinue
        }
    }
    if ($HasBuildMutex) {
        try { $BuildMutex.ReleaseMutex() } catch {}
    }
    $BuildMutex.Dispose()
}

# 4. Copy optional repo tools/ffmpeg binaries if present and not already restored
Write-Host "`n[4/4] 正在整理输出目录..." -ForegroundColor Yellow
$LocalFfmpeg = Join-Path $RepoRoot "tools\ffmpeg"
$TargetFfmpeg = Join-Path $OutBase "tools\ffmpeg"
if ((Test-Path $LocalFfmpeg) -and -not (Test-Path (Join-Path $TargetFfmpeg "bin\ffmpeg.exe"))) {
    New-Item -ItemType Directory -Force -Path $TargetFfmpeg | Out-Null
    Copy-Item -Recurse -Force (Join-Path $LocalFfmpeg "*") $TargetFfmpeg
    Write-Host "已将内置 tools/ffmpeg 复制到输出目录。" -ForegroundColor Green
}

$ExePath = Join-Path $OutBase "zidongbanyun.exe"
Write-Host "`n============================================================" -ForegroundColor Green
Write-Host "  打包完成！输出文件: $ExePath" -ForegroundColor Green
Write-Host "  首次双击运行后，所有数据库/日志/缓存将自动生成在同级 data/ 目录。" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Green
