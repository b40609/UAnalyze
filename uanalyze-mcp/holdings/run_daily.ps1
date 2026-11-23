# 每日盤後更新持股總表（公開資料），由 Windows 工作排程器在平日 18:30 執行。
# 手動執行：pwsh -File uanalyze-mcp\holdings\run_daily.ps1
$ErrorActionPreference = 'Stop'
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
python -X utf8 -m holdings.build --update 2>&1 | Out-File -Append -Encoding utf8 $log
$buildCode = $LASTEXITCODE
"exit $buildCode" | Out-File -Append -Encoding utf8 $log
if ($buildCode -eq 0 -and (Test-Path (Join-Path $repo 'private\share_config.json'))) {
  try {
    python -X utf8 -m holdings.share --publish-if-auto 2>&1 | Out-File -Append -Encoding utf8 $log
    "share exit $LASTEXITCODE" | Out-File -Append -Encoding utf8 $log
  } catch {
    "share error: $_" | Out-File -Append -Encoding utf8 $log
  }
}
if ($buildCode -eq 0) {
  try {
    python -X utf8 -m holdings.notify 2>&1 | Out-File -Append -Encoding utf8 $log
    "notify exit $LASTEXITCODE" | Out-File -Append -Encoding utf8 $log
  } catch {
    "notify error: $_" | Out-File -Append -Encoding utf8 $log
  }
}
