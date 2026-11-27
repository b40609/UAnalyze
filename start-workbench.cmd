@echo off
chcp 65001 >nul
title UAnalyze 6.0 本機投研與量化回測工作檯
cd /d "%~dp0uanalyze-mcp"
python -X utf8 -m holdings.local_server
if errorlevel 1 (
    echo.
    echo [UAnalyze] 啟動發生異常，請確認已安裝 Python 3.11+。
    pause
)
