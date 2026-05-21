# Disc Checker - WMI event-driven listener
#
# Subscribes to Win32_VolumeChangeEvent with an -Action block that fires
# disc_checker.py --once whenever the optical drive reports a disc-insert event.
#
# Uses Register-CimIndicationEvent -Action pattern (NOT Wait-Event) so events
# are delivered reliably even in a detached/hidden PowerShell session.
#
# Run via Task Scheduler at logon.

$DRIVE       = "G:"
$WORKER      = "%~dp0disc_checker.py"
$PYTHON      = "C:\Python314\pythonw.exe"
$STATE_FILE  = "%~dp0disc_checker_state.json"
$LOG_FILE    = "%~dp0disc_checker_listener.log"
$INSERT_DELAY_SEC = 20

function Write-DiscLog {
    param([string]$Message)
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Message"
    Add-Content -Path $LOG_FILE -Value $line -ErrorAction SilentlyContinue
}

Write-DiscLog "Listener starting. Watching $DRIVE for Win32_VolumeChangeEvent."

$source = "DiscCheckerEvent"

# Clean up any stale registration from a prior run
Unregister-Event -SourceIdentifier $source -ErrorAction SilentlyContinue
Get-EventSubscriber -SourceIdentifier $source -ErrorAction SilentlyContinue | Unregister-Event -ErrorAction SilentlyContinue

# Register with an -Action block. The action receives $event in its runspace.
# Variables from the parent scope are NOT available in the action block, so
# we hard-code paths inside.
Register-CimIndicationEvent -Query "SELECT * FROM Win32_VolumeChangeEvent" -SourceIdentifier $source -Action {
    $DRIVE       = "G:"
    $WORKER      = "%~dp0disc_checker.py"
    $PYTHON      = "C:\Python314\pythonw.exe"
    $STATE_FILE  = "%~dp0disc_checker_state.json"
    $LOG_FILE    = "%~dp0disc_checker_listener.log"
    $INSERT_DELAY_SEC = 20

    function Write-Inner {
        param([string]$Message)
        $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Message"
        Add-Content -Path $LOG_FILE -Value $line -ErrorAction SilentlyContinue
    }

    $e     = $event.SourceEventArgs.NewEvent
    $type  = $e.EventType
    $drive = $e.DriveName

    Write-Inner "WMI event fired: type=$type drive=$drive"

    if ($drive -ne $DRIVE) {
        Write-Inner "  ignored (not optical drive $DRIVE)"
        return
    }

    switch ($type) {
        2 {  # Arrival
            Write-Inner "  Disc INSERTED. Waiting $INSERT_DELAY_SEC sec for drive to spin up..."
            Start-Sleep -Seconds $INSERT_DELAY_SEC
            Write-Inner "  Firing disc_checker.py --once"
            $output = & $PYTHON $WORKER --once 2>&1
            foreach ($line in ($output -split "`n")) {
                if ($line) { Write-Inner "    $line" }
            }
        }
        3 {  # Removal
            Write-Inner "  Disc REMOVED. Resetting state file."
            if (Test-Path $STATE_FILE) {
                '{ "phase": "empty", "last_disc_label": null, "last_fired_at": null }' | Set-Content -Path $STATE_FILE -Encoding UTF8
            }
        }
        default {
            Write-Inner "  Ignoring event type $type"
        }
    }
} | Out-Null

Write-DiscLog "Subscription registered. Listener now blocking on sleep loop."

# Keep the host process alive so the action runspace stays available.
# Use Start-Sleep in a loop instead of Wait-Event (events go through the
# -Action runspace, not this main thread).
try {
    while ($true) { Start-Sleep -Seconds 3600 }
}
finally {
    Unregister-Event -SourceIdentifier $source -ErrorAction SilentlyContinue
    Write-DiscLog "Listener exiting."
}
