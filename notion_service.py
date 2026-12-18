from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo
from notion_client import AsyncClient
from dotenv import load_dotenv

load_dotenv()

notion = AsyncClient(auth=os.getenv("NOTION_TOKEN"), notion_version="2022-06-28")
TZ = ZoneInfo("Asia/Tashkent")

DB_GOALS = os.getenv("DB_GOALS_ID")
DB_TASKS = os.getenv("DB_TASKS_ID")
DB_LOGS = os.getenv("DB_LOGS_ID")
DB_TOKENS = os.getenv("DB_TOKENS_ID")

log = logging.getLogger(__name__)

TELEMETRY_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "telemetry.db")
VALID_CATEGORIES = ("distraction", "focus", "commute", "utility")

# The "token day" rolls over at 06:00 Tashkent (the same moment the daily debt reset runs),
# so late-night activity is booked to the day that is about to be reset.
TOKEN_DAY_START_HOUR = 6
AUTO_DISTRACTION_TITLE = "Auto-Distraction (PC/Phone)"
DISTRACTION_NOTIFY_BLOCK = 15
FOCUS_BLOCK_MINUTES = 15
FOCUS_BLOCK_REWARD = 5

PRIORITY_PROP_RE = re.compile(r"\b(high|urgent|muhim)\b", re.IGNORECASE)
PRIORITY_NAME_RE = re.compile(r"\[!\]|\b(high|muhim)\b", re.IGNORECASE)
GATE_CACHE_SECONDS = 30

_db_lock = threading.Lock()
_db_ready = False
_async_lock: asyncio.Lock | None = None
_async_lock_loop: Any = None
_gate_cache: tuple[float, str | None] | None = None
_logs_schema_cache: dict[str, Any] | None = None


