from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from dotenv import load_dotenv
from google import genai

import anti_cheat
import curriculum
import growth
import routines
from ai_service import generate_ai_response
from notion_service import (
    _dashboard_stats,
    add_token_or_penalty,
    create_daily_log,
    deactivate_negative_tokens,
    evaluate_streak,
    get_strategist_context,
    get_today_tasks,
    get_token_balance,
    token_day,
)
from planner import propose_plan, save_placed_tasks
from strategist import (
    load_anti_cheat_rules,
    run_agent,
    format_placed,
    format_prayers,
    format_slots,
    get_prayer_times,
    get_time_context_and_slots,
    load_schedule,
    quran_start,
)

load_dotenv()

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Tashkent")
TELEGRAM_LIMIT = 4000
MIN_DAILY_TASKS = 2


def _admin_id() -> int:
    return int(os.getenv("ADMIN_ID", "0"))


async def _send(bot: Bot, text: str) -> None:
    await bot.send_message(_admin_id(), text[:TELEGRAM_LIMIT])


async def _deep_text(ai_client: genai.Client, prompt: str) -> str:
    """gemini-3.5-flash with automatic fallback to flash-lite; '' when both fail (callers have a fallback)."""
    try:
        return await generate_ai_response(ai_client, prompt, deep_strategy=True, temperature=0.6)
    except Exception:
        log.exception("deep strategy generation failed")
        return ""


async def daily_reset(bot: Bot, ai_client: genai.Client) -> None:
    """06:00 — every gear back to 3-vites; clear carried-over debt so the day starts at >= 0."""
    try:
        await asyncio.to_thread(growth.reset_gears, token_day())
    except Exception:
        log.exception("gear reset failed (gears still expire with the day)")
    balance = await get_token_balance()
    if balance >= 0:
        log.info("06:00 reset: balance %s, nothing to clear", balance)
        return
    rows, cleared = await deactivate_negative_tokens()
    new_balance = await get_token_balance()
    await _send(
        bot,
        "🔄 Yangi kun reseti (06:00)\n"
        f"Qarz tozalandi: {cleared} daq ({rows} ta jazo yozuvi o'chirildi)\n"
        f"💰 Token balansi: {balance} → {new_balance} daq\n"
        "Yangi kun — yangi imkoniyat. Bugun qarzsiz boshla.",
    )


async def morning_routine(bot: Bot, ai_client: genai.Client) -> None:
    """06:00 — interactive Telegram checklist (routines are never written to Notion)."""
    routine = (await asyncio.to_thread(load_schedule))["routines"]["morning"]
    await routines.send_routine(
        bot, _admin_id(), "m", "🌅 " + routine["title"], routine["steps"],
        intro="%s–%s" % (routine["start"], routine["end"]),
    )


async def quran_reminder(bot: Bot, ai_client: genai.Client) -> None:
    """Shom + 25 min (19:00-ish on Arabic class days) — gentle evening Qur'an reminder."""
    routine = (await asyncio.to_thread(load_schedule))["routines"]["evening_quran"]
    await routines.send_routine(
        bot, _admin_id(), "q", "🕌 " + routine["title"], routine["steps"],
        intro="Shomdan keyin 15–20 daqiqa. Yengil va sokin.",
    )


