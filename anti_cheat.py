from __future__ import annotations

"""3-Layer Anti-Cheat Verification for "✓ Bajarildi".

Layer 1 — telemetry gate: a task is approved automatically only when telemetry.db holds at least
          `min_telemetry_ratio` of its planned minutes of focus for the task's goal (minutes already used
          to approve another task today are not counted twice).
Layer 2 — proof request: otherwise the task is NOT marked Done; it waits in `pending_proofs` and the
          user is asked for the goal's proof (screenshot, voice note or a concrete summary).
Layer 3 — Nazoratchi: the proof is checked by strategist.verify_task_proof (deterministic filter + AI).
          From the `repeat_reject_threshold`-th rejection of the same task on the same day, each one costs
          `repeat_reject_penalty` tokens.

Fairness: a task planned for less than `ai_proof_min_planned_mins` needs no heavy proof — a concrete
one-line note is enough. Up to `honor_passes_per_week` Honor Passes per ISO week bypass the gate.
Every approval also adds permanent XP (growth.award_task_xp).

"Ibodat va Intizom" needs no heavy proof: an honest confirmation is accepted inside its time window.
Every verdict is written to `verification_log`.
"""

import asyncio
import logging
import math
import re
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any

import notion_service as ns
import strategist

log = logging.getLogger(__name__)

METHOD_TELEMETRY = "telemetry"
METHOD_HONEST = "honest"
METHOD_PHOTO = "ai_photo"
METHOD_VOICE = "ai_voice"
METHOD_TEXT = "ai_text"
METHOD_NOTE = "note"
METHOD_HONOR = "honor_pass"

# Goal inference from a task's name/context when Notion carries no explicit Goal (first match wins).
GOAL_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (ns.GOAL_IBODAT, ("namoz", "qur'on", "quron", "quran", "tahorat", "zikr", "ibodat", "rutina", "bomdod",
                      "peshin", "asr", "shom", "xufton", "otjimaniya", "tilovat")),
    (ns.GOAL_ENG, ("ingliz", "english", "ibrat", "ielts", "docs", "documentation", "hujjat")),
    (ns.GOAL_ARAB, ("arab", "quizlet", "lug'at", "so'z", "harf", "nahv", "sarf")),
    (ns.GOAL_UNI, ("pdp", "lms", "hemis", "universitet", "topshiriq", "imtihon", "seminar", "ma'ruza",
                   "lektsiya", "konspekt", "kurs ishi")),
    (ns.GOAL_ML, ("ml", "kaggle", "xgboost", "python", "kod", "code", "github", "model", "dataset", "pytorch",
                  "sklearn", "scikit", "jupyter", "colab", "portfolio", "karyera", "career", "pandas", "numpy",
                  "leetcode", "deep learning", "machine learning")),
)
_GOAL_PATTERNS = [
    (goal, [re.compile(r"(?<![a-z0-9])" + re.escape(k) + (r"(?![a-z0-9])" if len(k) <= 3 else ""))
            for k in keywords])
    for goal, keywords in GOAL_KEYWORDS
]


# --------------------------------------------------------------------------- pure rules (unit-tested)

def rules() -> dict[str, Any]:
    return strategist.load_anti_cheat_rules()


def infer_task_goal(task: dict[str, Any]) -> str | None:
    """The task's Top-5 goal: Notion's explicit Goal if valid, else keywords in the name, else None."""
    explicit = task.get("goal")
    if explicit in ns.GOALS:
        return explicit
    text = re.sub(r"[\u2018\u2019\u02bb\u02bc`]", "'", "%s %s" % (task.get("name") or "", task.get("context") or "")).lower()
    for goal, patterns in _GOAL_PATTERNS:
        if any(p.search(text) for p in patterns):
            return goal
    return None


def required_minutes(planned_mins: int, ratio: float) -> int:
    """Minutes of telemetry a task needs: ceil(planned * ratio), never below 1 (some work must exist)."""
    return max(1, int(math.ceil(round(max(0, int(planned_mins or 0)) * float(ratio), 6))))


def evaluate_gate(planned_mins: int, logged_mins: int, ratio: float) -> dict[str, Any]:
    """Layer 1. Approved when logged >= planned * ratio and logged > 0."""
    required = required_minutes(planned_mins, ratio)
    logged = max(0, int(logged_mins or 0))
    return {"approved": logged >= required, "logged_mins": logged, "required_mins": required}


