"""
Disc Checker - WMI event-driven listener (Python version).

Subscribes to Win32_VolumeChangeEvent via the `wmi` package and fires
disc_checker.py --once whenever the optical drive (G:) reports a disc-insert
event. Python's WMI event watcher delivers events reliably in detached
background processes (unlike PowerShell's Register-CimIndicationEvent in
detached sessions).

Run via Task Scheduler at logon (pythonw.exe so no console window).
"""

import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pythoncom  # required to init COM in a non-main-thread context
import wmi

# --- Config ---
DRIVE             = "G:"
WORKER            = r"%~dp0disc_checker.py"
PYTHON            = r"C:\Python314\pythonw.exe"
STATE_FILE        = Path(r"%~dp0disc_checker_state.json")
LOG_FILE          = Path(r"%~dp0disc_checker_listener.log")
INSERT_DELAY_SEC  = 20

# Force UTF-8 on stdout/stderr
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def reset_state():
    try:
        STATE_FILE.write_text(
            '{"phase": "empty", "last_disc_label": null, "last_fired_at": null}',
            encoding="utf-8",
        )
    except Exception as e:
        log(f"  failed to reset state file: {e}")


def fire_check():
    """Run disc_checker.py --once and log its output."""
    log("  Firing disc_checker.py --once")
    try:
        result = subprocess.run(
            [PYTHON, WORKER, "--once"],
            capture_output=True, text=True, timeout=180,
            creationflags=_NO_WINDOW,
        )
        for line in (result.stdout or "").splitlines():
            if line.strip():
                log(f"    OUT: {line}")
        for line in (result.stderr or "").splitlines():
            if line.strip():
                log(f"    ERR: {line}")
    except subprocess.TimeoutExpired:
        log("    disc_checker timed out (180s)")
    except Exception as e:
        log(f"    disc_checker exception: {e}")


def main():
    log(f"Listener starting. Watching {DRIVE} for Win32_VolumeChangeEvent.")
    pythoncom.CoInitialize()
    try:
        c = wmi.WMI()
        watcher = c.watch_for(raw_wql="SELECT * FROM Win32_VolumeChangeEvent")
        log("Subscription registered. Entering event loop.")

        while True:
            try:
                event = watcher()  # blocks until an event arrives
            except wmi.x_wmi_timed_out:
                continue
            except Exception as e:
                log(f"watcher exception: {e}")
                time.sleep(5)
                continue

            event_type  = getattr(event, "EventType", None)
            drive_name  = getattr(event, "DriveName", None) or ""
            log(f"WMI event: type={event_type} drive={drive_name!r}")

            if drive_name != DRIVE:
                log("  ignored (not optical drive)")
                continue

            if event_type == 2:  # Arrival
                log(f"  Disc INSERTED. Waiting {INSERT_DELAY_SEC} sec for drive to spin up...")
                time.sleep(INSERT_DELAY_SEC)
                fire_check()
            elif event_type == 3:  # Removal
                log("  Disc REMOVED. Resetting state file.")
                reset_state()
            else:
                log(f"  Ignoring event type {event_type}")
    except KeyboardInterrupt:
        log("Listener exiting (KeyboardInterrupt).")
    except Exception as e:
        log(f"FATAL: {e}")
    finally:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass


if __name__ == "__main__":
    main()
