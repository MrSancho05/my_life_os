from __future__ import annotations
import asyncio
import json
import logging
import os
import uuid
from urllib.parse import quote
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
from dotenv import load_dotenv
from google import genai
from google.genai import types

import anti_cheat
import routines
from ai_service import generate_ai_response, parse_json
from notion_service import (
    add_task_to_notion,
    add_token_or_penalty,
    credit_routine_checklist,
    get_strategist_context,
    get_today_tasks,
    update_task_status,
)
from planner import propose_plan, render_plan, save_placed_tasks
from scheduler import create_scheduler
from strategist import (
    format_prayers,
    format_slots,
    get_time_context_and_slots,
    update_schedule_from_user,
)
from webhook_server import start_webhook_server

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
TZ = ZoneInfo("Asia/Tashkent")

PC_CONTEXT = "Kompyuter-Fokus"
PLAN_TTL = timedelta(minutes=45)
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://130.192.48.190:8085")

# /plan proposals waiting for the "create in Notion" button: id -> {"placed": [...], "expires": datetime}
PENDING_PLANS: dict = {}

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

SYSTEM_PROMPT = """
Sen foydalanuvchining shaxsiy AI Strategi (hayot, intizom, o'qish va karyera o'tishi bo'yicha qattiqqo'l, \
lekin qo'llab-quvvatlovchi ustoz) san. Faqat SHAXSIY hayot: intizom, o'qish, arab tili, ibodat, karyera / ML portfolio. \
Ish joyidagi (workplace) ma'lumotlar yoki inventar yozuvlarini hech qachon yuritma — ish vaqti faqat "band" vaqt.
Javobing qisqa, aniq, o'zbek tilida.

HOZIRGI VAQT (Toshkent): __NOW__

STRATEGIK KONTEKST (Notion, jonli):
__STRATEGIST__

VAQT KONTEKSTI (Python hisoblagan; oyna turi, namoz bloklari va aniq bo'sh oynalar):
__TIME__

QOIDALAR:
1. Vaqtni O'ZING hisoblama va ayirma. Faqat `free_slots` va `bus_slots` ichidagi tayyor oynalardan foydalan. \
Namoz+tahorat bloklari (`protected_prayer_blocks`) himoyalangan — hech qachon ularga vazifa qo'yma.
2. Foydalanuvchi xabaridan quyidagi amallarni bajar (kerak bo'lmasa bo'sh ro'yxat):
   - add_task: yangi vazifa; qilib bo'lgan ishni aytsa status="Done"; har 60 daqiqa fokus uchun +20 daqiqa "Mukofot Tokeni" (log_token).
   - complete_task: ro'yxatdagi vazifani yakunlash (page_id ro'yxatdan).
   - log_token: token / jazo yozuvi.
   - update_schedule: foydalanuvchi jadval yoki yo'l vaqtini o'zgartirsa. Masalan "Bugun dars bekor bo'ldi" -> \
op="cancel", block_type="university", scope="today"; "Do'stimnikiga 50 daqiqada yetib keldim" -> op="set_transit", \
minutes=50, day=bugungi kun (fri/sat), scope="permanent"; "Payshanba dars 17:00 da boshlanadi" -> op="set_time", \
block_type="university", day="thu", start="17:00", scope="permanent".
3. `coach_reply` OXIRIDA doim joriy oynaga mos AYNAN BITTA aniq tavsiya bo'lsin:
   - window_type=golden_focus yoki recommended_context="Kompyuter-Fokus" -> P1/P2 maqsadlarga bog'liq yuqori samarali karyera / ML portfolio vazifasi;
   - window_type=commute_bus -> arab tili lug'ati yoki universitet nazariyasi (audio/telefon). HECH QACHON kompyuter vazifasi emas;
   - window_type=prayer_wudu -> avval tahorat va namoz, vazifa berma;
   - work / university / arabic -> hozir band, keyingi bo'sh oynani (`free_slots`) ayt;
   - window_type=walking -> faqat yurish, o'qish vazifasi yo'q;
   - social_rest -> dam olish, vazifa berma; free -> keyingi mos oynadagi vazifa.
   Token balansi yoki priority lock (`lock`) bo'lsa, qisqa eslatib o't.
4. Faqat quyidagi JSON formatda javob ber:
{
  "actions": [
    {"type": "add_task", "task_name": "...", "planned_mins": 45, "actual_mins": 0,
     "context": "Kompyuter-Fokus | Yo'lda-Avtobus | Telefon-Yengil", "status": "To Do | Done", "proof_note": ""},
    {"type": "complete_task", "page_id": "...", "task_name": "...", "actual_mins": 60, "proof_note": "qisqa dalil"},
    {"type": "log_token", "entry_type": "Mukofot Tokeni | Jazo-Cheklov", "reason": "sababi", "minutes": 20},
    {"type": "update_schedule", "op": "cancel | add | set_time | set_transit", "scope": "today | permanent",
     "day": "mon|tue|wed|thu|fri|sat|sun yoki null",
     "block_type": "work | university | arabic | commute_bus | walking | golden_focus | light_study | social_rest",
     "start": "HH:MM", "end": "HH:MM", "label": "", "minutes": 50}
  ],
  "coach_reply": "..."
}
"""


