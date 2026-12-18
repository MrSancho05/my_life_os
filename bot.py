from __future__ import annotations
import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    PollAnswer,
    WebAppInfo,
)
from dotenv import load_dotenv
from google import genai
from google.genai import types

import anti_cheat
import curriculum
import growth
import lifeos_ui
import resets
import routines
import vocab
from ai_service import generate_ai_response, parse_json
from lifeos_ui import (
    BTN_AGENT,
    BTN_DASH,
    BTN_GOALS,
    BTN_RESET,
    BTN_STATUS,
    BTN_TODAY,
    build_agent_keyboard,
    build_done_keyboard,
    build_goals_keyboard,
    build_main_reply_keyboard,
    build_micro_keyboard,
    build_shop_keyboard,
    build_status_keyboard,
    compute_kb_sig,
    format_micro_step,
    format_shop,
    format_goal_view,
    format_status,
    format_today_view,
)
from notion_service import (
    _dashboard_stats,
    add_task_to_notion,
    add_token_or_penalty,
    credit_routine_checklist,
    get_dashboard_data,
    get_strategist_context,
    get_today_tasks,
    token_day,
    update_task_status,
)
from planner import propose_plan, render_plan, save_placed_tasks
from scheduler import create_scheduler
from strategist import (
    AGENT_ROLES,
    extract_vocab_pairs,
    format_prayers,
    format_slots,
    get_current_time_context,
    get_time_context_and_slots,
    run_agent,
    update_schedule_from_user,
)
from webapp_url import build_webapp_url, get_active_webapp_url
from webhook_server import start_webhook_server

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
TZ = ZoneInfo("Asia/Tashkent")

PC_CONTEXT = "Kompyuter-Fokus"
PLAN_TTL = timedelta(minutes=45)
KOTIB_TTL = timedelta(minutes=10)

# /plan proposals waiting for the "create in Notion" button: id -> {"placed": [...], "expires": datetime}
PENDING_PLANS: dict = {}
# While set (and in the future), plain text messages go to the Kotib agent (fast task/schedule logger).
_kotib_until: datetime | None = None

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
   - add_vocab: foydalanuvchi yangi arabcha/inglizcha so'zlarni yuborsa (matn, ovoz yoki daftar rasmi) — har bir \
so'z jufti (front = o'rganilayotgan so'z, back = o'zbekcha ma'nosi). Faqat aniq ko'ringan juftlar, o'ylab topma.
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
    {"type": "add_vocab", "lang": "ar | en", "pairs": [{"front": "كتاب", "back": "kitob", "example": ""}]},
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
        elif atype in GROWTH_ACTIONS:
            notes.append(await asyncio.to_thread(apply_growth_action, act))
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


GROWTH_ACTIONS = ("add_reward", "edit_reward", "add_curriculum_item", "mark_curriculum_done", "add_vocab")


def apply_growth_action(act: dict) -> str:
    """Rewards, curriculum and vocabulary actions from the Kotib / chat model. Returns a user-facing note."""
    atype = act.get("type")
    try:
        if atype == "add_reward":
            reward = growth.add_reward(act.get("title"), act.get("xp_cost"))
            return "🏆 Yangi mukofot: %s — %d XP" % (reward["title"], reward["xp_cost"])
        if atype == "edit_reward":
            reward = growth.get_reward(act["reward_id"]) if act.get("reward_id") else growth.find_reward(act.get("match") or act.get("title"))
            if reward is None:
                return "⚠️ Mukofot topilmadi."
            new_title = act.get("title") if act.get("reward_id") else act.get("new_title")
            updated = growth.update_reward(reward["id"], new_title, act.get("xp_cost"), act.get("active"))
            return "🏆 Mukofot yangilandi: %s — %d XP%s" % (
                updated["title"], updated["xp_cost"], "" if updated["active"] else " (o'chirilgan)")
        if atype == "add_curriculum_item":
            item = curriculum.add_item(act.get("goal"), act.get("title"), act.get("source") or "",
                                       act.get("note") or "", act.get("week"), act.get("exam_date"))
            if item.get("duplicate"):
                return "📚 Bu mavzu navbatda bor: %s" % item["title"]
            return "📚 Navbatga qo'shildi (%s): %s" % (item["goal"], item["title"])
        if atype == "mark_curriculum_done":
            item = curriculum.mark_done(act.get("item_id"), act.get("title"), act.get("goal"))
            return "✅ Mavzu yakunlandi: %s" % item["title"] if item else "⚠️ Bunday mavzu navbatda topilmadi."
        if atype == "add_vocab":
            result = vocab.add_cards(act.get("pairs") or [], act.get("lang") or "ar")
            return vocab_note(result)
    except (ValueError, KeyError, TypeError) as exc:
        return "⚠️ Bajarilmadi: %s" % exc
    return ""