async def daily_briefing(bot: Bot, ai_client: genai.Client) -> None:
    """07:30 — battle plan. With fewer than 2 tasks today, the deep model drafts 2–3 goal-aligned tasks."""
    ctx = await get_strategist_context()
    tasks = list(ctx["today_tasks"])
    time_ctx, slots = await get_time_context_and_slots(tasks)

    created: list[dict] = []
    topic = await _curriculum_focus()
    topic_text = ("Navbatdagi o'quv mavzusi (curriculum.json): %s — %s." % (topic["goal"], topic["title"])) if topic else ""
    tasks_known = not any(e.startswith("tasks") for e in ctx["errors"])  # never auto-plan on a failed read
    if tasks_known and len(tasks) < MIN_DAILY_TASKS and slots:
        try:
            placed, _dropped, _comment = await propose_plan(
                ai_client, ctx, time_ctx, slots,
                "Bugun uchun 2-3 ta aniq, bajariladigan vazifa tanla: P1/P2 maqsadlarga mos; "
                "stol oynalariga Kompyuter-Fokus, avtobus oynalariga Yo'lda-Avtobus. "
                + (topic_text + " O'qish vazifasi FAQAT shu bitta mavzudan bo'lsin; tasodifiy mavzu o'ylab topma."
                   if topic_text else ""),
            )
            created = placed[:3]
            if created:
                await save_placed_tasks(created)
                tasks += [
                    {"id": "new-%d" % i, "name": p["task_name"], "status": "To Do",
                     "mins": p["planned_mins"], "start": p["start"].isoformat(), "context": p["context"]}
                    for i, p in enumerate(created)
                ]
                time_ctx, slots = await get_time_context_and_slots(tasks)
        except Exception:
            log.exception("auto-planning failed")

    balance = ctx["token_balance"]
    lock = ctx.get("lock") or {}
    prompt = (
        "Sen qattiqqo'l, lekin adolatli shaxsiy hayot strategisan (intizom, o'qish, karyera o'tishi). "
        "Ish joyi haqida hech narsa yozma.\n"
        "Foydalanuvchiga bugungi jang rejasini o'zbek tilida 6-8 qatorda yoz: bugungi asosiy maqsad, "
        "vazifalar tartibi (faqat quyidagi tayyor oynalar bo'yicha, vaqtni o'zing hisoblama), token/lock holati "
        "va bitta aniq ko'rsatma. O'qish uchun faqat berilgan navbatdagi mavzuni tavsiya qil. Markdown ishlatma.\n"
        "Navbatdagi o'quv mavzusi: %s\n"
        "Maqsadlar: %s\nBugungi vazifalar: %s\nSo'nggi kunlar: %s\nToken balansi: %s, lock: %s\n"
        "Bo'sh oynalar: %s\nAvtobus oynalari: %s\nNamoz vaqtlari: %s"
        % (
            topic_text or "yo'q",
            json.dumps(ctx["goals"][:8], ensure_ascii=False, default=str),
            json.dumps([{k: t.get(k) for k in ("name", "status", "mins", "context", "start")} for t in tasks],
                       ensure_ascii=False, default=str),
            json.dumps(ctx["recent_logs"], ensure_ascii=False, default=str),
            balance, json.dumps(lock, ensure_ascii=False),
            json.dumps(time_ctx["free_slots"], ensure_ascii=False),
            json.dumps(time_ctx["bus_slots"], ensure_ascii=False),
            format_prayers(time_ctx),
        )
    )
    text = await _deep_text(ai_client, prompt)
    if not text:
        text = "Bugungi vazifalar:\n" + (
            "\n".join("- %s (%s daq) [%s]" % (t["name"], t.get("mins", 0), t["status"]) for t in tasks) or "- Vazifa yo'q"
        )

    lock_line = ""
    if lock.get("locked"):
        reason = "muhim vazifa: %s" % lock.get("pending_task") if lock.get("lock_reason") == "priority_task_pending" else "balans 0"
        lock_line = "\n🔒 Chalg'ituvchi ilovalar bloklangan (%s)" % reason
    parts = [
        "⚔️ Kunlik jang rejasi — %s" % datetime.now(TZ).strftime("%Y-%m-%d"),
        "💰 Token balansi: %s daq%s" % (balance, lock_line),
        "🕌 %s" % format_prayers(time_ctx),
    ]
    deadlines = await asyncio.to_thread(growth.nearest_deadlines, 2)
    parts += [growth.format_deadline(d) for d in deadlines]
    if topic:
        parts.append(curriculum.format_item(topic))
    parts += ["", text]
    if created:
        parts += ["", "🆕 Avto-rejalashtirilgan vazifalar:", format_placed(created)]
    parts += ["", "🟢 Bugungi bo'sh oynalar:", format_slots(time_ctx)]
    await _send(bot, "\n".join(parts))


def unfinished_penalty(unfinished: int, gear: int, rules: dict | None = None) -> int:
    """Token minutes for unfinished tasks: rules.json `unfinished_penalty` per task (default 0); never in gear 1/2."""
    if gear < 3:
        return 0
    rules = rules if rules is not None else load_anti_cheat_rules()
    return abs(int(rules.get("unfinished_penalty") or 0)) * int(unfinished)


async def _curriculum_focus() -> dict | None:
    """The single next pending curriculum item for the goal that needs time most today."""
    try:
        from lifeos_ui import pick_goal_focus

        stats = await asyncio.to_thread(_dashboard_stats, token_day())
        top, _ = pick_goal_focus(stats.get("weekly_goals") or [], stats["today"].get("goal_mins") or {})
        item = await asyncio.to_thread(curriculum.next_item, top["goal"]) if top else None
        return item or await asyncio.to_thread(curriculum.next_item)
    except Exception:
        log.exception("curriculum lookup failed")
        return None


