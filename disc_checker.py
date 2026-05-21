"""
Disc Pre-Check Daemon — fires when a disc is inserted into the configured drive.

Identifies the disc via MakeMKV's CINFO output, checks a remote Jellyfin
library (SQLite DB via SSH) for an existing copy, compares quality
(UHD/BD/DVD vs existing rip width), and pings Telegram with one of:

  NEW       — not in library, ready to rip
  HAVE      — already in library at equal or better quality, skip
  UPGRADE   — in library but at lower quality (disc is UHD, lib is BD)
  UNKNOWN   — couldn't identify the disc

Runs as a background daemon, typically via Task Scheduler at logon.

All paths and remote-host details are env-var overridable — see CONFIG block below.
Use `python disc_checker.py --once` to run a single check synchronously
(for manual diagnostics).
"""

import argparse
import atexit
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

# Force UTF-8 on stdout/stderr so emoji in log lines don't crash on Windows cp1252 consoles
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

# On Windows, suppress console windows for spawned children (makemkvcon, ssh)
# so the daemon doesn't flash terminals every poll cycle.
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0

# --- Config (override via env vars) ----------------------------------------

HERE = Path(__file__).resolve().parent

MAKEMKV       = os.environ.get("MAKEMKV_CON",
                               r"C:\Program Files (x86)\MakeMKV\makemkvcon64.exe")
SETTINGS      = Path(os.environ.get("AUTORIPPER_SETTINGS",
                                    str(Path.home() / "AppData" / "Roaming" / "AutoRipper" / "settings.json")))
STATE_FILE    = Path(os.environ.get("DISC_CHECKER_STATE", str(HERE / "disc_checker_state.json")))
LOCK_FILE     = Path(os.environ.get("DISC_CHECKER_LOCK",  str(HERE / "disc_checker.lock")))
SSH_KEY       = os.environ.get("DISC_CHECKER_SSH_KEY", str(Path.home() / ".ssh" / "id_ed25519"))

# Remote host hosting the Jellyfin DB. Format: user@host  (e.g. "root@192.168.1.10")
JELLYFIN_HOST = os.environ.get("JELLYFIN_HOST", "root@YOUR_NAS_IP")
JELLYFIN_DB   = os.environ.get("JELLYFIN_DB_PATH", "/mnt/appdata/Jellyfin/data/jellyfin.db")
POLL_SECONDS       = 15   # normal interval when drive is free
BUSY_RETRY_SECONDS = 5    # tighter retry when another makemkvcon is holding the drive
EMPTY_CONFIRM_POLLS = 3   # require N consecutive "no disc" reads before marking empty
                          # (avoids state reset from transient drive states post-rip)

# Quality classification thresholds (size-based fallback ONLY).
# These are deliberately conservative — DVD-9 dual-layer goes up to 8.5 GB, so
# a 5-GB threshold for BD would misclassify most movie DVDs. Real classification
# uses video WIDTH parsed from MakeMKV's SINFO output (see _classify_disc_type).
UHD_MIN_GB    = 30
BD_MIN_GB     = 15

# Width thresholds for resolution-based classification. Letterboxed heights vary,
# but encoded WIDTH is stable per format: DVD=720, BD=1920, UHD=3840.
WIDTH_UHD_MIN = 3000
WIDTH_BD_MIN  = 1500

# Expected RESOLUTION per disc type, using WIDTH (more reliable than height
# because letterboxing reduces height while keeping the source width intact).
DISC_WIDTHS  = {"UHD": 3840, "BD": 1920, "DVD": 720}


# --- Singleton lock (prevents duplicate daemons from racing the drive) -----

def _pid_is_our_daemon(pid):
    """Return True if `pid` is a running pythonw process executing disc_checker.py.
    Anything else (different exe, different script, stale PID) is treated as not-us."""
    try:
        out = subprocess.run(
            ["wmic", "process", "where", f"ProcessId={pid}", "get", "CommandLine", "/value"],
            capture_output=True, text=True, timeout=10,
            creationflags=_NO_WINDOW,
        )
        return "disc_checker.py" in (out.stdout or "")
    except Exception:
        # If we can't tell, err on the side of "not ours" so a stale lock
        # doesn't permanently lock out future runs.
        return False


