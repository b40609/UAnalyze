@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0uanalyze-mcp"
set UANALYZE_DOTENV=0
set UANALYZE_WINCRED=0
python -X utf8 -m holdings.local_server --recheck
if errorlevel 1 pause
