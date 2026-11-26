# 每日盤後更新 UAnalyze 5.0 全市場研究工作檯與持股總表（公開資料），由 Windows 工作排程器在平日 18:30 執行。
# 手動執行：pwsh -File uanalyze-mcp\holdings\run_daily.ps1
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
if ($buildCode -eq 0 -and (Test-Path (Join-Path $repo 'private\share_config.json'))) {
  try {
    python -X utf8 -m holdings.share --publish-if-auto 2>&1 | Out-File -Append -Encoding utf8 $log
    "share exit $LASTEXITCODE" | Out-File -Append -Encoding utf8 $log
  } catch {
    "share error: $_" | Out-File -Append -Encoding utf8 $log
  }
}
# 3. 盤後例外推播（整合持股變化 + 5.0 論點證偽觸發 + 五維體制切換 + 新季報/月營收就緒；無變化不洗版）
if ($buildCode -eq 0) {
  try {
    python -X utf8 -m holdings.notify 2>&1 | Out-File -Append -Encoding utf8 $log
    "notify exit $LASTEXITCODE" | Out-File -Append -Encoding utf8 $log
  } catch {
    "notify error: $_" | Out-File -Append -Encoding utf8 $log
  }
}