async def _query_database(
    database_id: str,
    filter_: dict | None = None,
    sorts: list | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Query a Notion database through the pinned (2022-06-28) client, following pagination."""
    results: list[dict] = []
    cursor = None
    while True:
        body: dict[str, Any] = {"page_size": min(limit, 100) if limit else 100}
        if filter_:
            body["filter"] = filter_
        if sorts:
            body["sorts"] = sorts
        if cursor:
            body["start_cursor"] = cursor
        response = await notion.request(
            path=f"databases/{database_id}/query",
            method="POST",
            body=body,
        )
        results.extend(response.get("results", []))
        cursor = response.get("next_cursor")
        if (limit and len(results) >= limit) or not response.get("has_more") or not cursor:
            break
    return results[:limit] if limit else results


async def add_task_to_notion(
    task_name: str,
    planned_mins: int = 30,
    actual_mins: int = 0,
    context: str = "Kompyuter-Fokus",
    status: str = "To Do",
    proof_note: str = "",
    date_iso: str | None = None,
):
    if not date_iso:
        date_iso = datetime.now(TZ).isoformat()

    properties = {
        "Task Name": {"title": [{"text": {"content": task_name}}]},
        "Date": {"date": {"start": date_iso}},
        "Planned Mins": {"number": planned_mins},
        "Actual Mins": {"number": actual_mins},
        "Context": {"select": {"name": context}},
        "Status": {"status": {"name": status}},
    }
    if proof_note:
        properties["Proof Note"] = {"rich_text": [{"text": {"content": proof_note}}]}

    invalidate_priority_cache()
    return await notion.pages.create(
        parent={"database_id": DB_TASKS},
        properties=properties,
    )


async def get_today_tasks(include_future: bool = True):
    """Tasks dated today (and later, unless include_future=False)."""
    now = datetime.now(TZ)
    day_start = datetime.combine(now.date(), dtime.min, tzinfo=TZ)
    conditions: list[dict] = [
        {"property": "Date", "date": {"on_or_after": day_start.isoformat()}}
    ]
    if not include_future:
        day_end = day_start + timedelta(days=1)
        conditions.append({"property": "Date", "date": {"before": day_end.isoformat()}})

    pages = await _query_database(DB_TASKS, {"and": conditions})
    tasks = []
    for page in pages:
        props = page["properties"]
        title_list = props.get("Task Name", {}).get("title", [])
        name = "".join(t.get("plain_text", "") for t in title_list) or "Nomsiz vazifa"
        status = (props.get("Status", {}).get("status") or {}).get("name", "To Do")
        context = (props.get("Context", {}).get("select") or {}).get("name", "")
        mins = props.get("Planned Mins", {}).get("number") or 0
        actual = props.get("Actual Mins", {}).get("number") or 0
        date_value = (props.get("Date") or {}).get("date") or {}
        prio_prop = props.get("Priority") or {}
        priority = (prio_prop.get("select") or prio_prop.get("status") or {}).get("name", "")
        goal_prop = props.get("Goal") or props.get("Maqsad") or {}
        goal = ((goal_prop.get("select") or {}).get("name") if isinstance(goal_prop, dict) else None) or None
        tasks.append(
            {
                "id": page["id"],
                "name": name,
                "status": status,
                "mins": mins,
                "actual_mins": actual,
                "context": context,
                "priority": priority,
                "start": date_value.get("start"),
                "goal": goal,
            }
        )
    return tasks


async def update_task_status(page_id: str, status: str = "Done", actual_mins: int = 0, proof_note: str = ""):
    props = {"Status": {"status": {"name": status}}}
    if actual_mins > 0:
        props["Actual Mins"] = {"number": actual_mins}
    if proof_note:
        props["Proof Note"] = {"rich_text": [{"text": {"content": proof_note}}]}
    invalidate_priority_cache()
    await notion.pages.update(page_id=page_id, properties=props)


def signed_token_minutes(entry_type: str, minutes: int) -> int:
    """Penalties are always negative and rewards always positive, whatever sign the caller used."""
    if entry_type == "Jazo-Cheklov":
        return -abs(int(minutes))
    if entry_type == "Mukofot Tokeni":
        return abs(int(minutes))
    return int(minutes)


async def add_token_or_penalty(reason: str, entry_type: str, minutes: int, date_str: str | None = None):
    date_str = date_str or datetime.now(TZ).strftime("%Y-%m-%d")
    return await notion.pages.create(
        parent={"database_id": DB_TOKENS},
        properties={
            "Reason": {"title": [{"text": {"content": reason}}]},
            "Date": {"date": {"start": date_str}},
            "Type": {"select": {"name": entry_type}},
            "Minutes Balance": {"number": signed_token_minutes(entry_type, minutes)},
            "Active": {"checkbox": True},
        },
    )


async def get_token_balance() -> int:
    """Net balance of all Active rows in Tokens & Penalties (0 when empty)."""
    pages = await _query_database(
        DB_TOKENS,
        {"property": "Active", "checkbox": {"equals": True}},
    )
    total = 0
    for page in pages:
        value = page["properties"].get("Minutes Balance", {}).get("number")
        if value:
            total += value
    return int(total)


# --------------------------------------------------------------------------- priority gate

def is_priority_task(task: dict) -> bool:
    if PRIORITY_PROP_RE.search(task.get("priority") or ""):
        return True
    return PRIORITY_NAME_RE.search(task.get("name") or "") is not None


def invalidate_priority_cache() -> None:
    global _gate_cache
    _gate_cache = None


async def get_pending_priority_task() -> str | None:
    """Name of an unfinished high-priority task scheduled for today (Asia/Tashkent), else None."""
    global _gate_cache
    if _gate_cache and time.monotonic() < _gate_cache[0]:
        return _gate_cache[1]
    tasks = await get_today_tasks(include_future=False)
    pending = next((t["name"] for t in tasks if t["status"] != "Done" and is_priority_task(t)), None)
    _gate_cache = (time.monotonic() + GATE_CACHE_SECONDS, pending)
    return pending


async def get_lock_state() -> dict:
    """Lock decision for /api/token-balance: a pending priority task locks even with a positive balance."""
    balance, pending = await asyncio.gather(
        get_token_balance(), get_pending_priority_task(), return_exceptions=True
    )
    if isinstance(balance, BaseException):
        raise balance
    if isinstance(pending, BaseException):
        log.error("priority gate lookup failed (ignored): %s", pending)
        pending = None
    if pending:
        state = {"balance": balance, "locked": True, "lock_reason": "priority_task_pending", "pending_task": pending}
    elif balance <= 0:
        state = {"balance": balance, "locked": True, "lock_reason": "zero_balance"}
    else:
        state = {"balance": balance, "locked": False, "lock_reason": "unlocked"}
    try:  # Sunday >= 14:00 after a >= 85% Mon-Sat week: everything is unlocked (cached SQLite check)
        import growth

        state = await asyncio.to_thread(growth.apply_sunday_freedom, state)
    except Exception:
        log.exception("sunday freedom check failed (ignored)")
    return state


async def deactivate_negative_tokens() -> tuple[int, int]:
    """Deactivate every active penalty row. Returns (rows deactivated, total debt cleared in minutes)."""
    pages = await _query_database(
        DB_TOKENS,
        {
            "and": [
                {"property": "Active", "checkbox": {"equals": True}},
                {"property": "Minutes Balance", "number": {"less_than": 0}},
            ]
        },
    )
    cleared = 0
    for page in pages:
        await notion.pages.update(page_id=page["id"], properties={"Active": {"checkbox": False}})
        cleared += abs(page["properties"].get("Minutes Balance", {}).get("number") or 0)
        await asyncio.sleep(0.35)  # stay under Notion's ~3 requests/second
    return len(pages), int(cleared)


# --------------------------------------------------------------------------- activity telemetry (SQLite)

# The user's real Top-5 goals, in priority order. Nothing else is ever a goal.
GOAL_ML = "ML & Career"
GOAL_IBODAT = "Ibodat va Intizom"
GOAL_ARAB = "Arab Tili"
GOAL_UNI = "Universitet (80/20)"
GOAL_ENG = "Texnik Ingliz tili"
GOALS = (GOAL_ML, GOAL_IBODAT, GOAL_ARAB, GOAL_UNI, GOAL_ENG)
GOAL_KEYS = {
    GOAL_ML: "ml",
    GOAL_IBODAT: "ibodat",
    GOAL_ARAB: "arab",
    GOAL_UNI: "uni",
    GOAL_ENG: "eng",
}
WEEKLY_TARGETS = {
    GOAL_ML: 480,
    GOAL_IBODAT: 210,
    GOAL_ARAB: 540,
    GOAL_UNI: 180,
    GOAL_ENG: 180,
}
# The single locked app (or app family) of each goal, shown on the dashboard.
GOAL_BADGES = {
    GOAL_ML: "VS Code",
    GOAL_IBODAT: "Al Quran + Rutina",
    GOAL_ARAB: "Quizlet",
    GOAL_UNI: "PDP / LMS",
    GOAL_ENG: "Ibrat / Docs",
}
UNAPPROVED = "Unapproved"
COMMUTE_BUS = "Commute-Bus"
COMMUTE_WALKING = "Commute-Walking"
# Notion is a neutral system utility, NOT a goal: zero reward, zero penalty, no daily cap.
NOTION_UTILITY = "Notion-Utility"
# Offline routines checked off in Telegram credit Ibodat va Intizom (device "routine" is internal only).
ROUTINE_DEVICE = "routine"
ROUTINE_CREDIT_MINUTES = 15
CREDITED_ROUTINES = {"m": "Ertalabki rutina (06:00, 20 otjimaniya)", "q": "Shomdan keyingi Qur'on"}

# Strict 1-Goal-1-App: only these apps / window titles ever count as focus, each for exactly one goal.
GOAL_RULES = (
    (GOAL_ML, ("code.exe", "pycharm64.exe", "cursor.exe", "jupyter", "colab", "localhost:5600")),
    (GOAL_IBODAT, ("al quran", "quran")),
    (GOAL_ARAB, ("quizlet",)),
    (GOAL_UNI, ("pdp", "lms", "hemis")),
    (GOAL_ENG, ("ibrat", "scikit-learn", "docs.python", "pytorch", "arxiv", "huggingface")),
)
# A keyword must not be glued to other letters/digits ("lms" must not match "films").
def _keyword_pattern(keyword: str) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(keyword))


_GOAL_PATTERNS = [(goal, [_keyword_pattern(k) for k in keywords]) for goal, keywords in GOAL_RULES]
_NOTION_PATTERN = _keyword_pattern("notion")  # notion.exe, notion.so, "... - Notion"

BUS_NUDGE_TEXT = "🚌 Avtobusdasiz — bugungi 15 ta yangi arabcha so'zni Quizlet'da takrorlang!"
BUS_NUDGE_MINUTES = 10
BUS_NUDGE_WINDOW = timedelta(minutes=30)
BUS_NUDGE_COOLDOWN = timedelta(hours=2)


def token_day(now: datetime | None = None) -> str:
    """Date string of the current token day (rolls over at 06:00 Asia/Tashkent)."""
    now = (now or datetime.now(TZ)).astimezone(TZ)
    return (now - timedelta(hours=TOKEN_DAY_START_HOUR)).strftime("%Y-%m-%d")


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(TELEMETRY_DB_PATH)


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)]


def _add_missing_columns(conn: sqlite3.Connection, table: str, wanted: dict[str, str]) -> None:
    """Safe migration: add columns an older database lacks; existing data is untouched."""
    present = set(_columns(conn, table))
    for name, decl in wanted.items():
        if name not in present:
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, decl))


_ACTIVITY_COLUMNS = {
    "ts": "TEXT",
    "date_str": "TEXT",
    "device": "TEXT",
    "app": "TEXT",
    "window_title": "TEXT",
    "category": "TEXT",
    "goal_name": "TEXT",
    "minutes": "INTEGER",
    "event_id": "TEXT",  # anti-duplicate key sent by clients
}
_STREAK_COLUMNS = {
    "current_streak": "INTEGER",
    "best_streak": "INTEGER",
    "freeze_shields": "INTEGER",
    "qualified": "INTEGER",
    "used_freeze": "INTEGER",
    "ml_mins": "INTEGER",
    "ibodat_mins": "INTEGER",
    "arab_mins": "INTEGER",
    "uni_mins": "INTEGER",
    "eng_mins": "INTEGER",
    "commute_walking_mins": "INTEGER",
    "commute_bus_mins": "INTEGER",
    "distract_mins": "INTEGER",
}


def _migrate_legacy_telemetry(conn: sqlite3.Connection) -> None:
    """Copy rows of the old `telemetry` table into activity_logs once, so history is kept."""
    if conn.execute("SELECT value FROM meta WHERE key = 'telemetry_migrated'").fetchone():
        return
    legacy = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'telemetry'"
    ).fetchone()
    if legacy:
        cols = set(_columns(conn, "telemetry"))
        event_expr = "event_id" if "event_id" in cols else "NULL"
        rows = conn.execute(
            "SELECT ts, device, app, category, minutes, %s FROM telemetry" % event_expr
        ).fetchall()
        for ts, device, app, category, minutes, event_id in rows:
            moment = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            goal = UNAPPROVED if category == "distraction" else None
            conn.execute(
                "INSERT OR IGNORE INTO activity_logs (ts, date_str, device, app, window_title, category,"
                " goal_name, minutes, event_id) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?)",
                (ts, token_day(moment), device, app, category, goal, minutes, event_id),
            )
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('telemetry_migrated', '1')")


def _migrate_goal_names(conn: sqlite3.Connection) -> None:
    """Once: move rows stored under the old goal set onto the real Top-5 goals."""
    if conn.execute("SELECT value FROM meta WHERE key = 'top5_goals_migrated'").fetchone():
        return
    conn.execute("UPDATE activity_logs SET goal_name = ? WHERE goal_name = 'Universitet'", (GOAL_UNI,))
    # The retired "Tizim boshqaruvi" goal was Notion time: it is a zero-reward utility now.
    conn.execute(
        "UPDATE activity_logs SET category = 'utility', goal_name = ?"
        " WHERE goal_name = 'Tizim boshqaruvi' AND category = 'focus'",
        (NOTION_UTILITY,),
    )
    conn.execute(
        "UPDATE activity_logs SET goal_name = ? WHERE goal_name = ? AND"
        " (LOWER(COALESCE(app, '')) LIKE '%quran%' OR LOWER(COALESCE(window_title, '')) LIKE '%quran%')",
        (GOAL_IBODAT, GOAL_ARAB),
    )
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('top5_goals_migrated', '1')")


def _ensure_db() -> None:
    global _db_ready
    if _db_ready:
        return
    with _db_lock:
        if _db_ready:
            return
        with closing(_connect()) as conn:
            with conn:
                conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS activity_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT,
                        date_str TEXT,
                        device TEXT,
                        app TEXT,
                        window_title TEXT,
                        category TEXT,
                        goal_name TEXT,
                        minutes INTEGER
                    )
                    """
                )
                _add_missing_columns(conn, "activity_logs", _ACTIVITY_COLUMNS)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_date ON activity_logs (date_str, category)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity_logs (ts, category)")
                # A client retry carrying the same event_id is stored once (NULLs stay allowed).
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_activity_event_id ON activity_logs (event_id)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS streak_state (
                        date_str TEXT PRIMARY KEY,
                        current_streak INTEGER,
                        best_streak INTEGER,
                        freeze_shields INTEGER,
                        qualified INTEGER,
                        used_freeze INTEGER,
                        ml_mins INTEGER,
                        ibodat_mins INTEGER,
                        arab_mins INTEGER,
                        uni_mins INTEGER,
                        eng_mins INTEGER,
                        commute_walking_mins INTEGER,
                        commute_bus_mins INTEGER,
                        distract_mins INTEGER
                    )
                    """
                )
                _add_missing_columns(conn, "streak_state", _STREAK_COLUMNS)
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS daily_state (
                        day TEXT PRIMARY KEY,
                        rewarded_blocks INTEGER NOT NULL DEFAULT 0,
                        synced_distraction INTEGER NOT NULL DEFAULT 0,
                        distraction_row_id TEXT
                    )
                    """
                )
                # Anti-cheat: one proof request per user, plus an audit trail of every verdict.
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS pending_proofs (
                        user_id INTEGER PRIMARY KEY,
                        task_id TEXT,
                        task_title TEXT,
                        goal TEXT,
                        requested_at TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS verification_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        date TEXT,
                        task_id TEXT,
                        goal TEXT,
                        method TEXT,
                        result TEXT,
                        reason TEXT,
                        created_at TEXT,
                        credited_mins INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_verification_day ON verification_log (date, task_id, result)")
                # Persistent reply-keyboard bookkeeping: the layout signature each user last received.
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_state (
                        user_id INTEGER PRIMARY KEY,
                        last_kb_sig TEXT,
                        updated_at TEXT
                    )
                    """
                )
                _add_missing_columns(conn, "user_state", _USER_STATE_COLUMNS)
                _add_missing_columns(conn, "pending_proofs", {"light": "INTEGER NOT NULL DEFAULT 0"})
                _ensure_growth_tables(conn)
                _migrate_legacy_telemetry(conn)
                _migrate_goal_names(conn)
        _db_ready = True


# Additive columns of older tables (never dropped, never rewritten).
_USER_STATE_COLUMNS = {
    "daily_gear": "INTEGER DEFAULT 3",       # 3 = 100%, 2 = 40% (busy day), 1 = 5-10 min survival day
    "gear_date": "TEXT",                     # token day the gear was chosen for (another day -> 3)
    "sunday_freedom_active": "INTEGER DEFAULT 0",
}
_STREAK_EXTRA_COLUMNS = {
    "tasks_done": "INTEGER",
    "tasks_planned": "INTEGER",
    "gear": "INTEGER",
    "protected": "INTEGER DEFAULT 0",        # a completed 1-vites survival day: the streak neither grows nor breaks
}

STARTER_REWARDS = (
    ("Sevimli kofe / shirinlik", 300),
    ("Erkin kino/o'yin kechasi", 800),
    ("Yangi kitob yoki do'stlar bilan o'tirish", 1500),
    ("1-ML loyiha marra bayrami", 3000),
)


def _ensure_growth_tables(conn: sqlite3.Connection) -> None:
    """XP ledger, reward shop, Honor Passes, micro-steps and vocabulary SRS (CREATE IF NOT EXISTS only)."""
    _add_missing_columns(conn, "streak_state", _STREAK_EXTRA_COLUMNS)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS xp_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, amount INTEGER,"
        " reason TEXT, goal TEXT, created_at TEXT)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_xp_reason ON xp_ledger (reason)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS reward_items (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, xp_cost INTEGER,"
        " active INTEGER DEFAULT 1)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS reward_redemptions (id INTEGER PRIMARY KEY AUTOINCREMENT, reward_id INTEGER,"
        " title TEXT, xp_cost INTEGER, redeemed_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS honor_pass_log (id INTEGER PRIMARY KEY AUTOINCREMENT, week_key TEXT, task_id TEXT,"
        " used_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS task_micro_steps (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,"
        " task_title TEXT, step_order INTEGER, text TEXT, est_mins INTEGER, done INTEGER DEFAULT 0, done_at TEXT,"
        " created_at TEXT)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_micro_task ON task_micro_steps (task_id, step_order)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS vocab_cards (id INTEGER PRIMARY KEY AUTOINCREMENT, lang TEXT DEFAULT 'ar',"
        " front TEXT, back TEXT, example TEXT, interval_days INTEGER DEFAULT 1, ease REAL DEFAULT 2.5,"
        " reps INTEGER DEFAULT 0, next_review TEXT, created_at TEXT)"
    )
    _add_missing_columns(conn, "vocab_cards", {"front_norm": "TEXT"})
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vocab_due ON vocab_cards (next_review)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS vocab_polls (poll_id TEXT PRIMARY KEY, card_id INTEGER, correct_option_id INTEGER)"
    )
    # Seed the starter rewards once (a user who later deactivates them all is never re-seeded).
    seeded = conn.execute("SELECT value FROM meta WHERE key = 'rewards_seeded'").fetchone()
    if seeded is None:
        if conn.execute("SELECT COUNT(*) FROM reward_items").fetchone()[0] == 0:
            conn.executemany("INSERT INTO reward_items (title, xp_cost, active) VALUES (?, ?, 1)", STARTER_REWARDS)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('rewards_seeded', '1')")


def _utc_stamp(dt: datetime) -> str:
    # Fixed-width UTC format so TEXT comparison in SQLite matches chronological order.
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _goal_minutes(day: str, goal: str, category: str = "focus") -> int:
    _ensure_db()
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(minutes), 0) FROM activity_logs"
            " WHERE date_str = ? AND category = ? AND goal_name = ?",
            (day, category, goal),
        ).fetchone()
    return int(row[0])


def _notion_minutes(day: str) -> int:
    return _goal_minutes(day, NOTION_UTILITY, "utility")


def match_goals(app: str, title: str) -> list[str]:
    """Approved goals whose app/title rules match, in Top-5 order."""
    app_l, title_l = (app or "").lower(), (title or "").lower()
    return [
        goal for goal, patterns in _GOAL_PATTERNS
        if any(p.search(app_l) or p.search(title_l) for p in patterns)
    ]


def is_notion(app: str, title: str) -> bool:
    return bool(_NOTION_PATTERN.search((app or "").lower()) or _NOTION_PATTERN.search((title or "").lower()))


def classify_activity(
    device: str,
    app: str,
    title: str,
    category: str,
    goal: str | None,
    mode: str | None,
    notion_mins_today: int | None = None,  # accepted for backward compatibility; Notion has no cap
) -> tuple[str, str]:
    """Strict 1-Goal-1-App classification -> (category, goal_name), mapped onto the real Top-5 goals.

    * commute keeps its own category: ("commute", "Commute-Bus" | "Commute-Walking").
    * a checked-off Telegram routine (internal device "routine") is Ibodat va Intizom.
    * an approved app (code.exe, quizlet, ...) is focus for its goal, whatever the window title.
    * Notion is a neutral utility, not a goal: always ("utility", "Notion-Utility"), with no daily cap.
      It wins over title keywords, so a Notion page titled "pytorch notes" never becomes focus.
    * an approved app/title is focus for exactly one goal; the client's `goal` only breaks ties.
    * anything else is ("distraction", "Unapproved").
    """
    category = (category or "").strip().lower()
    if category == "commute":
        return ("commute", COMMUTE_BUS if (mode or "").strip().lower() == "bus" else COMMUTE_WALKING)
    if (device or "").strip().lower() == ROUTINE_DEVICE:
        return ("focus", GOAL_IBODAT)
    by_app = match_goals(app, "")  # the app itself is approved (code.exe editing notion_service.py stays ML)
    if by_app:
        return ("focus", goal if goal in by_app else by_app[0])
    if is_notion(app, title):
        return ("utility", NOTION_UTILITY)
    matched = match_goals(app, title)
    if not matched:
        return ("distraction", UNAPPROVED)
    return ("focus", goal if goal in matched else matched[0])


def _insert_activity(rows: list[tuple]) -> bool:
    """Insert one event's rows atomically. Returns False when its event_id was already stored."""
    _ensure_db()
    with closing(_connect()) as conn:
        try:
            with conn:
                conn.executemany(
                    "INSERT INTO activity_logs (ts, date_str, device, app, window_title, category,"
                    " goal_name, minutes, event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
        except sqlite3.IntegrityError:
            return False
    return True


def _day_totals(day: str) -> tuple[int, int]:
    """(distraction minutes, focus minutes) of the token day. Commute never counts here."""
    _ensure_db()
    totals = {"distraction": 0, "focus": 0}
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT category, COALESCE(SUM(minutes), 0) FROM activity_logs"
            " WHERE date_str = ? GROUP BY category",
            (day,),
        )
        for category, total in rows:
            if category in totals:
                totals[category] = int(total)
    return totals["distraction"], totals["focus"]


def _commute_totals(day: str) -> dict[str, int]:
    _ensure_db()
    with closing(_connect()) as conn:
        rows = dict(
            conn.execute(
                "SELECT goal_name, COALESCE(SUM(minutes), 0) FROM activity_logs"
                " WHERE date_str = ? AND category = 'commute' GROUP BY goal_name",
                (day,),
            ).fetchall()
        )
    return {"walking": int(rows.get(COMMUTE_WALKING, 0)), "bus": int(rows.get(COMMUTE_BUS, 0))}


def _bus_nudge_due(now: datetime) -> bool:
    """True (and remembered) when >= 10 bus minutes were logged in the last 30 min and no nudge in 2 h."""
    _ensure_db()
    since = _utc_stamp(now - BUS_NUDGE_WINDOW)
    with closing(_connect()) as conn:
        recent = conn.execute(
            "SELECT COALESCE(SUM(minutes), 0) FROM activity_logs"
            " WHERE category = 'commute' AND goal_name = ? AND ts >= ?",
            (COMMUTE_BUS, since),
        ).fetchone()[0]
        if recent < BUS_NUDGE_MINUTES:
            return False
        row = conn.execute("SELECT value FROM meta WHERE key = 'bus_nudge_at'").fetchone()
        if row and now - datetime.fromisoformat(row[0]) < BUS_NUDGE_COOLDOWN:
            return False
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('bus_nudge_at', ?)", (now.isoformat(),)
            )
    return True


