"""
AutoRipper Notifier — sidecar watcher that sends Telegram pings for state transitions.
AutoRipper itself only notifies on completion; this fills the gap.

Tails new log files in the AutoRipper temp/logs folder and sends a ping when it detects:
  - Task started (rip beginning)
  - Transcoding started (HandBrake kicked in)
  - Final file moved (FileBot rename + push to your media library)
  - Failure

Runs as a background daemon. Launched via Task Scheduler at user logon.
"""

import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

import os

# All paths overridable via env vars; defaults match AutoRipper's stock layout.
TEMP_ROOT  = Path(os.environ.get("AUTORIPPER_TEMP_ROOT", r"D:\AutoRipper-Temp"))
LOG_DIR    = TEMP_ROOT / "Logs"
SETTINGS   = Path(os.environ.get("AUTORIPPER_SETTINGS",
                                 str(Path.home() / "AppData" / "Roaming" / "AutoRipper" / "settings.json")))
STATE_FILE = Path(os.environ.get("AUTORIPPER_NOTIFIER_STATE",
                                 str(Path(__file__).resolve().parent / "autoripper_notifier_state.json")))
POLL_SECONDS = int(os.environ.get("AUTORIPPER_NOTIFIER_POLL_SECONDS", "15"))

# Two log sources: AutoRipper main task logs (Logs/*.log) and Transcoder per-movie logs (<MovieName>/transcode_*.log)
# Patterns are checked against BOTH log files for any given task.

PATTERNS = {
    "started":          re.compile(r"Attempt \d+/\d+: (Movie|TV Show): (.+)"),
    "rip_complete":     re.compile(r"\[INFO\] Operation succeeded on attempt"),
    "transcode_start":  re.compile(r"TRANSCODING START|Starting transcode \d+/\d+"),
    "transcode_done":   re.compile(r"TRANSCODING COMPLETE|File replacement completed"),
    "filebot_start":    re.compile(r"FileBot.*license|Running FileBot|\[FileBot\]"),
    "moved":            re.compile(r"(Manual fallback moved|FileBot moved|Moved): .+ \u2192 (M:\\.+)"),
    "task_complete":    re.compile(r"\[INFO\] Task COMPLETED"),
    "failed":           re.compile(r"\[ERROR\] Task failed: (.+)|FATAL ERROR: (.+)|\[ERROR\] Operation failed after \d+ attempt\(s\): (.+)|\[ERROR\] Movie rip error: (.+)|MAKEMKV ERROR DETECTED"),
}

# Two parallel message sets — chosen per-log based on the "Transcode: True/False"
# line in the task settings. When transcode is disabled, AutoRipper rips, renames,
# and silently moves the raw MKV to M:\Movies, then logs "Task COMPLETED" — there's
# no transcode_start / transcode_done / Moved: chain to follow.
MESSAGES_TRANSCODE = {
    "started":         "AutoRipper: Starting rip - {detail}",
    "rip_complete":    "AutoRipper: Rip stage complete. Queuing for transcode...",
    "transcode_start": "AutoRipper: HandBrake transcoding now (CPU x265, ~20-90 min depending on length)",
    "transcode_done":  "AutoRipper: Transcode complete. Moving to Jellyfin library now...",
    "moved":           "AutoRipper: DONE - file at {detail}. Jellyfin scan in 1-5 min.",
    "failed":          "AutoRipper: FAILED - {detail}",
}

MESSAGES_NO_TRANSCODE = {
    "started":         "AutoRipper: Starting rip - {detail} (transcode disabled - raw MKV will be saved)",
    "rip_complete":    "AutoRipper: Rip complete. Skipping transcode (disabled). Moving raw MKV to library...",
    "task_complete":   "AutoRipper: DONE - raw MKV in M:\\Movies. Jellyfin scan in 1-5 min.",
    "failed":          "AutoRipper: FAILED - {detail}",
}

TRANSCODE_RE = re.compile(r"\[INFO\]\s+Transcode:\s+(True|False)", re.IGNORECASE)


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
    except Exception:
        return False


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            return {}
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def scan_log(path, seen_keys):
    """Return (transcode_enabled, [(state_key, detail), ...]) for new triggers."""
    triggers = []
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return True, triggers

    # Detect transcode setting — defaults to True if not found (transcoder logs
    # don't have this line; they're only created when transcode IS enabled).
    transcode_enabled = True
    m = TRANSCODE_RE.search(text)
    if m and m.group(1).lower() == "false":
        transcode_enabled = False

    # Choose the active state set so we don't fire transcode-related triggers
    # in a no-transcode run, and don't fire task_complete in a transcode run
    # (the moved/transcode_done chain handles that case).
    active_messages = MESSAGES_NO_TRANSCODE if not transcode_enabled else MESSAGES_TRANSCODE

    for state, pattern in PATTERNS.items():
        if state in seen_keys:
            continue
        if state not in active_messages:
            continue  # not relevant for this run's transcode mode
        m = pattern.search(text)
        if m:
            detail = ""
            if m.groups():
                for grp in reversed(m.groups()):
                    if grp:
                        detail = grp.strip()
                        break
            triggers.append((state, detail))
    return transcode_enabled, triggers


def collect_all_logs():
    """Returns dict {log_id: Path} of both main task logs AND transcoder logs."""
    logs = {}
    if LOG_DIR.exists():
        for p in LOG_DIR.glob("*.log"):
            logs[p.name] = p
    if TEMP_ROOT.exists():
        for subdir in TEMP_ROOT.iterdir():
            if subdir.is_dir() and subdir.name not in ("Logs", "Transcoder"):
                for p in subdir.glob("transcode_*.log"):
                    logs[f"{subdir.name}/{p.name}"] = p
    return logs


def bootstrap_state_if_first_run(state):
    """First run: mark all existing logs (main + transcoder) as fully processed."""
    if state:
        return state
    all_keys = sorted(PATTERNS.keys())
    for log_id in collect_all_logs():
        state[log_id] = all_keys
    return state


def messages_for(transcode_enabled):
    return MESSAGES_NO_TRANSCODE if not transcode_enabled else MESSAGES_TRANSCODE


def main():
    token, chat_id, enabled = load_telegram_config()
    if not (enabled and token and chat_id):
        print("Telegram not configured/enabled in AutoRipper settings.json — exiting.")
        return

    state = load_state()
    is_first_run = not state
    state = bootstrap_state_if_first_run(state)
    if is_first_run:
        save_state(state)
        print(f"First run — skipping {len(state)} stale logs, only notifying for NEW activity from now.")
    print(f"Watching {LOG_DIR} (poll every {POLL_SECONDS}s)")

    while True:
        try:
            for log_id, log_path in collect_all_logs().items():
                seen = set(state.get(log_id, []))
                transcode_enabled, triggers = scan_log(log_path, seen)
                msgs = messages_for(transcode_enabled)
                for trigger_state, detail in triggers:
                    msg_template = msgs.get(trigger_state)
                    if msg_template:
                        msg = msg_template.format(detail=detail)
                        if send_telegram(token, chat_id, msg):
                            print(f"[{log_id}] sent: {trigger_state}")
                        seen.add(trigger_state)
                state[log_id] = sorted(seen)
            save_state(state)
        except Exception as e:
            print(f"Loop error: {e}")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