def should_penalize(rejections_today: int, threshold: int = 3) -> bool:
    """Every rejection from the `threshold`-th one on (same task, same day) costs the repeat penalty."""
    return rejections_today >= threshold


def _parse_start(value: Any) -> tuple[datetime | None, bool]:
    """(datetime in Tashkent, has_time) of a Notion date start; (None, False) when missing/invalid."""
    if not value or not isinstance(value, str):
        return None, False
    try:
        if "T" in value:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ns.TZ)
            return dt.astimezone(ns.TZ), True
        return datetime.fromisoformat(value + "T12:00:00").replace(tzinfo=ns.TZ), False
    except ValueError:
        return None, False


def ibodat_window_ok(task_start: Any, now: datetime, before_mins: int, after_mins: int) -> bool:
    """An honest Ibodat confirmation counts only inside its window.

    Timed task: [start - before, start + after]. Date-only (or missing) date: the same token day.
    """
    start, has_time = _parse_start(task_start)
    now = now.astimezone(ns.TZ)
    if start is None:
        return True  # an undated task can only be "today" (it came from today's list)
    if not has_time:
        return start.strftime("%Y-%m-%d") in (ns.token_day(now), now.strftime("%Y-%m-%d"))
    return start - timedelta(minutes=before_mins) <= now <= start + timedelta(minutes=after_mins)


def _same_id(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.replace("-", "").lower() == b.replace("-", "").lower()


# --------------------------------------------------------------------------- SQLite (telemetry.db)

def _now_stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(ns.TZ)).astimezone(ns.TZ).isoformat(timespec="seconds")


def available_focus_minutes(day: str, goal: str | None) -> int:
    """Focus minutes logged today for the goal (all goals when None), minus minutes already credited
    to other tasks approved by telemetry today — the same 60 minutes can never approve two tasks."""
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        if goal:
            logged = conn.execute(
                "SELECT COALESCE(SUM(minutes), 0) FROM activity_logs WHERE date_str = ? AND category = 'focus'"
                " AND goal_name = ?", (day, goal),
            ).fetchone()[0]
            used = conn.execute(
                "SELECT COALESCE(SUM(credited_mins), 0) FROM verification_log WHERE date = ? AND result = 'approved'"
                " AND method = ? AND goal = ?", (day, METHOD_TELEMETRY, goal),
            ).fetchone()[0]
        else:
            logged = conn.execute(
                "SELECT COALESCE(SUM(minutes), 0) FROM activity_logs WHERE date_str = ? AND category = 'focus'",
                (day,),
            ).fetchone()[0]
            used = conn.execute(
                "SELECT COALESCE(SUM(credited_mins), 0) FROM verification_log WHERE date = ? AND result = 'approved'"
                " AND method = ?", (day, METHOD_TELEMETRY),
            ).fetchone()[0]
    return max(0, int(logged) - int(used))


def log_verification(
    day: str, task_id: str, goal: str | None, method: str, result: str, reason: str, credited_mins: int = 0,
) -> None:
    if result not in ("approved", "rejected"):
        raise ValueError("result must be 'approved' or 'rejected'")
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        with conn:
            conn.execute(
                "INSERT INTO verification_log (date, task_id, goal, method, result, reason, created_at, credited_mins)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (day, task_id, goal, method, result, (reason or "")[:500], _now_stamp(), int(credited_mins)),
            )


def approved_today(day: str, task_id: str) -> bool:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute(
            "SELECT 1 FROM verification_log WHERE date = ? AND task_id = ? AND result = 'approved' LIMIT 1",
            (day, task_id),
        ).fetchone()
    return row is not None


def rejection_count(day: str, task_id: str) -> int:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM verification_log WHERE date = ? AND task_id = ? AND result = 'rejected'",
            (day, task_id),
        ).fetchone()
    return int(row[0])


def rejected_today(day: str) -> int:
    """Rejected verifications of the day (all tasks) — reported in the 22:15 audit."""
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute("SELECT COUNT(*) FROM verification_log WHERE date = ? AND result = 'rejected'", (day,)).fetchone()
    return int(row[0])


