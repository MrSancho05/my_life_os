"""Life OS Windows telemetry watcher + app blocker.

Polls ActivityWatch for the active window, reports focus / distraction time to the
Life OS server, and force-closes distraction apps while the token balance is locked.

Usage:
    pythonw pc_watcher.py          # background loop
    python  pc_watcher.py --test   # one-shot diagnostics
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from logging.handlers import RotatingFileHandler

import requests

# --------------------------------------------------------------------------- configuration
SERVER_URL = "http://<SERVER_IP>:8085"
WEBHOOK_SECRET = "<WEBHOOK_SECRET>"
AW_URL = "http://localhost:5600/api/0"

FOCUS_APPS = {"pycharm64.exe", "code.exe", "cursor.exe", "windowsterminal.exe", "cmd.exe", "powershell.exe"}
FOCUS_TITLE_KEYWORDS = ("google colab", "github", "jupyter", "localhost:5600")

DISTRACTION_APPS = {"telegram.exe", "discord.exe", "steam.exe"}
DISTRACTION_SITES = ("youtube.com", "instagram.com", "tiktok.com", "facebook.com", "x.com", "youtube")

# Never force-closed, whatever the window says.
PROTECTED_APPS = {"explorer.exe", "python.exe", "pythonw.exe", "dwm.exe", "csrss.exe", "winlogon.exe"}

POLL_SECONDS = 10
FOCUS_REPORT_SECONDS = 300       # every 5 min of focus        -> POST minutes=5
DISTRACTION_REPORT_SECONDS = 60  # every 1 min of distraction  -> POST minutes=1
MAX_PENDING_EVENTS = 1000        # bound the offline queue (oldest dropped first)
HTTP_TIMEOUT = 5

_HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = r"C:\life_os\watcher.log" if os.name == "nt" else os.path.join(_HERE, "watcher.log")
STATE_PATH = r"C:\life_os\state.json" if os.name == "nt" else os.path.join(_HERE, "state.json")

log = logging.getLogger("pc_watcher")


def setup_logging(to_console=False):
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(fmt)
        log.addHandler(handler)
    except OSError:
        pass  # logging must never stop the watcher
    if to_console and sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(fmt)
        log.addHandler(console)


def out(text):
    # pythonw has no stdout
    if sys.stdout is not None:
        print(text)


# --------------------------------------------------------------------------- ActivityWatch
def _bucket_sort_key(item):
    info = item[1]
    return info.get("last_updated") or info.get("created") or ""


def find_window_bucket():
    """Id of the most recently updated aw-watcher-window bucket, or None."""
    resp = requests.get(AW_URL + "/buckets", timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    buckets = [
        (bid, info)
        for bid, info in resp.json().items()
        if bid.startswith("aw-watcher-window") or info.get("type") == "currentwindow"
    ]
    if not buckets:
        return None
    return max(buckets, key=_bucket_sort_key)[0]


def get_active_window():
    """Return (app, title) in lowercase, or None if there is no window event yet."""
    bucket = find_window_bucket()
    if bucket is None:
        log.warning("no aw-watcher-window bucket found")
        return None
    resp = requests.get("%s/buckets/%s/events" % (AW_URL, bucket), params={"limit": 1}, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    events = resp.json()
    if not events:
        return None
    data = events[0].get("data", {})
    return str(data.get("app", "")).lower(), str(data.get("title", "")).lower()


def user_is_afk():
    """True when the aw-watcher-afk bucket says the user is away. Best effort: False if unknown."""
    try:
        resp = requests.get(AW_URL + "/buckets", timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        afk = [(b, i) for b, i in resp.json().items() if b.startswith("aw-watcher-afk")]
        if not afk:
            return False
        bucket = max(afk, key=_bucket_sort_key)[0]
        resp = requests.get("%s/buckets/%s/events" % (AW_URL, bucket), params={"limit": 1}, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        events = resp.json()
        return bool(events) and events[0].get("data", {}).get("status") == "afk"
    except Exception as exc:
        log.warning("afk check failed: %s", exc)
        return False


# --------------------------------------------------------------------------- classification
def _contains(text, keyword):
    # Keyword must not be glued to other letters/digits ("x.com" must not match "dropbox.com").
    return re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(keyword), text) is not None


def classify(app, title):
    """Return 'distraction', 'focus' or None. App rules win over title rules."""
    if app in DISTRACTION_APPS:
        return "distraction"
    if app in FOCUS_APPS:
        return "focus"
    if any(_contains(title, kw) for kw in DISTRACTION_SITES):
        return "distraction"
    if any(_contains(title, kw) for kw in FOCUS_TITLE_KEYWORDS):
        return "focus"
    return None


# --------------------------------------------------------------------------- server
def _headers():
    return {"X-Webhook-Secret": WEBHOOK_SECRET}


def get_token_balance():
    """Return the server's JSON ({'balance': int, 'locked': bool}) or None on failure."""
    try:
        resp = requests.get(SERVER_URL + "/api/token-balance", headers=_headers(), timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        log.error("token-balance request failed: %s", exc)
        return None


def send_activity(event):
    """POST one event. Returns 'ok', 'retry' (try again later) or 'drop' (server rejects it for good)."""
    payload = {
        "device": "pc",
        "app": event["app"],
        "category": event["category"],
        "minutes": event["minutes"],
        "event_id": event["id"],  # the server ignores a repeated id, so a retry can never double count
    }
    try:
        resp = requests.post(SERVER_URL + "/api/activity", json=payload, headers=_headers(), timeout=HTTP_TIMEOUT)
    except Exception as exc:
        log.error("activity POST failed (%s): %s", payload, exc)
        return "retry"
    if resp.status_code == 200:
        log.info("sent %s", payload)
        return "ok"
    log.error("activity POST %s -> HTTP %s %s", payload, resp.status_code, resp.text[:200])
    if resp.status_code in (400, 422):
        return "drop"  # malformed for the server; retrying would block the queue forever
    return "retry"


def kill_app(app):
    if app in PROTECTED_APPS or not re.fullmatch(r"[\w.\- ]+\.exe", app):
        log.warning("refusing to kill %r", app)
        return False
    try:
        result = subprocess.run(
            ["taskkill", "/F", "/IM", app], capture_output=True, text=True, timeout=15
        )
        log.info("taskkill %s -> rc=%s %s", app, result.returncode, (result.stdout or result.stderr).strip())
        return result.returncode == 0
    except Exception as exc:
        log.error("taskkill %s failed: %s", app, exc)
        return False


# --------------------------------------------------------------------------- persistent state
def new_state():
    return {"focus": {}, "distraction": {}, "pending": []}


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        state = new_state()
        for key in ("focus", "distraction"):
            state[key] = {str(k): float(v) for k, v in data.get(key, {}).items()}
        state["pending"] = [
            e for e in data.get("pending", [])
            if isinstance(e, dict) and {"id", "app", "category", "minutes"} <= set(e)
        ]
        return state
    except FileNotFoundError:
        return new_state()
    except Exception as exc:
        log.error("could not read %s (%s); starting fresh", STATE_PATH, exc)
        return new_state()


def save_state(state):
    """Atomic write so a crash or power loss never leaves a half-written state file."""
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, STATE_PATH)
    except Exception as exc:
        log.error("could not save state: %s", exc)


