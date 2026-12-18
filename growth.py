from __future__ import annotations

"""Growth layer: permanent XP, the real-life reward shop, Honor Passes, 3-gear mode, deadlines,
Sunday freedom and task micro-steps. Everything is stored in telemetry.db (tables created by
notion_service._ensure_db) and is safe to call from a worker thread.

XP is permanent: `lifetime_xp` is SUM(xp_ledger.amount) and only ever grows (negative amounts are refused).
Redeeming a reward never touches the ledger; it is recorded in reward_redemptions, so
spendable XP = lifetime XP - SUM(redeemed xp_cost).
"""

import logging
import os
import re
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from typing import Any

import notion_service as ns
import strategist

log = logging.getLogger(__name__)

LEVEL_XP = 500
GEAR_LABELS = {3: "3-vites (100%)", 2: "2-vites (40%)", 1: "1-vites (5–10 daq)"}
SURVIVAL_CHECKLIST = ("5 vaqt namoz", "5 ta otjimaniya", "3 ta arabcha so'z", "ML faylni 5 daqiqa ochish")
GEAR2_EXTRAS = ("🚌 10 daq yo'l quiz (arabcha so'zlar)", "🕌 5 vaqt namoz")
ZERO_DAYS_REMINDER = "Qoida: ketma-ket 2 kun nol bo'lmasin."
MAX_REWARD_TITLE = 120
MAX_REWARD_COST = 1000000

XP_DEFAULTS = {
    "focus_xp_per_min": 1,
    "task_complete_xp": 25,
    "micro_step_xp": 5,
    "quiz_correct_xp": 3,
    "gear1_survival_xp": 15,
    "weekly_freedom_ratio": 0.85,
    "honor_passes_per_week": 2,
}
SUNDAY_FREEDOM_HOUR = 14
FREEDOM_CACHE_SECONDS = 600
_freedom_cache: dict[str, Any] = {}


def xp_rules() -> dict[str, Any]:
    rules = dict(XP_DEFAULTS)
    rules.update(strategist.load_rules().get("xp_rules") or {})
    return rules


def _now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(ns.TZ)).astimezone(ns.TZ)


def _stamp(now: datetime | None = None) -> str:
    return _now(now).isoformat(timespec="seconds")


def norm_task_id(task_id: str | None) -> str:
    return (task_id or "").replace("-", "").strip().lower()


# --------------------------------------------------------------------------- XP ledger

def add_xp(amount: int, reason: str, goal: str | None = None, day: str | None = None,
           once_key: str | None = None) -> int:
    """Append XP to the permanent ledger. Returns the amount added (0 when refused or already awarded).

    Lifetime XP never decreases: zero/negative amounts are ignored. `once_key` makes an award
    idempotent (stored as the reason; the same key is never paid twice).
    """
    amount = int(amount or 0)
    if amount <= 0:
        return 0
    ns._ensure_db()
    reason = (once_key or reason or "xp")[:200]
    with closing(ns._connect()) as conn:
        with conn:
            if once_key and conn.execute("SELECT 1 FROM xp_ledger WHERE reason = ? LIMIT 1", (reason,)).fetchone():
                return 0
            conn.execute(
                "INSERT INTO xp_ledger (date, amount, reason, goal, created_at) VALUES (?, ?, ?, ?, ?)",
                (day or ns.token_day(), amount, reason, goal, _stamp()),
            )
    return amount


def award_focus_xp(minutes: int, goal: str | None = None, day: str | None = None) -> int:
    return add_xp(int(minutes) * int(xp_rules()["focus_xp_per_min"]), "focus %d daq" % int(minutes), goal, day)


def award_task_xp(task_id: str, title: str, goal: str | None = None, day: str | None = None) -> int:
    return add_xp(int(xp_rules()["task_complete_xp"]), "task", goal, day,
                  once_key="task:%s" % norm_task_id(task_id))