def set_pending_proof(
    user_id: int, task_id: str, task_title: str, goal: str | None, now: datetime | None = None, light: bool = False,
) -> None:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO pending_proofs (user_id, task_id, task_title, goal, requested_at, light)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (int(user_id), task_id, task_title, goal, _now_stamp(now), int(bool(light))),
            )


def get_pending_proof(user_id: int) -> dict[str, Any] | None:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute(
            "SELECT task_id, task_title, goal, requested_at, light FROM pending_proofs WHERE user_id = ?", (int(user_id),)
        ).fetchone()
    if row is None:
        return None
    return {"task_id": row[0], "task_title": row[1], "goal": row[2], "requested_at": row[3], "light": bool(row[4])}


def clear_pending_proof(user_id: int, task_id: str | None = None) -> bool:
    """Remove the user's pending proof (only if it is for `task_id`, when given). True when a row was removed."""
    pending = get_pending_proof(user_id)
    if pending is None or (task_id is not None and not _same_id(pending["task_id"], task_id)):
        return False
    with closing(ns._connect()) as conn:
        with conn:
            conn.execute("DELETE FROM pending_proofs WHERE user_id = ?", (int(user_id),))
    return True


def pending_expired(pending: dict[str, Any], now: datetime | None = None, window_mins: int | None = None) -> bool:
    window = int(window_mins if window_mins is not None else rules().get("proof_window_mins") or 0)
    if window <= 0:
        return False
    try:
        requested = datetime.fromisoformat(pending["requested_at"])
    except (TypeError, ValueError, KeyError):
        return True
    return (now or datetime.now(ns.TZ)) > requested + timedelta(minutes=window)


def needs_heavy_proof(planned_mins: int, cfg: dict[str, Any] | None = None) -> bool:
    """AI proof only for tasks planned for at least `ai_proof_min_planned_mins` (default 45)."""
    cfg = cfg if cfg is not None else rules()
    return int(planned_mins or 0) >= int(cfg.get("ai_proof_min_planned_mins") or 0)


def light_note_problem(text: str | None, cfg: dict[str, Any] | None = None) -> str | None:
    """Why a one-line note is not enough (None = acceptable): too short, or only a vague "done"."""
    cfg = cfg if cfg is not None else rules()
    note = re.sub(r"\s+", " ", (text or "")).strip()
    if len(note) < int(cfg.get("light_note_min_chars") or 8):
        return "Izoh juda qisqa — nima qilganingizni 1 qatorda yozing (masalan: «15 ta so'z takrorladim»)."
    vague = {strategist._normalize_text(p) for p in cfg.get("vague_phrases") or []}
    if strategist._normalize_text(note).rstrip("!.") in vague:
        return "«%s» — bu dalil emas. Aniq nima qilganingizni 1 qatorda yozing." % note[:40]
    return None


# --------------------------------------------------------------------------- orchestration

def light_request_text(task_title: str, logged: int, required: int) -> str:
    return (
        "📝 «%s» — qisqa vazifa (telemetriya %d/%d daq).\n"
        "Og'ir dalil shart emas: nima qilganingizni 1 qatorda yozing (rasm yoki ovoz ham bo'ladi).\n"
        "Bekor qilish: /bekor" % (task_title, logged, required)
    )


def proof_request_text(task_title: str, goal: str | None, logged: int, required: int) -> str:
    ratio = float(rules().get("min_telemetry_ratio") or 0.7)
    return (
        "🛡 Nazoratchi: «%s» hali tasdiqlanmadi.\n"
        "📡 Telemetriya: %d/%d daq qayd etilgan (kamida %d%% kerak).\n"
        "📎 Dalil yuboring: %s.\n"
        "Keyingi rasm, ovozli yoki matnli xabaringiz dalil sifatida tekshiriladi. Bekor qilish: /bekor"
        % (task_title, logged, required, int(round(ratio * 100)), strategist.proof_rule_for(goal))
    )