def _get_state(day: str) -> dict[str, Any]:
    _ensure_db()
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT rewarded_blocks, synced_distraction, distraction_row_id FROM daily_state WHERE day = ?",
            (day,),
        ).fetchone()
    if row is None:
        return {"rewarded_blocks": 0, "synced_distraction": 0, "distraction_row_id": None}
    return {"rewarded_blocks": row[0], "synced_distraction": row[1], "distraction_row_id": row[2]}


def _set_state(day: str, **fields: Any) -> None:
    allowed = {"rewarded_blocks", "synced_distraction", "distraction_row_id"}
    if not fields or not set(fields) <= allowed:
        raise ValueError("bad daily_state fields")
    _ensure_db()
    with closing(_connect()) as conn:
        with conn:
            conn.execute("INSERT OR IGNORE INTO daily_state (day) VALUES (?)", (day,))
            assignments = ", ".join("%s = ?" % name for name in fields)
            conn.execute(
                "UPDATE daily_state SET %s WHERE day = ?" % assignments, (*fields.values(), day)
            )


def _sum_focus(since: str, device: str | None) -> int:
    _ensure_db()
    query = "SELECT COALESCE(SUM(minutes), 0) FROM activity_logs WHERE category = 'focus' AND ts >= ?"
    params: list[Any] = [since]
    if device:
        query += " AND device = ?"
        params.append(device.strip().lower())
    with closing(_connect()) as conn:
        return int(conn.execute(query, params).fetchone()[0])