def lifetime_xp() -> int:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        return int(conn.execute("SELECT COALESCE(SUM(amount), 0) FROM xp_ledger WHERE amount > 0").fetchone()[0])


def spent_xp() -> int:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        return int(conn.execute("SELECT COALESCE(SUM(xp_cost), 0) FROM reward_redemptions").fetchone()[0])


def xp_today(day: str | None = None) -> int:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM xp_ledger WHERE date = ?", (day or ns.token_day(),))
        return int(row.fetchone()[0])


def level_for(lifetime: int) -> int:
    return 1 + int(lifetime) // LEVEL_XP


def xp_summary(day: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    lifetime = lifetime_xp()
    spent = spent_xp()
    level = level_for(lifetime)
    into = lifetime - (level - 1) * LEVEL_XP
    rules = xp_rules()
    return {
        "lifetime_xp": lifetime,
        "spent_xp": spent,
        "spendable_xp": max(0, lifetime - spent),
        "level": level,
        "level_xp": into,
        "level_size": LEVEL_XP,
        "next_level_in": LEVEL_XP - into,
        "progress_pct": round(100.0 * into / LEVEL_XP, 1),
        "today_xp": xp_today(day),
        "honor_passes_left": honor_passes_left(now),
        "honor_passes_per_week": int(rules["honor_passes_per_week"]),
    }


# --------------------------------------------------------------------------- reward shop

def _reward_row(row: tuple) -> dict[str, Any]:
    return {"id": int(row[0]), "title": row[1], "xp_cost": int(row[2]), "active": bool(row[3])}


def list_rewards(active_only: bool = True) -> list[dict[str, Any]]:
    ns._ensure_db()
    query = "SELECT id, title, xp_cost, active FROM reward_items"
    if active_only:
        query += " WHERE active = 1"
    with closing(ns._connect()) as conn:
        return [_reward_row(r) for r in conn.execute(query + " ORDER BY xp_cost, id")]


def get_reward(reward_id: int) -> dict[str, Any] | None:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute("SELECT id, title, xp_cost, active FROM reward_items WHERE id = ?", (int(reward_id),)).fetchone()
    return _reward_row(row) if row else None


def _clean_reward(title: Any, xp_cost: Any) -> tuple[str, int]:
    title = re.sub(r"\s+", " ", str(title or "")).strip()[:MAX_REWARD_TITLE]
    if not title:
        raise ValueError("mukofot nomi bo'sh")
    if isinstance(xp_cost, bool):
        raise ValueError("xp_cost butun son bo'lishi kerak")
    try:
        cost = int(xp_cost)
    except (TypeError, ValueError):
        raise ValueError("xp_cost butun son bo'lishi kerak")
    if not 1 <= cost <= MAX_REWARD_COST:
        raise ValueError("xp_cost 1..%d oralig'ida bo'lsin" % MAX_REWARD_COST)
    return title, cost


def add_reward(title: Any, xp_cost: Any) -> dict[str, Any]:
    title, cost = _clean_reward(title, xp_cost)
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        with conn:
            cur = conn.execute("INSERT INTO reward_items (title, xp_cost, active) VALUES (?, ?, 1)", (title, cost))
            reward_id = cur.lastrowid
    return get_reward(reward_id)


def find_reward(title: str) -> dict[str, Any] | None:
    wanted = re.sub(r"\s+", " ", (title or "")).strip().lower()
    if not wanted:
        return None
    rewards = list_rewards(active_only=False)
    return next((r for r in rewards if r["title"].lower() == wanted), None) or next(
        (r for r in rewards if wanted in r["title"].lower()), None)


def update_reward(reward_id: int, title: Any = None, xp_cost: Any = None, active: Any = None) -> dict[str, Any]:
    current = get_reward(reward_id)
    if current is None:
        raise ValueError("mukofot topilmadi")
    new_title, new_cost = _clean_reward(current["title"] if title in (None, "") else title,
                                        current["xp_cost"] if xp_cost in (None, "") else xp_cost)
    new_active = current["active"] if active is None else bool(active)
    with closing(ns._connect()) as conn:
        with conn:
            conn.execute("UPDATE reward_items SET title = ?, xp_cost = ?, active = ? WHERE id = ?",
                         (new_title, new_cost, int(new_active), int(reward_id)))
    return get_reward(reward_id)


def redeem_reward(reward_id: int, now: datetime | None = None) -> dict[str, Any]:
    """Spend XP on a real-life reward. Lifetime XP is untouched; only spendable XP goes down."""
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")  # the balance check and the insert are one atomic step
        try:
            row = conn.execute("SELECT id, title, xp_cost, active FROM reward_items WHERE id = ?",
                               (int(reward_id),)).fetchone()
            if row is None or not row[3]:
                conn.execute("ROLLBACK")
                return {"ok": False, "status": "not_found", "message": "Bunday mukofot yo'q."}
            reward = _reward_row(row)
            lifetime = int(conn.execute("SELECT COALESCE(SUM(amount), 0) FROM xp_ledger WHERE amount > 0").fetchone()[0])
            spent = int(conn.execute("SELECT COALESCE(SUM(xp_cost), 0) FROM reward_redemptions").fetchone()[0])
            spendable = lifetime - spent
            if spendable < reward["xp_cost"]:
                conn.execute("ROLLBACK")
                return {"ok": False, "status": "insufficient", "reward": reward, "spendable_xp": max(0, spendable),
                        "message": "Yetarli XP yo'q: %d/%d. Yana %d XP yig'ing." % (
                            max(0, spendable), reward["xp_cost"], reward["xp_cost"] - max(0, spendable))}
            conn.execute(
                "INSERT INTO reward_redemptions (reward_id, title, xp_cost, redeemed_at) VALUES (?, ?, ?, ?)",
                (reward["id"], reward["title"], reward["xp_cost"], _stamp(now)),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"ok": True, "status": "redeemed", "reward": reward, "spendable_xp": spendable - reward["xp_cost"],
            "lifetime_xp": lifetime,
            "message": "🎁 «%s» — halol topilgan mukofot! Rohatlaning. (-%d XP, qoldi %d XP)" % (
                reward["title"], reward["xp_cost"], spendable - reward["xp_cost"])}


# --------------------------------------------------------------------------- Honor Passes

def week_key(now: datetime | None = None) -> str:
    """ISO week of the current token day, e.g. 2026-W51."""
    day = datetime.strptime(ns.token_day(_now(now)), "%Y-%m-%d").date()
    year, week, _ = day.isocalendar()
    return "%d-W%02d" % (year, week)


def honor_passes_used(now: datetime | None = None) -> int:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM honor_pass_log WHERE week_key = ?", (week_key(now),)).fetchone()[0])


def honor_passes_left(now: datetime | None = None) -> int:
    return max(0, int(xp_rules()["honor_passes_per_week"]) - honor_passes_used(now))


def consume_honor_pass(task_id: str, now: datetime | None = None) -> dict[str, Any]:
    """Record one Honor Pass for the task. {"ok", "status": used | no_passes | already_used, "left"}."""
    ns._ensure_db()
    key = week_key(now)
    cap = int(xp_rules()["honor_passes_per_week"])
    tid = norm_task_id(task_id)
    with closing(ns._connect()) as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("SELECT 1 FROM honor_pass_log WHERE week_key = ? AND task_id = ?", (key, tid)).fetchone():
                conn.execute("ROLLBACK")
                return {"ok": False, "status": "already_used", "left": max(0, cap - honor_passes_used(now))}
            used = int(conn.execute("SELECT COUNT(*) FROM honor_pass_log WHERE week_key = ?", (key,)).fetchone()[0])
            if used >= cap:
                conn.execute("ROLLBACK")
                return {"ok": False, "status": "no_passes", "left": 0}
            conn.execute("INSERT INTO honor_pass_log (week_key, task_id, used_at) VALUES (?, ?, ?)", (key, tid, _stamp(now)))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"ok": True, "status": "used", "left": cap - used - 1}


