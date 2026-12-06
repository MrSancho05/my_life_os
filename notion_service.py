from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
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
DISTRACTION_PENALTY_THRESHOLD = 15
VALID_CATEGORIES = ("distraction", "focus")

_db_lock = threading.Lock()
_db_ready = False
_logs_schema_cache: dict[str, Any] | None = None


async def _query_database(database_id: str, filter_: dict | None = None) -> list[dict]:
    """Query a Notion database through the pinned (2022-06-28) client, following pagination."""
    results: list[dict] = []
    cursor = None
    while True:
        body: dict[str, Any] = {"page_size": 100}
        if filter_:
            body["filter"] = filter_
        if cursor:
            body["start_cursor"] = cursor
        response = await notion.request(
            path=f"databases/{database_id}/query",
            method="POST",
            body=body,
        )
        results.extend(response.get("results", []))
        cursor = response.get("next_cursor")
        if not response.get("has_more") or not cursor:
            break
    return results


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
        tasks.append(
            {
                "id": page["id"],
                "name": name,
                "status": status,
                "mins": mins,
                "actual_mins": actual,
                "context": context,
            }
        )
    return tasks


async def update_task_status(page_id: str, status: str = "Done", actual_mins: int = 0, proof_note: str = ""):
    props = {"Status": {"status": {"name": status}}}
    if actual_mins > 0:
        props["Actual Mins"] = {"number": actual_mins}
    if proof_note:
        props["Proof Note"] = {"rich_text": [{"text": {"content": proof_note}}]}
    await notion.pages.update(page_id=page_id, properties=props)


async def add_token_or_penalty(reason: str, entry_type: str, minutes: int):
    today_str = datetime.now(TZ).strftime("%Y-%m-%d")
    await notion.pages.create(
        parent={"database_id": DB_TOKENS},
        properties={
            "Reason": {"title": [{"text": {"content": reason}}]},
            "Date": {"date": {"start": today_str}},
            "Type": {"select": {"name": entry_type}},
            "Minutes Balance": {"number": minutes},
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


# --------------------------------------------------------------------------- telemetry (SQLite)

def _ensure_db() -> None:
    global _db_ready
    if _db_ready:
        return
    with _db_lock:
        if _db_ready:
            return
        with closing(sqlite3.connect(TELEMETRY_DB_PATH)) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telemetry (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts TEXT NOT NULL,
                        device TEXT NOT NULL,
                        app TEXT NOT NULL,
                        category TEXT NOT NULL,
                        minutes INTEGER NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_telemetry_cat_ts ON telemetry (category, ts)"
                )
        _db_ready = True


def _utc_stamp(dt: datetime) -> str:
    # Fixed-width UTC format so TEXT comparison in SQLite matches chronological order.
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _insert_telemetry(device: str, app: str, category: str, minutes: int) -> None:
    _ensure_db()
    with closing(sqlite3.connect(TELEMETRY_DB_PATH)) as conn:
        with conn:
            conn.execute(
                "INSERT INTO telemetry (ts, device, app, category, minutes) VALUES (?, ?, ?, ?, ?)",
                (_utc_stamp(datetime.now(timezone.utc)), device, app, category, minutes),
            )


def _sum_focus(since: str, device: str | None) -> int:
    _ensure_db()
    query = "SELECT COALESCE(SUM(minutes), 0) FROM telemetry WHERE category = 'focus' AND ts >= ?"
    params: list[Any] = [since]
    if device:
        query += " AND device = ?"
        params.append(device.strip().lower())
    with closing(sqlite3.connect(TELEMETRY_DB_PATH)) as conn:
        return int(conn.execute(query, params).fetchone()[0])


async def log_telemetry_event(device: str, app: str, category: str, minutes: int) -> int:
    """Persist a telemetry event locally; apply a token penalty for long distractions.

    Returns the penalty (in minutes, positive number) that was deducted, or 0.
    """
    device = str(device).strip().lower()
    app = str(app).strip()
    category = str(category).strip().lower()
    minutes = int(minutes)

    await asyncio.to_thread(_insert_telemetry, device, app, category, minutes)

    if category == "distraction" and minutes >= DISTRACTION_PENALTY_THRESHOLD:
        await add_token_or_penalty(
            reason=f"Chalg'ish: {app} ({device}) {minutes} daq",
            entry_type="Jazo-Cheklov",
            minutes=-minutes,
        )
        return minutes
    return 0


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
