from __future__ import annotations

"""Deterministic time engine for the personal AI Strategist.

All time arithmetic (prayer buffers, busy blocks, free slots, task placement) happens here in
plain Python. The LLM only receives the pre-computed result and never subtracts times itself.
"""

import asyncio
import json
import logging
import math
import os
import re
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Tashkent")
_HERE = os.path.dirname(os.path.abspath(__file__))
SCHEDULE_PATH = os.path.join(_HERE, "schedule.json")
PRAYER_CACHE_PATH = os.path.join(_HERE, "prayer_cache.json")

LAT, LON = 41.2995, 69.2401
PRAYERS = ("Bomdod", "Peshin", "Asr", "Shom", "Xufton")
WUDU_MINS = 15
PRAYER_MINS = 15

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_ALIASES = {
    "dushanba": "mon", "seshanba": "tue", "chorshanba": "wed", "payshanba": "thu",
    "juma": "fri", "shanba": "sat", "yakshanba": "sun",
}
BLOCK_TYPES = (
    "work", "university", "arabic", "commute_bus", "walking",
    "golden_focus", "light_study", "social_rest",
)
TAG_TYPES = ("golden_focus", "light_study")  # windows that label free time; they never make time busy

# Which window wins when several contain "now".
WINDOW_PRIORITY = (
    "prayer_wudu", "work", "university", "arabic", "commute_bus", "walking",
    "social_rest", "routine", "golden_focus", "light_study",
)

CTX_DESK = "Kompyuter-Fokus"
CTX_BUS = "Yo'lda-Avtobus"
CTX_LIGHT = "Telefon-Yengil"
CONTEXTS = (CTX_DESK, CTX_BUS, CTX_LIGHT)

_schedule_lock = threading.Lock()


# --------------------------------------------------------------------------- small helpers

@dataclass
class Block:
    start: datetime
    end: datetime
    type: str
    label: str = ""
    id: str = ""

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.strftime("%H:%M"),
            "end": self.end.strftime("%H:%M"),
            "type": self.type,
            "label": self.label,
        }


@dataclass
class Slot:
    id: str
    start: datetime
    end: datetime
    tier: str  # golden | light | general | bus
    context: str

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "start": self.start.strftime("%H:%M"),
            "end": self.end.strftime("%H:%M"),
            "duration_mins": self.minutes,
            "recommended_context": self.context,
            "tier": self.tier,
        }


_HM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _check_hm(value: Any) -> str:
    text = str(value or "").strip()
    match = _HM_RE.match(text)
    if not match:
        raise ValueError("vaqt HH:MM formatida bo'lishi kerak: %r" % (value,))
    return "%02d:%s" % (int(match.group(1)), match.group(2))


def _at(day: date, hm: str) -> datetime:
    hour, minute = hm.split(":")
    return datetime(day.year, day.month, day.day, int(hour), int(minute), tzinfo=TZ)


def day_key(day: date) -> str:
    return DAYS[day.weekday()]