async def build_system_prompt():
    """Fresh Notion context + deterministic time context for every message. Returns (prompt, ctx)."""
    ctx = await get_strategist_context()
    time_ctx, _ = await get_time_context_and_slots(ctx.get("today_tasks"))
    prompt = (
        SYSTEM_PROMPT.replace("__NOW__", time_ctx["now"])
        .replace("__STRATEGIST__", json.dumps(ctx, ensure_ascii=False, default=str))
        .replace("__TIME__", json.dumps(time_ctx, ensure_ascii=False, default=str))
    )
    return prompt, ctx


async def process_with_gemini(
    user_text: str | None = None,
    audio_bytes: bytes | None = None,
    image_bytes: bytes | None = None,
):
    """Everyday interaction: fast model (gemini-3.5-flash-lite). Returns (parsed answer, today's tasks)."""
    prompt, ctx = await build_system_prompt()

    if audio_bytes:
        contents = [
            types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg"),
            "Ushbu ovozli xabarni tinglab, kerakli amallarni JSON ko'rinishida bajar.",
        ]
    elif image_bytes:
        contents = [
            types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
            "Foydalanuvchi bajarilgan ish DALILI sifatida rasm yubordi"
            + (f" (izoh: {user_text})" if user_text else "")
            + ". Rasmni tahlil qilib, kerakli amallarni JSON ko'rinishida bajar.",
        ]
    else:
        contents = [f"Foydalanuvchi xabari: {user_text}"]

    text = await generate_ai_response(
        ai_client, contents, system=prompt, deep_strategy=False, json_mode=True
    )
    return parse_json(text), ctx.get("today_tasks") or None


async def execute_actions(data: dict, tasks: list | None = None) -> list[str]:
    """Run the model's actions. Returns user-facing notes (verification results, schedule changes).

    Every "done" claim (complete_task, or add_task with status Done) goes through the anti-cheat gate:
    the task is marked Done only after telemetry or proof verification, never on the model's word alone.
    """
    if tasks is None:
        tasks = await get_today_tasks()
    by_id = {t["id"]: t for t in tasks}
    actions = data.get("actions", [])
    notes: list[str] = []
    unverified = False
    token_actions: list[dict] = []

    for act in actions:
        atype = act.get("type")
        if atype == "complete_task" and act.get("page_id"):
            outcome = await anti_cheat.request_completion(act["page_id"], ADMIN_ID, task=by_id.get(act["page_id"]))
            unverified = unverified or not outcome["ok"]
            notes.append(outcome["message"])
        elif atype in ("add_task", "create_task"):
            claims_done = act.get("status") == "Done"
            name = act.get("task_name", "Yangi vazifa")
            planned = act.get("planned_mins", 30)
            context = act.get("context", PC_CONTEXT)
            date_iso = datetime.now(TZ).isoformat()
            page = await add_task_to_notion(
                task_name=name,
                planned_mins=planned,
                actual_mins=0 if claims_done else act.get("actual_mins", 0),
                context=context,
                status="To Do",  # a claimed "Done" must be verified first
                proof_note=act.get("proof_note", ""),
                date_iso=date_iso,
            )
            if claims_done and page and page.get("id"):
                task = {"id": page["id"], "name": name, "status": "To Do", "mins": planned,
                        "context": context, "start": date_iso, "goal": None}
                outcome = await anti_cheat.request_completion(page["id"], ADMIN_ID, task=task)
                unverified = unverified or not outcome["ok"]
                notes.append(outcome["message"])
        elif atype in ("log_token", "token_penalty"):
            token_actions.append(act)  # applied last, once every claim in this message has been verified
        elif atype == "update_schedule":
            try:
                summary = await asyncio.to_thread(
                    update_schedule_from_user,
                    act.get("op"),
                    act.get("scope") or "today",
                    act.get("day"),
                    act.get("block_type"),
                    act.get("start"),
                    act.get("end"),
                    act.get("label"),
                    act.get("minutes"),
                )
                notes.append("🗓 Jadval yangilandi: " + summary)
            except ValueError as exc:
                notes.append("⚠️ Jadval o'zgarmadi: " + str(exc))

    for act in token_actions:
        minutes = act.get("minutes", 0)
        entry_type = act.get("entry_type", "Mukofot Tokeni")
        if unverified and entry_type == "Mukofot Tokeni" and minutes:
            continue  # no reward while a claim in this message is still unproven
        await add_token_or_penalty(
            reason=act.get("reason", "Faollik"),
            entry_type=entry_type,
            minutes=minutes,
        )
    return notes


