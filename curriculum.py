from __future__ import annotations

"""Hybrid curriculum queue: the structured 80/20 learning spine for the five real goals.

The repo ships `curriculum.json` (the starter spine). Edits made at runtime (Kotib: "add EDA to ML",
"mark it done") are written to `data/curriculum.json`, which is gitignored, so a `git pull` on the server
never conflicts with the user's own progress. Reads prefer the data/ copy when it exists.

Item status: "pending" (in the queue), "done", or "daily" (permanent daily foundation, never "next").
"""

import json
import os
import re
import tempfile
import threading
from datetime import datetime
from typing import Any

import notion_service as ns

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_PATH = os.path.join(HERE, "curriculum.json")
DATA_PATH = os.path.join(HERE, "data", "curriculum.json")
ID_PREFIX = {
    ns.GOAL_ML: "ml",
    ns.GOAL_ARAB: "ar",
    ns.GOAL_UNI: "uni",
    ns.GOAL_ENG: "en",
    ns.GOAL_IBODAT: "ib",
}
MAX_TITLE = 200
_lock = threading.Lock()


def _read(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("goals"), dict) else None


def load() -> dict[str, Any]:
    """The live curriculum (data/ copy first, then the repo spine; an empty skeleton as last resort)."""
    data = _read(DATA_PATH) or _read(REPO_PATH) or {"version": 1, "goals": {}}
    for goal in ns.GOALS:
        entry = data["goals"].setdefault(goal, {"items": []})
        entry.setdefault("items", [])
    return data


def save(data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(DATA_PATH), prefix=".curriculum.", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, DATA_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def resolve_goal(goal: Any) -> str | None:
    """A Top-5 goal from a loose name ("ml", "arab", "ingliz", "uni", "ibodat")."""
    text = str(goal or "").strip().lower()
    if not text:
        return None
    for g in ns.GOALS:
        if text == g.lower():
            return g
    aliases = (
        (ns.GOAL_ML, ("ml", "career", "karyera", "machine")),
        (ns.GOAL_ARAB, ("arab",)),
        (ns.GOAL_UNI, ("uni", "universitet", "imtihon", "lms", "hemis")),
        (ns.GOAL_ENG, ("ingliz", "english", "texnik")),
        (ns.GOAL_IBODAT, ("ibodat", "intizom", "namoz")),
    )
    for g, keys in aliases:
        if any(k in text for k in keys):
            return g
    return None


def next_item(goal: str | None = None, data: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The single next "pending" item: of `goal`, or the first one in goal priority order."""
    data = data or load()
    goals = [goal] if goal else list(ns.GOALS)
    for g in goals:
        for item in (data["goals"].get(g) or {}).get("items") or []:
            if item.get("status") == "pending":
                return dict(item, goal=g)
    return None


def next_per_goal(data: dict[str, Any] | None = None) -> dict[str, dict[str, Any] | None]:
    data = data or load()
    return {g: next_item(g, data) for g in ns.GOALS}


def _new_id(goal: str, items: list[dict[str, Any]]) -> str:
    prefix = ID_PREFIX[goal]
    numbers = [int(m.group(1)) for m in (re.match(r"^%s-(\d+)$" % prefix, str(i.get("id") or "")) for i in items) if m]
    return "%s-%03d" % (prefix, (max(numbers) if numbers else 0) + 1)


def add_item(goal: Any, title: Any, source: str = "", note: str = "", week: str | None = None,
             exam_date: str | None = None) -> dict[str, Any]:
    """Append a pending item to the goal's queue (end of the queue: the order is the plan)."""
    resolved = resolve_goal(goal)
    if resolved is None:
        raise ValueError("maqsad topilmadi: %r (faqat 5 ta haqiqiy maqsad)" % goal)
    title = re.sub(r"\s+", " ", str(title or "")).strip()[:MAX_TITLE]
    if not title:
        raise ValueError("mavzu nomi bo'sh")
    with _lock:
        data = load()
        items = data["goals"][resolved]["items"]
        if any(i.get("title", "").lower() == title.lower() and i.get("status") == "pending" for i in items):
            existing = next(i for i in items if i.get("title", "").lower() == title.lower())
            return dict(existing, goal=resolved, duplicate=True)
        item = {"id": _new_id(resolved, items), "title": title, "status": "pending",
                "added_at": datetime.now(ns.TZ).strftime("%Y-%m-%d")}
        for key, value in (("source", source), ("note", note), ("week", week), ("exam_date", exam_date)):
            if value:
                item[key] = str(value)[:120]
        items.append(item)
        save(data)
    return dict(item, goal=resolved)


def mark_done(item_id: Any = None, title: Any = None, goal: Any = None) -> dict[str, Any] | None:
    """Mark an item done by id, else by (part of) its title; None when nothing matched."""
    resolved = resolve_goal(goal) if goal else None
    wanted_id = str(item_id or "").strip().lower()
    wanted_title = re.sub(r"\s+", " ", str(title or "")).strip().lower()
    with _lock:
        data = load()
        for g in ([resolved] if resolved else list(ns.GOALS)):
            for item in data["goals"][g]["items"]:
                if item.get("status") == "daily":
                    continue
                hit = (wanted_id and str(item.get("id", "")).lower() == wanted_id) or (
                    not wanted_id and wanted_title and wanted_title in item.get("title", "").lower())
                if hit and item.get("status") != "done":
                    item["status"] = "done"
                    item["done_at"] = datetime.now(ns.TZ).strftime("%Y-%m-%d")
                    save(data)
                    return dict(item, goal=g)
    return None


def format_item(item: dict[str, Any] | None) -> str:
    if not item:
        return "📚 O'quv navbati bo'sh — Kotib orqali yangi mavzu qo'shing."
    source = " · %s" % item["source"] if item.get("source") else ""
    return "📚 Navbatdagi mavzu (%s): %s%s" % (item["goal"], item["title"], source)
