# 平日收盤後（19:00）自動更新路線 A（每日）、路線 B1（每月 10～11 日）、路線 C（季頻）與路線 C v2（月頻，N2 A 級策略）本地紙上模擬帳本（純 Mock，絕不發送真實委託）。
# 手動執行：pwsh -NoProfile -File uanalyze-mcp\holdings\run_paper_daily.ps1
$ErrorActionPreference = 'Continue'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$log = Join-Path $repo 'private\data\paper_track.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
Set-Location (Join-Path $repo 'uanalyze-mcp')
"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" | Out-File -Append -Encoding utf8 $log
try { . (Join-Path $PSScriptRoot 'ops_status.ps1') } catch { function Update-OpsStatus { } }
Update-OpsStatus -Repo $repo -Job 'run_paper_daily' -Phase start -Label '紙上模擬追蹤' -LogName 'paper_track.log' -MaxMinutes 60 -ExpectHours 100
python -X utf8 -m holdings.paper_runner 2>&1 | Out-File -Append -Encoding utf8 $log
$code = $LASTEXITCODE
"paper_runner exit $code" | Out-File -Append -Encoding utf8 $log
$opsDetail = ''
if ($code -ne 0) { $opsDetail = "paper_runner exit $code" }
Update-OpsStatus -Repo $repo -Job 'run_paper_daily' -Phase finish -ExitCode $code -Detail $opsDetail
exit $code