async def approve_task(
    task_id: str, task_title: str, goal: str | None, method: str, reason: str,
    user_id: int | None = None, credited_mins: int = 0, actual_mins: int = 0, day: str | None = None,
) -> dict[str, Any]:
    """Mark Done in Notion, write the audit row, clear the pending proof and pay the completion reward."""
    day = day or ns.token_day()
    await ns.update_task_status(
        page_id=task_id, status="Done", actual_mins=int(actual_mins or 0),
        proof_note=("[%s] %s" % (method, reason))[:1900],
    )
    await asyncio.to_thread(log_verification, day, task_id, goal, method, "approved", reason, credited_mins)
    if user_id is not None:
        await asyncio.to_thread(clear_pending_proof, user_id, task_id)
    xp = 0
    try:
        import growth

        xp = await asyncio.to_thread(growth.award_task_xp, task_id, task_title, goal, day)
    except Exception:
        log.exception("task XP for %s failed (task stays Done)", task_id)
    reward = abs(int(rules().get("completion_reward") or 0))
    if reward:
        try:
            await ns.add_token_or_penalty(
                reason=("Tasdiqlangan vazifa (%s): %s" % (method, task_title))[:180],
                entry_type="Mukofot Tokeni", minutes=reward,
            )
        except Exception:
            log.exception("completion reward for %s failed (task stays Done)", task_id)
            reward = 0
    return {"reward": reward, "xp": xp}


async def register_rejection(
    user_id: int, task_id: str, task_title: str, goal: str | None, method: str, reason: str,
    day: str | None = None,
) -> dict[str, Any]:
    """Write a 'rejected' verdict; from the `repeat_reject_threshold`-th rejection today on, apply the penalty."""
    day = day or ns.token_day()
    await asyncio.to_thread(log_verification, day, task_id, goal, method, "rejected", reason)
    count = await asyncio.to_thread(rejection_count, day, task_id)
    penalty = 0
    if should_penalize(count, int(rules().get("repeat_reject_threshold") or 3)):
        penalty = abs(int(rules().get("repeat_reject_penalty") or 0))
        if penalty:
            try:
                await ns.add_token_or_penalty(
                    reason="Anti-cheat: «%s» dalili %d marta rad etildi" % (task_title[:120], count),
                    entry_type="Jazo-Cheklov", minutes=-penalty,
                )
            except Exception:
                log.exception("repeat-rejection penalty for %s failed", task_id)
                penalty = 0
    return {"rejections": count, "penalty": penalty}


_gate_lock: asyncio.Lock | None = None


def _lock() -> asyncio.Lock:
    global _gate_lock
    if _gate_lock is None:  # created lazily inside the running loop (Python 3.9 binds a Lock to a loop)
        _gate_lock = asyncio.Lock()
    return _gate_lock