def normalize_day(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip().lower()
    text = DAY_ALIASES.get(text, text)
    key = text[:3]
    if key not in DAYS:
        raise ValueError("noma'lum kun: %r" % (value,))
    return key


def next_date_for(key: str, today: date) -> date:
    return today + timedelta(days=(DAYS.index(key) - today.weekday()) % 7)


# --------------------------------------------------------------------------- schedule.json

def load_schedule(path: str | None = None) -> dict[str, Any]:
    with _schedule_lock, open(path or SCHEDULE_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_schedule(schedule: dict[str, Any], path: str | None = None) -> None:
    """Atomic write, so a crash can never leave a half-written schedule."""
    path = path or SCHEDULE_PATH
    with _schedule_lock:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(schedule, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


def _prune_overrides(schedule: dict[str, Any], today: date) -> None:
    keep_from = (today - timedelta(days=14)).isoformat()
    overrides = schedule.setdefault("overrides", {})
    for key in [k for k in overrides if k < keep_from]:
        del overrides[key]


def update_schedule_from_user(
    op: str,
    scope: str = "today",
    day: str | None = None,
    block_type: str | None = None,
    start: str | None = None,
    end: str | None = None,
    label: str | None = None,
    minutes: int | None = None,
    today: date | None = None,
    path: str | None = None,
) -> str:
    """Apply a user's schedule change and persist it. Returns a short Uzbek summary.

    op: cancel | add | set_time | set_transit
    scope: "today" (a one-day override for the target date) or "permanent" (edits the weekly template).
    """
    today = today or datetime.now(TZ).date()
    op = str(op or "").strip().lower()
    scope = str(scope or "today").strip().lower()
    if scope not in ("today", "permanent"):
        raise ValueError("scope 'today' yoki 'permanent' bo'lishi kerak")
    schedule = load_schedule(path)
    key = normalize_day(day) or day_key(today)
    target = next_date_for(key, today) if scope == "today" else None
    if scope == "today" and day is None:
        target, key = today, day_key(today)
    overrides = schedule.setdefault("overrides", {})

    def _override() -> dict[str, Any]:
        return overrides.setdefault(target.isoformat(), {})

    if op in ("cancel", "add", "set_time"):
        if block_type not in BLOCK_TYPES:
            raise ValueError("block_type quyidagilardan biri bo'lishi kerak: %s" % ", ".join(BLOCK_TYPES))

    if op == "cancel":
        if scope == "today":
            types = _override().setdefault("cancel_types", [])
            if block_type not in types:
                types.append(block_type)
            summary = "%s (%s) bekor qilindi: %s" % (block_type, key, target.isoformat())
        else:
            removed = 0
            for block in list(schedule["blocks"]):
                if block["type"] == block_type and key in block["days"]:
                    block["days"] = [d for d in block["days"] if d != key]
                    removed += 1
                    if not block["days"]:
                        schedule["blocks"].remove(block)
            if not removed:
                raise ValueError("%s uchun %s kunida blok topilmadi" % (block_type, key))
            summary = "%s har haftalik jadvaldan %s kuni uchun olib tashlandi" % (block_type, key)

    elif op == "add":
        s, e = _check_hm(start), _check_hm(end)
        if s >= e:
            raise ValueError("tugash vaqti boshlanishdan keyin bo'lishi kerak")
        if scope == "today":
            _override().setdefault("add", []).append(
                {"type": block_type, "start": s, "end": e, "label": label or block_type}
            )
        else:
            schedule["blocks"].append(
                {"id": "u-" + uuid.uuid4().hex[:6], "type": block_type, "days": [key],
                 "start": s, "end": e, "label": label or block_type}
            )
        summary = "%s qo'shildi: %s-%s (%s)" % (block_type, s, e, scope)

    elif op == "set_time":
        original = next(
            (b for b in sorted(schedule["blocks"], key=lambda b: b["start"])
             if b["type"] == block_type and key in b["days"]),
            None,
        )
        if original is None:
            raise ValueError("%s uchun %s kunida blok topilmadi" % (block_type, key))
        s = _check_hm(start) if start else original["start"]
        e = _check_hm(end) if end else original["end"]
        if s >= e:
            raise ValueError("tugash vaqti boshlanishdan keyin bo'lishi kerak")
        if scope == "today":
            ov = _override()
            ov.setdefault("cancel_ids", []).append(original["id"])
            ov.setdefault("add", []).append(
                {"type": block_type, "start": s, "end": e, "label": original.get("label", block_type)}
            )
        else:
            if len(original["days"]) > 1:  # split the shared template block so only this weekday changes
                original["days"] = [d for d in original["days"] if d != key]
                schedule["blocks"].append(
                    dict(original, id="u-" + uuid.uuid4().hex[:6], days=[key], start=s, end=e)
                )
            else:
                original["start"], original["end"] = s, e
        summary = "%s vaqti %s-%s ga o'zgardi (%s)" % (block_type, s, e, scope)

    elif op == "set_transit":
        mins = int(minutes) if minutes is not None else 0
        if not 5 <= mins <= 240:
            raise ValueError("yo'l vaqti 5 dan 240 daqiqagacha bo'lishi kerak")
        dyn = schedule.get("dynamic_transit", {})
        if key not in dyn:
            raise ValueError("%s kuni uchun dinamik yo'l bloki yo'q (faqat: %s)" % (key, ", ".join(dyn)))
        dyn[key]["transit_mins"] = mins  # the new default: the user reported the real travel time
        for ov in overrides.values():
            ov.pop("transit_mins", None)
        summary = "%s kuni yo'l vaqti %d daqiqaga yangilandi" % (key, mins)

    else:
        raise ValueError("noma'lum op: %r (cancel|add|set_time|set_transit)" % (op,))

    _prune_overrides(schedule, today)
    save_schedule(schedule, path)
    return summary


# --------------------------------------------------------------------------- prayer times

def _solar_minutes(day: date) -> tuple[float, float]:
    """(solar noon in local minutes after midnight, declination in radians) for Tashkent."""
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqtime = 229.18 * (
        0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
        - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g)
    )
    decl = (
        0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
        - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
        - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g)
    )
    utc_offset_min = TZ.utcoffset(datetime(day.year, day.month, day.day, 12)).total_seconds() / 60
    noon = 720 - 4 * LON - eqtime + utc_offset_min
    return noon, decl


def compute_prayer_times(day: date, fajr_angle: float = 16.0, isha_angle: float = 15.0) -> dict[str, datetime]:
    """Offline astronomical fallback for Tashkent (Hanafi Asr)."""
    noon, decl = _solar_minutes(day)
    lat = math.radians(LAT)

    def hour_angle_minutes(altitude_deg: float) -> float:
        a = math.radians(altitude_deg)
        cos_h = (math.sin(a) - math.sin(lat) * math.sin(decl)) / (math.cos(lat) * math.cos(decl))
        cos_h = max(-1.0, min(1.0, cos_h))
        return math.degrees(math.acos(cos_h)) * 4

    asr_alt = math.degrees(math.atan(1 / (2 + math.tan(abs(lat - decl)))))  # shadow factor 2 (Hanafi)
    minutes = {
        "Bomdod": noon - hour_angle_minutes(-fajr_angle),
        "Peshin": noon + 1,
        "Asr": noon + hour_angle_minutes(asr_alt),
        "Shom": noon + hour_angle_minutes(-0.833),
        "Xufton": noon + hour_angle_minutes(-isha_angle),
    }
    midnight = datetime(day.year, day.month, day.day, tzinfo=TZ)
    return {name: midnight + timedelta(minutes=round(m)) for name, m in minutes.items()}


_LABELS = {
    "Bomdod": ("bomdod", "tong", "saharlik", "fajr"),
    "Peshin": ("peshin", "dhuhr", "zuhr"),
    "Asr": ("asr",),
    "Shom": ("shom", "iftor", "maghrib"),
    "Xufton": ("xufton", "hufton", "isha"),
}


def _times_from_json(payload: Any, day: date) -> dict[str, datetime] | None:
    """islomapi.uz-style JSON: {"times": {"tong_saharlik": "06:12", "peshin": ..., "shom_iftor": ..., "hufton": ...}}"""
    times = payload.get("times") if isinstance(payload, dict) else None
    if not isinstance(times, dict):
        return None
    found: dict[str, datetime] = {}
    for name, labels in _LABELS.items():
        for key, value in times.items():
            if any(key.lower().startswith(label) for label in labels) and _HM_RE.match(str(value).strip()):
                found[name] = _at(day, _check_hm(value))
                break
    return found if len(found) == 5 else None


def _times_from_html(html: str, day: date) -> dict[str, datetime] | None:
    """Last-resort scrape of the islom.uz page: label followed by an HH:MM time."""
    text = re.sub(r"<[^>]+>", " ", html)
    found: dict[str, datetime] = {}
    for name, labels in _LABELS.items():
        pattern = r"(?:%s)[^0-9]{0,60}?([01]?\d|2[0-3]):([0-5]\d)" % "|".join(labels)
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            found[name] = _at(day, "%02d:%s" % (int(match.group(1)), match.group(2)))
    return found if len(found) == 5 else None


def _plausible(times: dict[str, datetime]) -> bool:
    ordered = [times[name] for name in PRAYERS]
    return all(a < b for a, b in zip(ordered, ordered[1:])) and ordered[0].hour < 9 and ordered[-1].hour >= 17


async def _fetch_online(day: date) -> dict[str, datetime] | None:
    timeout = aiohttp.ClientTimeout(total=8)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        json_url = "https://islomapi.uz/api/daily?region=Toshkent&month=%d&day=%d" % (day.month, day.day)
        try:
            async with session.get(json_url) as resp:
                if resp.status == 200:
                    times = _times_from_json(await resp.json(content_type=None), day)
                    if times and _plausible(times):
                        return times
        except Exception as exc:
            log.warning("islomapi.uz prayer lookup failed: %s", exc)
        try:
            async with session.get("https://islom.uz/") as resp:
                if resp.status == 200:
                    times = _times_from_html(await resp.text(), day)
                    if times and _plausible(times):
                        return times
        except Exception as exc:
            log.warning("islom.uz prayer lookup failed: %s", exc)
    return None


def _read_cache() -> dict[str, Any]:
    try:
        with open(PRAYER_CACHE_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _write_cache(cache: dict[str, Any], today: date) -> None:
    keep_from = (today - timedelta(days=7)).isoformat()
    cache = {k: v for k, v in cache.items() if k >= keep_from}
    try:
        fd, tmp = tempfile.mkstemp(dir=_HERE, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
        os.replace(tmp, PRAYER_CACHE_PATH)
    except OSError as exc:
        log.warning("could not write prayer cache: %s", exc)


_fallback_until: dict[str, datetime] = {}
_fallback_memory: dict[str, dict[str, datetime]] = {}


async def get_prayer_times(day: date | None = None) -> dict[str, Any]:
    """{"times": {name: datetime}, "source": "islom.uz|cache|astronomical"}; cached per date."""
    day = day or datetime.now(TZ).date()
    iso = day.isoformat()
    cache = await asyncio.to_thread(_read_cache)
    if iso in cache:
        times = {n: _at(day, hm) for n, hm in cache[iso]["times"].items()}
        return {"times": times, "source": cache[iso].get("source", "cache")}

    online = await _fetch_online(day)
    if online:
        cache[iso] = {"times": {n: t.strftime("%H:%M") for n, t in online.items()}, "source": "islom.uz"}
        await asyncio.to_thread(_write_cache, cache, day)
        return {"times": online, "source": "islom.uz"}

    # Offline: use the astronomical calculation, but retry the network after an hour.
    now = datetime.now(TZ)
    if iso not in _fallback_memory or _fallback_until.get(iso, now) <= now:
        _fallback_memory[iso] = compute_prayer_times(day)
        _fallback_until[iso] = now + timedelta(hours=1)
    return {"times": _fallback_memory[iso], "source": "astronomical"}


# --------------------------------------------------------------------------- timeline

def expand_blocks(schedule: dict[str, Any], day: date) -> list[Block]:
    """Template blocks + dynamic transit + one-day overrides for `day` (no prayers/routines)."""
    key = day_key(day)
    override = schedule.get("overrides", {}).get(day.isoformat(), {})
    cancel_ids = set(override.get("cancel_ids", []))
    cancel_types = set(override.get("cancel_types", []))
    out: list[Block] = []

    for b in schedule.get("blocks", []):
        if key not in b.get("days", []) or b["id"] in cancel_ids or b["type"] in cancel_types:
            continue
        start, end = _at(day, b["start"]), _at(day, b["end"])
        if end > start:
            out.append(Block(start, end, b["type"], b.get("label", ""), b["id"]))

    dyn = schedule.get("dynamic_transit", {}).get(key)
    if dyn and "commute_bus" not in cancel_types:
        mins = int(override.get("transit_mins", dyn.get("transit_mins", 60)))
        start = _at(day, dyn["start"])
        arrive = start + timedelta(minutes=mins)
        rest_end = _at(day, dyn["rest_until"])
        out.append(Block(start, arrive, "commute_bus", dyn.get("label", "Yo'l"), "dyn-bus-" + key))
        if rest_end > arrive and "social_rest" not in cancel_types:
            out.append(Block(arrive, rest_end, "social_rest", "Do'stlar bilan dam olish", "dyn-rest-" + key))

    for i, extra in enumerate(override.get("add", [])):
        start, end = _at(day, extra["start"]), _at(day, extra["end"])
        if end > start:
            out.append(Block(start, end, extra["type"], extra.get("label", ""), "ov-%d" % i))
    return out


def prayer_blocks(prayers: dict[str, datetime]) -> list[Block]:
    """30 protected minutes per prayer: 15 min Tahorat (wudu) before Adhan + 15 min Namoz."""
    blocks = []
    for name in PRAYERS:
        adhan = prayers.get(name)
        if adhan is None:
            continue
        blocks.append(
            Block(adhan - timedelta(minutes=WUDU_MINS), adhan + timedelta(minutes=PRAYER_MINS),
                  "prayer_wudu", "%s: Tahorat + Namoz" % name, "prayer-" + name)
        )
    return blocks


def quran_start(schedule: dict[str, Any], day: date, prayers: dict[str, datetime]) -> datetime:
    """Shom + 25 min; moved to 10 min after Arabic class when the recitation would collide with it."""
    cfg = schedule["routines"]["evening_quran"]
    start = prayers["Shom"] + timedelta(minutes=cfg.get("offset_after_shom", 25))
    length = timedelta(minutes=cfg.get("mins", 15))
    for block in expand_blocks(schedule, day):
        if block.type == "arabic" and start < block.end and start + length > block.start:
            start = max(start, block.end + timedelta(minutes=cfg.get("after_arabic_gap", 10)))
    return start


def routine_blocks(schedule: dict[str, Any], day: date, prayers: dict[str, datetime]) -> list[Block]:
    routines = schedule.get("routines", {})
    out: list[Block] = []
    morning = routines.get("morning")
    if morning:
        out.append(Block(_at(day, morning["start"]), _at(day, morning["end"]), "routine", "Ertalabki rutina", "routine-morning"))
    if "evening_quran" in routines and "Shom" in prayers:
        start = quran_start(schedule, day, prayers)
        out.append(Block(start, start + timedelta(minutes=routines["evening_quran"].get("mins", 15)),
                         "routine", "Qur'on tilovati", "routine-quran"))
    night = routines.get("night")
    if night:
        start = _at(day, night["time"])
        out.append(Block(start, start + timedelta(minutes=night.get("mins", 5)), "routine", "Ertangi sumka", "routine-night"))
    return out


def _parse_task_start(value: Any) -> datetime | None:
    """Notion date start -> aware datetime, only when it carries a time of day."""
    text = str(value or "")
    if len(text) <= 10:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=TZ)).astimezone(TZ)


def task_blocks(tasks: list[dict[str, Any]] | None, now: datetime) -> list[Block]:
    """Unfinished Notion tasks explicitly scheduled for a future time today occupy their slot."""
    out = []
    for task in tasks or []:
        start = _parse_task_start(task.get("start"))
        if start is None or task.get("status") == "Done" or start < now or start.date() != now.date():
            continue
        out.append(Block(start, start + timedelta(minutes=max(int(task.get("mins") or 0), 5)),
                         "task", task.get("name", ""), "task-" + str(task.get("id", ""))))
    return out


def _subtract(interval: tuple[datetime, datetime], busy: list[Block]) -> list[tuple[datetime, datetime]]:
    pieces = [interval]
    for block in sorted(busy, key=lambda b: b.start):
        nxt = []
        for lo, hi in pieces:
            if block.end <= lo or block.start >= hi:
                nxt.append((lo, hi))
                continue
            if block.start > lo:
                nxt.append((lo, block.start))
            if block.end < hi:
                nxt.append((block.end, hi))
        pieces = nxt
    return pieces


def compute_slots(
    day: date,
    now: datetime,
    busy: list[Block],
    tags: list[Block],
    day_start: str,
    day_end: str,
    min_slot_mins: int,
) -> list[Slot]:
    """Free desk/phone time from `now` to day end: busy blocks subtracted, then labelled by tag window."""
    lo = max(_at(day, day_start), now.replace(second=0, microsecond=0))
    hi = _at(day, day_end)
    if hi <= lo:
        return []
    golden = [t for t in tags if t.type == "golden_focus"]
    light = [t for t in tags if t.type == "light_study"]

    def tier_at(moment: datetime) -> str:
        if any(t.contains(moment) for t in golden):
            return "golden"
        if any(t.contains(moment) for t in light):
            return "light"
        return "general"

    slots: list[Slot] = []
    for free_lo, free_hi in _subtract((lo, hi), busy):
        points = {free_lo, free_hi}
        for tag in tags:
            for edge in (tag.start, tag.end):
                if free_lo < edge < free_hi:
                    points.add(edge)
        ordered = sorted(points)
        segments: list[list[Any]] = []
        for a, b in zip(ordered, ordered[1:]):
            tier = tier_at(a)
            if segments and segments[-1][2] == tier and segments[-1][1] == a:
                segments[-1][1] = b
            else:
                segments.append([a, b, tier])
        for a, b, tier in segments:
            if (b - a) >= timedelta(minutes=min_slot_mins):
                ctx = CTX_DESK if tier in ("golden", "light") else CTX_LIGHT
                slots.append(Slot("", a, b, tier, ctx))
    return slots


def compute_bus_slots(now: datetime, commutes: list[Block], protected: list[Block], min_mins: int = 15) -> list[Slot]:
    """Bus rides (audio/vocab/theory only) minus prayer buffers, from `now` on."""
    out: list[Slot] = []
    now = now.replace(second=0, microsecond=0)
    for ride in commutes:
        lo = max(ride.start, now)
        if ride.end <= lo:
            continue
        for a, b in _subtract((lo, ride.end), protected):
            if (b - a) >= timedelta(minutes=min_mins):
                out.append(Slot("", a, b, "bus", CTX_BUS))
    return out


def window_at(now: datetime, blocks: list[Block]) -> tuple[str, Block | None]:
    for wtype in WINDOW_PRIORITY:
        hits = [b for b in blocks if b.type == wtype and b.contains(now)]
        if hits:
            return wtype, min(hits, key=lambda b: b.end)
    return "free", None


def build_time_context(
    schedule: dict[str, Any],
    prayers: dict[str, datetime],
    now: datetime,
    tasks: list[dict[str, Any]] | None = None,
    prayer_source: str = "",
) -> tuple[dict[str, Any], list[Slot]]:
    """Pure computation: returns (JSON-able context, slot objects) for `now`."""
    day = now.date()
    template = expand_blocks(schedule, day)
    prayer = prayer_blocks(prayers)
    routines = routine_blocks(schedule, day, prayers)
    tagged = [b for b in template if b.type in TAG_TYPES]
    commutes = [b for b in template if b.type == "commute_bus"]
    scheduled = task_blocks(tasks, now)

    busy = [b for b in template if b.type not in TAG_TYPES] + prayer + routines + scheduled
    free = compute_slots(
        day, now, busy, tagged,
        schedule.get("day_start", "06:00"), schedule.get("day_end", "22:30"),
        int(schedule.get("min_slot_mins", 20)),
    )
    bus = compute_bus_slots(now, commutes, prayer)
    for index, slot in enumerate(free + bus, start=1):
        slot.id = "S%d" % index

    everything = template + prayer + routines
    wtype, active = window_at(now, everything)
    recommended = None
    if wtype == "commute_bus":
        recommended = CTX_BUS
    elif wtype == "golden_focus":
        recommended = CTX_DESK
    elif wtype == "light_study":
        recommended = CTX_DESK
    elif wtype == "free":
        current = next((s for s in free if s.start <= now < s.end), None)
        recommended = current.context if current else None

    upcoming = sorted((b for b in everything if b.start > now and b.type not in TAG_TYPES), key=lambda b: b.start)
    context = {
        "now": now.strftime("%Y-%m-%d %H:%M (%A)"),
        "weekday": day_key(day),
        "window_type": wtype,
        "window_label": active.label if active else "",
        "window_ends": active.end.strftime("%H:%M") if active else None,
        "recommended_context": recommended,
        "prayer_times": {n: prayers[n].strftime("%H:%M") for n in PRAYERS if n in prayers},
        "prayer_source": prayer_source,
        "protected_prayer_blocks": [b.to_dict() for b in prayer],
        "free_slots": [s.to_dict() for s in free],
        "bus_slots": [s.to_dict() for s in bus],
        "total_free_mins": sum(s.minutes for s in free),
        "next_events": [b.to_dict() for b in upcoming[:4]],
        "schedule_today": [b.to_dict() for b in sorted(everything, key=lambda b: b.start)],
    }
    return context, free + bus


# slot objects of the latest computation, so callers that need to place tasks can reuse them
async def get_current_time_context(
    tasks: list[dict[str, Any]] | None = None, now: datetime | None = None
) -> dict[str, Any]:
    """Current window type plus the exact free slots left today (pre-computed, never LLM-derived)."""
    context, _ = await get_time_context_and_slots(tasks, now)
    return context


async def get_time_context_and_slots(
    tasks: list[dict[str, Any]] | None = None, now: datetime | None = None
) -> tuple[dict[str, Any], list[Slot]]:
    now = now or datetime.now(TZ)
    schedule = await asyncio.to_thread(load_schedule)
    prayers = await get_prayer_times(now.date())
    return build_time_context(schedule, prayers["times"], now, tasks, prayers["source"])


# --------------------------------------------------------------------------- task placement

def _compatible(context: str, slot: Slot) -> bool:
    if context == slot.context:
        return True
    return context == CTX_LIGHT and slot.tier in ("light", "general")


def place_tasks(proposed: list[dict[str, Any]], slots: list[Slot]) -> tuple[list[dict[str, Any]], list[str]]:
    """Fit LLM-proposed tasks into real slots. Python decides every start time.

    A task goes to its preferred `slot_id` first, then to any compatible slot; the slot's context must
    match (desk tasks never land on the bus, bus tasks never on the desk). Tasks that do not fit are dropped.
    """
    cursor = {s.id: s.start for s in slots}
    by_id = {s.id: s for s in slots}
    placed: list[dict[str, Any]] = []
    dropped: list[str] = []
    for item in proposed:
        name = str(item.get("task_name") or "").strip()
        context = item.get("context")
        try:
            mins = int(item.get("planned_mins"))
        except (TypeError, ValueError):
            mins = 0
        if not name or context not in CONTEXTS or mins < 5:
            dropped.append(name or "?")
            continue
        mins = min(mins, 180)
        preferred = by_id.get(item.get("slot_id"))
        order = ([preferred] if preferred and _compatible(context, preferred) else []) + [
            s for s in slots if s is not preferred and _compatible(context, s)
        ]
        done = False
        for slot in order:
            start = cursor[slot.id]
            room = int((slot.end - start).total_seconds() // 60)
            if room >= mins:
                use = mins
            elif room >= 20 and slot is order[0]:  # shrink a task rather than lose it
                use = room
            else:
                continue
            end = start + timedelta(minutes=use)
            cursor[slot.id] = end
            placed.append(
                {"task_name": name, "planned_mins": use, "context": context,
                 "start": start, "end": end, "slot_id": slot.id, "goal": item.get("goal", "")}
            )
            done = True
            break
        if not done:
            dropped.append(name)
    return placed, dropped


# --------------------------------------------------------------------------- formatting

def format_slots(time_ctx: dict[str, Any]) -> str:
    lines = []
    for s in time_ctx.get("free_slots", []):
        lines.append("• %s–%s (%d daq) — %s" % (s["start"], s["end"], s["duration_mins"], s["recommended_context"]))
    for s in time_ctx.get("bus_slots", []):
        lines.append("• %s–%s (%d daq) — %s" % (s["start"], s["end"], s["duration_mins"], s["recommended_context"]))
    return "\n".join(lines) if lines else "• Bugun bo'sh oyna qolmadi"


def format_prayers(time_ctx: dict[str, Any]) -> str:
    return " · ".join("%s %s" % (n, t) for n, t in time_ctx.get("prayer_times", {}).items())


def format_placed(placed: list[dict[str, Any]]) -> str:
    return "\n".join(
        "• %s–%s · %s · %s (%d daq)"
        % (p["start"].strftime("%H:%M"), p["end"].strftime("%H:%M"), p["context"], p["task_name"], p["planned_mins"])
        for p in placed
    )


# --------------------------------------------------------------------------- anti-cheat: nazoratchi (proof verifier)

RULES_PATH = os.path.join(_HERE, "rules.json")

ANTI_CHEAT_DEFAULTS: dict[str, Any] = {
    "min_telemetry_ratio": 0.7,
    "repeat_reject_penalty": -10,
    "completion_reward": 5,
    "proof_window_mins": 180,
    "min_proof_text_chars": 20,
    "min_voice_seconds": 3,
    "ibodat_window": {"before_mins": 15, "after_mins": 180},
    "vague_phrases": ["qildim", "bajarildi", "bajardim", "ok", "tayyor", "done", "ha", "bo'ldi", "tugadi"],
    "proof_rules": {},
    "default_proof_rule": "Ish natijasining skrinshoti/rasmi yoki aniq mazmunli qisqa ovozli xabar",
}
MIN_AUDIO_BYTES = 1000  # a Telegram voice note shorter than ~1 s is smaller than this

NAZORATCHI_PROMPT = """
Sen "Nazoratchi" san — Life OS tizimining qattiqqo'l, adolatli anti-cheat tekshiruvchisi.
Vazifang: foydalanuvchi yuborgan dalil (rasm, ovoz yoki matn) haqiqatan ko'rsatilgan vazifa bajarilganini
isbotlaydimi — shuni hal qilish. Foydalanuvchi o'zini aldamasligi uchun sen yordam berasan.

QAT'IY MEZONLAR:
1. Dalil aynan shu vazifa va maqsadga tegishli bo'lishi shart. Boshqa mavzudagi, bo'sh, qorong'i, tasodifiy,
   internetdan olingan (stock) rasm, meme, ish stoli yoki bosh sahifa skrinshoti — RAD.
2. Matn aniq mazmunga ega bo'lishi kerak: nima qilindi, nima o'rganildi, qanday natija. "qildim", "bajarildi",
   "ok", umumiy va mazmunsiz gaplar — RAD.
3. Ovozli xabarda haqiqiy mazmun eshitilishi kerak (masalan, arab tili uchun kamida 3 ta o'rganilgan so'z yoki gap,
   ingliz tili uchun aniq xulosa). Jimlik, shovqin, "qildim" deyish — RAD.
4. ML & Career: kod, terminal/notebook natijasi, grafik, model metrikasi yoki to'g'ri formatdagi GitHub commit
   havolasi (github.com/<user>/<repo>/commit/<sha>) qabul qilinadi.
5. Shubha bo'lsa — RAD et va nima yetishmayotganini aniq ayt. Hech qachon yumshoqlik qilma.

Faqat JSON qaytar: {"approved": true yoki false, "reason": "o'zbek tilida 1-2 qisqa gap"}
"""

_ai_client = None


def load_rules(path: str | None = None) -> dict[str, Any]:
    """The whole rules.json as a dict ({} when missing or invalid). Read on every call: it is tiny."""
    try:
        with open(path or RULES_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        log.warning("rules.json unreadable (%s): defaults in use", exc)
        return {}


def load_anti_cheat_rules(path: str | None = None) -> dict[str, Any]:
    """The `anti_cheat` section of rules.json merged over safe defaults."""
    rules = json.loads(json.dumps(ANTI_CHEAT_DEFAULTS))
    section = load_rules(path).get("anti_cheat")
    if isinstance(section, dict):
        rules.update(section)
    return rules


def proof_rule_for(goal: str | None, rules: dict[str, Any] | None = None) -> str:
    rules = rules or load_anti_cheat_rules()
    return (rules.get("proof_rules") or {}).get(goal or "") or rules.get("default_proof_rule") or ""


def _normalize_text(text: str) -> str:
    text = re.sub(r"[\u2018\u2019\u02bb\u02bc`]", "'", text or "")
    return re.sub(r"\s+", " ", text).strip().lower()


def precheck_proof(
    text: str | None = None,
    image_bytes: bytes | None = None,
    audio_bytes: bytes | None = None,
    audio_seconds: int | None = None,
    rules: dict[str, Any] | None = None,
) -> str | None:
    """Deterministic first filter (no AI). Returns a rejection reason, or None when the proof may go to the AI."""
    rules = rules or load_anti_cheat_rules()
    if image_bytes is not None:
        return None if len(image_bytes) > 0 else "Rasm bo'sh yoki yuklanmadi."
    if audio_bytes is not None:
        if len(audio_bytes) < MIN_AUDIO_BYTES:
            return "Ovozli xabar bo'sh yoki juda qisqa."
        min_secs = int(rules.get("min_voice_seconds") or 0)
        if audio_seconds is not None and audio_seconds < min_secs:
            return "Ovozli xabar juda qisqa (kamida %d soniya, aniq mazmun bilan)." % min_secs
        return None
    cleaned = _normalize_text(text or "")
    if not cleaned:
        return "Dalil yuborilmadi."
    vague = {_normalize_text(p) for p in rules.get("vague_phrases") or []}
    if cleaned.rstrip("!.") in vague:
        return "Mazmunsiz javob (\"%s\") dalil emas. Nima qilganingizni aniq yozing." % (text or "").strip()[:30]
    min_chars = int(rules.get("min_proof_text_chars") or 0)
    if len(cleaned) < min_chars:
        return "Matn juda qisqa (kamida %d belgi). Aniq natijani yozing." % min_chars
    return None


def _get_ai_client():
    global _ai_client
    if _ai_client is None:
        from google import genai

        _ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
    return _ai_client


async def verify_task_proof(
    goal: str | None,
    task_title: str,
    text: str | None = None,
    image_bytes: bytes | None = None,
    audio_bytes: bytes | None = None,
    mime_type: str | None = None,
    audio_seconds: int | None = None,
    ai_client: Any = None,
) -> dict[str, Any]:
    """Nazoratchi: strict AI check of a proof (gemini-3.5-flash). Returns {"approved": bool, "reason": str}.

    Vague text, empty images and empty/too-short audio are rejected before any AI call. When the AI itself
    fails, the result carries "error": True so the caller neither logs a rejection nor applies a penalty.
    """
    rules = load_anti_cheat_rules()
    reason = precheck_proof(text, image_bytes, audio_bytes, audio_seconds, rules)
    if reason:
        return {"approved": False, "reason": reason}

    from google.genai import types

    from ai_service import generate_ai_response, parse_json

    instruction = (
        "Vazifa: «%s»\nMaqsad: %s\nTalab qilinadigan dalil: %s\n"
        % (task_title, goal or "aniqlanmagan", proof_rule_for(goal, rules))
    )
    contents: list[Any] = []
    if image_bytes is not None:
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type=mime_type or "image/jpeg"))
        instruction += "Dalil turi: rasm/skrinshot."
    elif audio_bytes is not None:
        contents.append(types.Part.from_bytes(data=audio_bytes, mime_type=mime_type or "audio/ogg"))
        instruction += "Dalil turi: ovozli xabar. Avval nimani eshitganingni aniqla, keyin baho ber."
    else:
        instruction += "Dalil turi: matn."
    if text:
        instruction += "\nFoydalanuvchi matni/izohi: «%s»" % text.strip()[:1500]
    contents.append(instruction)

    try:
        answer = await generate_ai_response(
            ai_client or _get_ai_client(), contents, system=NAZORATCHI_PROMPT,
            deep_strategy=True, json_mode=True, temperature=0.0,
        )
        data = parse_json(answer)
    except Exception as exc:
        log.exception("verify_task_proof failed")
        return {"approved": False, "reason": "Nazoratchi hozir javob bermadi (%s). Dalilni qayta yuboring." % type(exc).__name__, "error": True}
    approved = data.get("approved") is True  # anything but a literal true is a rejection
    reason = str(data.get("reason") or "").strip()[:400]
    if not reason:
        reason = "Dalil tasdiqlandi." if approved else "Dalil vazifaga mos kelmadi."
    return {"approved": approved, "reason": reason}


# --------------------------------------------------------------------------- 4-role AI agent

AGENT_ROLES = ("strateg", "nazoratchi", "xulosa", "kotib")
AGENT_DEFAULT_MESSAGES = {
    "strateg": "Bugunning qolgan qismi uchun nima qilishim kerak?",
    "nazoratchi": "Bugungi holatimni tekshir.",
    "xulosa": "Bugungi kunga xulosa yoz.",
    "kotib": "",
}
# strateg and xulosa think (gemini-3.5-flash, falling back to flash-lite); nazoratchi and kotib are quick.
AGENT_DEEP = {"strateg": True, "nazoratchi": False, "xulosa": True, "kotib": False}

AGENT_COMMON = """
Sen Life OS shaxsiy hayot tizimining AI yordamchisisan. Foydalanuvchi: talaba, ML karyerasiga o'tayotgan.
Javob doim o'zbek tilida, juda qisqa va aniq. Markdown ishlatma.
FAQAT 5 ta haqiqiy maqsad bor: ML & Career, Ibodat va Intizom, Arab Tili, Universitet (80/20), Texnik Ingliz tili.
Notion — neytral yordamchi vosita (na maqsad, na chalg'ish, kunlik limiti yo'q). Boshqa maqsad o'ylab topma.
Ish joyidagi (workplace) ma'lumotlar yoki inventar yozuvlarini hech qachon yuritma: ish vaqti shunchaki "band".
Vaqtni o'zing hisoblama: faqat berilgan `free_slots`, `bus_slots`, `protected_prayer_blocks` va raqamlardan foydalan.
"""

AGENT_PROMPTS = {
    "strateg": AGENT_COMMON + """
ROLING: Strateg. Namoz (tahorat bilan), ish, universitet va yo'l (avtobus/piyoda) vaqtlarini hisobga olib,
bugunning qolgan qismi uchun real reja ber. O'qish vazifasi faqat `curriculum_next` (curriculum.json dagi
navbatdagi BITTA "pending" mavzu) dan olinadi — tasodifiy mavzu o'ylab topma. `gear` 2 bo'lsa faqat 1 ta asosiy
vazifa + 10 daq yo'l quiz + 5 vaqt namoz; `gear` 1 bo'lsa faqat 5 daqiqalik minimal ro'yxat. Eng yaqin
`deadlines` dan birini bir qatorda eslat. Namoz bloklariga vazifa qo'yma. Avtobus oynasi — arab tili
lug'ati yoki universitet nazariyasi (telefon), hech qachon kompyuter vazifasi emas. Oltin fokus oynasi — ML.
Format: 2-4 ta qisqa band (vaqt oralig'i — maqsad — nima qilish), oxirida bitta "Hozir boshla: ..." qatori.
""",
    "nazoratchi": AGENT_COMMON + """
ROLING: Nazoratchi. Qisqa, qat'iy hisob-kitob (4 qatordan oshma): 1) raqamlar (fokus/norma, chalg'ish/limit,
ochiq [!] vazifa, rad etilgan dalillar), 2) hukm (yetarli yoki yetarli emas), 3) bitta aniq buyruq.
Bahona qabul qilma, lekin haqorat qilma.
""",
    "xulosa": AGENT_COMMON + """
ROLING: Xulosa. Kun yakuni. Aynan 3 qator yoz:
✅ G'alaba: bitta eng yaxshi natija
⚠️ To'siq: bitta asosiy muammo
🔧 Ertaga: bitta aniq tuzatish
So'ng 4-qator: "🛡 Rad etilgan dalillar: N ta" (N — ma'lumotdagi `rejected_proofs`). Boshqa narsa yozma.
""",
    "kotib": AGENT_COMMON + """
ROLING: Kotib. Foydalanuvchi xabaridan tez va aniq amallarni chiqar (vazifa va jadval yozuvchisi).
Muhim: "bajardim/tugatdim" degan da'vo ham faqat complete_task amali; uni tizim alohida tekshiradi (anti-cheat),
sen hech qachon vazifani o'zing "Done" deb tasdiqlama va token yozuvi qo'shma.
Faqat shu JSON formatda javob ber:
{
  "actions": [
    {"type": "add_task", "task_name": "...", "planned_mins": 45, "context": "Kompyuter-Fokus | Yo'lda-Avtobus | Telefon-Yengil", "status": "To Do"},
    {"type": "complete_task", "page_id": "...", "task_name": "...", "actual_mins": 60},
    {"type": "update_schedule", "op": "cancel | add | set_time | set_transit", "scope": "today | permanent",
     "day": "mon|tue|wed|thu|fri|sat|sun yoki null",
     "block_type": "work | university | arabic | commute_bus | walking | golden_focus | light_study | social_rest",
     "start": "HH:MM", "end": "HH:MM", "label": "", "minutes": 50},
    {"type": "add_reward", "title": "real hayotdagi mukofot", "xp_cost": 500},
    {"type": "edit_reward", "reward_id": 3, "title": "yangi nom yoki null", "xp_cost": 900, "active": true},
    {"type": "add_curriculum_item", "goal": "ML & Career | Arab Tili | Universitet (80/20) | Texnik Ingliz tili | Ibodat va Intizom",
     "title": "aniq kichik mavzu", "week": "keyingi hafta yoki null", "source": "masalan scikit-learn docs yoki null"},
    {"type": "mark_curriculum_done", "item_id": "ml-002 yoki null", "title": "mavzu nomining qismi yoki null", "goal": "maqsad yoki null"}
  ],
  "coach_reply": "1 qisqa gap: nima yozildi"
}
page_id faqat berilgan `today_tasks` ro'yxatidan olinadi. reward_id faqat `rewards` ro'yxatidan.
Mukofotlar — real hayotdagi narsalar (kofe, kino, kitob); XP narxini foydalanuvchi aytganidek yoz.
O'quv mavzusi qo'shishda bir nechta mavzu aytilsa, har biri alohida add_curriculum_item bo'lsin; havola (URL) o'ylab topma.
Amal kerak bo'lmasa "actions" bo'sh bo'lsin.
""",
}


def _compact_dashboard(data: dict[str, Any]) -> dict[str, Any]:
    """The part of get_dashboard_data() an agent needs (no 90-day heatmap, no per-app chart data)."""
    today = data.get("today") or {}
    streak = data.get("streak") or {}
    return {
        "locked": data.get("locked"), "lock_reason": data.get("lock_reason"), "pending_task": data.get("pending_task"),
        "balance": data.get("balance"),
        "today": {k: today.get(k) for k in (
            "focus_mins", "distract_mins", "commute_walking_mins", "commute_bus_mins", "goal_mins",
            "requirement", "max_distract_mins", "tasks", "streak_rules")},
        "weekly_goals": [{k: g.get(k) for k in ("goal", "actual", "target")} for g in data.get("weekly_goals") or []],
        "streak": {k: streak.get(k) for k in ("current_streak", "best_streak", "freeze_shields", "max_freeze_shields")},
        "device_health": data.get("device_health"),
    }


async def build_agent_context(role: str) -> dict[str, Any]:
    """Live data for a role (lazy imports: strategist stays importable without Notion/anti-cheat)."""
    import notion_service as ns

    if role == "strateg":
        ctx = await ns.get_strategist_context()
        time_ctx, _ = await get_time_context_and_slots(ctx.get("today_tasks"))
        import curriculum
        import growth

        admin = int(os.getenv("ADMIN_ID", "0") or 0)
        return {"now": time_ctx["now"], "time": time_ctx, "strategist": ctx,
                "curriculum_next": await asyncio.to_thread(curriculum.next_item),
                "deadlines": await asyncio.to_thread(growth.nearest_deadlines, 2),
                "gear": await asyncio.to_thread(growth.get_gear, admin)}
    import curriculum
    import growth

    if role == "kotib":
        tasks = await ns.get_today_tasks(include_future=False)
        return {"today_tasks": [{k: t.get(k) for k in ("id", "name", "status", "mins", "context")} for t in tasks],
                "rewards": await asyncio.to_thread(growth.list_rewards, False),
                "curriculum_next": await asyncio.to_thread(curriculum.next_per_goal)}
    import anti_cheat

    data = _compact_dashboard(await ns.get_dashboard_data())
    data["rejected_proofs"] = await asyncio.to_thread(anti_cheat.rejected_today, ns.token_day())
    return data


async def run_agent(
    role: str,
    user_message: str = "",
    ai_client: Any = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one of the four agent roles. Returns {"role", "reply", "actions"} (+ "error" when the AI failed).

    strateg    — time-aware plan around prayer/work/university/commute (deep model).
    nazoratchi — short, firm accountability check (fast model).
    xulosa     — 1 win, 1 bottleneck, 1 fix for tomorrow + today's anti-cheat rejection count (deep model).
    kotib      — fast task/schedule logger: returns structured `actions` for the caller to execute through
                 the anti-cheat gate (fast model, JSON).
    `context` replaces the live data (the 22:15 audit passes its own numbers).
    """
    role = (role or "").strip().lower()
    if role not in AGENT_ROLES:
        raise ValueError("unknown agent role %r (expected one of %s)" % (role, ", ".join(AGENT_ROLES)))
    from ai_service import generate_ai_response, parse_json

    try:
        if context is None:
            context = await build_agent_context(role)
        message = (user_message or "").strip() or AGENT_DEFAULT_MESSAGES[role]
        prompt = "%s\n\nMA'LUMOT (jonli, JSON):\n%s\n\nFOYDALANUVCHI: %s" % (
            AGENT_PROMPTS[role], json.dumps(context, ensure_ascii=False, default=str), message)
        text = await generate_ai_response(
            ai_client or _get_ai_client(), [prompt], deep_strategy=AGENT_DEEP[role], json_mode=(role == "kotib"),
        )
        if role == "kotib":
            data = parse_json(text)
            actions = [a for a in (data.get("actions") or []) if isinstance(a, dict)]
            return {"role": role, "reply": str(data.get("coach_reply") or "").strip(), "actions": actions}
        return {"role": role, "reply": text.strip(), "actions": []}
    except Exception as exc:
        log.exception("agent %s failed", role)
        return {"role": role, "reply": "", "actions": [], "error": "%s: %s" % (type(exc).__name__, exc)}


# --------------------------------------------------------------------------- 🔪 task slicer

SLICE_PROMPT = """Sen vazifani mayda, ishqalanishsiz qadamlarga bo'luvchi yordamchisan (prokrastinatsiyaga qarshi).
Vazifa: {title}
Maqsad: {goal}
Rejalangan vaqt: {mins} daqiqa
3-5 ta juda aniq, jismoniy harakat bilan boshlanadigan qadam yoz (o'zbek tilida, har biri 1 qisqa gap).
Har qadam 5-15 daqiqa. 1-qadam 5 daqiqadan oshmasin va eng oson bo'lsin (masalan aniq faylni yoki sahifani ochish).
Havola (URL) o'ylab topma. Faqat JSON:
{{"steps": [{{"text": "...", "est_mins": 5}}]}}"""

_FALLBACK_STEPS = {
    "ML & Career": (
        ("Loyiha papkasi va kerakli notebook/faylni och", 5),
        ("Bugungi kichik maqsadni 1 qatorda fayl boshiga yoz", 5),
        ("Eng birinchi kod blokini yoz va ishga tushir", 10),
        ("Natijani tekshir va qisqa izoh qoldir", 10),
        ("O'zgarishlarni saqla va commit qil", 5),
    ),
    "Arab Tili": (
        ("Daftar yoki Quizlet to'plamini och", 5),
        ("5 ta so'zni ovoz chiqarib o'qi", 5),
        ("5 ta so'zni yopib, yoddan yoz", 10),
        ("Xato qilinganlarni yana 2 marta takrorla", 5),
    ),
    "Universitet (80/20)": (
        ("LMS/HEMIS'dagi kerakli mavzu yoki topshiriqni och", 5),
        ("Mavzuning sarlavhalarini ko'zdan kechir", 5),
        ("Eng muhim 20% qismni konspekt qil", 15),
        ("3 ta asosiy fikrni o'z so'zlaring bilan yoz", 10),
    ),
    "Texnik Ingliz tili": (
        ("Inglizcha hujjat yoki savol sahifasini och", 5),
        ("Birinchi bo'limni o'qi va 3 ta yangi atamani yoz", 10),
        ("1 daqiqa inglizcha qisqa xulosa ayt", 5),
    ),
    "Ibodat va Intizom": (
        ("Tahorat ol va joyni tayyorla", 5),
        ("Ibodat yoki rutinaning birinchi qismini bajar", 10),
        ("Qolgan qismini yakunla va belgilab qo'y", 5),
    ),
}
_GENERIC_STEPS = (
    ("Vazifa uchun kerakli fayl, sahifa yoki daftarni och", 5),
    ("Eng birinchi kichik qismni bajar", 10),
    ("Keyingi qismni davom ettir", 10),
    ("Natijani tekshir va yakunla", 5),
)


def fallback_micro_steps(task_title: str, goal: str, planned_mins: int) -> list[dict[str, Any]]:
    """Deterministic 3-5 steps when the AI is unavailable (step 1 always <= 5 min)."""
    template = _FALLBACK_STEPS.get(goal) or _GENERIC_STEPS
    steps = [{"text": text, "est_mins": mins} for text, mins in template]
    if int(planned_mins or 0) <= 15:
        steps = steps[:3]
    return _validate_steps(steps) or [{"text": t, "est_mins": m} for t, m in _GENERIC_STEPS]


def _validate_steps(raw: Any) -> list[dict[str, Any]]:
    """3-5 non-empty steps; est_mins clamped to 5-15; the first step at most 5 minutes."""
    if not isinstance(raw, list):
        return []
    steps = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()[:200]
        if not text:
            continue
        try:
            mins = int(item.get("est_mins") or 5)
        except (TypeError, ValueError):
            mins = 5
        steps.append({"text": text, "est_mins": max(5, min(15, mins))})
    steps = steps[:5]
    if len(steps) < 3:
        return []
    steps[0]["est_mins"] = 5
    return steps


async def slice_task_into_steps(
    task_title: str, goal: str, planned_mins: int, ai_client: Any = None,
) -> list[dict[str, Any]]:
    """3-5 tiny, frictionless steps for a task (fast model, JSON); deterministic fallback on any failure."""
    from ai_service import generate_ai_response, parse_json

    try:
        text = await generate_ai_response(
            ai_client or _get_ai_client(),
            [SLICE_PROMPT.format(title=task_title, goal=goal or "-", mins=int(planned_mins or 30))],
            deep_strategy=False, json_mode=True,
        )
        steps = _validate_steps(parse_json(text).get("steps"))
        if steps:
            return steps
        log.warning("slicer returned unusable steps for %r; using fallback", task_title)
    except Exception:
        log.exception("task slicing failed for %r; using fallback", task_title)
    return fallback_micro_steps(task_title, goal, planned_mins)


# --------------------------------------------------------------------------- vocabulary extraction

VOCAB_PROMPT = """Foydalanuvchi yangi so'zlarni yubordi (matn, ovoz yoki daftar rasmi).
Har bir so'z juftini chiqar: front — o'rganilayotgan til (arabcha yoki inglizcha) so'z, back — o'zbekcha ma'nosi,
example — bo'lsa qisqa misol, aks holda "". lang: "ar" (arabcha) yoki "en" (inglizcha).
Faqat aniq ko'rinayotgan/aytilgan juftlarni yoz, o'ylab topma. Faqat JSON:
{"pairs": [{"front": "...", "back": "...", "example": "", "lang": "ar"}]}"""


async def extract_vocab_pairs(
    text: str | None = None, image_bytes: bytes | None = None, audio_bytes: bytes | None = None,
    mime_type: str | None = None, ai_client: Any = None,
) -> list[dict[str, str]]:
    """Word pairs from text / a photo of notes / a voice note (fast model). Text falls back to a line parser."""
    from ai_service import generate_ai_response, parse_json

    contents: list[Any] = []
    if image_bytes is not None or audio_bytes is not None:
        from google.genai import types

        if image_bytes is not None:
            contents.append(types.Part.from_bytes(data=image_bytes, mime_type=mime_type or "image/jpeg"))
        if audio_bytes is not None:
            contents.append(types.Part.from_bytes(data=audio_bytes, mime_type=mime_type or "audio/ogg"))
    contents.append(VOCAB_PROMPT + ("\n\nMATN: %s" % text if text else ""))
    try:
        data = parse_json(await generate_ai_response(
            ai_client or _get_ai_client(), contents, deep_strategy=False, json_mode=True))
        pairs = [p for p in (data.get("pairs") or []) if isinstance(p, dict) and p.get("front") and p.get("back")]
        if pairs:
            return pairs
    except Exception:
        log.exception("vocab extraction failed")
    if text:
        import vocab

        return vocab.parse_pairs_text(text)
    return []