def _with_warnings(reply: str, warnings: list[str]) -> str:
    return "\n\n".join([reply] + warnings) if warnings else reply


async def _answer(result: dict, tasks: list | None) -> str:
    warnings = await execute_actions(result, tasks)
    return _with_warnings(result.get("coach_reply", "Bajarildi!"), warnings)


DASHBOARD_BUTTON_TEXT = "🚀 LIFE OS COMMAND CENTER"
MENU_BUTTON_TEXT = "📊 LifeOS"


def dashboard_url() -> str | None:
    """{PUBLIC_URL}/webapp?secret=..., or None when WEBHOOK_SECRET is not configured."""
    secret = os.getenv("WEBHOOK_SECRET", "")
    if not secret:
        return None
    return "%s/webapp?secret=%s" % (PUBLIC_URL.rstrip("/"), quote(secret, safe=""))


def build_dashboard_keyboard() -> InlineKeyboardMarkup | None:
    """Mini App button. Telegram only accepts web_app buttons over https; over http a plain URL
    button is used instead (it opens in the browser) so Telegram never answers BUTTON_URL_INVALID."""
    url = dashboard_url()
    if url is None:
        return None
    if PUBLIC_URL.lower().startswith("https://"):
        button = InlineKeyboardButton(text=DASHBOARD_BUTTON_TEXT, web_app=WebAppInfo(url=url))
    else:
        button = InlineKeyboardButton(text=DASHBOARD_BUTTON_TEXT, url=url)
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


async def setup_menu_button() -> None:
    """Persistent bottom-left Menu button that opens the Mini App inside Telegram (https only).

    Set for the admin's chat only: the URL carries the webhook secret, so other users must never see it.
    """
    url = dashboard_url()
    if url is None or not PUBLIC_URL.lower().startswith("https://"):
        logging.getLogger(__name__).info("Menu button skipped (needs https PUBLIC_URL and WEBHOOK_SECRET)")
        return
    try:
        await bot.set_chat_menu_button(
            chat_id=ADMIN_ID, menu_button=MenuButtonWebApp(text=MENU_BUTTON_TEXT, web_app=WebAppInfo(url=url))
        )
    except Exception:
        logging.getLogger(__name__).exception("set_chat_menu_button failed")


