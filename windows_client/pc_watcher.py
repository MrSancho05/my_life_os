from __future__ import annotations

# Life OS Windows telemetry watcher + app blocker (strict 1-Goal-1-App).
#
# Polls ActivityWatch for the active window, classifies it into exactly one approved goal
# (or a distraction), reports the time to the Life OS server, and force-closes distractions
# while the server says the token bank is locked.
#
# Usage:
#     pythonw pc_watcher.py          # background loop
#     python  pc_watcher.py --test   # one-shot diagnostics


import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

import requests

# --------------------------------------------------------------------------- configuration
SERVER_URL = "http://<SERVER_IP>:8085"
WEBHOOK_SECRET = "<WEBHOOK_SECRET>"
AW_URL = "http://localhost:5600/api/0"

# Strict 1-Goal-1-App rules (lowercase app name / window title). Mirrors the server's classify_activity.
# PC goals of the Top-5 (Ibodat va Intizom and Arab Tili live on the phone / Telegram routines).
GOAL_ML = "ML & Career"
GOAL_UNI = "Universitet (80/20)"
GOAL_ENG = "Texnik Ingliz tili"
# Notion is a system utility, not a goal: 10 min/day with zero reward, then a distraction.
NOTION_UTILITY = "Notion-Utility"

ML_APPS = {"code.exe", "pycharm64.exe", "cursor.exe"}
ML_TITLES = ("jupyter", "colab", "localhost:5600")
UNI_TITLES = ("pdp", "lms", "hemis")                                                # browser only
ENG_TITLES = ("scikit-learn", "docs.python", "pytorch", "arxiv", "huggingface")     # browser only
NOTION_APPS = {"notion.exe"}
NOTION_TITLES = ("notion",)                                                         # notion.so tabs
TELEGRAM_APPS = {"telegram.exe"}
TELEGRAM_TITLES = ("web.telegram.org", "t.me", "telegram web")                      # browser only

BROWSERS = {
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "opera_gx.exe",
    "vivaldi.exe", "browser.exe", "yandex.exe", "arc.exe",
}

# Windows shell / system / the watcher itself: never counted and never force-closed.
SYSTEM_APPS = {
    "", "unknown", "explorer.exe", "dwm.exe", "csrss.exe", "winlogon.exe", "logonui.exe", "lockapp.exe",
    "searchhost.exe", "searchapp.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe",
    "applicationframehost.exe", "textinputhost.exe", "taskmgr.exe", "systemsettings.exe",
    "python.exe", "pythonw.exe", "aw-qt.exe", "aw-server.exe", "aw-watcher-window.exe", "aw-watcher-afk.exe",
}
PROTECTED_APPS = SYSTEM_APPS

TELEGRAM_GRACE_SECONDS = 180   # free Telegram time per visit; resets when you leave Telegram
NOTION_CAP_SECONDS = 600       # Notion utility allowance per day (10 min), then distraction
DAY_START_HOUR = 6             # the day rolls over at 06:00, like the server's token day

POLL_SECONDS = 10
FOCUS_REPORT_SECONDS = 300       # every 5 min of focus        -> POST minutes=5
UTILITY_REPORT_SECONDS = 300     # every 5 min of Notion       -> POST category=utility, minutes=5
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
    # Keyword must not be glued to other letters/digits ("lms" must not match "films").
    return re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(keyword), text) is not None


def _any(title, keywords):
    return any(_contains(title, kw) for kw in keywords)


def classify_window(app, title):
    """Return (kind, goal): kind is 'focus', 'utility', 'telegram', 'neutral' or 'distraction'.

    Same precedence as the server: approved app > Notion > approved window title > distraction.
    """
    if app in SYSTEM_APPS:
        return "neutral", None
    is_browser = app in BROWSERS
    if app in TELEGRAM_APPS or (is_browser and _any(title, TELEGRAM_TITLES)):
        return "telegram", None
    if app in ML_APPS:
        return "focus", GOAL_ML  # VS Code editing notion_service.py is still ML
    if app in NOTION_APPS or (is_browser and _any(title, NOTION_TITLES)):
        return "utility", NOTION_UTILITY
    if _any(title, ML_TITLES):
        return "focus", GOAL_ML
    if is_browser:
        if _any(title, UNI_TITLES):
            return "focus", GOAL_UNI
        if _any(title, ENG_TITLES):
            return "focus", GOAL_ENG
        return "distraction", None  # any other browser tab
    return "distraction", None  # any other unapproved app


