from __future__ import annotations

"""Telegram UI helpers: the persistent 5-button keyboard, its signature, and the calm "single focus" views.

Everything here is import-light (aiogram types only) and free of Telegram I/O except `sync_keyboards`,
so it is unit-testable without a bot token.
"""

import asyncio
import hashlib
import json
import logging
import math
from contextlib import closing
from datetime import datetime
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

import notion_service as ns
from webapp_url import get_active_webapp_url

log = logging.getLogger(__name__)

BTN_TODAY = "📋 Bugun"
BTN_STATUS = "⚡ Holat"
BTN_GOALS = "🎯 Maqsadlar"
BTN_RESET = "😮‍💨 Reset"
BTN_AGENT = "🧠 Agent"
BTN_DASH = "📊 Dashboard"
KEYBOARD_LAYOUT = ((BTN_TODAY, BTN_STATUS, BTN_GOALS), (BTN_RESET, BTN_AGENT, BTN_DASH))
MAIN_BUTTONS = tuple(text for row in KEYBOARD_LAYOUT for text in row)

AGENT_ROLE_BUTTONS = (
    ("strateg", "🧭 Strateg"),
    ("nazoratchi", "🛡 Nazoratchi"),
    ("xulosa", "📈 Xulosa"),
    ("kotib", "✍️ Kotib"),
)
KB_REFRESH_TEXT = "⌨️ Menyu yangilandi — pastdagi tugmalardan foydalaning."