def acquire_singleton_lock():
    """Atomically claim the singleton lock. Returns True on success; if another
    live instance already holds the lock, returns False and the caller should
    exit. Stale locks (PID no longer running) are reclaimed."""
    if LOCK_FILE.exists():
        try:
            old_pid = int(LOCK_FILE.read_text().strip())
            if old_pid != os.getpid() and _pid_is_our_daemon(old_pid):
                print(f"another disc_checker daemon is already running (PID {old_pid}); exiting",
                      file=sys.stderr)
                return False
            # stale or our own — fall through and overwrite
        except Exception:
            pass  # corrupted lock; overwrite

    try:
        LOCK_FILE.write_text(str(os.getpid()))
    except Exception as e:
        print(f"could not write lock file: {e}", file=sys.stderr)
        return False

    atexit.register(_release_lock)
    return True


def _release_lock():
    """Delete the lock file IF it still holds our PID (avoid deleting another
    instance's lock if something weird happened)."""
    try:
        if LOCK_FILE.exists() and LOCK_FILE.read_text().strip() == str(os.getpid()):
            LOCK_FILE.unlink()
    except Exception:
        pass


# --- Telegram (pattern reused from autoripper_notifier.py) -----------------

def load_telegram_config():
    with SETTINGS.open(encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg.get("TelegramBotToken", ""), cfg.get("TelegramChatId", ""), cfg.get("TelegramEnabled", False)


def send_telegram(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=15) as r:
            return r.status == 200
    except Exception as e:
        print(f"telegram error: {e}", file=sys.stderr)
        return False


# --- State persistence -----------------------------------------------------

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"phase": "empty", "last_disc_label": None, "last_fired_at": None}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


# --- MakeMKV disc identification -------------------------------------------

def _hms_to_seconds(hms):
    """Convert 'H:MM:SS' to seconds. Returns 0 if invalid."""
    try:
        parts = [int(p) for p in hms.split(":")]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
    except Exception:
        pass
    return 0


def _size_str_to_gb(size_str):
    """Convert '25.4 GB' or '1234 MB' to GB float. Returns 0 if invalid."""
    try:
        m = re.match(r"([\d.]+)\s*(GB|MB|KB|TB)", size_str, re.IGNORECASE)
        if not m:
            return 0.0
        n = float(m.group(1))
        unit = m.group(2).upper()
        return {"TB": 1024.0, "GB": 1.0, "MB": 1 / 1024.0, "KB": 1 / (1024.0 * 1024.0)}[unit] * n
    except Exception:
        return 0.0


def _classify_disc_type(main_size_gb, video_width=None):
    """Classify disc as UHD / BD / DVD. Prefer video width (definitive) when
    available; fall back to size thresholds only if MakeMKV didn't return a
    resolution for the main title."""
    if video_width:
        if video_width >= WIDTH_UHD_MIN: return "UHD"
        if video_width >= WIDTH_BD_MIN:  return "BD"
        return "DVD"
    # Size fallback (thresholds are conservative — DVD-9 can be 8.5 GB)
    if main_size_gb >= UHD_MIN_GB: return "UHD"
    if main_size_gb >= BD_MIN_GB:  return "BD"
    return "DVD"


def _is_makemkv_busy():
    """
    Returns True if any other makemkvcon process is currently running.
    Optical drives only support a single reader at a time, so if AutoRipper
    (or any other tool) is ripping, our polling info call would lock the drive
    and slow them down.
    """
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq makemkvcon64.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
            creationflags=_NO_WINDOW,
        )
        # Count lines that mention makemkvcon64
        lines = [l for l in (out.stdout or "").splitlines() if "makemkvcon64" in l]
        return len(lines) > 0
    except Exception:
        return False