def local_day(now=None):
    now = now or datetime.now()
    return (now - timedelta(hours=DAY_START_HOUR)).strftime("%Y-%m-%d")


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
        "title": (event.get("title") or "")[:300],
        "category": event["category"],
        "minutes": event["minutes"],
        "event_id": event["id"],  # the server ignores a repeated id, so a retry can never double count
    }
    if event.get("goal"):
        payload["goal"] = event["goal"]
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
    return {
        "day": local_day(),
        "notion_secs": 0.0,     # Notion utility seconds used today (cap: NOTION_CAP_SECONDS)
        "telegram_secs": 0.0,   # seconds of the current Telegram visit (grace: TELEGRAM_GRACE_SECONDS)
        "focus": {},            # goal -> {"secs", "app", "title"}
        "utility": {"secs": 0.0, "app": "notion.exe", "title": ""},  # banked Notion seconds
        "distraction": {},      # app -> seconds
        "titles": {},           # app -> last window title
        "pending": [],          # events waiting to be delivered, in order
    }


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return new_state()
    except Exception as exc:
        log.error("could not read %s (%s); starting fresh", STATE_PATH, exc)
        return new_state()
    state = new_state()
    try:
        state["day"] = str(data.get("day") or state["day"])
        state["notion_secs"] = float(data.get("notion_secs", data.get("admin_secs", 0)))
        util = data.get("utility")
        if isinstance(util, dict):
            state["utility"] = {"secs": float(util.get("secs", 0)), "app": str(util.get("app", "notion.exe")),
                                "title": str(util.get("title", ""))}
        state["telegram_secs"] = float(data.get("telegram_secs", 0))
        for key, value in data.get("focus", {}).items():
            if isinstance(value, dict):
                bank = {
                    "secs": float(value.get("secs", 0)),
                    "app": str(value.get("app", "")),
                    "title": str(value.get("title", "")),
                }
                key = {"Universitet": GOAL_UNI}.get(str(key), str(key))  # old goal names
                if key == "Tizim boshqaruvi":  # retired fake goal: its Notion time is utility now
                    state["utility"]["secs"] += bank["secs"]
                else:
                    state["focus"][key] = bank
            else:  # state.json of the previous version: {app: seconds}
                kind, goal = classify_window(str(key), "")
                if kind == "focus":
                    state["focus"][goal] = {"secs": float(value), "app": str(key), "title": ""}
        for key, value in data.get("distraction", {}).items():
            state["distraction"][str(key)] = float(value)
        state["titles"] = {str(k): str(v) for k, v in data.get("titles", {}).items()}
        state["pending"] = [
            e for e in data.get("pending", [])
            if isinstance(e, dict) and {"id", "app", "category", "minutes"} <= set(e)
        ]
    except Exception as exc:
        log.error("state file %s is malformed (%s); starting fresh", STATE_PATH, exc)
        return new_state()
    return state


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


# --------------------------------------------------------------------------- accounting
def _trim_pending(state):
    if len(state["pending"]) > MAX_PENDING_EVENTS:
        del state["pending"][: len(state["pending"]) - MAX_PENDING_EVENTS]


def enqueue_focus(state):
    """Every completed 5 minutes of one goal becomes one focus event for that goal."""
    for goal, bank in state["focus"].items():
        while bank["secs"] >= FOCUS_REPORT_SECONDS:
            state["pending"].append({
                "id": uuid.uuid4().hex, "app": bank["app"], "title": bank["title"],
                "category": "focus", "goal": goal, "minutes": FOCUS_REPORT_SECONDS // 60,
            })
            bank["secs"] -= FOCUS_REPORT_SECONDS
    _trim_pending(state)