def release_honor_pass(task_id: str, now: datetime | None = None) -> None:
    """Give a pass back when the approval it was spent on failed (e.g. Notion was down)."""
    with closing(ns._connect()) as conn:
        with conn:
            conn.execute("DELETE FROM honor_pass_log WHERE week_key = ? AND task_id = ?", (week_key(now), norm_task_id(task_id)))


# --------------------------------------------------------------------------- 3-gear mode

def _ensure_user(conn, user_id: int) -> None:
    conn.execute("INSERT OR IGNORE INTO user_state (user_id, updated_at) VALUES (?, ?)", (int(user_id), _stamp()))


def get_gear(user_id: int, day: str | None = None) -> int:
    """Today's gear (3 unless the user chose 1 or 2 for this token day)."""
    ns._ensure_db()
    day = day or ns.token_day()
    with closing(ns._connect()) as conn:
        row = conn.execute("SELECT daily_gear, gear_date FROM user_state WHERE user_id = ?", (int(user_id),)).fetchone()
    if row is None or row[1] != day or row[0] not in (1, 2, 3):
        return 3
    return int(row[0])


def set_gear(user_id: int, gear: Any, day: str | None = None) -> int:
    if isinstance(gear, bool):
        raise ValueError("gear must be 1, 2 or 3")
    try:
        gear = int(gear)
    except (TypeError, ValueError):
        raise ValueError("gear must be 1, 2 or 3")
    if gear not in (1, 2, 3):
        raise ValueError("gear must be 1, 2 or 3")
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        with conn:
            _ensure_user(conn, user_id)
            conn.execute("UPDATE user_state SET daily_gear = ?, gear_date = ?, updated_at = ? WHERE user_id = ?",
                         (gear, day or ns.token_day(), _stamp(), int(user_id)))
    return gear


