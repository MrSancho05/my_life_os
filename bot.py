from __future__ import annotations
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message
from dotenv import load_dotenv
from google import genai
from google.genai import types

from notion_service import (
    add_task_to_notion,
    add_token_or_penalty,
    get_recent_focus_minutes,
    get_today_tasks,
    update_task_status,
)
from scheduler import create_scheduler
from webhook_server import start_webhook_server

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
TZ = ZoneInfo("Asia/Tashkent")

PC_CONTEXT = "Kompyuter-Fokus"
FOCUS_WINDOW_HOURS = 2
MIN_FOCUS_RATIO = 0.5
PROOF_WINDOW = timedelta(minutes=30)

# Set when a computer-task claim was rejected; the next voice message inside the window counts as proof.
_proof_until: datetime | None = None

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

SYSTEM_PROMPT = """
Sen foydalanuvchining shaxsiy AI Strategi, Nazoratchisi va Qattiqqo'l Ustozi (Life OS Coach) san.
Hozirgi vaqt (Toshkent): {now}.
Bugungi Notion'dagi mavjud vazifalar: {tasks_json}

Foydalanuvchi senga ovozli yoki matnli xabar yuboradi (masalan: qilgan ishini aytadi yoki yangi vazifa qo'shadi).
Sen xabarni tahlil qilib, FAQAT quyidagi JSON formatda javob qaytar:
{{
  "actions": [
    {{
      "type": "complete_task",
      "page_id": "mavjud vazifa id si (agar ro'yxatda bo'lsa)",
      "task_name": "vazifa nomi",
      "actual_mins": 60,
      "proof_note": "qisqa dalil/izoh"
    }},
    {{
      "type": "create_task",
      "task_name": "yangi vazifa nomi",
      "planned_mins": 45,
      "actual_mins": 0,
      "context": "Kompyuter-Fokus | Yo'lda-Avtobus | Telefon-Yengil",
      "status": "To Do | Done",
      "proof_note": ""
    }},
    {{
      "type": "token_penalty",
      "entry_type": "Mukofot Tokeni | Jazo-Cheklov",
      "reason": "sababi",
      "minutes": 20
    }}
  ],
  "coach_reply": "O'zbek tilida qisqa, aniq, qattiqqo'l lekin adolatli mentor javobi"
}}
Agar foydalanuvchi yangi qilib bo'lgan ishini aytsa va u ro'yxatda yo'q bo'lsa, uni 'create_task' bilan status='Done' qilib qo'sh va har 60 daqiqa fokus uchun +20 daqiqa 'Mukofot Tokeni' ber.
"""


async def process_with_gemini(
    user_text: str | None = None,
    audio_bytes: bytes | None = None,
    image_bytes: bytes | None = None,
):
    tasks = await get_today_tasks()
    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M (%A)")
    prompt = SYSTEM_PROMPT.format(now=now_str, tasks_json=json.dumps(tasks, ensure_ascii=False))

    contents = [prompt]
    if audio_bytes:
        contents.append(types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg"))
        contents.append("Ushbu ovozli xabarni tinglab, kerakli amallarni JSON ko'rinishida bajar.")
    elif image_bytes:
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))
        contents.append(
            "Foydalanuvchi bajarilgan ish DALILI sifatida rasm yubordi"
            + (f" (izoh: {user_text})" if user_text else "")
            + ". Rasmni tahlil qilib, kerakli amallarni JSON ko'rinishida bajar."
        )
    else:
        contents.append(f"Foydalanuvchi xabari: {user_text}")

    response = ai_client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=contents,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    return json.loads(response.text), tasks


async def _telemetry_mismatch(actual_mins: int) -> bool:
    """True when recorded PC focus in the last 2h is below 50% of the claimed minutes."""
    if actual_mins <= 0:
        return False
    focus = await get_recent_focus_minutes(hours=FOCUS_WINDOW_HOURS, device="pc")
    return focus < MIN_FOCUS_RATIO * actual_mins