def _telemetry_lock() -> asyncio.Lock:
    # Created lazily inside the running loop (asyncio.Lock binds to a loop at creation on Python 3.9).
    global _async_lock, _async_lock_loop
    loop = asyncio.get_running_loop()
    if _async_lock is None or _async_lock_loop is not loop:
        _async_lock, _async_lock_loop = asyncio.Lock(), loop
    return _async_lock


async def _upsert_distraction_row(day: str, total: int, row_id: str | None) -> str:
    """Create or update the single consolidated penalty row of the token day to -total."""
    properties = {
        "Minutes Balance": {"number": signed_token_minutes("Jazo-Cheklov", total)},
        "Active": {"checkbox": True},  # also revives the row if a late reset deactivated it
    }
    if not row_id:
        existing = await _query_database(
            DB_TOKENS,
            {
                "and": [
                    {"property": "Reason", "title": {"equals": AUTO_DISTRACTION_TITLE}},
                    {"property": "Date", "date": {"equals": day}},
                ]
            },
        )
        if existing:
            row_id = existing[0]["id"]
    if row_id:
        await notion.pages.update(page_id=row_id, properties=properties)
        return row_id
    page = await add_token_or_penalty(AUTO_DISTRACTION_TITLE, "Jazo-Cheklov", total, date_str=day)
    return page["id"]