def reset_gears(day: str | None = None) -> None:
    """06:00 — every user starts the day in 3-vites."""
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        with conn:
            conn.execute("UPDATE user_state SET daily_gear = 3, gear_date = ?", (day or ns.token_day(),))


def survival_key(day: str) -> str:
    return "survival:%s" % day


def survival_done(day: str | None = None) -> bool:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute("SELECT 1 FROM xp_ledger WHERE reason = ? LIMIT 1", (survival_key(day or ns.token_day()),))
        return row.fetchone() is not None


def complete_survival(user_id: int, day: str | None = None) -> dict[str, Any]:
    """The 1-vites checklist is done: +15 XP once per day and the streak is protected tonight."""
    day = day or ns.token_day()
    if get_gear(user_id, day) != 1:
        return {"ok": False, "status": "not_gear1", "xp": 0, "message": "Bu ro'yxat faqat 1-vites kunida."}
    xp = add_xp(int(xp_rules()["gear1_survival_xp"]), "survival", ns.GOAL_IBODAT, day, once_key=survival_key(day))
    return {"ok": True, "status": "done" if xp else "already_done", "xp": xp,
            "message": ("🪫 1-vites ro'yxati bajarildi: +%d XP. Strek himoyalangan. %s" % (xp, ZERO_DAYS_REMINDER))
            if xp else "1-vites ro'yxati bugun allaqachon hisoblangan."}


def gear_view(gear: int) -> dict[str, Any]:
    return {"gear": gear, "label": GEAR_LABELS.get(gear, GEAR_LABELS[3]),
            "survival_checklist": list(SURVIVAL_CHECKLIST) if gear == 1 else [],
            "extras": list(GEAR2_EXTRAS) if gear == 2 else []}


# --------------------------------------------------------------------------- deadlines

