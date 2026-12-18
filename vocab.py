from __future__ import annotations

"""Vocabulary SRS: cards in telemetry.db, an SM-2-style ladder, Telegram quiz polls and a Quizlet export.

Review ladder after consecutive correct answers: 1 -> 3 -> 7 -> 21 -> 60 days, then interval x ease.
A wrong answer resets the card to 1 day and lowers its ease (never below 1.3).
"""

import random
import re
import unicodedata
from contextlib import closing
from datetime import date, datetime, timedelta
from typing import Any

import notion_service as ns

INTERVAL_LADDER = (1, 3, 7, 21, 60)
MIN_EASE = 1.3
MAX_EASE = 3.0
MAX_FIELD = 200
POLL_QUESTION_MAX = 300
POLL_OPTION_MAX = 100
QUIZ_SIZE = 5
FILLER_OPTIONS = ("Bilmayman", "Boshqa ma'no", "Hech biri")

_ARABIC_MARKS = re.compile("[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed\u0640]")  # harakat + tatweel
VOCAB_INTENT = re.compile(
    r"(yangi\s+so['\u2018\u2019\u02bb\u02bc`]?z|lug['\u2018\u2019\u02bb\u02bc`]?at|so['\u2018\u2019\u02bb\u02bc`]?z(lar)?\s+qo['\u2018\u2019\u02bb\u02bc`]?sh|"
    r"new\s+words|vocab)",
    re.IGNORECASE,
)


def is_vocab_request(text: str | None) -> bool:
    """True for "yangi so'zlar", "lug'at", "so'z qo'sh", "new words", "vocab" (any apostrophe)."""
    return bool(text) and VOCAB_INTENT.search(text) is not None


def normalize_front(text: str | None) -> str:
    """Duplicate key: NFKC, no Arabic diacritics/tatweel, lower-case, single spaces, no edge punctuation."""
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = _ARABIC_MARKS.sub("", value).lower()
    value = re.sub(r"\s+", " ", value).strip(" \t.,;:!?-–—\"'«»")
    return value


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:MAX_FIELD]


def _today(today: date | None = None) -> date:
    return today or datetime.now(ns.TZ).date()


def parse_pairs_text(text: str) -> list[dict[str, str]]:
    """Deterministic fallback: one pair per line, "front - back", "front: back", "front = back" or tab."""
    pairs = []
    for line in (text or "").splitlines():
        line = line.strip().lstrip("•*-0123456789.) ").strip()
        m = re.match(r"^(.+?)\s*(?:\t|\s[-–—=]\s|:|=)\s*(.+)$", line)
        if not m:
            continue
        front, back = _clean(m.group(1)), _clean(m.group(2))
        if front and back and not is_vocab_request(front):
            pairs.append({"front": front, "back": back})
    return pairs


def add_cards(pairs: list[dict[str, Any]], lang: str = "ar", today: date | None = None) -> dict[str, int]:
    """Insert new cards (due today). A front already in the deck (normalized) is skipped."""
    ns._ensure_db()
    lang = (lang or "ar").strip().lower()[:5] or "ar"
    added = skipped = 0
    stamp = datetime.now(ns.TZ).isoformat(timespec="seconds")
    due = _today(today).isoformat()
    with closing(ns._connect()) as conn:
        with conn:
            known = {r[0] for r in conn.execute("SELECT front_norm FROM vocab_cards WHERE front_norm IS NOT NULL")}
            known |= {normalize_front(r[0]) for r in conn.execute("SELECT front FROM vocab_cards WHERE front_norm IS NULL")}
            for pair in pairs or []:
                front, back = _clean(pair.get("front")), _clean(pair.get("back"))
                key = normalize_front(front)
                if not key or not back or key in known:
                    skipped += 1
                    continue
                conn.execute(
                    "INSERT INTO vocab_cards (lang, front, back, example, interval_days, ease, reps, next_review,"
                    " created_at, front_norm) VALUES (?, ?, ?, ?, 1, 2.5, 0, ?, ?, ?)",
                    ((pair.get("lang") or lang)[:5], front, back, _clean(pair.get("example")), due, stamp, key),
                )
                known.add(key)
                added += 1
    return {"added": added, "skipped": skipped}


_CARD_COLS = "id, lang, front, back, example, interval_days, ease, reps, next_review"


def _card(row: tuple) -> dict[str, Any]:
    return {"id": int(row[0]), "lang": row[1], "front": row[2], "back": row[3], "example": row[4] or "",
            "interval_days": int(row[5] or 1), "ease": float(row[6] or 2.5), "reps": int(row[7] or 0),
            "next_review": row[8]}


def get_card(card_id: int) -> dict[str, Any] | None:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        row = conn.execute("SELECT %s FROM vocab_cards WHERE id = ?" % _CARD_COLS, (int(card_id),)).fetchone()
    return _card(row) if row else None


def due_cards(today: date | None = None, limit: int = QUIZ_SIZE) -> list[dict[str, Any]]:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        rows = conn.execute(
            "SELECT %s FROM vocab_cards WHERE next_review IS NULL OR next_review <= ? ORDER BY next_review, id LIMIT ?"
            % _CARD_COLS, (_today(today).isoformat(), int(limit)),
        ).fetchall()
    return [_card(r) for r in rows]