# --------------------------------------------------------------------------- main loop
def enqueue_completed(state, bank, category, threshold, minutes):
    """Turn every completed interval in `bank` into a pending event (no network here)."""
    while sum(bank.values()) >= threshold:
        dominant = max(bank, key=bank.get)
        state["pending"].append(
            {"id": uuid.uuid4().hex, "app": dominant, "category": category, "minutes": minutes}
        )
        remaining = float(threshold)  # remove one interval's worth of time, dominant app first
        for key in sorted(bank, key=bank.get, reverse=True):
            take = min(bank[key], remaining)
            bank[key] -= take
            remaining -= take
            if remaining <= 0:
                break
    for key in [k for k, v in bank.items() if v <= 1e-9]:
        del bank[key]
    if len(state["pending"]) > MAX_PENDING_EVENTS:
        del state["pending"][: len(state["pending"]) - MAX_PENDING_EVENTS]


def deliver_pending(state):
    """Send queued events in order; stop at the first temporary failure. Returns True if state changed."""
    changed = False
    while state["pending"]:
        result = send_activity(state["pending"][0])
        if result == "retry":
            break
        state["pending"].pop(0)
        changed = True
    return changed


def run_loop():
    state = load_state()
    last = time.monotonic()
    log.info(
        "watcher started (server=%s, pending=%d, banked focus=%ds, distraction=%ds)",
        SERVER_URL, len(state["pending"]), sum(state["focus"].values()), sum(state["distraction"].values()),
    )
    while True:
        time.sleep(POLL_SECONDS)
        now = time.monotonic()
        elapsed = min(now - last, POLL_SECONDS * 2)  # a sleep/suspend gap must not count as activity
        last = now
        try:
            window = get_active_window()
            if window is not None and not user_is_afk():
                app, title = window
                category = classify(app, title)
                if category == "distraction":
                    gate = get_token_balance()
                    if gate is not None and gate.get("locked") is True:
                        log.warning(
                            "locked (%s) and distracted by %s (%s): closing",
                            gate.get("lock_reason"), app, title[:60],
                        )
                        kill_app(app)
                    else:
                        state["distraction"][app] = state["distraction"].get(app, 0) + elapsed
                elif category == "focus":
                    state["focus"][app] = state["focus"].get(app, 0) + elapsed

            enqueue_completed(state, state["focus"], "focus", FOCUS_REPORT_SECONDS, 5)
            enqueue_completed(state, state["distraction"], "distraction", DISTRACTION_REPORT_SECONDS, 1)
            save_state(state)  # every poll: queued events and banked seconds survive a reboot
            if deliver_pending(state):
                save_state(state)
        except Exception as exc:  # never die silently
            log.exception("loop iteration failed: %s", exc)


