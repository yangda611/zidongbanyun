@echo off
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 首次运行，正在创建 Python 虚拟环境...
    python -m venv .venv
    if %ERRORLEVEL% neq 0 ( pause & exit /b %ERRORLEVEL% )
)

if not exist ".venv\.deps_installed" (
    echo [1/3] 正在安装 Python 依赖（使用阿里云镜像）...
    .venv\Scripts\python.exe -m pip install -i https://mirrors.aliyun.com/pypi/simple -r requirements.txt
    if %ERRORLEVEL% neq 0 (
        echo [错误] 依赖安装失败，请检查网络后重试。
        pause
        exit /b %ERRORLEVEL%
    )
    echo ok > ".venv\.deps_installed"
)

if not exist "frontend\dist\index.html" (
    echo [2/3] 正在首次编译前端界面...
    pushd frontend
    if not exist "node_modules" (
        call npm.cmd ci || call npm.cmd install
    )
    call npm.cmd run build
    popd
)

echo [3/3] 正在启动 zidongbanyun 桌面应用...
.venv\Scripts\python.exe -m backend.main %*
if %ERRORLEVEL% neq 0 pause
