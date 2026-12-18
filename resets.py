from __future__ import annotations

"""😮‍💨 Reset — five short, evidence-based protocols as crisp Uzbek action cards (no lecturing).

5 daq qoidasi (start for only 5 minutes), physiological sigh, if-then planning, urge surfing and
switching down to 1-vites. Pure text/keyboard builders; bot.py does the I/O.
"""

import random
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

PROTOCOLS = (
    ("five", "⏱ 5 daq qoidasi"),
    ("breath", "🌬 Nafas (90 son)"),
    ("ifthen", "🧭 Agar–Unda"),
    ("surf", "🌊 10 daq kutish"),
    ("gear1", "🪫 1-vitesga o'tish"),
)
PROTOCOL_KEYS = tuple(key for key, _ in PROTOCOLS)
RESET_TIP_BUTTON = "😮‍💨 Qayta boshlash"

CARDS = {
    "five": (
        "⏱ 5 daqiqa qoidasi\n"
        "Faqat 5 daqiqa. Undan keyin to'xtash mumkin.\n"
        "1) Faylni / sahifani och.\n2) Birinchi bo'lakni boshla.\n3) Taymer 5:00."
    ),
    "breath": (
        "🌬 Fiziologik nafas — 90 soniya\n"
        "Burun orqali 2 ta qisqa nafas ol (ikkinchisi to'ldiradi),\n"
        "og'iz orqali 1 ta uzun, sekin nafas chiqar.\n"
        "5 marta takrorla. Keyin bitta kichik ishni boshla."
    ),
    "surf": (
        "🌊 10 daqiqa kutish (urge surfing)\n"
        "YouTube/Instagram'ni ochma — faqat 10 daqiqa kut.\n"
        "Istak to'lqin kabi: ko'tariladi, cho'qqiga chiqadi, pasayadi.\n"
        "Tanadagi his-ni kuzat, 3 marta sekin nafas ol.\n"
        "10 daqiqadan keyin ham kerak bo'lsa — o'zing qaror qil."
    ),
}

TIPS = (
    "⏱ Faqat 5 daqiqa boshla. Keyin to'xtash ixtiyoriy.",
    "🌬 2 qisqa nafas + 1 uzun nafas chiqarish × 5. Keyin bitta kichik qadam.",
    "🌊 Istakni 10 daqiqa kut — u o'zi pasayadi.",
    "🧭 Agar telefon qo'limda bo'lsa, unda uni boshqa xonaga qo'yaman.",
    "🔪 Vazifani bo'lakla: birinchi qadam 5 daqiqadan oshmasin.",
    "🪫 Kuch yo'qmi? 1-vites: 5 daqiqalik minimal ro'yxat — nol kun bo'lmasin.",
)

# If-then pivots for the current schedule window (strategist window types).
IF_THEN = {
    "golden_focus": "Agar hozir chalg'isam, unda ML faylini ochib 1 ta qator kod yozaman.",
    "light_study": "Agar charchasam, unda 10 daqiqa yengil takrorlash (arabcha so'zlar) qilaman.",
    "commute_bus": "Agar avtobusda telefon qo'limda bo'lsa, unda /quiz bilan 5 ta so'z takrorlayman.",
    "walking": "Agar yo'lda bo'lsam, unda telefonni cho'ntakka solib, faqat yuraman va nafas olaman.",
    "prayer_wudu": "Agar namoz vaqti bo'lsa, unda avval tahorat va namoz — vazifa keyin.",
    "work": "Agar ishda bo'lsam, unda keyingi bo'sh oynada 5 daqiqalik qadam qilaman.",
    "university": "Agar darsda bo'lsam, unda 1 ta asosiy fikrni yozib olaman.",
    "arabic": "Agar arab darsida bo'lsam, unda 3 ta yangi so'zni darhol botga yuboraman.",
    "routine": "Agar rutina vaqti bo'lsa, unda ro'yxatdagi keyingi bandni bajaraman.",
    "social_rest": "Agar dam olish vaqti bo'lsa, unda ekransiz dam olaman — skrollsiz.",
    "free": "Agar bo'sh vaqtda chalg'isam, unda 🔪 Bo'lakla'ni bosib birinchi bo'lakni boshlayman.",
}


def build_reset_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=label, callback_data="reset:%s" % key)] for key, label in PROTOCOLS]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reset_menu_text() -> str:
    return "😮‍💨 Reset — bittasini tanlang (1 bosish):"


def if_then_card(window_type: str | None, window_label: str = "", next_event: dict[str, Any] | None = None) -> str:
    line = IF_THEN.get(window_type or "free", IF_THEN["free"])
    head = "🧭 Agar–Unda"
    if window_label:
        head += " · hozir: %s" % window_label
    lines = [head, line]
    if next_event and next_event.get("start"):
        lines.append("Keyingi: %s %s" % (next_event.get("start"), next_event.get("label") or next_event.get("type") or ""))
    return "\n".join(lines).strip()


def card_text(key: str) -> str:
    if key not in CARDS:
        raise KeyError(key)
    return CARDS[key]


def random_tip(rng: random.Random | None = None) -> str:
    return (rng or random).choice(TIPS)


def tip_keyboard() -> InlineKeyboardMarkup:
    """The single button appended to distraction alerts."""
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=RESET_TIP_BUTTON, callback_data="reset:tip")]])


def five_minute_keyboard(task_id: str | None) -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(text="▶ 5 daq boshlash", callback_data="timer5")]
    if task_id:
        row.insert(0, InlineKeyboardButton(text="🔪 Bo'lakla", callback_data="slice:%s" % task_id))
    return InlineKeyboardMarkup(inline_keyboard=[row])