def build_main_reply_keyboard() -> ReplyKeyboardMarkup:
    """The persistent bottom keyboard: a symmetrical 2x3 grid."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=text) for text in row] for row in KEYBOARD_LAYOUT],
        resize_keyboard=True,
        is_persistent=True,
    )


def build_agent_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data="agent:" + role) for role, label in AGENT_ROLE_BUTTONS[:2]],
            [InlineKeyboardButton(text=label, callback_data="agent:" + role) for role, label in AGENT_ROLE_BUTTONS[2:]],
        ]
    )


def compute_kb_sig() -> str:
    """SHA-256 of the keyboard button layout plus the major (base) Mini App URL.

    The signature changes when a button is added/renamed/moved or when the tunnel URL changes — exactly
    the moments when users must be sent a fresh keyboard. The secret and cache-busting version are not
    part of it, so a normal redeploy does not re-send anything.
    """
    payload = json.dumps(
        {"layout": [list(row) for row in KEYBOARD_LAYOUT], "url": get_active_webapp_url()},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- user_state (telemetry.db)

def get_last_kb_sig(user_id: int) -> str | None:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute("SELECT last_kb_sig FROM user_state WHERE user_id = ?", (int(user_id),)).fetchone()
    return row[0] if row else None


def set_last_kb_sig(user_id: int, sig: str) -> None:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO user_state (user_id, last_kb_sig, updated_at) VALUES (?, ?, ?)",
                (int(user_id), sig, datetime.now(ns.TZ).isoformat(timespec="seconds")),
            )


def keyboard_recipients(admin_id: int) -> list[int]:
    """Every user in user_state, plus the admin even when the table is empty."""
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        ids = [int(r[0]) for r in conn.execute("SELECT user_id FROM user_state ORDER BY user_id")]
    if int(admin_id) not in ids:
        ids.insert(0, int(admin_id))
    return ids


async def sync_keyboards(bot: Any, admin_id: int, delay: float = 0.05) -> int:
    """On startup: send ONE silent message carrying the keyboard to each user whose signature changed.

    Returns how many users were sent a keyboard. A blocked/unreachable user is skipped (and retried at the
    next startup, because the new signature is only saved after a successful send).
    """
    sig = await asyncio.to_thread(compute_kb_sig)
    sent = 0
    for user_id in await asyncio.to_thread(keyboard_recipients, admin_id):
        try:
            if await asyncio.to_thread(get_last_kb_sig, user_id) == sig:
                continue
            await bot.send_message(
                user_id, KB_REFRESH_TEXT, reply_markup=build_main_reply_keyboard(), disable_notification=True
            )
            await asyncio.to_thread(set_last_kb_sig, user_id, sig)
            sent += 1
        except Exception as exc:  # blocked the bot, chat not found, network hiccup ...
            log.warning("keyboard refresh for %s skipped: %s", user_id, exc)
        await asyncio.sleep(delay)
    return sent


# --------------------------------------------------------------------------- single-focus selectors

def select_focus_task(tasks: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, int]:
    """(the one task to do now, how many other open tasks wait behind it).

    Open = not Done. A [!] priority task always comes first; then the earliest scheduled start; then
    Notion's order. Done tasks never count.
    """
    open_tasks = [(i, t) for i, t in enumerate(tasks) if t.get("status") != "Done"]
    if not open_tasks:
        return None, 0
    open_tasks.sort(key=lambda it: (not ns.is_priority_task(it[1]), it[1].get("start") or "9999", it[0]))
    return open_tasks[0][1], len(open_tasks) - 1


def pick_goal_focus(
    weekly_goals: list[dict[str, Any]], goal_mins_today: dict[str, int],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """(the top remaining goal with its minutes for today, the other goals still owed time today).

    The weekly target is a rolling 7-day window, so each goal's daily share is ceil(target / 7). Minutes
    left today = daily share - minutes already logged today, capped by what is left of the weekly target.
    The top goal is the first one in the user's priority order (ML, Ibodat, Arab, Universitet, Ingliz).
    """
    owed: list[dict[str, Any]] = []
    by_name = {g.get("goal"): g for g in weekly_goals}
    for goal in ns.GOALS:
        info = by_name.get(goal)
        if not info:
            continue
        target = int(info.get("target") or 0)
        actual = int(info.get("actual") or 0)
        done_today = int((goal_mins_today or {}).get(goal) or 0)
        today_left = min(max(0, math.ceil(target / 7.0) - done_today), max(0, target - actual))
        if today_left > 0:
            owed.append({"goal": goal, "minutes": today_left, "week_actual": actual, "week_target": target,
                         "badge": ns.GOAL_BADGES.get(goal, "")})
    return (owed[0], owed[1:]) if owed else (None, [])


# --------------------------------------------------------------------------- text views

def format_ago(mins: int | None) -> str:
    if mins is None:
        return "ulanmagan"
    if mins < 1:
        return "hozir"
    if mins < 60:
        return "%d daq oldin" % mins
    if mins < 1440:
        return "%d soat oldin" % (mins // 60)
    return "%d kun oldin" % (mins // 1440)


def lock_reason_text(data: dict[str, Any]) -> str:
    reason = data.get("lock_reason")
    if reason == "priority_task_pending":
        return "avval [!] missiya: %s" % (data.get("pending_task") or "?")
    if reason == "zero_balance":
        return "balans tugagan — fokus bilan token yig'ing"
    if data.get("locked") is None:
        return "holat noma'lum"
    return "hammasi tayyor"


def _deadline_lines(deadlines: list[dict[str, Any]] | None) -> list[str]:
    import growth

    return [growth.format_deadline(d) for d in (deadlines or [])[:2]]


def format_today_view(
    tasks: list[dict[str, Any]],
    pending: dict[str, Any] | None = None,
    gear: int = 3,
    deadlines: list[dict[str, Any]] | None = None,
    next_topic: dict[str, Any] | None = None,
    micro: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Text of the 📋 Bugun button and the task its buttons belong to (gear-aware, single focus)."""
    import curriculum
    import growth

    tail = _deadline_lines(deadlines)
    if gear == 1:
        lines = ["🪫 1-vites (5–10 daq) — bugun faqat minimal ro'yxat:"]
        lines += ["⬜ %s" % item for item in growth.SURVIVAL_CHECKLIST]
        lines += ["", "Strek himoyalangan, jarima yo'q. %s" % growth.ZERO_DAYS_REMINDER]
        return "\n".join(lines + ([""] + tail if tail else [])), None
    if not tasks or all(t.get("status") == "Done" for t in tasks):
        head = ("🎉 Bugungi barcha vazifalar bajarildi (%d/%d)." % (len(tasks), len(tasks))) if tasks else \
            "📋 Bugun hali vazifa yo'q."
        lines = [head, curriculum.format_item(next_topic)] if next_topic or not tasks else [head]
        return "\n".join(lines + ([""] + tail if tail else [])), None
    task, waiting = select_focus_task(tasks)
    mark = "[!] " if ns.is_priority_task(task) and "[!]" not in task.get("name", "") else ""
    lines = ["🎯 Hozirgi vazifa:", "%s%s" % (mark, task["name"]), "⏱ Tavsiya: %d daq" % int(task.get("mins") or 0)]
    if pending and ns_same(pending.get("task_id"), task.get("id")):
        if pending.get("light"):
            lines.append("📝 1 qatorlik izoh kutilmoqda — nima qilganingizni yozing (/bekor — bekor qilish).")
        else:
            lines.append("🛡 Dalil kutilmoqda — rasm, ovoz yoki aniq matn yuboring (/bekor — bekor qilish).")
    if micro and micro.get("current"):
        lines.append("🔪 Joriy bo'lak: %s (%d daq) · qolgan bo'laklar: %d" % (
            micro["current"]["text"], micro["current"]["est_mins"], micro["remaining"]))
    if gear == 2:
        lines += ["", "⚙️ 2-vites (40%): faqat shu vazifa +"] + ["• %s" % x for x in growth.GEAR2_EXTRAS]
        if waiting:
            lines.append("Qolgan %d ta vazifa ertaga — jarimasiz." % waiting)
    elif waiting:
        lines.append("")
        lines.append("Navbatda yana %d ta vazifa" % waiting)
    if tail:
        lines += [""] + tail
    return "\n".join(lines), task