async def _sync_effects(day: str) -> dict[str, int]:
    """Bring Notion in line with SQLite totals. Idempotent, so retries and duplicates are safe."""
    distraction, focus = await asyncio.to_thread(_day_totals, day)
    state = await asyncio.to_thread(_get_state, day)

    if distraction != state["synced_distraction"]:
        row_id = await _upsert_distraction_row(day, distraction, state["distraction_row_id"])
        await asyncio.to_thread(
            _set_state, day, synced_distraction=distraction, distraction_row_id=row_id
        )

    reward = 0
    blocks = focus // FOCUS_BLOCK_MINUTES
    new_blocks = blocks - state["rewarded_blocks"]
    if new_blocks > 0:
        reward = FOCUS_BLOCK_REWARD * new_blocks
        await add_token_or_penalty(
            reason=f"Fokus mukofoti: {new_blocks} x {FOCUS_BLOCK_MINUTES} daq",
            entry_type="Mukofot Tokeni",
            minutes=reward,
            date_str=day,
        )
        await asyncio.to_thread(_set_state, day, rewarded_blocks=blocks)
    return {"distraction_total": distraction, "focus_total": focus, "reward": reward}


async def log_telemetry_event(
    device: str,
    app: str,
    category: str,
    minutes: int,
    event_id: str | None = None,
    title: str = "",
    goal: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """Classify (1-Goal-1-App), store in activity_logs and apply token effects.

    focus: every full 15 focus minutes of the day earns +5 reward minutes.
    utility (Notion): neutral — stored for analytics only, no reward, no penalty, no daily cap.
    distraction: deducted at once via one consolidated "Auto-Distraction (PC/Phone)" row per day.
    commute: never touches tokens; bus time can trigger a Quizlet nudge (at most once per 2 hours).
    A repeated event_id is stored once and never counted twice.
    """
    device = str(device).strip().lower()
    app = str(app).strip()
    title = str(title or "").strip()
    category = str(category).strip().lower()
    minutes = int(minutes)
    if category not in VALID_CATEGORIES or minutes < 1:
        raise ValueError("category must be focus|distraction|commute|utility and minutes >= 1")

    now = datetime.now(TZ)
    day = token_day(now)
    async with _telemetry_lock():
        before_distraction, _ = await asyncio.to_thread(_day_totals, day)
        notion_today = await asyncio.to_thread(_notion_minutes, day)
        final_category, goal_name = classify_activity(
            device, app, title, category, goal, mode, notion_mins_today=notion_today
        )

        parts = [(final_category, goal_name, minutes)]
        stamp = _utc_stamp(now)
        rows = [
            (stamp, day, device, app, title[:300], cat, name, mins,
             None if event_id is None else (event_id if i == 0 else "%s#%d" % (event_id, i)))
            for i, (cat, name, mins) in enumerate(p for p in parts if p[2] > 0)
        ]
        inserted = await asyncio.to_thread(_insert_activity, rows)
        bus_nudge = False
        if inserted and final_category == "commute" and goal_name == COMMUTE_BUS:
            bus_nudge = await asyncio.to_thread(_bus_nudge_due, now)
        effects = await _sync_effects(day)
        commute = await asyncio.to_thread(_commute_totals, day)

    deducted = sum(r[7] for r in rows if r[5] == "distraction") if inserted else 0
    if inserted and final_category == "focus":
        try:  # permanent XP: 1 XP per verified focus minute (lazy import: growth imports this module)
            import growth

            await asyncio.to_thread(growth.award_focus_xp, minutes, goal_name, day)
        except Exception:
            log.exception("focus XP failed (telemetry kept)")
    return {
        "duplicate": not inserted,
        "day": day,
        "category": final_category,
        "goal": goal_name,
        "deducted": deducted,
        "reward": effects["reward"],
        "distraction_total": effects["distraction_total"],
        "focus_total": effects["focus_total"],
        "notion_utility_total": notion_today + sum(r[7] for r in rows if r[5] == "utility") if inserted else notion_today,
        "commute_walking_total": commute["walking"],
        "commute_bus_total": commute["bus"],
        "bus_nudge": bus_nudge,
        "crossed_distraction_block": deducted > 0
        and before_distraction // DISTRACTION_NOTIFY_BLOCK
        < effects["distraction_total"] // DISTRACTION_NOTIFY_BLOCK,
    }


# --------------------------------------------------------------------------- device health

DEVICE_PING_DEVICES = ("pc", "phone")


def record_device_ping(device: str) -> None:
    """Remember that an authenticated client of `device` just called the API (e.g. MacroDroid's balance poll)."""
    if device not in DEVICE_PING_DEVICES:
        return
    _ensure_db()
    with closing(_connect()) as conn:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("ping:" + device, _utc_stamp(datetime.now(timezone.utc))),
            )


def _health_entry(stamp: str | None, now: datetime) -> tuple[str | None, int | None]:
    if not stamp:
        return None, None
    try:
        seen = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None, None
    return seen.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S"), max(0, int((now - seen).total_seconds() // 60))


def get_device_health(now: datetime | None = None) -> dict[str, Any]:
    """Last time each data source was heard from (activity events or authenticated pings).

    pc / phone: newest activity row of that device or API ping; commute: newest commute row.
    Keys: {pc,phone,commute}_last_seen (Asia/Tashkent "YYYY-MM-DD HH:MM:SS" or None) and
    {pc,phone,commute}_mins_ago (int or None).
    """
    _ensure_db()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    with closing(_connect()) as conn:
        def newest(sql: str, args: tuple = ()) -> str | None:
            row = conn.execute(sql, args).fetchone()
            return row[0] if row and row[0] else None

        stamps: dict[str, str | None] = {}
        for device in DEVICE_PING_DEVICES:
            candidates = [
                newest("SELECT MAX(ts) FROM activity_logs WHERE device = ?", (device,)),
                newest("SELECT value FROM meta WHERE key = ?", ("ping:" + device,)),
            ]
            stamps[device] = max((c for c in candidates if c), default=None)
        stamps["commute"] = newest("SELECT MAX(ts) FROM activity_logs WHERE category = 'commute'")
    health: dict[str, Any] = {}
    for name in ("pc", "phone", "commute"):
        seen, ago = _health_entry(stamps[name], now)
        health[name + "_last_seen"] = seen
        health[name + "_mins_ago"] = ago
    return health


async def get_recent_focus_minutes(hours: int = 2, device: str | None = None) -> int:
    """Total `focus` minutes recorded in the last `hours` (optionally for one device)."""
    since = _utc_stamp(datetime.now(timezone.utc) - timedelta(hours=hours))
    return await asyncio.to_thread(_sum_focus, since, device)


async def credit_routine_checklist(routine_id: str) -> dict[str, Any] | None:
    """+15 min Ibodat va Intizom when a morning / post-Shom Qur'an checklist is fully checked off.

    Credited once per routine per token day (the event_id dedupes re-checks). Returns None for routines
    that are not Ibodat (e.g. the night bag-packing checklist).
    """
    label = CREDITED_ROUTINES.get(routine_id)
    if label is None:
        return None
    return await log_telemetry_event(
        ROUTINE_DEVICE, "routine:%s" % routine_id, "focus", ROUTINE_CREDIT_MINUTES,
        event_id="routine:%s:%s" % (routine_id, token_day()), title=label, goal=GOAL_IBODAT,
    )


# --------------------------------------------------------------------------- streak + freeze shields

MAX_FREEZE_SHIELDS = 2
SHIELD_EVERY = 7
MAX_DISTRACT_FOR_STREAK = 30


def streak_requirement(day: date) -> tuple[int, int]:
    """(minimum focus minutes, minimum ML & Career minutes) for the weekday."""
    weekday = day.weekday()  # Mon = 0
    if weekday in (0, 3, 5):  # Mon, Thu, Sat
        return 60, 0
    if weekday in (1, 2, 6):  # Tue, Wed, Sun
        return 120, 90
    return 45, 0  # Fri