def vocab_note(result: dict) -> str:
    if not result["added"] and not result["skipped"]:
        return "📚 So'z juftlari topilmadi. Har qatorda «so'z - ma'nosi» ko'rinishida yuboring."
    note = "📚 %d ta yangi so'z SRS'ga qo'shildi." % result["added"]
    if result["skipped"]:
        note += " (%d ta takroriy/bo'sh o'tkazildi)" % result["skipped"]
    return note + " Takrorlash: /quiz"


def _with_warnings(reply: str, warnings: list[str]) -> str:
    return "\n\n".join([reply] + warnings) if warnings else reply


async def _answer(result: dict, tasks: list | None) -> str:
    warnings = await execute_actions(result, tasks)
    return _with_warnings(result.get("coach_reply", "Bajarildi!"), warnings)


DASHBOARD_BUTTON_TEXT = "🚀 LIFE OS COMMAND CENTER"
MENU_BUTTON_TEXT = "📊 LifeOS"


def build_dashboard_keyboard() -> InlineKeyboardMarkup | None:
    """Mini App button built from build_webapp_url() (fresh tunnel URL, cache-busting ?v=, secret).

    Telegram only accepts web_app buttons over https; over http a plain URL button is used instead
    (it opens in the browser) so Telegram never answers BUTTON_URL_INVALID. None without WEBHOOK_SECRET.
    """
    if not os.getenv("WEBHOOK_SECRET"):
        return None
    url = build_webapp_url()
    if url.lower().startswith("https://"):
        button = InlineKeyboardButton(text=DASHBOARD_BUTTON_TEXT, web_app=WebAppInfo(url=url))
    else:
        button = InlineKeyboardButton(text=DASHBOARD_BUTTON_TEXT, url=url)
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


async def setup_menu_button() -> None:
    """Persistent bottom-left Menu button that opens the Mini App inside Telegram (https only).

    Set for the admin's chat only: the URL carries the webhook secret, so other users must never see it.
    """
    if not os.getenv("WEBHOOK_SECRET") or not get_active_webapp_url().lower().startswith("https://"):
        logging.getLogger(__name__).info("Menu button skipped (needs an https URL and WEBHOOK_SECRET)")
        return
    try:
        await bot.set_chat_menu_button(
            chat_id=ADMIN_ID,
            menu_button=MenuButtonWebApp(text=MENU_BUTTON_TEXT, web_app=WebAppInfo(url=build_webapp_url())),
        )
    except Exception:
        logging.getLogger(__name__).exception("set_chat_menu_button failed")


async def send_main_keyboard(chat_id: int) -> None:
    """Send the persistent 2x3 keyboard (silently) and remember which layout this user now has."""
    await bot.send_message(
        chat_id, lifeos_ui.KB_REFRESH_TEXT, reply_markup=build_main_reply_keyboard(), disable_notification=True
    )
    await asyncio.to_thread(lifeos_ui.set_last_kb_sig, chat_id, compute_kb_sig())


async def on_startup() -> None:
    """Menu button for the current URL, then ONE silent keyboard message per user whose layout/URL changed."""
    await setup_menu_button()
    try:
        sent = await lifeos_ui.sync_keyboards(bot, ADMIN_ID)
        logging.getLogger(__name__).info("keyboard sync: %d user(s) updated", sent)
    except Exception:
        logging.getLogger(__name__).exception("keyboard sync failed")


