from __future__ import annotations

from typing import Any

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

TODO = "⬜ "
DONE = "✅ "


def build_keyboard(routine_id: str, steps: list[str], done: set[int] | None = None) -> InlineKeyboardMarkup:
    done = done or set()
    rows = [
        [
            InlineKeyboardButton(
                text="%s%s" % (DONE if i in done else TODO, step),
                callback_data="rt:%s:%d" % (routine_id, i),
            )
        ]
        for i, step in enumerate(steps)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def toggle(markup: InlineKeyboardMarkup, callback_data: str) -> tuple[InlineKeyboardMarkup, bool]:
    """Flip the clicked step between ⬜ and ✅. Returns (new keyboard, is everything done?)."""
    rows: list[list[InlineKeyboardButton]] = []
    all_done = True
    for row in markup.inline_keyboard:
        new_row = []
        for button in row:
            label = button.text
            if button.callback_data == callback_data:
                if label.startswith(DONE):
                    label = TODO + label[len(DONE):]
                else:
                    label = DONE + label[len(TODO):]
            if not label.startswith(DONE):
                all_done = False
            new_row.append(InlineKeyboardButton(text=label, callback_data=button.callback_data))
        rows.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=rows), all_done


async def send_routine(
    bot: Bot, chat_id: int, routine_id: str, title: str, steps: list[str], intro: str = ""
) -> Any:
    lines = [title]
    if intro:
        lines.append(intro)
    lines.append("Bajarganingizda tugmani bosing — ✅ Bajarildi deb belgilanadi.")
    return await bot.send_message(chat_id, "\n".join(lines), reply_markup=build_keyboard(routine_id, steps))