def get_deadline_countdowns(today: date | None = None) -> list[dict[str, Any]]:
    """Every rules.json deadline with the exact days left from today's Asia/Tashkent calendar date."""
    today = today or datetime.now(ns.TZ).date()
    out = []
    for item in strategist.load_rules().get("deadlines") or []:
        try:
            when = datetime.strptime(str(item.get("date")), "%Y-%m-%d").date()
        except ValueError:
            log.warning("bad deadline date in rules.json: %r", item)
            continue
        days = (when - today).days
        out.append({"id": item.get("id"), "goal": item.get("goal"), "title": item.get("title"),
                    "date": when.isoformat(), "days_left": days, "passed": days < 0})
    out.sort(key=lambda d: (d["passed"], d["date"]))
    return out


def nearest_deadlines(n: int = 2, today: date | None = None) -> list[dict[str, Any]]:
    return [d for d in get_deadline_countdowns(today) if not d["passed"]][:n]


def format_deadline(d: dict[str, Any]) -> str:
    left = "bugun!" if d["days_left"] == 0 else "%d kun" % d["days_left"]
    return "⏳ %s — %s (%s)" % (left, d["title"], d["date"])


# --------------------------------------------------------------------------- Sunday freedom

def week_completion_ratio(now: datetime | None = None) -> dict[str, Any]:
    """Mon–Sat tasks done / planned of the current ISO week (from the 22:15 audits in streak_state)."""
    today = _now(now).date()
    monday = today - timedelta(days=today.weekday())
    saturday = monday + timedelta(days=5)
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(tasks_done), 0), COALESCE(SUM(tasks_planned), 0) FROM streak_state"
            " WHERE date_str >= ? AND date_str <= ? AND tasks_planned IS NOT NULL",
            (monday.isoformat(), saturday.isoformat()),
        ).fetchone()
    done, planned = int(row[0]), int(row[1])
    return {"done": done, "planned": planned, "ratio": round(done / planned, 3) if planned else 0.0}


def sunday_freedom(now: datetime | None = None, use_cache: bool = True) -> dict[str, Any]:
    now = _now(now)
    if now.weekday() != 6 or now.hour < SUNDAY_FREEDOM_HOUR:
        return {"active": False, "eligible_time": False}
    key = now.strftime("%Y-%m-%d")
    cached = _freedom_cache.get(key)
    if use_cache and cached and time.monotonic() < cached[0]:
        return cached[1]
    week = week_completion_ratio(now)
    need = float(xp_rules()["weekly_freedom_ratio"])
    state = {"active": week["ratio"] >= need, "eligible_time": True, "ratio": week["ratio"], "need": need,
             "done": week["done"], "planned": week["planned"]}
    _freedom_cache.clear()
    _freedom_cache[key] = (time.monotonic() + FREEDOM_CACHE_SECONDS, state)
    return state


def _mark_freedom_flag(active: bool) -> None:
    admin = os.getenv("ADMIN_ID")
    if not admin:
        return
    with closing(ns._connect()) as conn:
        with conn:
            _ensure_user(conn, int(admin))
            conn.execute("UPDATE user_state SET sunday_freedom_active = ? WHERE user_id = ?", (int(active), int(admin)))