def get_disc_info():
    """
    Run makemkvcon info disc:0 and parse output. Returns None if no disc
    present, else dict with disc identification fields.

    Returns sentinel string 'BUSY' if another makemkvcon process is currently
    using the drive (e.g. AutoRipper mid-rip) — caller should skip this cycle.
    """
    if _is_makemkv_busy():
        return "BUSY"

    try:
        out = subprocess.run(
            [MAKEMKV, "-r", "--cache=1", "info", "disc:0"],
            capture_output=True, text=True, timeout=120,
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return None
    except FileNotFoundError:
        print("ERROR: makemkvcon not found at", MAKEMKV, file=sys.stderr)
        return None

    text = out.stdout

    # DRV: 0,STATE,FLAGS,REGION,"DESCRIPTION","LABEL","MOUNT"
    # state=2 means disc present and ready
    drv_match = re.search(r'^DRV:0,(\d+),\d+,\d+,"([^"]*)","([^"]*)","([^"]*)"', text, re.MULTILINE)
    if not drv_match:
        return None
    state, drive_desc, disc_label, mount = drv_match.groups()
    if state != "2":
        return None  # no disc / loading / unloading
    if not disc_label:
        return None

    # CINFO:CODE,LANG,"VALUE"  — disc-level metadata
    # CINFO:30 = title in English (preferred), CINFO:2 = title, CINFO:32 = volume label
    english_title = ""
    for code in ("30", "2"):
        m = re.search(rf'^CINFO:{code},\d+,"([^"]+)"', text, re.MULTILINE)
        if m:
            english_title = m.group(1).strip()
            break
    if not english_title:
        english_title = disc_label

    # Normalize for matching: many discs return the bare volume label in CINFO:30
    # (e.g. "HOW_TO_TRAIN_YOUR_DRAGON") which won't match Jellyfin's pretty title
    # ("How to Train Your Dragon"). Replace underscores with spaces, collapse
    # whitespace, and title-case so case-insensitive Jellyfin lookups succeed.
    english_title = re.sub(r"\s+", " ", english_title.replace("_", " ")).strip()
    if english_title.isupper() or english_title.islower():
        english_title = english_title.title()

    # TINFO:TITLE_INDEX,CODE,LANG,"VALUE"
    # Code 9 = duration "H:MM:SS", Code 10 = size "NN.N GB"
    title_durations = {}
    title_sizes_gb  = {}
    for m in re.finditer(r'^TINFO:(\d+),9,\d+,"([^"]+)"', text, re.MULTILINE):
        title_durations[int(m.group(1))] = _hms_to_seconds(m.group(2))
    for m in re.finditer(r'^TINFO:(\d+),10,\d+,"([^"]+)"', text, re.MULTILINE):
        title_sizes_gb[int(m.group(1))] = _size_str_to_gb(m.group(2))

    # SINFO:TITLE_INDEX,STREAM_INDEX,CODE,LANG,"VALUE"
    # Code 19 = "Video size" like "720x480" / "1920x1080" / "3840x2160".
    # Per-title video width — picked off the first video stream we see for each title.
    title_widths = {}
    for m in re.finditer(r'^SINFO:(\d+),\d+,19,\d+,"(\d+)x\d+"', text, re.MULTILINE):
        idx = int(m.group(1))
        if idx not in title_widths:
            title_widths[idx] = int(m.group(2))

    if not title_durations:
        return None

    # Main title = longest duration
    main_idx = max(title_durations, key=lambda i: title_durations[i])
    main_duration_sec = title_durations[main_idx]
    main_size_gb = title_sizes_gb.get(main_idx, 0.0)
    main_width   = title_widths.get(main_idx)
    disc_type    = _classify_disc_type(main_size_gb, main_width)

    return {
        "label":            disc_label,
        "english_title":    english_title,
        "main_duration_sec": main_duration_sec,
        "main_size_gb":     round(main_size_gb, 1),
        "disc_type":        disc_type,
        "drive_desc":       drive_desc,
        "mount":            mount,
    }


# --- Jellyfin DB query -----------------------------------------------------

# Movie type constant in Jellyfin DB
JF_MOVIE_TYPE = "MediaBrowser.Controller.Entities.Movies.Movie"


def query_jellyfin(title):
    """
    SSH to Tower, query jellyfin.db for a movie matching `title`.
    Match is case-insensitive on Name, ignores leading 'The '.
    Returns None if not found, or dict with name/year/height/codec.
    """
    # Build search variants: as-given, with leading "the " added, and stripped.
    # SQLite REPLACE() doesn't support a position arg, so we do the prefix toggling here.
    raw = title.lower().strip()
    variants = {raw}
    if raw.startswith("the "):
        variants.add(raw[4:])
    else:
        variants.add("the " + raw)

    # Escape single quotes for SQL literals; build IN (...) list
    quoted = ",".join("'" + v.replace("'", "''") + "'" for v in variants)
    # Jellyfin stores video stream as MediaStreamInfos.StreamType=1.
    # We pull WIDTH (more reliable than height for letterboxed films) + Height + Codec.
    sql = (
        "SELECT bi.Name, bi.ProductionYear, "
        "       (SELECT Width  FROM MediaStreamInfos ms "
        "        WHERE ms.ItemId=bi.Id AND ms.StreamType=1 LIMIT 1) AS Width, "
        "       (SELECT Height FROM MediaStreamInfos ms "
        "        WHERE ms.ItemId=bi.Id AND ms.StreamType=1 LIMIT 1) AS Height, "
        "       (SELECT Codec  FROM MediaStreamInfos ms "
        "        WHERE ms.ItemId=bi.Id AND ms.StreamType=1 LIMIT 1) AS Codec "
        "FROM BaseItems bi "
        f"WHERE bi.Type='{JF_MOVIE_TYPE}' "
        f"AND LOWER(bi.Name) IN ({quoted}) "
        "LIMIT 1"
    )

    # Copy DB to /tmp to avoid contending with live writes, query, then clean up.
    remote_cmd = (
        f"cp {JELLYFIN_DB} /tmp/jf_check.db && "
        f"sqlite3 -separator '|' /tmp/jf_check.db {shlex.quote(sql)} ; "
        f"rm -f /tmp/jf_check.db"
    )

    try:
        out = subprocess.run(
            ["ssh", "-i", SSH_KEY, "-o", "StrictHostKeyChecking=no", JELLYFIN_HOST, remote_cmd],
            capture_output=True, text=True, timeout=30,
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return None

    line = (out.stdout or "").strip().splitlines()
    if not line:
        return None
    parts = line[0].split("|")
    if len(parts) < 5:
        return None
    name, year, width, height, codec = parts[0], parts[1], parts[2], parts[3], parts[4]
    return {
        "name":   name,
        "year":   int(year) if year.isdigit() else None,
        "width":  int(width) if width.isdigit() else None,
        "height": int(height) if height.isdigit() else None,
        "codec":  codec,
    }


# --- Decision + message formatting -----------------------------------------

def _lib_quality_label(lib):
    """Translate library width into human-readable quality label."""
    w = lib.get("width") or 0
    if w >= 3000: return "4K"
    if w >= 1500: return "1080p"
    if w >  0:    return "DVD-quality"
    return "unknown quality"


def compare_and_format(disc):
    """Take disc info dict, query Jellyfin, return (verdict, telegram_text)."""
    title = disc["english_title"]
    disc_w = DISC_WIDTHS[disc["disc_type"]]

    # Pretty duration H:MM
    secs = disc["main_duration_sec"]
    duration_str = f"{secs // 3600}:{(secs % 3600) // 60:02d}"

    lib = query_jellyfin(title)
    if lib is None:
        verdict = "NEW"
        msg = (
            f"🎬 DISC: {title} ({duration_str}, {disc['disc_type']} {disc['main_size_gb']:.0f} GB). "
            f"NEW to Jellyfin — ready to rip."
        )
        return verdict, msg

    lib_w = lib.get("width")
    lib_year = lib.get("year")
    year_str = f" ({lib_year})" if lib_year else ""
    lib_q = _lib_quality_label(lib)

    if lib_w and disc_w > lib_w + 400:
        # disc resolution materially exceeds library resolution → upgrade
        verdict = "UPGRADE"
        msg = (
            f"⚠️ DISC: {title}{year_str}. You have it at {lib_q} in Jellyfin. "
            f"This is a {disc['disc_type']} disc ({disc['main_size_gb']:.0f} GB) — UPGRADE opportunity."
        )
    else:
        verdict = "HAVE"
        msg = (
            f"✅ DISC: {title}{year_str}. ALREADY in Jellyfin at {lib_q}. "
            f"Disc is {disc['disc_type']} — eject, no need to re-rip."
        )
    return verdict, msg


# --- Main loop --------------------------------------------------------------

def run_once(token, chat_id):
    disc = get_disc_info()
    if disc == "BUSY":
        print(f"[{datetime.now().isoformat(timespec='seconds')}] drive busy (another makemkvcon process is running)")
        return None
    if not disc:
        print(f"[{datetime.now().isoformat(timespec='seconds')}] no disc")
        return None
    verdict, msg = compare_and_format(disc)
    print(f"[{datetime.now().isoformat(timespec='seconds')}] {verdict}: {msg}")
    if token and chat_id:
        send_telegram(token, chat_id, msg)
    return verdict


def daemon(token, chat_id):
    state = load_state()
    print(f"[{datetime.now().isoformat(timespec='seconds')}] disc_checker daemon started "
          f"(phase={state['phase']}, last_label={state.get('last_disc_label')})")

    no_disc_streak = 0   # consecutive polls that returned None (no disc / transient)

    while True:
        sleep_for = POLL_SECONDS
        try:
            disc = get_disc_info()

            if disc == "BUSY":
                # Another makemkvcon process (e.g. AutoRipper's startup scan or a rip)
                # is using the drive. Retry quickly, don't touch state, don't count
                # against the no-disc streak (a busy drive means a disc IS present).
                sleep_for = BUSY_RETRY_SECONDS
                no_disc_streak = 0
            elif disc is None:
                # Could be truly empty, OR a transient state during/after a rip
                # (drive loading, disc spinning down, etc). Only reset state to
                # "empty" after N consecutive misses — otherwise we'll forget
                # we already announced a disc and re-fire when the drive recovers.
                no_disc_streak += 1
                if no_disc_streak >= EMPTY_CONFIRM_POLLS and state["phase"] != "empty":
                    state["phase"] = "empty"
                    save_state(state)
            else:
                no_disc_streak = 0
                label = disc["label"]
                if state["phase"] == "fired" and state.get("last_disc_label") == label:
                    pass  # same disc still in drive, already reported
                else:
                    # New disc inserted OR re-armed after eject
                    verdict, msg = compare_and_format(disc)
                    print(f"[{datetime.now().isoformat(timespec='seconds')}] {verdict}: {msg}")
                    if token and chat_id:
                        send_telegram(token, chat_id, msg)
                    state["phase"] = "fired"
                    state["last_disc_label"] = label
                    state["last_fired_at"] = datetime.now().isoformat(timespec="seconds")
                    save_state(state)
        except Exception as e:
            print(f"loop error: {e}", file=sys.stderr)
        time.sleep(sleep_for)


def main():
    parser = argparse.ArgumentParser(description="Disc Pre-Check Daemon")
    parser.add_argument("--once", action="store_true", help="Run a single check and exit (manual diagnostic)")
    parser.add_argument("--no-telegram", action="store_true", help="Skip sending Telegram (print only)")
    args = parser.parse_args()

    token, chat_id, enabled = load_telegram_config()
    if args.no_telegram or not enabled:
        token, chat_id = "", ""

    if args.once:
        # --once is a manual diagnostic; don't enforce singleton, just run.
        verdict = run_once(token, chat_id)
        sys.exit(0 if verdict else 1)
    else:
        if not acquire_singleton_lock():
            sys.exit(0)  # silent exit — another instance is already running
        daemon(token, chat_id)


if __name__ == "__main__":
    main()
