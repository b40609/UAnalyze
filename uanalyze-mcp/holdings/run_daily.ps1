# 每日盤後更新 UAnalyze 5.0 全市場研究工作檯與持股總表（公開資料），由 Windows 工作排程器在平日 18:30 執行。
# 手動執行：pwsh -File uanalyze-mcp\holdings\run_daily.ps1
# 僅供排程使用：這支會連網同步全市場、對外發佈朋友持股頁並推播。只是要看組合診斷請用唯讀入口（見 AGENTS.md 路由表第 8 列）。
# 結束碼：0 全部成功；10 build 失敗；11 不變量測試失敗；12 新鮮度沒通過；13 發佈失敗（含研究頁匯出失敗）；
#         14 推播失敗或應推而沒推；15 其他都成功，但分點、優分析同步或本益比歷史有失敗（build exit 3，總表照常發佈）。
# 注意：使用 Continue + $LASTEXITCODE 檢查，避免 Windows PowerShell 5.1 下 Python 輸出 stderr warning 時 2>&1 觸發中止。
$ErrorActionPreference = 'Continue'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$log = Join-Path $repo 'private\data\daily.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
Set-Location (Join-Path $repo 'uanalyze-mcp')
"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" | Out-File -Append -Encoding utf8 $log
try { . (Join-Path $PSScriptRoot 'ops_status.ps1') } catch { function Update-OpsStatus { } }
Update-OpsStatus -Repo $repo -Job 'run_daily' -Phase start -Label '每日盤後更新' -LogName 'daily.log' -MaxMinutes 120 -ExpectHours 100
# 1. 盤後增量更新（全市場行情/籌碼/月營收/季報彙總/五維體制/新公告日因子 + 重建 index.html、regime.html、research.html）
python -X utf8 -m holdings.build --update 2>&1 | Out-File -Append -Encoding utf8 $log
$buildCode = $LASTEXITCODE
"build exit $buildCode" | Out-File -Append -Encoding utf8 $log
# 1.5 四層自動化邏輯與不變量稽核守門（跨模組契約、會計/估值數學恆等式、防前視偏差與 20 題黃金測試集）
python -X utf8 test_system_invariants.py 2>&1 | Out-File -Append -Encoding utf8 $log
$invCode = $LASTEXITCODE
"invariants exit $invCode" | Out-File -Append -Encoding utf8 $log
# 1.6 日更表新鮮度守衛（落後超過容許交易日即寫入 freshness_state.json 並回傳非零碼供盤後推播告警）
python -X utf8 -m holdings.data_integrity --check-freshness --write-state 2>&1 | Out-File -Append -Encoding utf8 $log
$freshCode = $LASTEXITCODE
"freshness exit $freshCode" | Out-File -Append -Encoding utf8 $log
# 2. 若已啟用 auto_publish，自動加密發佈朋友持股頁與（已啟用之）5.0 研究工作檯 research.html
#    發佈條件：build 成功、不變量測試通過、新鮮度沒有 block。任何一項不成立就不發佈，並把原因寫進 log。
#    build exit 3 是軟失敗（總表已建好，只有分點、優分析同步或本益比歷史失敗）：照常發佈，另外推一則異常。
$buildSoft = ($buildCode -eq 3)
$buildHard = ($buildCode -ne 0 -and -not $buildSoft)
$softAlerts = @()
if ($buildSoft) { $softAlerts += "總表已更新，但有步驟失敗：分點、優分析同步或本益比歷史（build exit 3，詳見 daily.log 的 BUILD PARTIAL 那一行）" }
$blockReasons = @()
if ($buildHard) { $blockReasons += "build exit $buildCode" }
if ($invCode -ne 0) { $blockReasons += "不變量測試失敗（invariants exit $invCode）" }
if ($freshCode -ne 0) { $blockReasons += "新鮮度沒通過（freshness exit $freshCode）" }
$hasShare = Test-Path (Join-Path $repo 'private\share_config.json')
$shareCode = 0
if ($hasShare) {
  if ($blockReasons.Count -eq 0) {
    python -X utf8 -m holdings.share --publish-if-auto 2>&1 | Out-File -Append -Encoding utf8 $log
    $shareCode = $LASTEXITCODE
    "share exit $shareCode" | Out-File -Append -Encoding utf8 $log
  } else {
    "share skipped：這次不發佈，原因：$($blockReasons -join '；')" | Out-File -Append -Encoding utf8 $log
  }
}
# 3. 盤後例外推播（整合持股變化 + 5.0 論點證偽觸發 + 五維體制切換 + 新季報/月營收就緒；無變化不洗版）
#    有步驟失敗時一併推「排程異常」；build 失敗時只推異常（--ops-only），不重送前一天的持股變化。
$notifyArgs = @()
foreach ($r in $blockReasons) { $notifyArgs += @('--ops-alert', $r) }
foreach ($r in $softAlerts) { $notifyArgs += @('--ops-alert', $r) }
if ($shareCode -eq 5) { $notifyArgs += @('--ops-alert', "朋友持股頁已發佈，但研究工作檯匯出失敗，線上研究頁仍是上一版（share exit 5）") }
elseif ($shareCode -ne 0) { $notifyArgs += @('--ops-alert', "發佈失敗或被新鮮度閘門擋下（share exit $shareCode）") }
if ($buildHard) { $notifyArgs += '--ops-only' }
python -X utf8 -m holdings.notify --ops-catchup --ops-self run_daily @notifyArgs 2>&1 | Out-File -Append -Encoding utf8 $log
$notifyCode = $LASTEXITCODE
"notify exit $notifyCode" | Out-File -Append -Encoding utf8 $log
# 4. 結束碼與本次執行摘要：排程器的「上次執行結果」與 private\data\last_run.json 只看這裡（跨排程的總覽另見 ops_status.json）
$final = 0
if ($buildHard) { $final = 10 }
elseif ($invCode -ne 0) { $final = 11 }
elseif ($freshCode -ne 0) { $final = 12 }
elseif ($shareCode -ne 0) { $final = 13 }
elseif ($notifyCode -ne 0) { $final = 14 }
elseif ($buildSoft) { $final = 15 }
$summary = [ordered]@{
  finished_at = (Get-Date -Format 'yyyy-MM-ddTHH:mm:ss')
  exit = $final
  build = $buildCode
  invariants = $invCode
  freshness = $freshCode
  share = $shareCode
  notify = $notifyCode
  published = ($hasShare -and $blockReasons.Count -eq 0 -and ($shareCode -eq 0 -or $shareCode -eq 5))
  not_published_reasons = $blockReasons
  soft_failures = $softAlerts
}
[System.IO.File]::WriteAllText((Join-Path $repo 'private\data\last_run.json'), ($summary | ConvertTo-Json -Depth 4), $utf8NoBom)
"run_daily exit $final" | Out-File -Append -Encoding utf8 $log
# 5. 排程健康狀態（離線寫入，build 失敗時儀表板靠旁路 ops_status.js 仍看得到）
$opsDetail = @($blockReasons) + @($softAlerts)
if ($shareCode -ne 0) { $opsDetail += "share exit $shareCode" }
if ($notifyCode -ne 0) { $opsDetail += "推播步驟回報異常（notify exit $notifyCode）" }
Update-OpsStatus -Repo $repo -Job 'run_daily' -Phase finish -ExitCode $final -Detail ($opsDetail -join '；')
exit $final
