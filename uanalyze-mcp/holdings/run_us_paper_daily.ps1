# 美股收盤後（台灣時間週二～週六 06:30）純本機自動更新美股雙引擎三軌紙上模擬帳本（純 Mock PAPER_MOCK_ONLY，零實盤委託、零對外發佈、零推播）。
# 手動執行：pwsh -NoProfile -File uanalyze-mcp\holdings\run_us_paper_daily.ps1
$ErrorActionPreference = 'Continue'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$log = Join-Path $repo 'private\data\us_paper_track.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
Set-Location (Join-Path $repo 'uanalyze-mcp')
"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" | Out-File -Append -Encoding utf8 $log
try { . (Join-Path $PSScriptRoot 'ops_status.ps1') } catch { function Update-OpsStatus { } }
Update-OpsStatus -Repo $repo -Job 'run_us_paper_daily' -Phase start -Label '美股紙上模擬追蹤' -LogName 'us_paper_track.log' -MaxMinutes 60 -ExpectHours 100
python -X utf8 -m holdings.us_paper_runner 2>&1 | Out-File -Append -Encoding utf8 $log
$code = $LASTEXITCODE
"us_paper_runner exit $code" | Out-File -Append -Encoding utf8 $log
$opsDetail = ''
if ($code -ne 0) { $opsDetail = "us_paper_runner exit $code" }
Update-OpsStatus -Repo $repo -Job 'run_us_paper_daily' -Phase finish -ExitCode $code -Detail $opsDetail
exit $code