def next_streak(prev: dict[str, int], qualified: bool, protected: bool = False) -> dict[str, int]:
    """Pure streak transition from the previous evaluated day.

    `protected` (a completed 1-vites survival day): a miss neither breaks the streak nor spends a shield.
    """
    current = int(prev.get("current_streak") or 0)
    best = int(prev.get("best_streak") or 0)
    shields = int(prev.get("freeze_shields") or 0)
    used_freeze = 0
    shield_earned = 0
    if qualified:
        current += 1
        best = max(best, current)
        if current % SHIELD_EVERY == 0 and shields < MAX_FREEZE_SHIELDS:
            shields += 1
            shield_earned = 1
    elif protected:
        pass  # survival day: the streak holds, no shield spent
    elif shields > 0:
        shields -= 1
        used_freeze = 1  # the shield absorbs the miss; the streak survives
    else:
        current = 0
    return {
        "current_streak": current,
        "best_streak": best,
        "freeze_shields": shields,
        "used_freeze": used_freeze,
        "shield_earned": shield_earned,
    }


def day_metrics(day: str) -> dict[str, int]:
    """Per-goal focus, distraction and commute minutes of one token day."""
    _ensure_db()
    metrics = {key + "_mins": 0 for key in GOAL_KEYS.values()}
    metrics.update(focus_mins=0, distract_mins=0, commute_walking_mins=0, commute_bus_mins=0, utility_mins=0)
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT category, goal_name, COALESCE(SUM(minutes), 0) FROM activity_logs"
            " WHERE date_str = ? GROUP BY category, goal_name",
            (day,),
        ).fetchall()
    for category, goal, total in rows:
        total = int(total)
        if category == "focus":
            metrics["focus_mins"] += total
            if goal in GOAL_KEYS:
                metrics[GOAL_KEYS[goal] + "_mins"] += total
        elif category == "distraction":
            metrics["distract_mins"] += total
        elif category == "utility":
            metrics["utility_mins"] += total
        elif category == "commute":
            key = "commute_bus_mins" if goal == COMMUTE_BUS else "commute_walking_mins"
            metrics[key] += total
    return metrics


def _latest_streak(conn: sqlite3.Connection, before: str | None = None, upto: str | None = None) -> dict[str, int]:
    query = "SELECT current_streak, best_streak, freeze_shields FROM streak_state"
    params: list[Any] = []
    if before is not None:
        query += " WHERE date_str < ?"
        params.append(before)
    elif upto is not None:
        query += " WHERE date_str <= ?"
        params.append(upto)
    row = conn.execute(query + " ORDER BY date_str DESC LIMIT 1", params).fetchone()
    if row is None:
        return {"current_streak": 0, "best_streak": 0, "freeze_shields": 0}
    return {"current_streak": row[0] or 0, "best_streak": row[1] or 0, "freeze_shields": row[2] or 0}


GEAR2_REQUIREMENT_SHARE = 0.4


def gear_requirement(day: date, gear: int = 3) -> tuple[int, int]:
    """Streak focus/ML minimums for the day's gear: 3 = full, 2 = 40% (busy day), 1 = none (survival)."""
    min_focus, min_ml = streak_requirement(day)
    if gear == 2:
        return int(math.ceil(min_focus * GEAR2_REQUIREMENT_SHARE)), int(math.ceil(min_ml * GEAR2_REQUIREMENT_SHARE))
    if gear == 1:
        return 0, 0
    return min_focus, min_ml


def _evaluate_streak_sync(
    day: str, priority_total: int, priority_done: int, gear: int = 3, survival_done: bool = False,
    tasks_done: int | None = None, tasks_planned: int | None = None,
) -> dict[str, Any]:
    metrics = day_metrics(day)
    min_focus, min_ml = gear_requirement(datetime.strptime(day, "%Y-%m-%d").date(), gear)
    reasons = []
    if metrics["focus_mins"] < min_focus:
        reasons.append("fokus %d/%d daq" % (metrics["focus_mins"], min_focus))
    if min_ml and metrics["ml_mins"] < min_ml:
        reasons.append("ML & Career %d/%d daq" % (metrics["ml_mins"], min_ml))
    if gear == 1:
        if not survival_done:
            reasons.append("1-vites ro'yxati bajarilmadi")
    elif priority_done < priority_total:
        reasons.append("[!] vazifalar %d/%d" % (priority_done, priority_total))
    if metrics["distract_mins"] > MAX_DISTRACT_FOR_STREAK:
        reasons.append("chalg'ish %d > %d daq" % (metrics["distract_mins"], MAX_DISTRACT_FOR_STREAK))
    # A 1-vites day is survival, not success: with the checklist done it is protected (never "qualified").
    qualified = not reasons and gear != 1
    protected = gear == 1 and survival_done

    with closing(_connect()) as conn:
        prev = _latest_streak(conn, before=day)  # re-running a day never compounds
        state = next_streak(prev, qualified, protected=protected)
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO streak_state (date_str, current_streak, best_streak, freeze_shields,"
                " qualified, used_freeze, ml_mins, ibodat_mins, arab_mins, uni_mins, eng_mins,"
                " commute_walking_mins, commute_bus_mins, distract_mins, tasks_done, tasks_planned, gear, protected)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    day, state["current_streak"], state["best_streak"], state["freeze_shields"],
                    int(qualified), state["used_freeze"], metrics["ml_mins"], metrics["ibodat_mins"],
                    metrics["arab_mins"], metrics["uni_mins"], metrics["eng_mins"],
                    metrics["commute_walking_mins"], metrics["commute_bus_mins"], metrics["distract_mins"],
                    tasks_done, tasks_planned, int(gear), int(protected),
                ),
            )
    return dict(state, qualified=qualified, protected=protected, reasons=reasons, metrics=metrics,
                requirement={"focus": min_focus, "ml": min_ml}, gear=gear)


def completion_counts(tasks: list[dict], gear: int = 3, survival_done: bool = False) -> tuple[int, int]:
    """(done, planned) of a day for the weekly completion ratio (Sunday freedom).

    3-vites: every task. 2-vites: only the one kept top task counts (the deferred rest is never held
    against the user). 1-vites: the survival checklist is the day's single item.
    """
    done = sum(1 for t in tasks if t.get("status") == "Done")
    if gear == 1:
        return (1 if survival_done else 0), 1
    if gear == 2:
        return (1 if done else 0), (1 if tasks else 0)
    return done, len(tasks)


async def evaluate_streak(
    day: str, tasks: list[dict], gear: int = 3, survival_done: bool = False,
) -> dict[str, Any]:
    """Evaluate the day's streak (22:15 audit) from telemetry, today's [!] tasks and the day's gear."""
    priority = [t for t in tasks if is_priority_task(t)]
    done = sum(1 for t in priority if t.get("status") == "Done")
    tasks_done, tasks_planned = completion_counts(tasks, gear, survival_done)
    return await asyncio.to_thread(
        _evaluate_streak_sync, day, len(priority), done, gear, survival_done, tasks_done, tasks_planned
    )


# --------------------------------------------------------------------------- Mini App dashboard

def _heat_status(row: tuple | None, day: date, focus: int, distract: int) -> str:
    if row is None:
        return "empty"
    qualified, used_freeze = row
    if used_freeze:
        return "freeze"
    if not qualified:
        return "missed"
    min_focus, _ = streak_requirement(day)
    return "perfect" if focus >= 1.5 * min_focus and distract <= 10 else "ok"


