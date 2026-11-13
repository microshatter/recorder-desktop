# 打包脚本（main 分支，Python 3.14）
# 用法：powershell -ExecutionPolicy Bypass -File build.ps1
# 产物：dist\RecorderDesktop\RecorderDesktop.exe（onedir）；若 PATH 中有 ffmpeg 会一并复制到同目录。
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

uv sync
uv pip install --python .venv\Scripts\python.exe pyinstaller

& .venv\Scripts\pyinstaller.exe --noconfirm --clean --windowed --name RecorderDesktop `
    --add-data "recorder_desktop/core/ATTRIBUTION.md;recorder_desktop/core" main.py

$ff = Get-Command ffmpeg -ErrorAction SilentlyContinue
if ($ff) {
    Copy-Item $ff.Source "dist\RecorderDesktop\ffmpeg.exe" -Force
    Write-Host "bundled ffmpeg: $($ff.Source)"
} else {
    Write-Warning "未找到 ffmpeg，原始 Opus 解码/转码会失败；请安装到 PATH 或手动放入 dist\RecorderDesktop"
}
Write-Host "done: dist\RecorderDesktop\RecorderDesktop.exe"
