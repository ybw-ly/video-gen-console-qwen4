$ErrorActionPreference = 'SilentlyContinue'
$url = 'http://127.0.0.1:8795/'
$ok = $false
try {
  $r = Invoke-WebRequest -Uri ($url + 'api/health') -TimeoutSec 2 -UseBasicParsing
  if ($r.StatusCode -eq 200) { $ok = $true }
} catch {}
if (-not $ok) {
  Start-Process -WindowStyle Hidden -FilePath 'C:\py\pythonw.exe' -ArgumentList '"<WORKSPACE>\agentworkplace3\qwen4-video\server.py"' -WorkingDirectory '<WORKSPACE>\agentworkplace3\qwen4-video'
  for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 300
    try {
      $r = Invoke-WebRequest -Uri ($url + 'api/health') -TimeoutSec 2 -UseBasicParsing
      if ($r.StatusCode -eq 200) { $ok = $true; break }
    } catch {}
  }
}
Start-Process $url
