from __future__ import annotations

import json
import logging
from typing import Any

from google import genai

from ai_service import generate_ai_response, parse_json
from notion_service import add_task_to_notion
from strategist import (
    Slot,
    format_placed,
    place_tasks,
)

log = logging.getLogger(__name__)

PLAN_PROMPT = """\
Sen foydalanuvchining shaxsiy hayoti, intizomi, o'qishi va karyera o'tishi bo'yicha qattiqqo'l, lekin \
qo'llab-quvvatlovchi AI Strategisan. Faqat shaxsiy rivojlanish: ish joyidagi (workplace) ma'lumot yoki \
inventar bilan bog'liq hech narsa rejalashtirma.

Hozir: {now}. Oyna turi: {window}.
Faol maqsadlar (P1 > P2 > P3): {goals}
Bugungi mavjud vazifalar: {tasks}
Token balansi: {balance} daqiqa.

PYTHON TOMONIDAN HISOB-KITOB QILINGAN bo'sh oynalar (vaqtni o'zing hisoblama, faqat shu oynalardan foydalan):
{slots}

Vazifa: {goal_text}
Qoidalar:
- Har bir vazifa uchun ro'yxatdagi bitta oyna `slot_id` ni tanla. Namoz/tahorat bloklari allaqachon ayirilgan.
- `Kompyuter-Fokus` faqat recommended_context = "Kompyuter-Fokus" oynalariga: yuqori samarali karyera / ML portfolio ishlari, P1/P2 maqsadlarga bog'liq.
- `Yo'lda-Avtobus` faqat recommended_context = "Yo'lda-Avtobus" oynalariga: arab tili lug'ati, audio yoki universitet nazariyasi. HECH QACHON kompyuter vazifasi emas.
- `Telefon-Yengil` faqat "Telefon-Yengil" (yoki yengil) oynalarga: qisqa, yengil vazifalar.
- planned_mins oynaning duration_mins qiymatidan oshmasin. Mavjud vazifalarni takrorlama.
Faqat JSON qaytar:
{{"tasks": [{{"task_name": "...", "planned_mins": 60, "context": "Kompyuter-Fokus | Yo'lda-Avtobus | Telefon-Yengil", "slot_id": "S1", "goal": "maqsad nomi"}}], "comment": "1-2 gapli qisqa o'zbekcha izoh"}}
"""


def _slim_goals(goals: list[dict]) -> list[dict]:
    return [
        {k: g.get(k) for k in ("name", "category", "priority", "progress", "deadline")}
        for g in goals[:10]
    ]


async def propose_plan(
    ai_client: genai.Client,
    ctx: dict[str, Any],
    time_ctx: dict[str, Any],
    slots: list[Slot],
    goal_text: str,
) -> tuple[list[dict[str, Any]], list[str], str]:
    """Ask the deep model for tasks, then let Python place them. Returns (placed, dropped, comment)."""
    if not slots:
        return [], [], "Bugun bo'sh oyna qolmadi."
    prompt = PLAN_PROMPT.format(
        now=time_ctx["now"],
        window=time_ctx["window_type"],
        goals=json.dumps(_slim_goals(ctx.get("goals", [])), ensure_ascii=False),
        tasks=json.dumps(
            [{k: t[k] for k in ("name", "status", "mins", "context")} for t in ctx.get("today_tasks", [])],
            ensure_ascii=False,
        ),
        balance=ctx.get("token_balance"),
        slots=json.dumps([s.to_dict() for s in slots], ensure_ascii=False),
        goal_text=goal_text,
    )
    text = await generate_ai_response(ai_client, prompt, deep_strategy=True, json_mode=True)
    data = parse_json(text)
    proposed = data.get("tasks") if isinstance(data.get("tasks"), list) else []
    placed, dropped = place_tasks(proposed, slots)
    return placed, dropped, str(data.get("comment") or "")


def render_plan(placed: list[dict[str, Any]], dropped: list[str], comment: str, header: str) -> str:
    parts = [header]
    parts.append(format_placed(placed) if placed else "• Mos oyna topilmadi")
    if comment:
        parts.append("\n" + comment)
    if dropped:
        parts.append("\n⚠️ Sig'madi: " + ", ".join(dropped))
    return "\n".join(parts)


async def save_placed_tasks(placed: list[dict[str, Any]]) -> int:
    """Create the placed tasks in Notion, dated at their exact start time so they block that slot."""
    created = 0
    for item in placed:
        await add_task_to_notion(
            task_name=item["task_name"],
            planned_mins=item["planned_mins"],
            actual_mins=0,
            context=item["context"],
            status="To Do",
            date_iso=item["start"].isoformat(),
        )
        created += 1
    return created