def enqueue_utility(state):
    """Every completed 5 minutes of Notion becomes one utility event (zero reward on the server)."""
    bank = state["utility"]
    while bank["secs"] >= UTILITY_REPORT_SECONDS:
        state["pending"].append({
            "id": uuid.uuid4().hex, "app": bank["app"], "title": bank["title"],
            "category": "utility", "minutes": UTILITY_REPORT_SECONDS // 60,
        })
        bank["secs"] -= UTILITY_REPORT_SECONDS
    _trim_pending(state)


def enqueue_distraction(state):
    """Every completed minute of distraction (all apps together) becomes one 1-minute event."""
    bank = state["distraction"]
    while sum(bank.values()) >= DISTRACTION_REPORT_SECONDS:
        dominant = max(bank, key=bank.get)
        state["pending"].append({
            "id": uuid.uuid4().hex, "app": dominant, "title": state["titles"].get(dominant, ""),
            "category": "distraction", "minutes": DISTRACTION_REPORT_SECONDS // 60,
        })
        remaining = float(DISTRACTION_REPORT_SECONDS)  # take one minute, dominant app first
        for key in sorted(bank, key=bank.get, reverse=True):
            take = min(bank[key], remaining)
            bank[key] -= take
            remaining -= take
            if remaining <= 0:
                break
    for key in [k for k, v in bank.items() if v <= 1e-9]:
        del bank[key]
    _trim_pending(state)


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


def bank_focus(state, goal, app, title, seconds):
    bank = state["focus"].setdefault(goal, {"secs": 0.0, "app": app, "title": title})
    bank["secs"] += seconds
    bank["app"], bank["title"] = app, title  # the server re-classifies this window to the same goal


def handle_distraction(state, app, title, seconds):
    """Locked: close the app at once. Unlocked: bank the time (1 token minute per 60 s)."""
    gate = get_token_balance()
    if gate is not None and gate.get("locked") is True:
        log.warning("locked (%s) and distracted by %s (%s): closing", gate.get("lock_reason"), app, title[:60])
        kill_app(app)
        return
    state["distraction"][app] = state["distraction"].get(app, 0.0) + seconds
    state["titles"][app] = title


def process_window(state, window, elapsed):
    """Apply one poll's worth of activity to the state (no network except the lock check)."""
    today = local_day()
    if state["day"] != today:
        state["day"], state["notion_secs"] = today, 0.0
    if window is None:
        state["telegram_secs"] = 0.0
        return None
    app, title = window
    kind, goal = classify_window(app, title)
    if kind != "telegram":
        state["telegram_secs"] = 0.0  # leaving Telegram resets the grace window

    if kind == "telegram":
        before = state["telegram_secs"]
        state["telegram_secs"] = before + elapsed
        over = state["telegram_secs"] - max(before, TELEGRAM_GRACE_SECONDS)
        if over > 0:
            handle_distraction(state, app, title, over)
    elif kind == "utility":
        allowed = max(0.0, NOTION_CAP_SECONDS - state["notion_secs"])
        used = min(elapsed, allowed)
        if used > 0:
            state["notion_secs"] += used
            bank = state["utility"]
            bank["secs"] += used
            bank["app"], bank["title"] = app, title
        if elapsed - used > 0:  # past the daily Notion cap
            handle_distraction(state, app, title, elapsed - used)
    elif kind == "focus":
        bank_focus(state, goal, app, title, elapsed)
    elif kind == "distraction":
        handle_distraction(state, app, title, elapsed)
    return kind, goal


def run_loop():
    state = load_state()
    last = time.monotonic()
    log.info(
        "watcher started (server=%s, pending=%d, banked focus=%ds, distraction=%ds)",
        SERVER_URL, len(state["pending"]),
        sum(b["secs"] for b in state["focus"].values()), sum(state["distraction"].values()),
    )
    while True:
        time.sleep(POLL_SECONDS)
        now = time.monotonic()
        elapsed = min(now - last, POLL_SECONDS * 2)  # a sleep/suspend gap must not count as activity
        last = now
        try:
            window = get_active_window()
            if window is not None and user_is_afk():
                window = None
            process_window(state, window, elapsed)
            enqueue_focus(state)
            enqueue_utility(state)
            enqueue_distraction(state)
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
            kind, goal = classify_window(*window)
            out("classified as: %s%s" % (kind, " -> %s" % goal if goal else ""))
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
