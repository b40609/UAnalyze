# 優分析選項 A 獨立低頻同步排程（Phase 1a：27 檔共識＋隨頁免費 3 件套＋2 張全市場整表，約 30 動作／16 分鐘）。
# 設計目的：自 18:30 build.py / run_daily.ps1 拆離，避開 19:00 紙上模擬與使用者看盤時段，降低單裝置登入互擠。
# 建議 Windows 工作排程器時間：平日 02:30（或使用者非看盤離峰時段）。
# 帶 -TablesOnly 時只更新 2 張全市場整表，27 檔個股共識（private\ua_data\*.json）不會更新（2026-11-27 審查 F-03）。
# 2026-11-28 起排程「UAnalyze 優分析低頻同步」改為完整同步（不帶 -TablesOnly）：使用者要求導航員分類必須自動讀，
# 而分類只在逐檔切換股票時隨頁載入（/api/guides），所以每晚頁面動作由 2 個變成約 30 個（間隔 15～45 秒、約 16 分鐘）。
# 舊設定備份：private\data\schedule_backup_2026-11-28\。
# 2026-12-12 起依 KAI 拍板啟用 --relogin-auto：遇 session 過期時自 Windows Credential Manager 讀取帳密自動代填（每日最多 1 次），
# 遇 captcha／密碼錯誤／非預期頁面立即停止不重試並回傳非零結束碼寫入 ops_status.json 告警。
# 不管排程怎麼設，個股共識停更超過 2 個交易日時，18:30 的新鮮度檢查會列進 alert 並由盤後推播提醒，不會再靜默停更。
# 手動執行：
#   pwsh -NoProfile -File uanalyze-mcp\holdings\run_ua_sync.ps1
#   pwsh -NoProfile -File uanalyze-mcp\holdings\run_ua_sync.ps1 -TablesOnly
param(
    [switch]$TablesOnly
)
$ErrorActionPreference = 'Continue'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$log = Join-Path $repo 'private\data\ua_sync.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
Set-Location (Join-Path $repo 'uanalyze-mcp')
"=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [TablesOnly=$TablesOnly]" | Out-File -Append -Encoding utf8 $log
try { . (Join-Path $PSScriptRoot 'ops_status.ps1') } catch { function Update-OpsStatus { } }
Update-OpsStatus -Repo $repo -Job 'run_ua_sync' -Phase start -Label '優分析低頻同步' -LogName 'ua_sync.log' -MaxMinutes 90 -ExpectHours 100
if ($TablesOnly) {
    python -X utf8 -m holdings.ua_sync --tables-only --relogin-auto 2>&1 | Out-File -Append -Encoding utf8 $log
} else {
    python -X utf8 -m holdings.ua_sync --phase1a --relogin-auto 2>&1 | Out-File -Append -Encoding utf8 $log
}
$uaCode = $LASTEXITCODE
"ua_sync exit $uaCode" | Out-File -Append -Encoding utf8 $log
$opsDetail = ''
if ($uaCode -ne 0) { $opsDetail = "ua_sync exit $uaCode" }
Update-OpsStatus -Repo $repo -Job 'run_ua_sync' -Phase finish -ExitCode $uaCode -Detail $opsDetail
exit $uaCode