def _dashboard_stats(today: str) -> dict[str, Any]:
    _ensure_db()
    end = datetime.strptime(today, "%Y-%m-%d").date()
    days90 = [end - timedelta(days=i) for i in range(89, -1, -1)]
    start = days90[0].isoformat()

    empty = dict({key: 0 for key in GOAL_KEYS.values()}, focus=0, distract=0, utility=0, walking=0, bus=0)
    per_day: dict[str, dict[str, int]] = {}
    apps: dict[str, dict[str, int]] = {}
    week_start = (end - timedelta(days=6)).isoformat()
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT date_str, category, goal_name, app, COALESCE(SUM(minutes), 0) FROM activity_logs"
            " WHERE date_str >= ? AND date_str <= ? GROUP BY date_str, category, goal_name, app",
            (start, today),
        ).fetchall()
        streak_rows = {
            r[0]: (r[1], r[2])
            for r in conn.execute(
                "SELECT date_str, qualified, MAX(COALESCE(used_freeze, 0), COALESCE(protected, 0)) FROM streak_state"
                " WHERE date_str >= ? AND date_str <= ?",
                (start, today),
            )
        }
        latest = _latest_streak(conn, upto=today)

    for date_str, category, goal, app, total in rows:
        total = int(total)
        bucket = per_day.setdefault(date_str, dict(empty))
        if category == "focus":
            bucket["focus"] += total
            if goal in GOAL_KEYS:
                bucket[GOAL_KEYS[goal]] += total
        elif category == "distraction":
            bucket["distract"] += total
        elif category == "utility":
            bucket["utility"] += total
        elif category == "commute":
            bucket["bus" if goal == COMMUTE_BUS else "walking"] += total
        if category in ("focus", "distraction", "utility") and date_str >= week_start:
            entry = apps.setdefault(
                app or "?", {"minutes": 0, "focus_mins": 0, "distract_mins": 0, "utility_mins": 0}
            )
            entry["minutes"] += total
            entry[{"focus": "focus_mins", "distraction": "distract_mins"}.get(category, "utility_mins")] += total

    today_bucket = per_day.get(today, dict(empty))
    week_days = [d.isoformat() for d in days90[-7:]]
    weekly = []
    for goal in GOALS:
        key = GOAL_KEYS[goal]
        actual = sum(per_day.get(d, empty)[key] for d in week_days)
        target = WEEKLY_TARGETS[goal]
        weekly.append({"goal": goal, "key": key, "actual": actual, "target": target, "badge": GOAL_BADGES[goal],
                       "pct": round(100.0 * actual / target, 1) if target else 0.0})

    history = []
    for d in days90[-30:]:
        b = per_day.get(d.isoformat(), empty)
        history.append(dict({key: b[key] for key in GOAL_KEYS.values()}, date=d.isoformat(),
                            commute=b["walking"] + b["bus"], walking=b["walking"], bus=b["bus"],
                            distract=b["distract"], utility=b["utility"]))

    heatmap = []
    for d in days90:
        iso = d.isoformat()
        b = per_day.get(iso, empty)
        heatmap.append({"date": iso, "status": _heat_status(streak_rows.get(iso), d, b["focus"], b["distract"]),
                        "focus_mins": b["focus"], "distract_mins": b["distract"]})

    top_apps = sorted(
        ({"app": name, **vals} for name, vals in apps.items()), key=lambda a: a["minutes"], reverse=True
    )[:8]
    return {
        "today": {
            "date": today,
            "focus_mins": today_bucket["focus"],
            "distract_mins": today_bucket["distract"],
            "commute_walking_mins": today_bucket["walking"],
            "commute_bus_mins": today_bucket["bus"],
            "notion_utility_mins": today_bucket["utility"],
            "max_distract_mins": MAX_DISTRACT_FOR_STREAK,
            "goal_mins": {goal: today_bucket[GOAL_KEYS[goal]] for goal in GOALS},
            "requirement": dict(zip(("focus", "ml"), streak_requirement(end))),
        },
        "goals": [{"goal": g, "key": GOAL_KEYS[g], "badge": GOAL_BADGES[g], "weekly_target": WEEKLY_TARGETS[g]}
                  for g in GOALS],
        "weekly_goals": weekly,
        "top_apps": top_apps,
        "history_30d": history,
        "streak": {
            "current_streak": latest["current_streak"],
            "best_streak": latest["best_streak"],
            "freeze_shields": latest["freeze_shields"],
            "max_freeze_shields": MAX_FREEZE_SHIELDS,
            "heatmap_90d": heatmap,
        },
    }


async def get_dashboard_data() -> dict[str, Any]:
    """Everything the Mini App shows. SQLite stats always; Notion parts degrade to errors."""
    day = token_day()
    stats = await asyncio.to_thread(_dashboard_stats, day)
    errors: list[str] = []
    try:
        lock = await get_lock_state()
    except Exception as exc:
        log.exception("dashboard: lock state failed")
        errors.append("balance: %s" % exc)
        lock = {"balance": None, "locked": None, "lock_reason": "unknown"}
    try:
        tasks = await get_today_tasks(include_future=False)
    except Exception as exc:
        log.exception("dashboard: tasks failed")
        errors.append("tasks: %s" % exc)
        tasks = []
    today = stats["today"]
    today["tasks"] = [
        {"id": t["id"], "name": t["name"], "status": t["status"], "mins": t["mins"],
         "is_priority": is_priority_task(t), "start": t.get("start"), "goal": t.get("goal")}
        for t in tasks
    ]
    priority = [t for t in today["tasks"] if t["is_priority"]]
    priority_done = sum(1 for t in priority if t["status"] == "Done")
    need = today["requirement"]
    ml_now = today["goal_mins"][GOAL_ML]
    # The 3 streak rules of today, live (the 22:15 audit makes the final call).
    today["streak_rules"] = {
        "priority": {"done": priority_done, "total": len(priority), "ok": priority_done == len(priority),
                     "known": "tasks" not in " ".join(errors)},
        "focus": {"actual": today["focus_mins"], "required": need["focus"], "ml_actual": ml_now,
                  "ml_required": need["ml"],
                  "ok": today["focus_mins"] >= need["focus"] and ml_now >= need["ml"]},
        "distraction": {"actual": today["distract_mins"], "limit": MAX_DISTRACT_FOR_STREAK,
                        "ok": today["distract_mins"] <= MAX_DISTRACT_FOR_STREAK},
    }
    try:
        device_health = await asyncio.to_thread(get_device_health)
    except Exception as exc:
        log.exception("dashboard: device health failed")
        errors.append("device_health: %s" % exc)
        device_health = {}
    return {
        "balance": lock.get("balance"),
        "locked": lock.get("locked"),
        "lock_reason": lock.get("lock_reason"),
        "pending_task": lock.get("pending_task"),
        "device_health": device_health,
        **stats,
        "generated_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
        "errors": errors,
    }


# --------------------------------------------------------------------------- daily logs

def _find_prop(
    schema: dict[str, Any],
    types: tuple[str, ...],
    keywords: tuple[str, ...],
    used: set,
    exclude: tuple[str, ...] = (),
) -> str | None:
    for name, meta in schema.items():
        if name in used or meta.get("type") not in types:
            continue
        lowered = name.lower()
        if any(x in lowered for x in exclude):
            continue
        if any(k in lowered for k in keywords):
            return name
    return None


def _exact_prop(schema: dict[str, Any], names: tuple[str, ...], used: set) -> str | None:
    lowered = {n.lower(): n for n in schema if n not in used}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _prop_payload(kind: str | None, value: Any) -> dict[str, Any] | None:
    """Notion property value for the column's real type; None for read-only/unknown types."""
    if kind == "number":
        return {"number": int(value) if isinstance(value, bool) else value}
    if kind == "checkbox":
        return {"checkbox": bool(value)}
    if kind == "select":
        name = ("Ha" if value else "Yo'q") if isinstance(value, bool) else str(value)
        return {"select": {"name": name}}
    if kind == "rich_text":
        text = ("Ha" if value else "Yo'q") if isinstance(value, bool) else str(value)
        return {"rich_text": [{"text": {"content": text[:2000]}}]}
    return None


