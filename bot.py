from __future__ import annotations
import asyncio
import json
import os
from datetime import datetime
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
    get_today_tasks,
    update_task_status,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID"))
TZ = ZoneInfo("Asia/Tashkent")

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


async def process_with_gemini(user_text: str | None = None, audio_bytes: bytes | None = None):
    tasks = await get_today_tasks()
    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M (%A)")
    prompt = SYSTEM_PROMPT.format(now=now_str, tasks_json=json.dumps(tasks, ensure_ascii=False))

    contents = [prompt]
    if audio_bytes:
        contents.append(types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg"))
        contents.append("Ushbu ovozli xabarni tinglab, kerakli amallarni JSON ko'rinishida bajar.")
    else:
        contents.append(f"Foydalanuvchi xabari: {user_text}")

    response = ai_client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=contents,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    return json.loads(response.text)


async def execute_actions(data: dict):
    for act in data.get("actions", []):
        atype = act.get("type")
        if atype == "complete_task" and act.get("page_id"):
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
                context=act.get("context", "Kompyuter-Fokus"),
                status=act.get("status", "To Do"),
                proof_note=act.get("proof_note", ""),
            )
        elif atype == "token_penalty":
            await add_token_or_penalty(
                reason=act.get("reason", "Faollik"),
                entry_type=act.get("entry_type", "Mukofot Tokeni"),
                minutes=act.get("minutes", 0),
            )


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
    if message.from_user.id != ADMIN_ID:
        return
    wait_msg = await message.answer("🎙 Ovoz tahlil qilinmoqda...")
    file = await bot.get_file(message.voice.file_id)
    audio_io = await bot.download_file(file.file_path)
    result = await process_with_gemini(audio_bytes=audio_io.read())
    await execute_actions(result)
    await wait_msg.edit_text(result.get("coach_reply", "Bajarildi!"))


@dp.message(F.text)
async def handle_text(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    result = await process_with_gemini(user_text=message.text)
    await execute_actions(result)
    await message.answer(result.get("coach_reply", "Bajarildi!"))


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