# --------------------------------------------------------------------------- --test
def run_test():
    ok = True
    out("== ActivityWatch (%s) ==" % AW_URL)
    try:
        bucket = find_window_bucket()
        out("connection: OK")
        out("window bucket: %s" % bucket)
        window = get_active_window() if bucket else None
        if window:
            out("active window: app=%r title=%r" % window)
            out("classified as: %s" % classify(*window))
        else:
            out("active window: none detected")
            ok = False
    except Exception as exc:
        log.error("ActivityWatch test failed: %s", exc)
        out("connection: FAILED (%s)" % exc)
        ok = False

    out("== Life OS server (%s) ==" % SERVER_URL)
    try:
        resp = requests.get(SERVER_URL + "/api/token-balance", headers=_headers(), timeout=HTTP_TIMEOUT)
        out("HTTP %s: %s" % (resp.status_code, resp.text.strip()))
        if resp.status_code != 200:
            ok = False
    except Exception as exc:
        log.error("server test failed: %s", exc)
        out("connection: FAILED (%s)" % exc)
        ok = False

    out("RESULT: %s" % ("all checks passed" if ok else "some checks FAILED (see %s)" % LOG_PATH))
    return 0 if ok else 1


def acquire_single_instance():
    """Windows named mutex so startup + manual launch do not run two watchers."""
    if os.name != "nt":
        return True
    import ctypes

    ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\LifeOSPcWatcher")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def main():
    test = "--test" in sys.argv[1:]
    setup_logging(to_console=test)
    if "<" in SERVER_URL or "<" in WEBHOOK_SECRET:
        out("Set SERVER_URL and WEBHOOK_SECRET at the top of pc_watcher.py first.")
        return 2
    if test:
        return run_test()
    if not acquire_single_instance():
        log.info("another watcher instance is already running; exiting")
        return 0
    run_loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
