# 供 Kai 端每日正式庫更新完成後，原子重建阿姨版純公開唯讀副本（private\data\aunt_public.db）。
# 19:15 啟動後最多等候 45 分鐘，未確認當日正式更新完成則保留舊庫並回傳非零。
# 本腳本唯讀來源 market.db，嚴格排除優分析私有共識、個人持股日 K 與分點資料，不碰 .env 或任何對外發佈設定。

$ErrorActionPreference = 'Continue'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:UANALYZE_DOTENV = '0'
$env:UANALYZE_WINCRED = '0'
$env:UANALYZE_REMOTE_ENABLED = '0'

$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$log = Join-Path $repo 'private\data\aunt_public_sync.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
Set-Location (Join-Path $repo 'uanalyze-mcp')

"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') 開始重建阿姨版純公開資料庫 ===" | Out-File -Append -Encoding utf8 $log
python -X utf8 -m holdings.aunt_edition --rebuild-public-db 2>&1 | Out-File -Append -Encoding utf8 $log
$rc = $LASTEXITCODE
"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') 結束（exit $rc） ===" | Out-File -Append -Encoding utf8 $log
exit $rc