def _streak_lines(streak: dict | None) -> list[str]:
    if streak is None:
        return ["🔥 Strek: hisoblab bo'lmadi (loglarni tekshiring)"]
    head = "🔥 Strek: %d kun (eng yaxshi: %d) · 🛡 %d" % (
        streak["current_streak"], streak["best_streak"], streak["freeze_shields"]
    )
    if streak.get("protected"):
        lines = [head, "🪫 1-vites kuni: minimal ro'yxat bajarildi — strek himoyalandi."]
    elif streak["qualified"]:
        lines = [head, "✅ Bugun strek shartlari bajarildi."]
        if streak["shield_earned"]:
            lines.append("🛡 +1 muzlatish qalqoni qo'lga kiritildi!")
    elif streak["used_freeze"]:
        lines = [head, "🧊 Shartlar bajarilmadi — 1 ta qalqon sarflandi, strek saqlandi."]
    else:
        lines = [head, "💔 Shartlar bajarilmadi — strek 0 ga tushdi."]
    if streak["reasons"]:
        lines.append("Sabab: " + "; ".join(streak["reasons"]))
    return lines


async def daily_audit(bot: Bot, ai_client: genai.Client) -> None:
    """22:15 — tasks, token penalty, streak + freeze shields, commute, Daily Log, evening report."""
    tasks = await get_today_tasks(include_future=False)
    now = datetime.now(TZ)
    date_str = now.strftime("%Y-%m-%d")

    done = [t for t in tasks if t["status"] == "Done"]
    unfinished = [t for t in tasks if t["status"] != "Done"]
    task_mins = int(sum(t["actual_mins"] for t in tasks))
    day = token_day(now)
    gear = await asyncio.to_thread(growth.get_gear, _admin_id(), day)
    survived = await asyncio.to_thread(growth.survival_done, day)
    penalty = unfinished_penalty(len(unfinished), gear)

    if penalty:
        await add_token_or_penalty(
            reason=f"Kunlik audit {date_str}: {len(unfinished)} ta bajarilmagan vazifa",
            entry_type="Jazo-Cheklov",
            minutes=-penalty,
        )
    balance = await get_token_balance()

    streak = None
    try:
        streak = await evaluate_streak(day, tasks, gear=gear, survival_done=survived)
    except Exception:
        log.exception("streak evaluation failed")
    metrics = streak["metrics"] if streak else {}
    focus_mins = metrics.get("focus_mins", task_mins)
    distract_mins = metrics.get("distract_mins", 0)
    walking = metrics.get("commute_walking_mins", 0)
    bus = metrics.get("commute_bus_mins", 0)

    streak_word = "davom etmoqda" if streak and streak["current_streak"] else "yo'q"
    try:
        rejected = await asyncio.to_thread(anti_cheat.rejected_today, token_day(now))
    except Exception:
        log.exception("reading verification_log failed")
        rejected = 0
    # Xulosa agent: 1 win, 1 bottleneck, 1 fix for tomorrow + today's anti-cheat rejections.
    xulosa = await run_agent(
        "xulosa",
        "Kun yakuni — qisqa xulosa yoz.",
        ai_client=ai_client,
        context={
            "date": date_str,
            "done_tasks": len(done), "unfinished_tasks": len(unfinished),
            "verified_focus_mins": focus_mins, "distraction_mins": distract_mins,
            "commute_mins": walking + bus, "penalty_mins": penalty,
            "token_balance": balance, "streak": streak_word,
            "unfinished_names": [t["name"] for t in unfinished][:5],
            "rejected_proofs": rejected,
        },
    )
    verdict = xulosa["reply"]
    if not verdict:
        verdict = "Reja bajarildi." if tasks and not unfinished else "Reja bajarilmadi. Ertaga qattiqroq."

    log_error = None
    try:
        await create_daily_log(
            date_str, len(done), focus_mins, verdict,
            distract_mins=distract_mins,
            commute_mins=walking + bus,
            tasks_planned=len(tasks),
            streak_qualified=streak["qualified"] if streak else None,
            current_streak=streak["current_streak"] if streak else None,
        )
    except Exception as exc:
        log.exception("create_daily_log failed")
        log_error = exc

    night = (await asyncio.to_thread(load_schedule))["routines"]["night"]
    shower_today = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[now.weekday()] in night.get("shower_days", [])

    report = [
        f"🌙 Kunlik audit — {date_str}",
        f"✅ Vazifalar: {len(done)}/{len(tasks)} bajarildi",
        f"⏱ Fokus (telemetriya): {focus_mins} daq · vazifalar bo'yicha: {task_mins} daq",
        f"📵 Chalg'ish: {distract_mins} daq",
        f"🚶 Yo'l: {walking + bus} daq (piyoda {walking}, avtobus {bus})",
        f"➖ Jazo: -{penalty} daq" if penalty else "➖ Jazo: yo'q",
        f"💰 Token balansi: {balance} daq",
        f"🛡 Nazoratchi: bugun {rejected} ta dalil rad etildi" if rejected else "🛡 Nazoratchi: rad etilgan dalil yo'q",
    ]
    try:
        xp = await asyncio.to_thread(growth.xp_summary, day)
        report.append(f"⭐ Bugun +{xp['today_xp']} XP · daraja {xp['level']} · jami {xp['lifetime_xp']} XP")
    except Exception:
        log.exception("xp summary failed")
    if gear < 3:
        report.append(f"⚙️ {growth.GEAR_LABELS[gear]}: bajarilmagan vazifalar jarimasiz ertaga o'tadi.")
    report.append("")
    report.extend(_streak_lines(streak))
    if unfinished:
        report.append("\nBajarilmaganlar:")
        report.extend(f"• {t['name']}" for t in unfinished)
    report.append(f"\n{verdict}")
    report.append("\n🎒 Ertangi sumka va kiyimni tayyorlang (5 daqiqa).")
    if shower_today:
        report.append("🚿 Bugun dush qabul qilish kuni.")
    if log_error is not None:
        report.append("\n⚠️ Notion'ga kunlik log yozilmadi (loglarni tekshiring).")
    await _send(bot, "\n".join(report))

    steps = list(night["steps"]) + ([night["shower_step"]] if shower_today and night.get("shower_step") else [])
    await routines.send_routine(bot, _admin_id(), "n", "🌙 " + night["title"], steps)