def apply_sunday_freedom(state: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Unlock everything on Sunday >= 14:00 after a >= 85% Mon–Sat week (keeps every other key)."""
    freedom = sunday_freedom(now)
    try:
        _mark_freedom_flag(bool(freedom.get("active")))
    except Exception:
        log.exception("could not store sunday_freedom_active")
    if not freedom.get("active"):
        return state
    out = dict(state, locked=False, lock_reason="sunday_freedom")
    out.pop("pending_task", None)
    return out


# --------------------------------------------------------------------------- micro-steps (🔪 Bo'lakla)

def _step_row(row: tuple) -> dict[str, Any]:
    return {"id": int(row[0]), "task_id": row[1], "task_title": row[2], "order": int(row[3]), "text": row[4],
            "est_mins": int(row[5] or 0), "done": bool(row[6])}


_STEP_COLS = "id, task_id, task_title, step_order, text, est_mins, done"


def get_steps(task_id: str) -> list[dict[str, Any]]:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        rows = conn.execute("SELECT %s FROM task_micro_steps WHERE task_id = ? ORDER BY step_order, id" % _STEP_COLS,
                            (norm_task_id(task_id),)).fetchall()
    return [_step_row(r) for r in rows]


def save_steps(task_id: str, task_title: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Store a task's steps once (a second call keeps the first set: no duplicate slicing)."""
    existing = get_steps(task_id)
    if existing:
        return existing
    with closing(ns._connect()) as conn:
        with conn:
            conn.executemany(
                "INSERT INTO task_micro_steps (task_id, task_title, step_order, text, est_mins, done, created_at)"
                " VALUES (?, ?, ?, ?, ?, 0, ?)",
                [(norm_task_id(task_id), (task_title or "")[:200], i + 1, str(s["text"])[:300], int(s.get("est_mins") or 5),
                  _stamp()) for i, s in enumerate(steps)],
            )
    return get_steps(task_id)


def step_state(task_id: str) -> dict[str, Any]:
    """The ONE current undone step and how many wait behind it."""
    steps = get_steps(task_id)
    undone = [s for s in steps if not s["done"]]
    return {"task_id": task_id, "total": len(steps), "done": len(steps) - len(undone),
            "current": undone[0] if undone else None, "remaining": max(0, len(undone) - 1),
            "all_done": bool(steps) and not undone, "sliced": bool(steps)}


def complete_step(step_id: int, now: datetime | None = None) -> dict[str, Any] | None:
    """Mark a micro-step done (+5 XP once). Returns the task's new step state, None for an unknown step."""
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute("SELECT %s FROM task_micro_steps WHERE id = ?" % _STEP_COLS, (int(step_id),)).fetchone()
        if row is None:
            return None
        step = _step_row(row)
        if not step["done"]:
            with conn:
                conn.execute("UPDATE task_micro_steps SET done = 1, done_at = ? WHERE id = ?", (_stamp(now), step["id"]))
    xp = add_xp(int(xp_rules()["micro_step_xp"]), "micro", None, once_key="micro:%d" % step["id"])
    state = step_state(step["task_id"])
    state.update(completed_step=step, xp=xp, task_title=step["task_title"])
    return state


async def ensure_steps(task: dict[str, Any], goal: str | None, ai_client: Any = None) -> dict[str, Any]:
    """Slice the task (AI, deterministic fallback) on first use; afterwards return the stored steps."""
    import asyncio

    if not await asyncio.to_thread(get_steps, task["id"]):
        steps = await strategist.slice_task_into_steps(
            task.get("name") or "vazifa", goal or "", int(task.get("mins") or 30), ai_client=ai_client)
        await asyncio.to_thread(save_steps, task["id"], task.get("name") or "", steps)
    return await asyncio.to_thread(step_state, task["id"])


# --------------------------------------------------------------------------- dashboard block

def dashboard_block(user_id: int, tasks: list[dict[str, Any]] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Everything growth-related the Mini App shows (SQLite + rules.json + curriculum.json only)."""
    import curriculum

    day = ns.token_day(_now(now))
    gear = get_gear(user_id, day)
    micro = {}
    for t in tasks or []:
        if t.get("status") != "Done":
            state = step_state(t["id"])
            if state["sliced"]:
                micro[t["id"]] = state
    return {
        "xp": xp_summary(day, now),
        "rewards": list_rewards(),
        "gear": dict(gear_view(gear), survival_done=survival_done(day)),
        "deadlines": nearest_deadlines(2, _now(now).date()),
        "micro_steps": micro,
        "curriculum_next": curriculum.next_per_goal(),
        "sunday_freedom": sunday_freedom(now),
    }


def requirement_for_gear(day: str, gear: int) -> dict[str, int]:
    focus, ml = ns.gear_requirement(datetime.strptime(day, "%Y-%m-%d").date(), gear)
    return {"focus": focus, "ml": ml}