async def _get_logs_schema() -> dict[str, Any]:
    global _logs_schema_cache
    if _logs_schema_cache is None:
        db = await notion.request(path=f"databases/{DB_LOGS}", method="GET")
        _logs_schema_cache = db.get("properties", {})
    return _logs_schema_cache


async def create_daily_log(
    date_str: str,
    completed: int,
    focus_mins: int,
    verdict: str,
    distract_mins: int | None = None,
    commute_mins: int | None = None,
    tasks_planned: int | None = None,
    streak_qualified: bool | None = None,
    current_streak: int | None = None,
):
    """Create a Daily Logs & Streak page, filling only properties that exist in the real schema.

    Known column names are matched exactly first (Focus Mins, Distraction Mins, Commute Mins,
    Tasks Planned, Tasks Done, Streak Qualified, Streak); absent columns are simply skipped.
    """
    schema = await _get_logs_schema()
    used: set = set()
    properties: dict[str, Any] = {}

    title_prop = next((n for n, m in schema.items() if m.get("type") == "title"), None)
    if not title_prop:
        raise RuntimeError("Daily Logs database has no title property")
    used.add(title_prop)
    properties[title_prop] = {
        "title": [{"text": {"content": f"{date_str} — {completed} bajarildi, {focus_mins} daq"}}]
    }

    exact_fields = (
        (("Focus Mins", "Focus Minutes"), focus_mins),
        (("Distraction Mins", "Distract Mins", "Distraction Minutes"), distract_mins),
        (("Commute Mins", "Commute Minutes"), commute_mins),
        (("Tasks Planned", "Planned Tasks"), tasks_planned),
        (("Tasks Done", "Done Tasks"), completed),
        (("Streak Qualified",), streak_qualified),
        (("Streak", "Current Streak"), current_streak),
    )
    for names, value in exact_fields:
        if value is None:
            continue
        prop = _exact_prop(schema, names, used)
        payload = _prop_payload(schema[prop].get("type"), value) if prop else None
        if payload is not None:
            used.add(prop)
            properties[prop] = payload

    date_prop = _find_prop(schema, ("date",), ("date", "sana", "day", "kun"), used)
    if date_prop:
        used.add(date_prop)
        properties[date_prop] = {"date": {"start": date_str}}

    # Fuzzy fallbacks for older schemas, never touching distraction/commute/plan/streak columns.
    skip = ("distract", "commute", "plan", "streak")
    if not any(n in used for n in schema if n.lower() in ("tasks done", "done tasks")):
        completed_prop = _find_prop(schema, ("number",), ("complet", "done", "bajar", "finished"), used, skip)
        if completed_prop:
            used.add(completed_prop)
            properties[completed_prop] = {"number": completed}
    if not any(n in used for n in schema if n.lower() in ("focus mins", "focus minutes")):
        focus_prop = _find_prop(schema, ("number",), ("focus", "fokus", "actual", "min", "daq"), used, skip)
        if focus_prop:
            used.add(focus_prop)
            properties[focus_prop] = {"number": focus_mins}

    verdict_prop = _find_prop(
        schema, ("rich_text",), ("verdict", "hukm", "summary", "note", "comment", "izoh"), used
    )
    if verdict_prop:
        used.add(verdict_prop)
        properties[verdict_prop] = {"rich_text": [{"text": {"content": verdict[:2000]}}]}

    return await notion.pages.create(parent={"database_id": DB_LOGS}, properties=properties)


# --------------------------------------------------------------------------- strategist context

def _read_prop(prop: dict | None) -> Any:
    """Best-effort plain value of any Notion property, so schema differences never break the bot."""
    if not prop:
        return None
    kind = prop.get("type")
    value = prop.get(kind)
    if kind in ("title", "rich_text"):
        return "".join(part.get("plain_text", "") for part in value or []) or None
    if kind in ("select", "status"):
        return (value or {}).get("name")
    if kind == "multi_select":
        return [item.get("name") for item in value or []]
    if kind == "date":
        return (value or {}).get("start")
    if kind == "formula":
        inner = value or {}
        result = inner.get(inner.get("type"))
        return result.get("start") if isinstance(result, dict) else result
    if kind == "rollup":
        inner = value or {}
        result = inner.get(inner.get("type"))
        if isinstance(result, list):
            return [_read_prop(item) for item in result]
        return result.get("start") if isinstance(result, dict) else result
    if kind in ("number", "checkbox", "url", "email", "phone_number", "created_time", "last_edited_time"):
        return value
    return None


def _pick(props: dict, *names: str) -> Any:
    lowered = {key.lower(): key for key in props}
    for name in names:
        key = lowered.get(name.lower())
        if key is not None:
            return _read_prop(props[key])
    return None


def _title_of(props: dict) -> str:
    for prop in props.values():
        if prop.get("type") == "title":
            return _read_prop(prop) or ""
    return ""


_goals_cache: tuple[float, list[dict]] | None = None
GOALS_CACHE_SECONDS = 300
PRIORITY_ORDER = {"P1": 1, "P2": 2, "P3": 3}


async def _fetch_goals() -> list[dict]:
    global _goals_cache
    if _goals_cache and time.monotonic() < _goals_cache[0]:
        return _goals_cache[1]
    pages = await _query_database(DB_GOALS)
    goals = []
    for page in pages:
        props = page.get("properties", {})
        status = _pick(props, "Status")
        if isinstance(status, str) and status.strip().lower() == "yakunlandi":
            continue
        goals.append(
            {
                "name": _title_of(props) or _pick(props, "Name", "Goal"),
                "category": _pick(props, "Category", "Kategoriya"),
                "priority": _pick(props, "Priority", "Prioritet"),
                "progress": _pick(props, "Progress", "Progres"),
                "deadline": _pick(props, "Deadline", "Muddat"),
                "status": status,
            }
        )
    goals.sort(key=lambda g: (PRIORITY_ORDER.get(str(g["priority"]), 9), str(g["deadline"] or "9999")))
    _goals_cache = (time.monotonic() + GOALS_CACHE_SECONDS, goals)
    return goals


async def _fetch_recent_logs(limit: int = 3) -> list[dict]:
    pages = await _query_database(
        DB_LOGS,
        sorts=[{"timestamp": "created_time", "direction": "descending"}],
        limit=limit,
    )
    logs = []
    for page in pages:
        entry = {}
        for name, prop in page.get("properties", {}).items():
            value = _read_prop(prop)
            if value not in (None, "", []):
                entry[name] = value
        logs.append(entry)
    return logs


async def get_strategist_context() -> dict:
    """Goals, today's tasks, recent daily logs, token balance and lock state for the AI Strategist.

    Every query is isolated: a failing or differently-shaped database only adds an entry to `errors`.
    """
    errors: list[str] = []

    async def safe(label: str, coro: Any, default: Any) -> Any:
        try:
            return await coro
        except Exception as exc:
            log.exception("strategist context: %s failed", label)
            errors.append("%s: %s" % (label, exc))
            return default

    goals, tasks, logs, lock = await asyncio.gather(
        safe("goals", _fetch_goals(), []),
        safe("tasks", get_today_tasks(include_future=False), []),
        safe("logs", _fetch_recent_logs(), []),
        safe("lock", get_lock_state(), None),
    )
    return {
        "goals": goals,
        "today_tasks": [
            {
                "id": t["id"],
                "name": t["name"],
                "status": t["status"],
                "mins": t["mins"],
                "planned_mins": t["mins"],
                "actual_mins": t["actual_mins"],
                "context": t["context"],
                "start": t.get("start"),
            }
            for t in tasks
        ],
        "recent_logs": logs,
        "token_balance": lock["balance"] if lock else None,
        "lock": lock,
        "errors": errors,
    }