async def execute_actions(data: dict, tasks: list | None = None, proof_provided: bool = False) -> list[str]:
    """Run the model's actions. Returns user-facing warnings (e.g. telemetry mismatches)."""
    global _proof_until
    if tasks is None:
        tasks = await get_today_tasks()
    by_id = {t["id"]: t for t in tasks}
    actions = data.get("actions", [])
    warnings: list[str] = []

    # Cross-verification: claims of finished computer work must be backed by PC telemetry
    # (or by photo/voice proof). A rejected claim stays open and blocks automatic rewards.
    rejected: set[int] = set()
    if not proof_provided:
        for i, act in enumerate(actions):
            atype = act.get("type")
            if atype == "complete_task":
                task = by_id.get(act.get("page_id"))
                is_pc = bool(task) and task.get("context") == PC_CONTEXT
                name = (task or {}).get("name") or act.get("task_name", "vazifa")
            elif atype == "create_task" and act.get("status") == "Done":
                is_pc = act.get("context", PC_CONTEXT) == PC_CONTEXT
                name = act.get("task_name", "vazifa")
            else:
                continue
            claimed = int(act.get("actual_mins") or 0)
            if is_pc and await _telemetry_mismatch(claimed):
                rejected.add(i)
                warnings.append(
                    f"⚠️ Telemetriya mos kelmadi: «{name}» uchun {claimed} daq fokus aytdingiz, "
                    f"lekin so'nggi {FOCUS_WINDOW_HOURS} soatda kompyuter fokusi 50% dan kam qayd etilgan. "
                    "Avtomatik mukofot tokeni berilmaydi — vazifa tasdiqlanmaguncha ochiq qoladi."
                )
    if rejected:
        _proof_until = datetime.now(TZ) + PROOF_WINDOW
        warnings.append(
            "📸 Iltimos, ishni tasdiqlovchi rasm (skrinshot/natija) yoki ovozli xabar yuboring."
        )

    for i, act in enumerate(actions):
        atype = act.get("type")
        if atype == "complete_task" and act.get("page_id"):
            if i in rejected:
                continue
            await update_task_status(
                page_id=act["page_id"],
                status="Done",
                actual_mins=act.get("actual_mins", 0),
                proof_note=act.get("proof_note", ""),
            )
        elif atype == "create_task":
            await add_task_to_notion(
                task_name=act.get("task_name", "Yangi vazifa"),
                planned_mins=act.get("planned_mins", 30),
                actual_mins=act.get("actual_mins", 0),
                context=act.get("context", PC_CONTEXT),
                status="To Do" if i in rejected else act.get("status", "To Do"),
                proof_note=act.get("proof_note", ""),
            )
        elif atype == "token_penalty":
            minutes = act.get("minutes", 0)
            entry_type = act.get("entry_type", "Mukofot Tokeni")
            if rejected and entry_type == "Mukofot Tokeni" and minutes > 0:
                continue  # reward blocked until the claim is proven
            await add_token_or_penalty(
                reason=act.get("reason", "Faollik"),
                entry_type=entry_type,
                minutes=minutes,
            )
    return warnings


def _with_warnings(reply: str, warnings: list[str]) -> str:
    return "\n\n".join([reply] + warnings) if warnings else reply


@dp.message(Command("start", "status"))
async def cmd_status(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    tasks = await get_today_tasks()
    if not tasks:
        await message.answer("🔗 Notion ulanishi faol! Bugun uchun hali vazifa yo'q. Ovozli yoki matnli xabar yuboring.")
        return
    lines = ["📋 **Bugungi Notion vazifalari:**\n"]
    for t in tasks:
        icon = "✅" if t["status"] == "Done" else "⏳"
        lines.append(f"{icon} {t['name']} ({t['mins']} daq)")
    await message.answer("\n".join(lines), parse_mode="Markdown")


@dp.message(F.voice)
async def handle_voice(message: Message):
    global _proof_until
    if message.from_user.id != ADMIN_ID:
        return
    wait_msg = await message.answer("🎙 Ovoz tahlil qilinmoqda...")
    file = await bot.get_file(message.voice.file_id)
    audio_io = await bot.download_file(file.file_path)
    proof = _proof_until is not None and datetime.now(TZ) <= _proof_until
    result, tasks = await process_with_gemini(audio_bytes=audio_io.read())
    if proof:
        _proof_until = None
    warnings = await execute_actions(result, tasks, proof_provided=proof)
    await wait_msg.edit_text(_with_warnings(result.get("coach_reply", "Bajarildi!"), warnings))


@dp.message(F.photo)
async def handle_photo(message: Message):
    global _proof_until
    if message.from_user.id != ADMIN_ID:
        return
    wait_msg = await message.answer("📸 Dalil tahlil qilinmoqda...")
    file = await bot.get_file(message.photo[-1].file_id)
    image_io = await bot.download_file(file.file_path)
    result, tasks = await process_with_gemini(user_text=message.caption, image_bytes=image_io.read())
    _proof_until = None
    warnings = await execute_actions(result, tasks, proof_provided=True)
    await wait_msg.edit_text(_with_warnings(result.get("coach_reply", "Bajarildi!"), warnings))


@dp.message(F.text)
async def handle_text(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    result, tasks = await process_with_gemini(user_text=message.text)
    warnings = await execute_actions(result, tasks)
    await message.answer(_with_warnings(result.get("coach_reply", "Bajarildi!"), warnings))


async def main():
    """Telegram polling, APScheduler and the aiohttp webhook server share one event loop."""
    logging.basicConfig(level=logging.INFO)
    scheduler = create_scheduler(bot, ai_client)
    runner = await start_webhook_server(bot)
    scheduler.start()
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
