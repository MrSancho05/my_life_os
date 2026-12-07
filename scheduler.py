from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv
from google import genai
from google.genai import types

from notion_service import (
    add_token_or_penalty,
    create_daily_log,
    deactivate_negative_tokens,
    get_today_tasks,
    get_token_balance,
)

load_dotenv()

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Tashkent")
GEMINI_MODEL = "gemini-3.5-flash-lite"
UNFINISHED_PENALTY_MINS = 15
TELEGRAM_LIMIT = 4000


def _admin_id() -> int:
    return int(os.getenv("ADMIN_ID", "0"))


async def _generate(ai_client: genai.Client, prompt: str) -> str:
    response = await ai_client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.6),
    )
    return (response.text or "").strip()


async def _send(bot: Bot, text: str) -> None:
    await bot.send_message(_admin_id(), text[:TELEGRAM_LIMIT])


async def daily_reset(bot: Bot, ai_client: genai.Client) -> None:
    """06:00 — clear carried-over debt so the day starts at >= 0. Earned (positive) tokens stay intact."""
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


async def daily_briefing(bot: Bot, ai_client: genai.Client) -> None:
    """07:30 — strict mentor briefing from today's tasks and the token balance."""
    tasks = await get_today_tasks(include_future=False)
    balance = await get_token_balance()
    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M (%A)")

    prompt = (
        "Sen foydalanuvchining qattiqqo'l, lekin adolatli Life OS ustozisan. "
        f"Hozir Toshkent vaqti: {now_str}.\n"
        f"Token balansi: {balance} daqiqa (<= 0 bo'lsa chalg'ituvchi ilovalar bloklangan).\n"
        f"Bugungi vazifalar (JSON): {json.dumps(tasks, ensure_ascii=False)}\n\n"
        "O'zbek tilida QISQA (6-8 qator) ertalabki brifing yoz: bugungi asosiy vazifalar tartibi, "
        "token holati haqida qat'iy ogohlantirish va bitta aniq ko'rsatma. "
        "Bahona va uzundan-uzoq kirish yo'q. Markdown ishlatma."
    )
    try:
        text = await _generate(ai_client, prompt)
    except Exception:
        log.exception("Gemini briefing failed, using fallback text")
        text = ""
    if not text:
        lines = [f"- {t['name']} ({t['mins']} daq) [{t['status']}]" for t in tasks] or ["- Vazifa yo'q"]
        text = "Bugungi vazifalar:\n" + "\n".join(lines)

    await _send(bot, f"🌅 Ertalabki brifing\n💰 Token balansi: {balance} daq\n\n{text}")


async def daily_audit(bot: Bot, ai_client: genai.Client) -> None:
    """22:15 — count Done vs unfinished, penalise unfinished, write the daily log, report."""
    tasks = await get_today_tasks(include_future=False)
    date_str = datetime.now(TZ).strftime("%Y-%m-%d")

    done = [t for t in tasks if t["status"] == "Done"]
    unfinished = [t for t in tasks if t["status"] != "Done"]
    focus_mins = int(sum(t["actual_mins"] for t in tasks))
    penalty = UNFINISHED_PENALTY_MINS * len(unfinished)

    if penalty:
        await add_token_or_penalty(
            reason=f"Kunlik audit {date_str}: {len(unfinished)} ta bajarilmagan vazifa",
            entry_type="Jazo-Cheklov",
            minutes=-penalty,
        )
    balance = await get_token_balance()

    verdict_prompt = (
        "Sen qattiqqo'l Life OS ustozisan. Kun yakuni: "
        f"bajarildi {len(done)}, bajarilmadi {len(unfinished)}, fokus {focus_mins} daq, "
        f"jazo -{penalty} daq, token balansi {balance} daq. "
        "O'zbek tilida 1-2 gapli aniq hukm yoz. Markdown ishlatma."
    )
    try:
        verdict = await _generate(ai_client, verdict_prompt)
    except Exception:
        log.exception("Gemini verdict failed, using fallback text")
        verdict = ""
    if not verdict:
        verdict = "Reja bajarildi." if tasks and not unfinished else "Reja bajarilmadi. Ertaga qattiqroq."

    log_error = None
    try:
        await create_daily_log(date_str, len(done), focus_mins, verdict)
    except Exception as exc:
        log.exception("create_daily_log failed")
        log_error = exc

    report = [
        f"🌙 Kunlik audit — {date_str}",
        f"✅ Bajarildi: {len(done)}",
        f"❌ Bajarilmadi: {len(unfinished)}",
        f"⏱ Jami fokus: {focus_mins} daq",
        f"➖ Jazo: -{penalty} daq" if penalty else "➖ Jazo: yo'q",
        f"💰 Token balansi: {balance} daq",
    ]
    if unfinished:
        report.append("\nBajarilmaganlar:")
        report.extend(f"• {t['name']}" for t in unfinished)
    report.append(f"\n{verdict}")
    if log_error is not None:
        report.append("\n⚠️ Notion'ga kunlik log yozilmadi (loglarni tekshiring).")
    await _send(bot, "\n".join(report))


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
    scheduler.add_job(
        _guarded(daily_reset, bot, ai_client, "Kunlik reset"),
        CronTrigger(hour=6, minute=0, timezone=TZ),
        id="daily_reset",
        replace_existing=True,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _guarded(daily_briefing, bot, ai_client, "Ertalabki brifing"),
        CronTrigger(hour=7, minute=30, timezone=TZ),
        id="daily_briefing",
        replace_existing=True,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _guarded(daily_audit, bot, ai_client, "Kunlik audit"),
        CronTrigger(hour=22, minute=15, timezone=TZ),
        id="daily_audit",
        replace_existing=True,
        coalesce=True,
        misfire_grace_time=3600,
    )
    return scheduler
