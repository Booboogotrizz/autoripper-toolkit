# AutoRipper Status Viewer
# Shows current state of any active rip/transcode/move + recent log lines

$tempDir   = "D:\AutoRipper-Temp"
$logDir    = "$tempDir\Logs"
$moviesDir = "M:\Movies"
$telegram  = "$env:USERPROFILE\Claude\Scripts\system\autoripper_notifier_state.json"

Write-Host "============================================" -ForegroundColor Cyan
Write-Host "         AutoRipper Pipeline Status         " -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan
Write-Host ""

# Active processes
$processes = @{
    "MakeMKV (ripping disc)"     = "makemkvcon64"
    "HandBrakeCLI (transcoding)" = "HandBrakeCLI"
    "AutoRipper (main UI)"       = "AutoRipper"
    "AutoRipperTranscoder"       = "AutoRipperTranscoder"
    "FileBot"                    = "filebot"
    "Sidecar notifier daemon"    = "pythonw"
}
Write-Host "ACTIVE PROCESSES:" -ForegroundColor Yellow
foreach ($name in $processes.Keys) {
    $procName = $processes[$name]
    $procs = Get-Process -Name $procName -ErrorAction SilentlyContinue
    if ($procs) {
        $cpu = ($procs | Measure-Object -Property CPU -Sum).Sum
        $mem = ($procs | Measure-Object -Property WorkingSet64 -Sum).Sum / 1MB
        Write-Host ("  [RUNNING]  {0,-32}  CPU: {1,8:N0}s  Mem: {2,7:N0} MB" -f $name, $cpu, $mem) -ForegroundColor Green
    } else {
        Write-Host ("  [stopped]  {0}" -f $name) -ForegroundColor DarkGray
    }
}

Write-Host ""
Write-Host "TEMP FILES (D:\AutoRipper-Temp):" -ForegroundColor Yellow
Get-ChildItem $tempDir -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -notin @("Logs","Transcoder") } | ForEach-Object {
    $folder = $_.FullName
    Get-ChildItem $folder -File -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.Length -ge 1GB) {
            $sizeStr = ("{0,7:N2} GB" -f ($_.Length / 1GB))
        } else {
            $sizeStr = ("{0,7:N0} MB" -f ($_.Length / 1MB))
        }
        $modAgo = ((Get-Date) - $_.LastWriteTime).TotalSeconds
        $isLive = if ($modAgo -lt 300) { "WRITING" } else { "idle   " }
        Write-Host ("  [{0}] {1}  {2}" -f $isLive, $sizeStr, $_.Name)
    }
}

Write-Host ""
Write-Host "RECENT LOG (last 8 lines of newest task log):" -ForegroundColor Yellow
$latestLog = Get-ChildItem $logDir -Filter "*.log" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($latestLog) {
    Write-Host "  File: $($latestLog.Name)" -ForegroundColor DarkCyan
    Get-Content $latestLog.FullName -Tail 8 | ForEach-Object { Write-Host "  $_" -ForegroundColor Gray }
}

Write-Host ""
Write-Host "MOVIES LIBRARY (M:\Movies, newest 5):" -ForegroundColor Yellow
Get-ChildItem $moviesDir -Directory -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 5 | ForEach-Object {
    $sub = Get-ChildItem $_.FullName -File -ErrorAction SilentlyContinue | Select-Object -First 1
    $size = if ($sub) { "{0:N2} GB" -f ($sub.Length / 1GB) } else { "—" }
    Write-Host ("  {0,8}  {1}" -f $size, $_.Name)
}

Write-Host ""
Write-Host "============================================" -ForegroundColor Cyan
