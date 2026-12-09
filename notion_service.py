from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, time as dtime, timedelta, timezone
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
VALID_CATEGORIES = ("distraction", "focus")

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
        return {"balance": balance, "locked": True, "lock_reason": "priority_task_pending", "pending_task": pending}
    if balance <= 0:
        return {"balance": balance, "locked": True, "lock_reason": "zero_balance"}
    return {"balance": balance, "locked": False, "lock_reason": "unlocked"}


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


# --------------------------------------------------------------------------- telemetry (SQLite)

def token_day(now: datetime | None = None) -> str:
    """Date string of the current token day (rolls over at 06:00 Asia/Tashkent)."""
    now = (now or datetime.now(TZ)).astimezone(TZ)
    return (now - timedelta(hours=TOKEN_DAY_START_HOUR)).strftime("%Y-%m-%d")


def _day_bounds_utc(day: str) -> tuple[str, str]:
    start = datetime.strptime(day, "%Y-%m-%d").replace(hour=TOKEN_DAY_START_HOUR, tzinfo=TZ)
    return _utc_stamp(start), _utc_stamp(start + timedelta(days=1))


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(TELEMETRY_DB_PATH)


def _ensure_db() -> None:
    global _db_ready
    if _db_ready:
        return
    with _db_lock:
        if _db_ready:
            return
        with closing(_connect()) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telemetry (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL,
                        device TEXT NOT NULL,
                        app TEXT NOT NULL,
                        category TEXT NOT NULL,
                        minutes INTEGER NOT NULL,
                        event_id TEXT
                    )
                    """
                )
                columns = [row[1] for row in conn.execute("PRAGMA table_info(telemetry)")]
                if "event_id" not in columns:  # database created by an older version
                    conn.execute("ALTER TABLE telemetry ADD COLUMN event_id TEXT")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_telemetry_cat_ts ON telemetry (category, ts)"
                )
                # Anti-duplicate: a client retry carrying the same event_id is ignored (NULLs stay allowed).
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_telemetry_event_id ON telemetry (event_id)"
                )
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
        _db_ready = True


def _utc_stamp(dt: datetime) -> str:
    # Fixed-width UTC format so TEXT comparison in SQLite matches chronological order.
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _insert_telemetry(
    device: str, app: str, category: str, minutes: int, event_id: str | None, ts: str
) -> bool:
    """Insert one event. Returns False when event_id was already recorded (duplicate)."""
    _ensure_db()
    with closing(_connect()) as conn:
        try:
            with conn:
                conn.execute(
                    "INSERT INTO telemetry (ts, device, app, category, minutes, event_id)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (ts, device, app, category, minutes, event_id),
                )
        except sqlite3.IntegrityError:
            return False
    return True


def _day_totals(day: str) -> tuple[int, int]:
    """(distraction minutes, focus minutes) recorded during the token day."""
    _ensure_db()
    start, end = _day_bounds_utc(day)
    totals = {"distraction": 0, "focus": 0}
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT category, COALESCE(SUM(minutes), 0) FROM telemetry"
            " WHERE ts >= ? AND ts < ? GROUP BY category",
            (start, end),
        )
        for category, total in rows:
            if category in totals:
                totals[category] = int(total)
    return totals["distraction"], totals["focus"]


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
    query = "SELECT COALESCE(SUM(minutes), 0) FROM telemetry WHERE category = 'focus' AND ts >= ?"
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
    device: str, app: str, category: str, minutes: int, event_id: str | None = None
) -> dict[str, Any]:
    """Record a telemetry chunk and apply its token effects.

    distraction: minutes are deducted immediately through one consolidated Notion row per token day.
    focus: every full 15 minutes of focus earns +5 reward minutes.
    A repeated event_id is stored once and never counted twice.
    """
    device = str(device).strip().lower()
    app = str(app).strip()
    category = str(category).strip().lower()
    minutes = int(minutes)
    if category not in VALID_CATEGORIES or minutes < 1:
        raise ValueError("category must be distraction|focus and minutes >= 1")

    now = datetime.now(TZ)
    day = token_day(now)
    async with _telemetry_lock():
        before_distraction, _ = await asyncio.to_thread(_day_totals, day)
        inserted = await asyncio.to_thread(
            _insert_telemetry, device, app, category, minutes, event_id, _utc_stamp(now)
        )
        effects = await _sync_effects(day)

    new_distraction = inserted and category == "distraction"
    return {
        "duplicate": not inserted,
        "day": day,
        "deducted": minutes if new_distraction else 0,
        "reward": effects["reward"],
        "distraction_total": effects["distraction_total"],
        "focus_total": effects["focus_total"],
        "crossed_distraction_block": new_distraction
        and before_distraction // DISTRACTION_NOTIFY_BLOCK
        < effects["distraction_total"] // DISTRACTION_NOTIFY_BLOCK,
    }


async def get_recent_focus_minutes(hours: int = 2, device: str | None = None) -> int:
    """Total `focus` minutes recorded in the last `hours` (optionally for one device)."""
    since = _utc_stamp(datetime.now(timezone.utc) - timedelta(hours=hours))
    return await asyncio.to_thread(_sum_focus, since, device)


# --------------------------------------------------------------------------- daily logs

def _find_prop(schema: dict[str, Any], types: tuple[str, ...], keywords: tuple[str, ...], used: set) -> str | None:
    for name, meta in schema.items():
        if name in used or meta.get("type") not in types:
            continue
        lowered = name.lower()
        if any(k in lowered for k in keywords):
            return name
    return None


async def _get_logs_schema() -> dict[str, Any]:
    global _logs_schema_cache
    if _logs_schema_cache is None:
        db = await notion.request(path=f"databases/{DB_LOGS}", method="GET")
        _logs_schema_cache = db.get("properties", {})
    return _logs_schema_cache


async def create_daily_log(date_str: str, completed: int, focus_mins: int, verdict: str):
    """Create a Daily Logs & Streak page, filling only properties that exist in the real schema."""
    schema = await _get_logs_schema()
    used: set = set()
    properties: dict[str, Any] = {}

    title_prop = next((n for n, m in schema.items() if m.get("type") == "title"), None)
    if title_prop:
        used.add(title_prop)
        properties[title_prop] = {
            "title": [{"text": {"content": f"{date_str} — {completed} bajarildi, {focus_mins} daq"}}]
        }

    date_prop = _find_prop(schema, ("date",), ("date", "sana", "day", "kun"), used)
    if date_prop:
        used.add(date_prop)
        properties[date_prop] = {"date": {"start": date_str}}

    completed_prop = _find_prop(schema, ("number",), ("complet", "done", "bajar", "finished"), used)
    if completed_prop:
        used.add(completed_prop)
        properties[completed_prop] = {"number": completed}

    focus_prop = _find_prop(schema, ("number",), ("focus", "fokus", "actual", "min", "daq"), used)
    if focus_prop:
        used.add(focus_prop)
        properties[focus_prop] = {"number": focus_mins}

    verdict_prop = _find_prop(
        schema, ("rich_text",), ("verdict", "hukm", "summary", "note", "comment", "izoh"), used
    )
    if verdict_prop:
        used.add(verdict_prop)
        properties[verdict_prop] = {"rich_text": [{"text": {"content": verdict[:2000]}}]}

    if not title_prop:
        raise RuntimeError("Daily Logs database has no title property")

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