async def request_completion(
    task_id: str, user_id: int, now: datetime | None = None, task: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The "✓ Bajarildi" gate (Telegram button, dashboard, AI complete_task).

    Returns a dict with ok, status ('approved' | 'already_done' | 'proof_required' | 'rejected' | 'not_found'),
    message (Uzbek), and logged_mins / required_mins / goal / method where relevant.
    Serialized, so a double tap can never approve (or pay for) the same task twice.
    """
    async with _lock():
        return await _request_completion(task_id, user_id, now or datetime.now(ns.TZ), task)


async def _request_completion(
    task_id: str, user_id: int, now: datetime, task: dict[str, Any] | None,
) -> dict[str, Any]:
    if task is None or not _same_id(task.get("id"), task_id):  # a caller-supplied task skips the Notion query
        tasks = await ns.get_today_tasks()
        task = next((t for t in tasks if _same_id(t.get("id"), task_id)), None)
    if task is None:
        return {"ok": False, "status": "not_found", "message": "Vazifa bugungi ro'yxatda topilmadi."}
    task_id, name = task["id"], task.get("name") or "vazifa"
    day = ns.token_day(now)
    if task.get("status") == "Done" or await asyncio.to_thread(approved_today, day, task_id):
        return {"ok": True, "status": "already_done", "task_id": task_id, "message": "«%s» allaqachon bajarilgan." % name}

    cfg = rules()
    goal = infer_task_goal(task)
    planned = int(task.get("mins") or 0)
    available = await asyncio.to_thread(available_focus_minutes, day, goal)
    gate = evaluate_gate(planned, available, float(cfg.get("min_telemetry_ratio") or 0.7))
    base = {"task_id": task_id, "goal": goal, "logged_mins": gate["logged_mins"], "required_mins": gate["required_mins"]}

    if gate["approved"]:
        credited = min(gate["logged_mins"], max(planned, gate["required_mins"]))
        reason = "Telemetriya: %d/%d daq (%s)" % (gate["logged_mins"], gate["required_mins"], goal or "jami fokus")
        paid = await approve_task(task_id, name, goal, METHOD_TELEMETRY, reason, user_id, credited, credited, day)
        return dict(base, ok=True, status="approved", method=METHOD_TELEMETRY, reward=paid["reward"], xp=paid["xp"],
                    message="✅ «%s» telemetriya bilan tasdiqlandi (%d/%d daq). +%d token · +%d XP"
                    % (name, gate["logged_mins"], gate["required_mins"], paid["reward"], paid["xp"]))

    if goal == ns.GOAL_IBODAT:
        window = cfg.get("ibodat_window") or {}
        if ibodat_window_ok(task.get("start"), now, int(window.get("before_mins", 15)), int(window.get("after_mins", 180))):
            paid = await approve_task(task_id, name, goal, METHOD_HONEST, "Halol tasdiq (vaqt oynasi ichida)", user_id, day=day)
            return dict(base, ok=True, status="approved", method=METHOD_HONEST, reward=paid["reward"], xp=paid["xp"],
                        message="🕌 «%s» halol tasdiq bilan qabul qilindi. +%d token · +%d XP" % (
                            name, paid["reward"], paid["xp"]))
        reason = "Ibodat vazifasi faqat o'z vaqt oynasida tasdiqlanadi (oyna tashqarisida)."
        verdict = await register_rejection(user_id, task_id, name, goal, METHOD_HONEST, reason, day)
        extra = " Takroriy rad uchun jazo: -%d token." % verdict["penalty"] if verdict["penalty"] else ""
        return dict(base, ok=False, status="rejected", method=METHOD_HONEST, penalty=verdict["penalty"],
                    message="⛔ %s%s" % (reason, extra))

    if not needs_heavy_proof(planned, cfg):
        await asyncio.to_thread(set_pending_proof, user_id, task_id, name, goal, now, True)
        return dict(base, ok=False, status="proof_required", light=True,
                    message=light_request_text(name, gate["logged_mins"], gate["required_mins"]))
    await asyncio.to_thread(set_pending_proof, user_id, task_id, name, goal, now)
    return dict(base, ok=False, status="proof_required", light=False,
                message=proof_request_text(name, goal, gate["logged_mins"], gate["required_mins"]))


async def use_honor_pass(
    task_id: str, user_id: int, now: datetime | None = None, task: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """🛡 Honor Pass: complete a task on your word, at most `honor_passes_per_week` times per ISO week."""
    async with _lock():
        import growth

        now = now or datetime.now(ns.TZ)
        if task is None or not _same_id(task.get("id"), task_id):
            tasks = await ns.get_today_tasks()
            task = next((t for t in tasks if _same_id(t.get("id"), task_id)), None)
        if task is None:
            return {"ok": False, "status": "not_found", "message": "Vazifa bugungi ro'yxatda topilmadi."}
        task_id, name, day = task["id"], task.get("name") or "vazifa", ns.token_day(now)
        if task.get("status") == "Done" or await asyncio.to_thread(approved_today, day, task_id):
            return {"ok": True, "status": "already_done", "task_id": task_id, "message": "«%s» allaqachon bajarilgan." % name}
        slot = await asyncio.to_thread(growth.consume_honor_pass, task_id, now)
        if not slot["ok"]:
            msg = ("🛡 Bu haftaning Honor Pass'lari tugagan (0/%d). Dalil yoki telemetriya bilan yakunlang."
                   % int(growth.xp_rules()["honor_passes_per_week"])) if slot["status"] == "no_passes" else \
                "🛡 Bu vazifaga Honor Pass allaqachon ishlatilgan."
            return {"ok": False, "status": slot["status"], "task_id": task_id, "honor_left": slot["left"], "message": msg}
        goal = infer_task_goal(task)
        try:
            paid = await approve_task(task_id, name, goal, METHOD_HONOR, "Honor Pass (halol so'z)", user_id, day=day)
        except Exception:
            await asyncio.to_thread(growth.release_honor_pass, task_id, now)  # not spent on a failed approval
            raise
        return {"ok": True, "status": "approved", "method": METHOD_HONOR, "task_id": task_id, "reward": paid["reward"],
                "xp": paid["xp"], "honor_left": slot["left"],
                "message": "🛡 «%s» Honor Pass bilan yakunlandi. +%d XP · qolgan pass: %d" % (name, paid["xp"], slot["left"])}


async def handle_proof(
    user_id: int,
    text: str | None = None,
    image_bytes: bytes | None = None,
    audio_bytes: bytes | None = None,
    mime_type: str | None = None,
    audio_seconds: int | None = None,
    ai_client: Any = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Layer 3 for a Telegram photo/voice/text. None when no (unexpired) proof is pending for the user."""
    async with _lock():  # one verdict at a time: a photo and a text sent together cannot both be paid
        return await _handle_proof(user_id, text, image_bytes, audio_bytes, mime_type, audio_seconds, ai_client, now)


async def _handle_proof(
    user_id: int, text: str | None, image_bytes: bytes | None, audio_bytes: bytes | None,
    mime_type: str | None, audio_seconds: int | None, ai_client: Any, now: datetime | None,
) -> dict[str, Any] | None:
    pending = await asyncio.to_thread(get_pending_proof, user_id)
    if pending is None:
        return None
    if pending_expired(pending, now):
        await asyncio.to_thread(clear_pending_proof, user_id)
        return None
    task_id, title, goal = pending["task_id"], pending["task_title"] or "vazifa", pending["goal"]
    day = ns.token_day(now)
    if await asyncio.to_thread(approved_today, day, task_id):
        await asyncio.to_thread(clear_pending_proof, user_id, task_id)
        return None
    method = METHOD_PHOTO if image_bytes is not None else METHOD_VOICE if audio_bytes is not None else METHOD_TEXT

    if pending.get("light") and method == METHOD_TEXT:
        problem = light_note_problem(text)
        if problem is None:
            note = re.sub(r"\s+", " ", text or "").strip()
            paid = await approve_task(task_id, title, goal, METHOD_NOTE, "Qisqa izoh: %s" % note[:300], user_id, day=day)
            return {"status": "approved", "task_id": task_id, "method": METHOD_NOTE, "reward": paid["reward"],
                    "xp": paid["xp"], "message": "✅ «%s» qabul qilindi. +%d XP" % (title, paid["xp"])}
        result = await register_rejection(user_id, task_id, title, goal, METHOD_NOTE, problem, day)
        lines = ["📝 " + problem]
        if result["penalty"]:
            lines.append("➖ Takroriy bo'sh javob uchun jazo: -%d token." % result["penalty"])
        return {"status": "rejected", "task_id": task_id, "method": METHOD_NOTE, "rejections": result["rejections"],
                "penalty": result["penalty"], "message": "\n".join(lines)}

    verdict = await strategist.verify_task_proof(
        goal, title, text=text, image_bytes=image_bytes, audio_bytes=audio_bytes,
        mime_type=mime_type, audio_seconds=audio_seconds, ai_client=ai_client,
    )
    if verdict.get("error"):
        return {"status": "error", "task_id": task_id, "message": "⚠️ " + verdict["reason"]}
    if verdict.get("approved") is True:
        paid = await approve_task(task_id, title, goal, method, verdict["reason"], user_id, day=day)
        return {"status": "approved", "task_id": task_id, "method": method, "reward": paid["reward"], "xp": paid["xp"],
                "message": "✅ Dalil qabul qilindi: «%s» bajarildi. +%d token · +%d XP\n%s" % (
                    title, paid["reward"], paid["xp"], verdict["reason"])}
    result = await register_rejection(user_id, task_id, title, goal, method, verdict["reason"], day)
    lines = ["⛔ Dalil rad etildi (%d-marta): %s" % (result["rejections"], verdict["reason"])]
    if result["penalty"]:
        lines.append("➖ Takroriy soxta/yetarsiz dalil uchun jazo: -%d token." % result["penalty"])
    lines.append("📎 Talab: %s. Bekor qilish: /bekor" % strategist.proof_rule_for(goal))
    return {"status": "rejected", "task_id": task_id, "method": method, "rejections": result["rejections"],
            "penalty": result["penalty"], "message": "\n".join(lines)}
