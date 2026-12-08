# 每週六上午 10:00 自動歸檔 TDCC 官方集保股權分散表（全市場 1～17 級原始 CSV.gz + 同步 market.db）。
# 原因：TDCC 免費開放資料 id=1-5 僅保留最新一週、每週六覆蓋前週；官網 qryStock 亦只留約 51 週。
# 手動執行：pwsh -NoProfile -File uanalyze-mcp\holdings\run_tdcc_weekly.ps1
$ErrorActionPreference = 'Continue'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$log = Join-Path $repo 'private\data\tdcc_weekly.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
Set-Location (Join-Path $repo 'uanalyze-mcp')
"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" | Out-File -Append -Encoding utf8 $log
try { . (Join-Path $PSScriptRoot 'ops_status.ps1') } catch { function Update-OpsStatus { } }
Update-OpsStatus -Repo $repo -Job 'run_tdcc_weekly' -Phase start -Label 'TDCC 每週歸檔' -LogName 'tdcc_weekly.log' -MaxMinutes 60 -ExpectHours 200
python -X utf8 -m holdings.tdcc_archive 2>&1 | Out-File -Append -Encoding utf8 $log
$code = $LASTEXITCODE
"tdcc_archive exit $code" | Out-File -Append -Encoding utf8 $log
$opsDetail = ''
if ($code -ne 0) { $opsDetail = "tdcc_archive exit $code" }
Update-OpsStatus -Repo $repo -Job 'run_tdcc_weekly' -Phase finish -ExitCode $code -Detail $opsDetail
exit $code
