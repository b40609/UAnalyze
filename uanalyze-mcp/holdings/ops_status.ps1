# 排程健康狀態：六支排程腳本開頭與結尾各呼叫一次，把「開始時間、結束時間、結束碼」離線寫進
# private\data\ops_status.json，並同步輸出 private\dashboard\ops_status.js 給本機儀表板即時讀取。
# 設計重點：
# - 純 PowerShell、不連網、不呼叫 Python：就算 Python 環境壞掉或斷網，失敗一樣留得下紀錄。
# - 任何錯誤都自己吞掉並寫進該排程的 log，絕不改變呼叫端的結束碼。
# - 具名 Mutex 序列化寫入（18:30 每日更新可能還沒跑完，19:00 紙上模擬就開始），寫檔用暫存檔再改名。
# - 「開始」時如果上一輪還停在執行中，代表上一輪沒有跑到結尾（被中止或當機），標成中斷留在紀錄裡。
# 用法（dot-source 後）：
#   Update-OpsStatus -Repo $repo -Job 'run_daily' -Phase start -Label '每日盤後更新' -LogName 'daily.log' -MaxMinutes 120 -ExpectHours 100
#   Update-OpsStatus -Repo $repo -Job 'run_daily' -Phase finish -ExitCode $final -Detail 'build exit 1'

function ConvertTo-OpsHash {
  # ConvertFrom-Json 回來的是 PSCustomObject，而且 pwsh 7 會把 ISO 時間字串自動轉成 DateTime；這裡統一還原成可改寫的 hashtable 與字串。
  param($Value)
  if ($null -eq $Value) { return $null }
  if ($Value -is [datetime]) { return $Value.ToString('yyyy-MM-ddTHH:mm:ss') }
  if ($Value -is [string] -or $Value -is [bool] -or $Value -is [int] -or $Value -is [long] -or $Value -is [double] -or $Value -is [decimal]) { return $Value }
  if ($Value -is [System.Collections.IDictionary]) {
    $h = [ordered]@{}
    foreach ($k in $Value.Keys) { $h[[string]$k] = ConvertTo-OpsHash $Value[$k] }
    return $h
  }
  if ($Value -is [System.Collections.IEnumerable]) {
    $items = @()
    foreach ($x in $Value) { $items += , (ConvertTo-OpsHash $x) }
    return , $items
  }
  if ($Value -is [psobject]) {
    $h = [ordered]@{}
    foreach ($p in $Value.PSObject.Properties) { $h[$p.Name] = ConvertTo-OpsHash $p.Value }
    return $h
  }
  return [string]$Value
}

function Update-OpsStatus {
  param(
    [Parameter(Mandatory = $true)][string]$Repo,
    [Parameter(Mandatory = $true)][string]$Job,
    [Parameter(Mandatory = $true)][ValidateSet('start', 'finish')][string]$Phase,
    [string]$Label = '',
    [string]$LogName = '',
    [int]$MaxMinutes = 0,
    [int]$ExpectHours = 0,
    [int]$ExitCode = 0,
    [string]$Detail = ''
  )
  $mutex = $null
  $locked = $false
  try {
    $enc = New-Object System.Text.UTF8Encoding($false)
    $dataDir = Join-Path $Repo 'private\data'
    $statusPath = Join-Path $dataDir 'ops_status.json'
    New-Item -ItemType Directory -Force $dataDir | Out-Null
    $mutex = New-Object System.Threading.Mutex($false, 'UAnalyzeOpsStatus')
    try { $locked = $mutex.WaitOne(15000) } catch [System.Threading.AbandonedMutexException] { $locked = $true }
    $now = Get-Date -Format 'yyyy-MM-ddTHH:mm:ss'

    $doc = $null
    if (Test-Path $statusPath) {
      try { $doc = ConvertTo-OpsHash ([System.IO.File]::ReadAllText($statusPath, $enc) | ConvertFrom-Json) } catch { $doc = $null }
    }
    if (-not ($doc -is [System.Collections.IDictionary])) { $doc = [ordered]@{} }
    if (-not ($doc['jobs'] -is [System.Collections.IDictionary])) { $doc['jobs'] = [ordered]@{} }
    $doc['schema'] = 1
    $doc['updated_at'] = $now
    $j = $doc['jobs'][$Job]
    if (-not ($j -is [System.Collections.IDictionary])) { $j = [ordered]@{} }
    if ($Label) { $j['label'] = $Label } elseif (-not $j['label']) { $j['label'] = $Job }
    if ($LogName) { $j['log'] = $LogName }
    if ($MaxMinutes -gt 0) { $j['max_minutes'] = $MaxMinutes }
    if ($ExpectHours -gt 0) { $j['expect_hours'] = $ExpectHours }
    $history = @()
    if ($null -ne $j['history']) { foreach ($x in @($j['history'])) { if ($x -is [System.Collections.IDictionary]) { $history += , $x } } }
    $running = $j['running']

    if ($Phase -eq 'start') {
      if (($running -is [System.Collections.IDictionary]) -and $running['started_at']) {
        $rec = [ordered]@{ started_at = $running['started_at']; finished_at = $null; exit = $null; aborted = $true; detail = '沒有結束紀錄（中途中斷）' }
        $j['last'] = $rec
        $history += , $rec
      }
      $j['running'] = [ordered]@{ started_at = $now }
    } else {
      $startedAt = $now
      if (($running -is [System.Collections.IDictionary]) -and $running['started_at']) { $startedAt = $running['started_at'] }
      $rec = [ordered]@{ started_at = $startedAt; finished_at = $now; exit = $ExitCode; aborted = $false; detail = $Detail }
      $j['last'] = $rec
      $history += , $rec
      $j['running'] = $null
      if ($ExitCode -eq 0) { $j['last_ok_at'] = $now }
    }
    if ($history.Count -gt 10) { $history = @($history[($history.Count - 10)..($history.Count - 1)]) }
    $j['history'] = @($history)
    $doc['jobs'][$Job] = $j

    $json = $doc | ConvertTo-Json -Depth 8
    $tmp = "$statusPath.tmp-$PID"
    [System.IO.File]::WriteAllText($tmp, $json, $enc)
    Move-Item -Force $tmp $statusPath

    # 旁路：儀表板目錄存在才寫（免持股的全市場研究模式沒有個人儀表板）。index.html 重建失敗時，舊頁面仍讀得到這份最新狀態。
    $dashDir = Join-Path $Repo 'private\dashboard'
    if (Test-Path $dashDir) {
      $compact = ($doc | ConvertTo-Json -Depth 8 -Compress).Replace('<', '\u003c')
      $jsPath = Join-Path $dashDir 'ops_status.js'
      $jsTmp = "$jsPath.tmp-$PID"
      [System.IO.File]::WriteAllText($jsTmp, "window.__OPS_STATUS__ = $compact;`n", $enc)
      Move-Item -Force $jsTmp $jsPath
    }
  } catch {
    try {
      if ($LogName) { "ops_status 寫入失敗（不影響結束碼）：$($_.Exception.Message)" | Out-File -Append -Encoding utf8 (Join-Path $Repo "private\data\$LogName") }
    } catch { }
  } finally {
    if ($mutex) {
      if ($locked) { try { $mutex.ReleaseMutex() } catch { } }
      $mutex.Dispose()
    }
  }
}