def ns_same(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.replace("-", "").lower() == b.replace("-", "").lower()


def format_status(data: dict[str, Any], pending: dict[str, Any] | None = None) -> str:
    today = data.get("today") or {}
    streak = data.get("streak") or {}
    health = data.get("device_health") or {}
    need = today.get("requirement") or {}
    locked = data.get("locked")
    head = "🔒 QULFLANGAN" if locked else ("🔓 OCHIQ" if locked is False else "❔ Noma'lum")
    lines = [
        "%s — %s" % (head, lock_reason_text(data)),
        "💰 Token balansi: %s daq" % (data.get("balance") if data.get("balance") is not None else "?"),
        "",
        "🎯 Fokus: %d daq" % int(today.get("focus_mins") or 0),
        "🚶 Yo'l: %d daq (piyoda %d, avtobus %d)" % (
            int(today.get("commute_walking_mins") or 0) + int(today.get("commute_bus_mins") or 0),
            int(today.get("commute_walking_mins") or 0), int(today.get("commute_bus_mins") or 0)),
        "📵 Chalg'ish: %d daq" % int(today.get("distract_mins") or 0),
    ]
    if need.get("focus"):
        ml = int((today.get("goal_mins") or {}).get(ns.GOAL_ML) or 0)
        extra = " · ML %d/%d" % (ml, need["ml"]) if need.get("ml") else ""
        lines.append("⏳ Bugungi fokus maqsadi: %d/%d daq%s" % (int(today.get("focus_mins") or 0), need["focus"], extra))
    lines += [
        "",
        "🔥 Strek: %d kun (rekord %d) · 🛡 qalqon %d/%d" % (
            int(streak.get("current_streak") or 0), int(streak.get("best_streak") or 0),
            int(streak.get("freeze_shields") or 0), int(streak.get("max_freeze_shields") or 2)),
        "",
        "📡 Qurilmalar:",
        "• Kompyuter: %s" % format_ago(health.get("pc_mins_ago")),
        "• Telefon: %s" % format_ago(health.get("phone_mins_ago")),
        "• Yo'l kuzatuvi: %s" % format_ago(health.get("commute_mins_ago")),
    ]
    if pending:
        lines += ["", "🛡 Dalil kutilmoqda: %s" % (pending.get("task_title") or "vazifa")]
    growth_block = data.get("growth") or {}
    xp = growth_block.get("xp") or {}
    gear = (growth_block.get("gear") or {}).get("label")
    if xp or gear:
        lines += [""]
        if gear:
            lines.append("⚙️ Bugun: %s" % gear)
        if xp:
            lines.append("⭐ Daraja %d · %d XP (sarflash mumkin: %d) · 🛡 Honor Pass %d/%d" % (
                xp.get("level", 1), xp.get("lifetime_xp", 0), xp.get("spendable_xp", 0),
                xp.get("honor_passes_left", 0), xp.get("honor_passes_per_week", 2)))
    freedom = growth_block.get("sunday_freedom") or {}
    if freedom.get("active"):
        lines.append("🌴 Yakshanba erkinligi: hafta %d%% bajarildi — hammasi ochiq." % int(round(freedom.get("ratio", 0) * 100)))
    tail = _deadline_lines(growth_block.get("deadlines"))
    if tail:
        lines += [""] + tail
    return "\n".join(lines)


def format_goal_view(data: dict[str, Any]) -> str:
    top, others = pick_goal_focus(data.get("weekly_goals") or [], (data.get("today") or {}).get("goal_mins") or {})
    if top is None:
        return "🎯 Bugungi maqsad normalari bajarildi ✅"
    lines = [
        "🎯 Hozirgi maqsad: %s" % top["goal"],
        "⏱ Bugun yana %d daq sarflang" % top["minutes"],
        "📱 Ilova: %s" % top["badge"],
        "📊 Hafta: %d/%d daq" % (top["week_actual"], top["week_target"]),
    ]
    if others:
        lines += ["", "Yana %d ta maqsad navbatda" % len(others)]
    topic = (data.get("curriculum_next") or {}).get(top["goal"])
    if topic:
        lines += ["📚 Keyingi mavzu: %s" % topic["title"]]
    return "\n".join(lines)


def build_done_keyboard(task: dict[str, Any] | None, honor_left: int = 0) -> InlineKeyboardMarkup | None:
    """✓ Bajarildi + 🔪 Bo'lakla (+ 🛡 Honor Pass while passes are left this week)."""
    if task is None:
        return None
    rows = [[InlineKeyboardButton(text="✓ Bajarildi", callback_data="done:%s" % task["id"]),
             InlineKeyboardButton(text="🔪 Bo'lakla", callback_data="slice:%s" % task["id"])]]
    if honor_left > 0:
        rows.append([InlineKeyboardButton(text="🛡 Honor Pass (%d)" % honor_left, callback_data="honor:%s" % task["id"])])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_gear_keyboard(current: int) -> list[list[InlineKeyboardButton]]:
    return [[InlineKeyboardButton(text=("● " if g == current else "") + "%d-vites" % g, callback_data="gear:%d" % g)
             for g in (1, 2, 3)]]


def build_status_keyboard(gear: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=build_gear_keyboard(gear) + [
        [InlineKeyboardButton(text="🏆 XP Do'kon", callback_data="xp:shop")]])


def build_goals_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📚 So'z / Quiz", callback_data="vocab:quiz"),
         InlineKeyboardButton(text="⬇️ Quizlet", callback_data="vocab:export")],
        [InlineKeyboardButton(text="🏆 XP Do'kon", callback_data="xp:shop")],
    ])