@dp.message(Command("start", "status"))
async def cmd_status(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    if (message.text or "").startswith("/start"):
        await send_main_keyboard(message.chat.id)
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


@dp.message(Command("kb"))
async def cmd_keyboard(message: Message):
    """Force-send the persistent keyboard (e.g. after Telegram dropped it)."""
    if message.from_user.id != ADMIN_ID:
        return
    await send_main_keyboard(message.chat.id)


# --------------------------------------------------------------------------- the 5 persistent buttons
# Registered before the generic text handler, so a button press is never mistaken for a proof or a chat.

def _end_kotib_mode() -> None:
    global _kotib_until
    _kotib_until = None


async def _menu_failed(message: Message, what: str) -> None:
    logging.getLogger(__name__).exception("%s failed", what)
    await message.answer("⚠️ Hozir Notion bilan bog'lanib bo'lmadi. Birozdan keyin qayta urining.")


@dp.message(F.text == BTN_TODAY)
async def on_btn_today(message: Message):
    """Single focus: the one task to do now (a [!] first), the rest hidden behind a count."""
    if message.from_user.id != ADMIN_ID:
        return
    _end_kotib_mode()
    day = token_day()
    gear = await asyncio.to_thread(growth.get_gear, ADMIN_ID, day)
    deadlines = await asyncio.to_thread(growth.nearest_deadlines, 2)
    if gear == 1:
        text, _ = format_today_view([], gear=1, deadlines=deadlines)
        await message.answer(text)
        await send_survival_checklist(message.chat.id)
        return
    try:
        tasks = await get_today_tasks(include_future=False)
        pending = await asyncio.to_thread(anti_cheat.get_pending_proof, ADMIN_ID)
    except Exception:
        await _menu_failed(message, "today view")
        return
    task, _waiting = lifeos_ui.select_focus_task(tasks)
    micro = await asyncio.to_thread(growth.step_state, task["id"]) if task else None
    next_topic = await asyncio.to_thread(curriculum.next_item)
    text, task = format_today_view(tasks, pending, gear, deadlines, next_topic, micro)
    honor_left = await asyncio.to_thread(growth.honor_passes_left)
    await message.answer(text, reply_markup=build_done_keyboard(task, honor_left))


async def send_survival_checklist(chat_id: int) -> None:
    await routines.send_routine(bot, chat_id, "g", "🪫 1-vites — minimal ro'yxat", list(growth.SURVIVAL_CHECKLIST),
                                intro="5–10 daqiqa. Hammasi belgilansa: +%d XP va strek himoyasi."
                                % int(growth.xp_rules()["gear1_survival_xp"]))


async def growth_block(tasks: list | None = None) -> dict:
    return await asyncio.to_thread(growth.dashboard_block, ADMIN_ID, tasks or [])


@dp.message(F.text == BTN_STATUS)
async def on_btn_status(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    _end_kotib_mode()
    try:
        data = await get_dashboard_data()
        pending = await asyncio.to_thread(anti_cheat.get_pending_proof, ADMIN_ID)
    except Exception:
        await _menu_failed(message, "status view")
        return
    try:
        data["growth"] = await growth_block()
    except Exception:
        logging.getLogger(__name__).exception("growth block failed")
    gear = (data.get("growth") or {}).get("gear", {}).get("gear", 3)
    await message.answer(format_status(data, pending), reply_markup=build_status_keyboard(gear))


@dp.message(F.text == BTN_GOALS)
async def on_btn_goals(message: Message):
    """Single focus: the top remaining goal with the exact minutes to spend today (SQLite only, no Notion)."""
    if message.from_user.id != ADMIN_ID:
        return
    _end_kotib_mode()
    try:
        stats = await asyncio.to_thread(_dashboard_stats, token_day())
        stats["curriculum_next"] = await asyncio.to_thread(curriculum.next_per_goal)
        deck = await asyncio.to_thread(vocab.deck_stats)
    except Exception:
        await _menu_failed(message, "goals view")
        return
    text = format_goal_view(stats) + "\n\n📚 Lug'at: %d ta so'z · bugun takrorlash: %d" % (deck["total"], deck["due"])
    await message.answer(text, reply_markup=build_goals_keyboard())


@dp.message(F.text == BTN_RESET)
async def on_btn_reset(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    _end_kotib_mode()
    await message.answer(resets.reset_menu_text(), reply_markup=resets.build_reset_keyboard())


@dp.message(F.text == BTN_AGENT)
async def on_btn_agent(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    _end_kotib_mode()
    await message.answer(
        "🧠 Qaysi rol bilan ishlaymiz?\n"
        "🧭 Strateg — vaqtni rejalash\n🛡 Nazoratchi — qat'iy hisob\n"
        "📈 Xulosa — kun yakuni\n✍️ Kotib — vazifa/jadval yozuvchi",
        reply_markup=build_agent_keyboard(),
    )


@dp.message(F.text == BTN_DASH)
async def on_btn_dashboard(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    _end_kotib_mode()
    keyboard = build_dashboard_keyboard()
    if keyboard is None:
        await message.answer("⚠️ .env faylida WEBHOOK_SECRET sozlanmagan.")
        return
    await message.answer("📊 Dashboard — bir bosishda oching:", reply_markup=keyboard)


@dp.callback_query(F.data.startswith("agent:"))
async def on_agent_button(cb: CallbackQuery):
    global _kotib_until
    if cb.from_user.id != ADMIN_ID:
        await cb.answer()
        return
    role = cb.data.split(":", 1)[1]
    if role not in AGENT_ROLES or cb.message is None:
        await cb.answer()
        return
    if role == "kotib":
        _kotib_until = datetime.now(TZ) + KOTIB_TTL
        await cb.answer("✍️ Kotib")
        await cb.message.answer(
            "✍️ Kotib tayyor. Vazifa yoki jadval o'zgarishini yozing (masalan: «ertaga 10:00 da Kaggle, 45 daq»). "
            "Chiqish: pastdagi tugmalardan birini bosing."
        )
        return
    await cb.answer("⏳")
    wait = await cb.message.answer("⏳ Agent o'ylamoqda...")
    result = await run_agent(role, ai_client=ai_client)
    text = result["reply"] or "⚠️ Agent hozir javob bermadi. Birozdan keyin qayta urining."
    await wait.edit_text(text[:4000])


async def run_kotib(text: str) -> str:
    """Kotib: the model extracts actions; they run through the same anti-cheat-gated executor as chat."""
    global _kotib_until
    result = await run_agent("kotib", text, ai_client=ai_client)
    if result.get("error"):
        return "⚠️ Kotib hozir javob bermadi. Qayta yuboring."
    _kotib_until = datetime.now(TZ) + KOTIB_TTL  # sliding window: keep logging
    tasks = await get_today_tasks()
    notes = await execute_actions({"actions": result["actions"]}, tasks)
    return _with_warnings(result["reply"] or "Yozildi.", notes)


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


# --------------------------------------------------------------------------- slicer, Honor Pass, gears, XP shop

async def _today_task(task_id: str) -> dict | None:
    tasks = await get_today_tasks()
    return next((t for t in tasks if lifeos_ui.ns_same(t.get("id"), task_id)), None)


@dp.callback_query(F.data.startswith("slice:"))
async def on_slice_button(cb: CallbackQuery):
    """🔪 Bo'lakla — 3-5 tiny steps, shown strictly one at a time."""
    if cb.from_user.id != ADMIN_ID or cb.message is None:
        await cb.answer()
        return
    await cb.answer("🔪")
    try:
        task = await _today_task(cb.data.split(":", 1)[1])
        if task is None:
            await cb.message.answer("Vazifa bugungi ro'yxatda topilmadi.")
            return
        state = await growth.ensure_steps(task, anti_cheat.infer_task_goal(task), ai_client=ai_client)
    except Exception:
        logging.getLogger(__name__).exception("slicing failed")
        await cb.message.answer("⚠️ Bo'laklab bo'lmadi. Birozdan keyin qayta bosing.")
        return
    await cb.message.answer(format_micro_step(state, task.get("name") or ""), reply_markup=build_micro_keyboard(state))


@dp.callback_query(F.data.startswith("ms:"))
async def on_micro_step_done(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID or cb.message is None:
        await cb.answer()
        return
    try:
        state = await asyncio.to_thread(growth.complete_step, int(cb.data.split(":", 1)[1]))
    except ValueError:
        state = None
    if state is None:
        await cb.answer("Bo'lak topilmadi")
        return
    await cb.answer("+%d XP" % state["xp"] if state["xp"] else "✓")
    await cb.message.edit_text(format_micro_step(state, state.get("task_title") or ""),
                               reply_markup=build_micro_keyboard(state))


_timers: set = set()


async def _five_minute_ping(chat_id: int) -> None:
    await asyncio.sleep(300)
    await bot.send_message(chat_id, "⏰ 5 daqiqa tugadi! Davom etasizmi? Keyingi bo'lak — bir qadam.")


@dp.callback_query(F.data == "timer5")
async def on_timer5(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer()
        return
    task = asyncio.create_task(_five_minute_ping(cb.from_user.id))
    _timers.add(task)
    task.add_done_callback(_timers.discard)
    await cb.answer("▶ 5:00 boshlandi — 5 daqiqadan keyin eslataman.", show_alert=False)


@dp.callback_query(F.data.startswith("honor:"))
async def on_honor_button(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer()
        return
    await cb.answer("🛡")
    try:
        outcome = await anti_cheat.use_honor_pass(cb.data.split(":", 1)[1], ADMIN_ID)
    except Exception:
        logging.getLogger(__name__).exception("honor pass failed")
        outcome = {"message": "⚠️ Honor Pass ishlamadi (Notion). Pass sarflanmadi, birozdan keyin qayta bosing."}
    if cb.message is not None:
        await cb.message.answer(outcome["message"])


@dp.callback_query(F.data.startswith("gear:"))
async def on_gear_button(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer()
        return
    try:
        gear = await asyncio.to_thread(growth.set_gear, ADMIN_ID, cb.data.split(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    await cb.answer(growth.GEAR_LABELS[gear])
    if cb.message is None:
        return
    await cb.message.answer(gear_switch_text(gear))
    if gear == 1:
        await send_survival_checklist(cb.message.chat.id)


def gear_switch_text(gear: int) -> str:
    if gear == 1:
        return "🪫 1-vites yoqildi: bugun faqat 5–10 daqiqalik minimal ro'yxat. Jarima yo'q. " + growth.ZERO_DAYS_REMINDER
    if gear == 2:
        return ("⚙️ 2-vites (40%): faqat 1 ta asosiy vazifa + 10 daq yo'l quiz + 5 vaqt namoz. "
                "Qolgan vazifalar jarimasiz ertaga qoladi.")
    return "🚀 3-vites (100%): odatiy kun — bitta fokus, keyin keyingisi."


async def send_shop(chat_id: int) -> None:
    summary = await asyncio.to_thread(growth.xp_summary)
    rewards = await asyncio.to_thread(growth.list_rewards)
    await bot.send_message(chat_id, format_shop(summary, rewards), reply_markup=build_shop_keyboard(summary, rewards))


@dp.callback_query(F.data.startswith("xp:"))
async def on_xp_button(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID or cb.message is None:
        await cb.answer()
        return
    parts = cb.data.split(":")
    if parts[1] == "shop":
        await cb.answer("🏆")
        await send_shop(cb.message.chat.id)
        return
    if parts[1] == "redeem" and len(parts) == 3 and parts[2].isdigit():
        result = await asyncio.to_thread(growth.redeem_reward, int(parts[2]))
        await cb.answer("🎁" if result["ok"] else "🔒")
        await cb.message.answer(result["message"])
        return
    await cb.answer()


# --------------------------------------------------------------------------- 😮‍💨 Reset

@dp.callback_query(F.data.startswith("reset:"))
async def on_reset_button(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID or cb.message is None:
        await cb.answer()
        return
    key = cb.data.split(":", 1)[1]
    await cb.answer()
    if key == "tip":
        await cb.message.answer(resets.random_tip(), reply_markup=resets.build_reset_keyboard())
        return
    if key == "five":
        task_id = None
        try:
            task, _ = lifeos_ui.select_focus_task(await get_today_tasks(include_future=False))
            task_id = task["id"] if task else None
        except Exception:
            logging.getLogger(__name__).exception("focus task lookup failed")
        await cb.message.answer(resets.card_text("five"), reply_markup=resets.five_minute_keyboard(task_id))
    elif key in ("breath", "surf"):
        await cb.message.answer(resets.card_text(key))
    elif key == "ifthen":
        try:
            ctx = await get_current_time_context()
            text = resets.if_then_card(ctx.get("window_type"), ctx.get("window_label") or "",
                                       (ctx.get("next_events") or [None])[0])
        except Exception:
            logging.getLogger(__name__).exception("time context failed")
            text = resets.if_then_card("free")
        await cb.message.answer(text)
    elif key == "gear1":
        await asyncio.to_thread(growth.set_gear, ADMIN_ID, 1)
        await cb.message.answer(gear_switch_text(1))
        await send_survival_checklist(cb.message.chat.id)


# --------------------------------------------------------------------------- 📚 vocabulary SRS

async def send_quiz(chat_id: int) -> int:
    """Up to 5 due cards as native quiz polls. Returns how many were sent."""
    cards = await asyncio.to_thread(vocab.due_cards)
    if not cards:
        deck = await asyncio.to_thread(vocab.deck_stats)
        await bot.send_message(chat_id, "📚 Bugun takrorlanadigan so'z yo'q (jami %d ta). Yangi so'z: «yangi so'zlar: ...»"
                               % deck["total"])
        return 0
    sent = 0
    for card in cards:
        quiz = vocab.build_quiz(card, await asyncio.to_thread(vocab.distractor_pool, card["id"]))
        msg = await bot.send_poll(chat_id, question=quiz["question"], options=quiz["options"], type="quiz",
                                  correct_option_id=quiz["correct_option_id"], is_anonymous=False)
        await asyncio.to_thread(vocab.register_poll, msg.poll.id, card["id"], quiz["correct_option_id"])
        sent += 1
        await asyncio.sleep(0.05)
    return sent


@dp.message(Command("quiz"))
async def cmd_quiz(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    await send_quiz(message.chat.id)


async def send_quizlet_export(chat_id: int) -> None:
    text = await asyncio.to_thread(vocab.export_tsv)
    if not text:
        await bot.send_message(chat_id, "📚 Lug'at hali bo'sh.")
        return
    name = "quizlet_%s.txt" % datetime.now(TZ).strftime("%Y%m%d")
    await bot.send_document(chat_id, BufferedInputFile(text.encode("utf-8"), filename=name),
                            caption="Quizlet → Create → Import: matnni joylang (so'z va ma'no orasida TAB).")


@dp.message(Command("export_quizlet"))
async def cmd_export_quizlet(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    await send_quizlet_export(message.chat.id)


@dp.callback_query(F.data.startswith("vocab:"))
async def on_vocab_button(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID or cb.message is None:
        await cb.answer()
        return
    await cb.answer()
    if cb.data == "vocab:quiz":
        await send_quiz(cb.message.chat.id)
    elif cb.data == "vocab:export":
        await send_quizlet_export(cb.message.chat.id)


@dp.poll_answer()
async def on_poll_answer(answer: PollAnswer):
    if answer.user is None or answer.user.id != ADMIN_ID:
        return
    graded = await asyncio.to_thread(vocab.answer_poll, answer.poll_id, list(answer.option_ids or []))
    if graded is None or not graded["correct"]:
        return
    await asyncio.to_thread(growth.add_xp, int(growth.xp_rules()["quiz_correct_xp"]), "quiz", None, None,
                            "quiz:%s" % answer.poll_id)


async def add_vocab_from(message: Message, wait_msg: Message, text: str | None = None, image: bytes | None = None,
                         audio: bytes | None = None, mime: str | None = None) -> None:
    pairs = await extract_vocab_pairs(text=text, image_bytes=image, audio_bytes=audio, mime_type=mime, ai_client=ai_client)
    lang = "en" if pairs and all((p.get("lang") or "ar") == "en" for p in pairs) else "ar"
    result = await asyncio.to_thread(vocab.add_cards, pairs, lang)
    await wait_msg.edit_text(vocab_note(result))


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
    if all_done and cb.data.split(":")[1] == "g":
        result = await asyncio.to_thread(growth.complete_survival, ADMIN_ID)
        await cb.answer(("+%d XP" % result["xp"]) if result["xp"] else None)
        if result["xp"]:
            await message.answer(result["message"])
        return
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
    wants_vocab = vocab.is_vocab_request(message.caption)
    wait_msg = await message.answer("📚 So'zlar o'qilmoqda..." if wants_vocab else "📸 Dalil tahlil qilinmoqda...")
    try:
        file = await bot.get_file(message.photo[-1].file_id)
        image = (await bot.download_file(file.file_path)).read()
        if wants_vocab:  # an explicit vocabulary request wins over a pending proof
            await add_vocab_from(message, wait_msg, text=message.caption, image=image, mime="image/jpeg")
            return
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
        if vocab.is_vocab_request(message.text):  # explicit vocabulary request wins over a pending proof
            wait_msg = await message.answer("📚 So'zlar qo'shilmoqda...")
            await add_vocab_from(message, wait_msg, text=message.text)
            return
        outcome = await anti_cheat.handle_proof(ADMIN_ID, text=message.text, ai_client=ai_client)
        if outcome is not None:
            reply = outcome["message"]
        elif _kotib_until is not None and datetime.now(TZ) <= _kotib_until:
            reply = await run_kotib(message.text)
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
    await on_startup()
    scheduler.start()
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