def deck_stats(today: date | None = None) -> dict[str, int]:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        total = conn.execute("SELECT COUNT(*) FROM vocab_cards").fetchone()[0]
        due = conn.execute("SELECT COUNT(*) FROM vocab_cards WHERE next_review IS NULL OR next_review <= ?",
                           (_today(today).isoformat(),)).fetchone()[0]
        learned = conn.execute("SELECT COUNT(*) FROM vocab_cards WHERE reps >= 3").fetchone()[0]
    return {"total": int(total), "due": int(due), "learned": int(learned)}


def next_schedule(reps: int, interval: int, ease: float, correct: bool) -> tuple[int, int, float]:
    """Pure SM-2-style step -> (reps, interval_days, ease)."""
    if not correct:
        return 0, 1, round(max(MIN_EASE, ease - 0.2), 2)
    reps += 1
    ease = round(min(MAX_EASE, ease + 0.1), 2)
    if reps <= len(INTERVAL_LADDER):
        return reps, INTERVAL_LADDER[reps - 1], ease
    return reps, int(round(max(interval, INTERVAL_LADDER[-1]) * ease)), ease


def review(card_id: int, correct: bool, today: date | None = None) -> dict[str, Any] | None:
    card = get_card(card_id)
    if card is None:
        return None
    reps, interval, ease = next_schedule(card["reps"], card["interval_days"], card["ease"], bool(correct))
    due = (_today(today) + timedelta(days=interval)).isoformat()
    with closing(ns._connect()) as conn:
        with conn:
            conn.execute("UPDATE vocab_cards SET reps = ?, interval_days = ?, ease = ?, next_review = ? WHERE id = ?",
                         (reps, interval, ease, due, card["id"]))
    return dict(card, reps=reps, interval_days=interval, ease=ease, next_review=due)


# --------------------------------------------------------------------------- Telegram quiz polls

def build_quiz(card: dict[str, Any], pool: list[str], rng: random.Random | None = None) -> dict[str, Any]:
    """Question + 2-4 options (the right meaning + distractors from other cards) and the correct index."""
    rng = rng or random.Random()
    answer = card["back"][:POLL_OPTION_MAX]
    seen = {answer.lower()}
    distractors = []
    for option in rng.sample(pool, len(pool)):
        option = (option or "")[:POLL_OPTION_MAX]
        if option and option.lower() not in seen:
            distractors.append(option)
            seen.add(option.lower())
        if len(distractors) == 3:
            break
    for filler in FILLER_OPTIONS:
        if len(distractors) >= 1:
            break
        distractors.append(filler)
    options = distractors + [answer]
    rng.shuffle(options)
    question = ("«%s» — ma'nosi qaysi?" % card["front"])[:POLL_QUESTION_MAX]
    return {"question": question, "options": options, "correct_option_id": options.index(answer), "card_id": card["id"]}


def distractor_pool(exclude_id: int | None = None, limit: int = 40) -> list[str]:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        rows = conn.execute("SELECT back FROM vocab_cards WHERE id != ? ORDER BY RANDOM() LIMIT ?",
                            (int(exclude_id or 0), int(limit))).fetchall()
    return [r[0] for r in rows if r[0]]


def register_poll(poll_id: str, card_id: int, correct_option_id: int) -> None:
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        with conn:
            conn.execute("INSERT OR REPLACE INTO vocab_polls (poll_id, card_id, correct_option_id) VALUES (?, ?, ?)",
                         (str(poll_id), int(card_id), int(correct_option_id)))


def answer_poll(poll_id: str, option_ids: list[int], today: date | None = None) -> dict[str, Any] | None:
    """Grade a quiz answer once (the poll row is consumed). None for unknown / already-answered polls."""
    ns._ensure_db()
    with closing(ns._connect()) as conn:
        with conn:
            row = conn.execute("SELECT card_id, correct_option_id FROM vocab_polls WHERE poll_id = ?",
                               (str(poll_id),)).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM vocab_polls WHERE poll_id = ?", (str(poll_id),))
    correct = list(option_ids or []) == [int(row[1])]
    card = review(int(row[0]), correct, today)
    return {"correct": correct, "card": card}


# --------------------------------------------------------------------------- Quizlet export

def _tsv_field(text: Any) -> str:
    return re.sub(r"[\t\r\n]+", " ", str(text or "")).strip()


def export_tsv(lang: str | None = None) -> str:
    """UTF-8 "front<TAB>back" lines — Quizlet's import box accepts this as-is."""
    ns._ensure_db()
    query, args = "SELECT front, back FROM vocab_cards", ()
    if lang:
        query, args = query + " WHERE lang = ?", (lang,)
    with closing(ns._connect()) as conn:
        rows = conn.execute(query + " ORDER BY id", args).fetchall()
    return "".join("%s\t%s\n" % (_tsv_field(f), _tsv_field(b)) for f, b in rows if _tsv_field(f) and _tsv_field(b))
