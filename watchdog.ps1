# lazy-gate watchdog: restart via LazyGateOnce only when the gate process is gone.
# ASCII only on purpose (CP932 console safety).
$ErrorActionPreference = "SilentlyContinue"
$logPath = Join-Path $PSScriptRoot "watchdog.log"

function Write-WatchdogLog($msg) {
    $line = "{0} [watchdog] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $logPath -Value $line -Encoding ASCII
}

$ports = @(7861, 7862, 8188, 7860)
$listening = @(Get-NetTCPConnection -State Listen -LocalPort $ports | Select-Object -ExpandProperty LocalPort -Unique)
$missing = @($ports | Where-Object { $listening -notcontains $_ })

if ($missing.Count -eq 0) { exit 0 }

$gateProc = Get-CimInstance Win32_Process | Where-Object {
    $_.Name -eq "python.exe" -and $_.CommandLine -match "lazy-gate" -and $_.CommandLine -match "main\.py"
}

if ($gateProc) {
    # Process exists but a port is missing: it may be starting, or check_idle_loop
    # will rebind the listener. Do not start a second instance.
    Write-WatchdogLog ("ports missing ({0}) but gate process exists (PID {1}); skipping" -f ($missing -join ","), ($gateProc.ProcessId -join ","))
    exit 0
}

Write-WatchdogLog ("gate process not found, ports missing ({0}); starting LazyGateOnce" -f ($missing -join ","))
Start-ScheduledTask -TaskName "LazyGateOnce"
exit 0
