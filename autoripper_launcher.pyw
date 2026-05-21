"""
AutoRipper Launcher Wrapper

Spawns disc_checker.py daemon, launches AutoRipper.exe in foreground, and
kills the daemon when AutoRipper exits. Result: zero background processes
when AutoRipper isn't running.

Replaces the direct AutoRipper.exe desktop shortcut. Click this instead.
Use .pyw extension so pythonw runs it with no console window.
"""

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Override any of these via env vars if your install paths differ.
AUTORIPPER   = os.environ.get("AUTORIPPER_EXE",   r"C:\Program Files\AutoRipper\AutoRipper.exe")
DISC_CHECKER = os.environ.get("DISC_CHECKER_PY", str(HERE / "disc_checker.py"))
PYTHON       = os.environ.get("PYTHONW_EXE",     r"C:\Python314\pythonw.exe")
LOG_FILE     = Path(os.environ.get("AUTORIPPER_LAUNCHER_LOG", str(HERE / "autoripper_launcher.log")))

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def main():
    log("Launcher invoked. Starting disc_checker daemon + AutoRipper.")

    # Spawn disc_checker daemon (background, hidden)
    try:
        daemon = subprocess.Popen(
            [PYTHON, DISC_CHECKER],
            creationflags=_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        log(f"  daemon PID={daemon.pid}")
    except Exception as e:
        log(f"  failed to spawn daemon: {e}")
        daemon = None

    # Spawn AutoRipper and wait for it
    try:
        autoripper = subprocess.Popen([AUTORIPPER])
        log(f"  AutoRipper PID={autoripper.pid}")
        autoripper.wait()
        log("  AutoRipper exited.")
    except Exception as e:
        log(f"  AutoRipper error: {e}")

    # Kill the daemon now that AutoRipper is gone
    if daemon and daemon.poll() is None:
        try:
            daemon.kill()
            daemon.wait(timeout=5)
            log("  daemon terminated.")
        except Exception as e:
            log(f"  failed to terminate daemon: {e}")

    log("Launcher exiting.")


if __name__ == "__main__":
    main()