@dp.message(Command("start", "status"))
async def cmd_status(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    keyboard = build_dashboard_keyboard()
    tasks = await get_today_tasks()
    if not tasks:
        await message.answer(
            "🔗 Notion ulanishi faol! Bugun uchun hali vazifa yo'q. Ovozli yoki matnli xabar yuboring.",
            reply_markup=keyboard,
        )
        return
    lines = ["📋 Bugungi Notion vazifalari:\n"]
    rows = []
    for t in tasks:
        icon = "✅" if t["status"] == "Done" else "⏳"
        lines.append(f"{icon} {t['name']} ({t['mins']} daq)")
        if t["status"] != "Done":
            rows.append([InlineKeyboardButton(text=f"✓ Bajarildi: {t['name'][:40]}", callback_data=f"done:{t['id']}")])
    if keyboard is not None:
        rows.extend(keyboard.inline_keyboard)
    markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    await message.answer("\n".join(lines), reply_markup=markup)


@dp.callback_query(F.data.startswith("done:"))
async def on_done_button(cb: CallbackQuery):
    """"✓ Bajarildi" — never marks Done directly: telemetry gate first, else a proof request."""
    if cb.from_user.id != ADMIN_ID:
        await cb.answer()
        return
    task_id = cb.data.split(":", 1)[1]
    await cb.answer("🛡 Tekshirilmoqda...")
    try:
        outcome = await anti_cheat.request_completion(task_id, ADMIN_ID)
    except Exception:
        logging.getLogger(__name__).exception("verification gate failed for %s", task_id)
        outcome = {"message": "⚠️ Tekshirib bo'lmadi (Notion). Birozdan keyin qayta bosing."}
    if cb.message is not None:
        await cb.message.answer(outcome["message"])


@dp.message(Command("bekor"))
async def cmd_cancel_proof(message: Message):
    """Stop waiting for a proof (the task simply stays open)."""
    if message.from_user.id != ADMIN_ID:
        return
    removed = await asyncio.to_thread(anti_cheat.clear_pending_proof, ADMIN_ID)
    await message.answer(
        "🛑 Dalil kutish bekor qilindi. Vazifa ochiq qoladi." if removed else "Kutilayotgan dalil yo'q."
    )


@dp.message(Command("app"))
async def cmd_app(message: Message):
    """One tap to the Command Center Mini App (served by the webhook server at /webapp)."""
    if message.from_user.id != ADMIN_ID:
        return
    keyboard = build_dashboard_keyboard()
    if keyboard is None:
        await message.answer("⚠️ .env faylida WEBHOOK_SECRET sozlanmagan.")
        return
    await message.answer("⚔️ Life OS Command Center — bir bosishda oching:", reply_markup=keyboard)


@dp.message(Command("schedule"))
async def cmd_schedule(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    tasks = await get_today_tasks(include_future=False)
    time_ctx, _ = await get_time_context_and_slots(tasks)
    timeline = "\n".join(
        f"• {b['start']}–{b['end']} {b['label'] or b['type']}" for b in time_ctx["schedule_today"]
    )
    await message.answer(
        f"🗓 Bugungi jadval ({time_ctx['now']})\nHozir: {time_ctx['window_type']}\n\n{timeline}\n\n"
        f"🕌 {format_prayers(time_ctx)} (manba: {time_ctx['prayer_source']})\n\n"
        f"🟢 Bo'sh oynalar:\n{format_slots(time_ctx)}"
    )


@dp.message(Command("plan"))
async def cmd_plan(message: Message):
    """Deep strategy: a realistic time-blocked plan for the rest of today, created in Notion on one click."""
    if message.from_user.id != ADMIN_ID:
        return
    wait_msg = await message.answer("🧠 Strategik reja tuzilmoqda...")
    try:
        ctx = await get_strategist_context()
        time_ctx, slots = await get_time_context_and_slots(ctx.get("today_tasks"))
        placed, dropped, comment = await propose_plan(
            ai_client, ctx, time_ctx, slots,
            "Bugunning qolgan qismi uchun real, vaqt bloklangan reja tuz (3-5 ta vazifa), P1/P2 maqsadlarga mos.",
        )
    except Exception:
        logging.getLogger(__name__).exception("/plan failed")
        await wait_msg.edit_text("⚠️ Reja tuzib bo'lmadi. Birozdan keyin /plan ni qayta yuboring.")
        return

    text = render_plan(placed, dropped, comment, "🧭 Bugungi qolgan vaqt uchun reja:")
    if not placed:
        await wait_msg.edit_text(text)
        return
    now = datetime.now(TZ)
    for key in [k for k, v in PENDING_PLANS.items() if v["expires"] < now]:
        del PENDING_PLANS[key]
    plan_id = uuid.uuid4().hex[:8]
    PENDING_PLANS[plan_id] = {"placed": placed, "expires": now + PLAN_TTL}
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="✅ Notion'da yaratish", callback_data=f"plan:create:{plan_id}"),
            InlineKeyboardButton(text="🚫 Bekor qilish", callback_data=f"plan:cancel:{plan_id}"),
        ]]
    )
    await wait_msg.edit_text(text, reply_markup=keyboard)


