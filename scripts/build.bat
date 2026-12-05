@echo off
chcp 65001 >nul
echo ============================================================
echo   zidongbanyun Windows 一键打包工具（小白双击版）
echo ============================================================
echo.
echo 默认使用阿里云 PyPI 镜像加速依赖下载，自动绕过 PowerShell 执行策略限制。
echo 如需打包为单目录版（启动更快），可在命令行运行：scripts\build.bat -OneDir
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build.ps1" -PipIndexUrl "https://mirrors.aliyun.com/pypi/simple" %*

if %ERRORLEVEL% neq 0 (
    echo.
    echo [错误] 打包失败，请查看上方报错信息。
    pause
    exit /b %ERRORLEVEL%
)

echo.
pause