def format_shop(summary: dict[str, Any], rewards: list[dict[str, Any]]) -> str:
    lines = [
        "🏆 XP Do'kon",
        "⭐ Daraja %d · umrbod XP: %d (keyingi darajaga %d)" % (
            summary["level"], summary["lifetime_xp"], summary["next_level_in"]),
        "💎 Sarflash mumkin: %d XP" % summary["spendable_xp"],
        "🛡 Honor Pass: %d/%d (bu hafta)" % (summary["honor_passes_left"], summary["honor_passes_per_week"]),
        "",
    ]
    if not rewards:
        lines.append("Mukofot yo'q — Kotib orqali qo'shing (masalan: «Kino kechasi 800 XP»).")
    for r in rewards:
        mark = "✅" if summary["spendable_xp"] >= r["xp_cost"] else "🔒"
        lines.append("%s %s — %d XP" % (mark, r["title"], r["xp_cost"]))
    lines += ["", "Umrbod XP hech qachon kamaymaydi: mukofot olish faqat «sarflash mumkin» qismidan."]
    return "\n".join(lines)


def build_shop_keyboard(summary: dict[str, Any], rewards: list[dict[str, Any]]) -> InlineKeyboardMarkup | None:
    rows = [[InlineKeyboardButton(text="🎁 %s (%d)" % (r["title"][:40], r["xp_cost"]), callback_data="xp:redeem:%d" % r["id"])]
            for r in rewards if summary["spendable_xp"] >= r["xp_cost"]]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _micro_xp() -> int:
    import growth

    return int(growth.xp_rules()["micro_step_xp"])


def format_micro_step(state: dict[str, Any], title: str = "") -> str:
    if state.get("all_done"):
        return "🔪 «%s»: barcha bo'laklar tayyor ✅\nEndi vazifani yakunlaysizmi?" % (title or "vazifa")
    step = state.get("current") or {}
    lines = ["🔪 %s" % (title or "Vazifa"),
             "Hozirgi bo'lak (%d/%d): %s" % (state.get("done", 0) + 1, state.get("total", 0), step.get("text", "")),
             "⏱ ~%d daq" % int(step.get("est_mins") or 5)]
    if state.get("remaining"):
        lines.append("Qolgan bo'laklar: %d" % state["remaining"])
    return "\n".join(lines)


def build_micro_keyboard(state: dict[str, Any]) -> InlineKeyboardMarkup | None:
    if state.get("all_done"):
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✓ Bajarildi", callback_data="done:%s" % state["task_id"])]])
    step = state.get("current")
    if not step:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✓ Tayyor (+%d XP)" % int(_micro_xp()), callback_data="ms:%d" % step["id"]),
        InlineKeyboardButton(text="▶ 5 daq", callback_data="timer5")]])
