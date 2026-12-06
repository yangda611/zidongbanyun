@echo off
chcp 65001 >nul
echo ============================================================
echo   zidongbanyun Windows 一键打包工具（小白双击版）
echo ============================================================
echo.
echo 默认打包为单目录桌面版（支持应用内自动更新，启动更快），并自动保护已有 data/ 与 tools/ 目录。
echo 如需单文件模式，可在命令行运行：scripts\build.bat -OneFile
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
