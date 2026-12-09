# 排程健康狀態：六支排程腳本開頭與結尾各呼叫一次，把「開始時間、結束時間、結束碼」離線寫進
# private\data\ops_status.json，並同步輸出 private\dashboard\ops_status.js 給本機儀表板即時讀取。
# 設計重點：
# - 純 PowerShell、不連網、不呼叫 Python：就算 Python 環境壞掉或斷網，失敗一樣留得下紀錄。
# - 任何錯誤都自己吞掉並寫進該排程的 log，絕不改變呼叫端的結束碼。
# - 具名 Mutex 序列化寫入（18:30 每日更新可能還沒跑完，19:00 紙上模擬就開始），寫檔用暫存檔再改名。
#   等不到鎖、讀不到既有狀態檔、改名一直失敗時，一律放棄這次更新並記進 log，不在沒把握的情況下覆寫別支排程的紀錄。
# - 沒拿到結束碼（例如 python 根本沒啟動，$LASTEXITCODE 是空的）記成 -1，不當成成功。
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

function Move-OpsFile {
  # 暫存檔改名蓋過正式檔。別的程式剛好開著正式檔在讀時（Python 讀檔、防毒掃描）改名會失敗，短暫重試；一直失敗就清掉暫存檔並回報。
  param([string]$Tmp, [string]$Target, [int]$Retries = 25)
  $lastError = ''
  for ($i = 0; $i -lt $Retries; $i++) {
    try { Move-Item -Force -LiteralPath $Tmp -Destination $Target -ErrorAction Stop; return } catch { $lastError = $_.Exception.Message; Start-Sleep -Milliseconds 200 }
  }
  try { Remove-Item -Force -LiteralPath $Tmp -ErrorAction Stop } catch { }
  throw "寫不進 $(Split-Path -Leaf $Target)：$lastError"
}

function Read-OpsDoc {
  # 讀既有狀態檔。檔案不存在回空的；讀不到（被別的程式鎖住）重試後仍失敗就丟錯誤，讓呼叫端放棄這次更新；
  # 內容壞掉（不是 JSON）才從空的重新開始，壞掉的那份另存成 .bad 供事後檢查。
  param([string]$Path, $Enc, [int]$Retries = 25)
  if (-not (Test-Path -LiteralPath $Path)) { return [ordered]@{} }
  $text = $null
  $lastError = ''
  for ($i = 0; $i -lt $Retries; $i++) {
    try { $text = [System.IO.File]::ReadAllText($Path, $Enc); break } catch [System.IO.FileNotFoundException] { return [ordered]@{} } catch { $lastError = $_.Exception.Message; Start-Sleep -Milliseconds 200 }
  }
  if ($null -eq $text) { throw "讀不到既有的狀態檔：$lastError" }
  try {
    $doc = ConvertTo-OpsHash ($text | ConvertFrom-Json -ErrorAction Stop)
    if ($doc -is [System.Collections.IDictionary]) { return $doc }
  } catch { }
  try { Copy-Item -Force -LiteralPath $Path -Destination "$Path.bad" -ErrorAction Stop } catch { }
  return [ordered]@{}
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
    $ExitCode = 0,
    [string]$Detail = '',
    [int]$LockWaitMs = 30000,  # 等鎖上限
    [int]$IoRetries = 25       # 讀檔、改名被擋時的重試次數（每次間隔 0.2 秒）
  )
  $mutex = $null
  $locked = $false
  try {
    # 結尾那次呼叫不必再傳 log 檔名：沿用同一支腳本開頭傳過的，寫入失敗時才有地方記
    if (-not ($script:OpsLogNames -is [hashtable])) { $script:OpsLogNames = @{} }
    if ($LogName) { $script:OpsLogNames[$Job] = $LogName } elseif ($script:OpsLogNames[$Job]) { $LogName = $script:OpsLogNames[$Job] }
    $exitValue = -1
    $hasExit = $false
    if ($null -ne $ExitCode -and "$ExitCode" -ne '') { try { $exitValue = [int]$ExitCode; $hasExit = $true } catch { } }
    if ($Phase -eq 'finish' -and -not $hasExit) {
      $note = '沒有拿到結束碼（程式可能沒有啟動）'
      $Detail = if ($Detail.Trim()) { "$($Detail.Trim())；$note" } else { $note }
    }
    $enc = New-Object System.Text.UTF8Encoding($false)
    $dataDir = Join-Path $Repo 'private\data'
    $statusPath = Join-Path $dataDir 'ops_status.json'
    New-Item -ItemType Directory -Force $dataDir | Out-Null
    $mutex = New-Object System.Threading.Mutex($false, 'UAnalyzeOpsStatus')
    try { $locked = $mutex.WaitOne($LockWaitMs) } catch [System.Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw "等了 $([int]($LockWaitMs / 1000)) 秒拿不到狀態檔的鎖（另一支排程卡在寫入）" }
    $now = Get-Date -Format 'yyyy-MM-ddTHH:mm:ss'

    $doc = Read-OpsDoc $statusPath $enc $IoRetries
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
      $rec = [ordered]@{ started_at = $startedAt; finished_at = $now; exit = $exitValue; aborted = $false; detail = $Detail }
      $j['last'] = $rec
      $history += , $rec
      $j['running'] = $null
      if ($exitValue -eq 0) { $j['last_ok_at'] = $now }
    }
    if ($history.Count -gt 10) { $history = @($history[($history.Count - 10)..($history.Count - 1)]) }
    $j['history'] = @($history)
    $doc['jobs'][$Job] = $j

    $json = $doc | ConvertTo-Json -Depth 8
    $tmp = "$statusPath.tmp-$PID"
    [System.IO.File]::WriteAllText($tmp, $json, $enc)
    Move-OpsFile $tmp $statusPath $IoRetries

    # 旁路：儀表板目錄存在才寫（免持股的全市場研究模式沒有個人儀表板）。index.html 重建失敗時，舊頁面仍讀得到這份最新狀態。
    $dashDir = Join-Path $Repo 'private\dashboard'
    if (Test-Path $dashDir) {
      $compact = ($doc | ConvertTo-Json -Depth 8 -Compress).Replace('<', '\u003c')
      $jsPath = Join-Path $dashDir 'ops_status.js'
      $jsTmp = "$jsPath.tmp-$PID"
      [System.IO.File]::WriteAllText($jsTmp, "window.__OPS_STATUS__ = $compact;`n", $enc)
      Move-OpsFile $jsTmp $jsPath $IoRetries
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
