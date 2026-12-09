# 每晚 22:30 分批回補全歷史公開資料（日 K 回溯到上市 2004-02-11／上櫃 2007-04-23、月營收到 2005-01、財報實際上傳日、2004～2006 除權息係數）。
# 全部遇錯即停、下次從斷點續跑；補完後每晚只做幾次檢查就結束。只連 TWSE／TPEx／MOPS 官方公開資料，不碰優分析。
# 申報日走 doc.twse.com.tw，主機約每分鐘 12 次上限（2026-11-28 實測），程式端 6 秒一次；兩段合計 900 次約 90 分鐘。
# 手動執行：pwsh -NoProfile -File uanalyze-mcp\holdings\run_history_backfill.ps1
# 結束碼：0 全部成功；2 至少一段有抓取錯誤（詳見 private\data\history_backfill.log，下次會自動續跑）
$ErrorActionPreference = 'Continue'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$log = Join-Path $repo 'private\data\history_backfill.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
Set-Location (Join-Path $repo 'uanalyze-mcp')
"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" | Out-File -Append -Encoding utf8 $log
try { . (Join-Path $PSScriptRoot 'ops_status.ps1') } catch { function Update-OpsStatus { } }
Update-OpsStatus -Repo $repo -Job 'run_history_backfill' -Phase start -Label '全歷史回補' -LogName 'history_backfill.log' -MaxMinutes 200 -ExpectHours 36

$steps = @(
    @{ name = 'adj';            args = @('--backfill-adj') },
    @{ name = 'quotes';         args = @('--backfill-quotes', '--max-days', '250') },
    @{ name = 'chips';          args = @('--backfill-chips', '--earliest-date', '2015-01-01', '--max-days', '80') },
    @{ name = 'revenue';        args = @('--backfill-revenue', '--max-requests', '40') },
    @{ name = 'filing_core';    args = @('--backfill-filing-dates', '--max-requests', '300') },
    @{ name = 'filing_all';     args = @('--backfill-filing-dates', '--all-market', '--max-requests', '600') }
)
$final = 0
$failedSteps = @()
foreach ($s in $steps) {
    python -X utf8 -m holdings.history_backfill @($s.args) 2>&1 | Out-File -Append -Encoding utf8 $log
    $code = $LASTEXITCODE
    "$($s.name) exit $code" | Out-File -Append -Encoding utf8 $log
    if ($code -ne 0) { $final = 2; $failedSteps += "$($s.name) exit $code" }
}
python -X utf8 -m holdings.taifex_hist --sync --earliest-ym 2014-01 --max-months 24 2>&1 | Out-File -Append -Encoding utf8 $log
$taifexCode = $LASTEXITCODE
"taifex_hist exit $taifexCode" | Out-File -Append -Encoding utf8 $log
if ($taifexCode -ne 0) { $final = 2; $failedSteps += "taifex_hist exit $taifexCode" }
"history_backfill exit $final" | Out-File -Append -Encoding utf8 $log
Update-OpsStatus -Repo $repo -Job 'run_history_backfill' -Phase finish -ExitCode $final -Detail ($failedSteps -join '；')
exit $final