@dp.callback_query(F.data.startswith("plan:"))
async def on_plan_button(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer()
        return
    _, action, plan_id = cb.data.split(":", 2)
    plan = PENDING_PLANS.pop(plan_id, None)  # pop first: a double tap can never create tasks twice
    if plan is None or plan["expires"] < datetime.now(TZ):
        await cb.answer("Reja eskirgan. /plan ni qayta yuboring.", show_alert=True)
        return
    if action == "create":
        count = await save_placed_tasks(plan["placed"])
        suffix = f"\n\n✅ Notion'da {count} ta vazifa yaratildi."
    else:
        suffix = "\n\n🚫 Bekor qilindi."
    if cb.message is not None:
        await cb.message.edit_text((cb.message.text or "") + suffix, reply_markup=None)
    await cb.answer("Tayyor")


@dp.callback_query(F.data.startswith("rt:"))
async def on_routine_toggle(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer()
        return
    message = cb.message
    if message is None or message.reply_markup is None:
        await cb.answer()
        return
    markup, all_done = routines.toggle(message.reply_markup, cb.data)
    text = message.text or ""
    finished = "\n\n🎉 Hammasi bajarildi!"
    if all_done and finished not in text:
        await message.edit_text(text + finished, reply_markup=markup)
    elif not all_done and finished in text:
        await message.edit_text(text.replace(finished, ""), reply_markup=markup)
    else:
        await message.edit_reply_markup(reply_markup=markup)
    note = None
    if all_done:
        # Morning routine / post-Shom Qur'an -> +15 min Ibodat va Intizom (once per routine per day).
        try:
            credit = await credit_routine_checklist(cb.data.split(":")[1])
            if credit is not None and not credit["duplicate"]:
                note = "🕌 Ibodat va Intizom: +15 daq"
        except Exception:
            logging.getLogger(__name__).exception("routine credit failed")
    await cb.answer(note)


async def _proof_reply(wait_msg: Message, outcome: dict) -> None:
    await wait_msg.edit_text(outcome["message"])


@dp.message(F.voice)
async def handle_voice(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    wait_msg = await message.answer("🎙 Ovoz tahlil qilinmoqda...")
    try:
        file = await bot.get_file(message.voice.file_id)
        audio = (await bot.download_file(file.file_path)).read()
        outcome = await anti_cheat.handle_proof(
            ADMIN_ID, audio_bytes=audio, mime_type=message.voice.mime_type or "audio/ogg",
            audio_seconds=message.voice.duration, ai_client=ai_client,
        )
        if outcome is not None:
            await _proof_reply(wait_msg, outcome)
            return
        result, tasks = await process_with_gemini(audio_bytes=audio)
        reply = await _answer(result, tasks)
    except Exception:
        logging.getLogger(__name__).exception("voice handling failed")
        reply = "⚠️ Xabarni qayta ishlab bo'lmadi. Qaytadan yuboring."
    await wait_msg.edit_text(reply)


@dp.message(F.photo)
async def handle_photo(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    wait_msg = await message.answer("📸 Dalil tahlil qilinmoqda...")
    try:
        file = await bot.get_file(message.photo[-1].file_id)
        image = (await bot.download_file(file.file_path)).read()
        outcome = await anti_cheat.handle_proof(
            ADMIN_ID, text=message.caption, image_bytes=image, mime_type="image/jpeg", ai_client=ai_client,
        )
        if outcome is not None:
            await _proof_reply(wait_msg, outcome)
            return
        result, tasks = await process_with_gemini(user_text=message.caption, image_bytes=image)
        reply = await _answer(result, tasks)
    except Exception:
        logging.getLogger(__name__).exception("photo handling failed")
        reply = "⚠️ Rasmni qayta ishlab bo'lmadi. Qaytadan yuboring."
    await wait_msg.edit_text(reply)


@dp.message(F.text)
async def handle_text(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        outcome = await anti_cheat.handle_proof(ADMIN_ID, text=message.text, ai_client=ai_client)
        if outcome is not None:
            reply = outcome["message"]
        else:
            result, tasks = await process_with_gemini(user_text=message.text)
            reply = await _answer(result, tasks)
    except Exception:
        logging.getLogger(__name__).exception("text handling failed")
        reply = "⚠️ Xabarni qayta ishlab bo'lmadi. Qaytadan yuboring."
    await message.answer(reply)


async def main():
    """Telegram polling, APScheduler and the aiohttp webhook server share one event loop."""
    logging.basicConfig(level=logging.INFO)
    scheduler = create_scheduler(bot, ai_client)
    runner = await start_webhook_server(bot)
    await setup_menu_button()
    scheduler.start()
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