async def plan_dynamic_jobs(scheduler: AsyncIOScheduler, bot: Bot, ai_client: genai.Client) -> None:
    """Schedule today's Qur'an reminder from today's Shom time (runs at boot and 00:30)."""
    now = datetime.now(TZ)
    schedule = await asyncio.to_thread(load_schedule)
    prayers = await get_prayer_times(now.date())
    when = quran_start(schedule, now.date(), prayers["times"])
    if when <= now:
        return
    scheduler.add_job(
        _guarded(quran_reminder, bot, ai_client, "Qur'on eslatmasi"),
        DateTrigger(run_date=when, timezone=TZ),
        id="quran_today",
        replace_existing=True,
        misfire_grace_time=900,
    )
    log.info("Qur'an reminder scheduled for %s (prayer times: %s)", when.strftime("%H:%M"), prayers["source"])


def _guarded(coro_fn, bot: Bot, ai_client: genai.Client, label: str):
    async def runner() -> None:
        try:
            await coro_fn(bot, ai_client)
        except Exception:
            log.exception("%s job failed", label)
            try:
                await _send(bot, f"⚠️ {label} bajarilmadi. Loglarni tekshiring.")
            except Exception:
                log.exception("could not report %s failure", label)

    return runner


def create_scheduler(bot: Bot, ai_client: genai.Client) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=TZ)

    def cron(job, label: str, job_id: str, hour: int, minute: int) -> None:
        scheduler.add_job(
            _guarded(job, bot, ai_client, label),
            CronTrigger(hour=hour, minute=minute, timezone=TZ),
            id=job_id,
            replace_existing=True,
            coalesce=True,
            misfire_grace_time=3600,
        )

    cron(daily_reset, "Kunlik reset", "daily_reset", 6, 0)
    cron(morning_routine, "Ertalabki rutina", "morning_routine", 6, 0)
    cron(daily_briefing, "Ertalabki jang rejasi", "daily_briefing", 7, 30)
    cron(daily_audit, "Kunlik audit", "daily_audit", 22, 15)

    async def plan_dynamic() -> None:
        try:
            await plan_dynamic_jobs(scheduler, bot, ai_client)
        except Exception:
            log.exception("could not plan today's dynamic jobs")

    scheduler.add_job(plan_dynamic, CronTrigger(hour=0, minute=30, timezone=TZ), id="plan_dynamic",
                      replace_existing=True, coalesce=True, misfire_grace_time=3600)
    scheduler.add_job(plan_dynamic, id="plan_dynamic_boot")  # once, right after start
    return scheduler
