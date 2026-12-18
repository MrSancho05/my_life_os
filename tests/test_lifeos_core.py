from __future__ import annotations

"""Core anti-cheat tests: telemetry gate threshold, proof requests and the repeat-rejection penalty.

Runs offline: Notion calls are replaced by fakes and telemetry.db is a temporary file.
"""

import asyncio
import json
import os
import sys
from datetime import datetime

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import anti_cheat  # noqa: E402
import notion_service as ns  # noqa: E402
import strategist  # noqa: E402

ADMIN = 4242
ML_TASK = {"id": "11111111-2222-3333-4444-555555555555", "name": "Kaggle: XGBoost baseline", "status": "To Do",
           "mins": 60, "context": "Kompyuter-Fokus", "start": None, "goal": None}
ARAB_TASK = {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "name": "Quizlet: 15 ta so'z", "status": "To Do",
             "mins": 30, "context": "Telefon-Yengil", "start": None, "goal": None}


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeNotion:
    def __init__(self, tasks):
        self.tasks = [dict(t) for t in tasks]
        self.updates = []
        self.tokens = []

    async def get_today_tasks(self, include_future=True):
        return [dict(t) for t in self.tasks]

    async def update_task_status(self, page_id, status="Done", actual_mins=0, proof_note=""):
        self.updates.append((page_id, status, proof_note))
        for t in self.tasks:
            if t["id"] == page_id:
                t["status"] = status

    async def add_token_or_penalty(self, reason, entry_type, minutes, date_str=None):
        self.tokens.append((entry_type, ns.signed_token_minutes(entry_type, minutes), reason))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ns, "TELEMETRY_DB_PATH", str(tmp_path / "telemetry.db"))
    monkeypatch.setattr(ns, "_db_ready", False)
    monkeypatch.setattr(anti_cheat, "_gate_lock", None)
    fake = FakeNotion([ML_TASK, ARAB_TASK])
    monkeypatch.setattr(ns, "get_today_tasks", fake.get_today_tasks)
    monkeypatch.setattr(ns, "update_task_status", fake.update_task_status)
    monkeypatch.setattr(ns, "add_token_or_penalty", fake.add_token_or_penalty)
    return fake


def add_focus(goal, minutes, day=None):
    day = day or ns.token_day()
    ns._ensure_db()
    with ns.closing(ns._connect()) as conn:
        with conn:
            conn.execute(
                "INSERT INTO activity_logs (ts, date_str, device, app, window_title, category, goal_name, minutes)"
                " VALUES (?, ?, 'pc', 'code.exe', '', 'focus', ?, ?)",
                (datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S"), day, goal, minutes),
            )


def log_rows():
    with ns.closing(ns._connect()) as conn:
        return conn.execute("SELECT task_id, goal, method, result FROM verification_log ORDER BY id").fetchall()


# --------------------------------------------------------------------------- rules.json

def test_rules_json_anti_cheat_section():
    with open(os.path.join(ROOT, "rules.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)["anti_cheat"]
    assert cfg["min_telemetry_ratio"] == 0.7
    assert cfg["repeat_reject_penalty"] == -5 and cfg["repeat_reject_threshold"] == 3
    assert cfg["unfinished_penalty"] == 0 and cfg["ai_proof_min_planned_mins"] == 45
    assert set(cfg["proof_rules"]) == set(ns.GOALS)


# --------------------------------------------------------------------------- layer 1: telemetry threshold

@pytest.mark.parametrize("planned,logged,approved", [
    (60, 42, True),    # exactly 70%
    (60, 60, True),
    (60, 41, False),   # just below 70%
    (30, 21, True),
    (30, 20, False),
    (0, 0, False),     # some work must exist
    (0, 1, True),
])
def test_gate_threshold(planned, logged, approved):
    gate = anti_cheat.evaluate_gate(planned, logged, 0.7)
    assert gate["approved"] is approved
    assert gate["required_mins"] == max(1, -(-planned * 7 // 10))


def test_at_least_70_percent_auto_approves(env):
    add_focus(ns.GOAL_ML, 45)
    out = run(anti_cheat.request_completion(ML_TASK["id"], ADMIN))
    assert out["ok"] is True and out["status"] == "approved" and out["method"] == "telemetry"
    assert (out["logged_mins"], out["required_mins"]) == (45, 42)
    assert env.updates and env.updates[0][:2] == (ML_TASK["id"], "Done")
    assert ("Mukofot Tokeni", 5) == env.tokens[0][:2]
    assert log_rows() == [(ML_TASK["id"], ns.GOAL_ML, "telemetry", "approved")]
    assert anti_cheat.get_pending_proof(ADMIN) is None


def test_below_70_percent_requires_proof(env):
    add_focus(ns.GOAL_ML, 41)
    add_focus(ns.GOAL_ARAB, 100)  # another goal's minutes never count for ML
    out = run(anti_cheat.request_completion(ML_TASK["id"], ADMIN))
    assert out["ok"] is False and out["status"] == "proof_required"
    assert (out["logged_mins"], out["required_mins"]) == (41, 42)
    assert "41/42" in out["message"]
    assert env.updates == [] and env.tokens == []  # NOT marked Done, no reward
    pending = anti_cheat.get_pending_proof(ADMIN)
    assert pending["task_id"] == ML_TASK["id"] and pending["goal"] == ns.GOAL_ML
    assert log_rows() == []


def test_minutes_cannot_approve_two_tasks(env):
    second = dict(ML_TASK, id="99999999-2222-3333-4444-555555555555", name="ML: model tuning")
    env.tasks.append(second)
    add_focus(ns.GOAL_ML, 60)
    assert run(anti_cheat.request_completion(ML_TASK["id"], ADMIN))["status"] == "approved"
    out = run(anti_cheat.request_completion(second["id"], ADMIN))
    assert out["status"] == "proof_required" and out["logged_mins"] == 0


def test_double_tap_is_idempotent(env):
    add_focus(ns.GOAL_ML, 60)
    run(anti_cheat.request_completion(ML_TASK["id"], ADMIN))
    env.tasks[0]["status"] = "To Do"  # Notion read lagging behind the write
    out = run(anti_cheat.request_completion(ML_TASK["id"], ADMIN))
    assert out["status"] == "already_done" and len(env.tokens) == 1


def test_ibodat_honest_confirmation_only_inside_window(env):
    now = datetime(2026, 12, 17, 18, 0, tzinfo=ns.TZ)
    inside = {"id": "cccccccc-0000-0000-0000-000000000001", "name": "Shom namozi + Qur'on", "status": "To Do",
              "mins": 15, "context": "", "start": "2026-12-17T17:30:00+05:00", "goal": None}
    outside = dict(inside, id="cccccccc-0000-0000-0000-000000000002", start="2026-12-17T08:00:00+05:00")
    env.tasks.extend([inside, outside])
    ok = run(anti_cheat.request_completion(inside["id"], ADMIN, now=now))
    assert ok["status"] == "approved" and ok["method"] == "honest"
    late = run(anti_cheat.request_completion(outside["id"], ADMIN, now=now))
    assert late["ok"] is False and late["status"] == "rejected"
    assert anti_cheat.get_pending_proof(ADMIN) is None  # Ibodat never waits for heavy proof


# --------------------------------------------------------------------------- layer 3: proofs + penalty counter

def test_vague_text_rejected_before_ai():
    for text in ("qildim", "Bajarildi!", "ok", "tayyor", "short text"):
        assert strategist.precheck_proof(text=text) is not None
    assert strategist.precheck_proof(text="Bugun 15 ta so'z: kitab, qalam, maktab, uy, suv va boshqalar") is None
    assert strategist.precheck_proof(audio_bytes=b"") is not None
    assert strategist.precheck_proof(image_bytes=b"") is not None
    assert run(strategist.verify_task_proof(ns.GOAL_ML, "X", text="qildim"))["approved"] is False


@pytest.mark.parametrize("count,penalize", [(0, False), (1, False), (2, False), (3, True), (4, True)])
def test_should_penalize(count, penalize):
    assert anti_cheat.should_penalize(count) is penalize          # only from the 3rd deliberate rejection


def test_repeat_rejection_penalty(env, monkeypatch):
    run(anti_cheat.request_completion(ML_TASK["id"], ADMIN))  # 60 min, no telemetry -> heavy proof_required
    assert anti_cheat.get_pending_proof(ADMIN)["task_id"] == ML_TASK["id"]

    async def reject(*args, **kwargs):
        return {"approved": False, "reason": "Rasm vazifaga tegishli emas."}

    monkeypatch.setattr(strategist, "verify_task_proof", reject)
    first = run(anti_cheat.handle_proof(ADMIN, image_bytes=b"\x89PNG..."))
    assert first["status"] == "rejected" and first["rejections"] == 1 and first["penalty"] == 0
    assert env.tokens == []
    second = run(anti_cheat.handle_proof(ADMIN, image_bytes=b"\x89PNG..."))
    assert second["rejections"] == 2 and second["penalty"] == 0 and env.tokens == []
    third = run(anti_cheat.handle_proof(ADMIN, image_bytes=b"\x89PNG..."))
    assert third["rejections"] == 3 and third["penalty"] == 5
    assert env.tokens == [("Jazo-Cheklov", -5, env.tokens[0][2])]
    assert anti_cheat.rejected_today(ns.token_day()) == 3
    assert anti_cheat.get_pending_proof(ADMIN) is not None  # still waiting for a real proof

    async def approve(*args, **kwargs):
        return {"approved": True, "reason": "Quizlet natijasi ko'rinmoqda."}

    monkeypatch.setattr(strategist, "verify_task_proof", approve)
    done = run(anti_cheat.handle_proof(ADMIN, image_bytes=b"\x89PNG..."))
    assert done["status"] == "approved" and done["method"] == "ai_photo"
    assert env.updates[-1][:2] == (ML_TASK["id"], "Done")
    assert anti_cheat.get_pending_proof(ADMIN) is None
    assert [r[3] for r in log_rows()] == ["rejected", "rejected", "rejected", "approved"]


def test_ai_failure_is_not_a_rejection(env, monkeypatch):
    run(anti_cheat.request_completion(ML_TASK["id"], ADMIN))

    async def broken(*args, **kwargs):
        return {"approved": False, "reason": "timeout", "error": True}

    monkeypatch.setattr(strategist, "verify_task_proof", broken)
    out = run(anti_cheat.handle_proof(ADMIN, text="Bugun 15 ta so'z takrorladim: kitab, qalam, maktab"))
    assert out["status"] == "error" and log_rows() == [] and env.tokens == []


def test_no_pending_proof_means_normal_chat(env):
    assert run(anti_cheat.handle_proof(ADMIN, text="Bugungi jadval qanday?")) is None


def test_goal_inference():
    assert anti_cheat.infer_task_goal(ML_TASK) == ns.GOAL_ML
    assert anti_cheat.infer_task_goal(ARAB_TASK) == ns.GOAL_ARAB
    assert anti_cheat.infer_task_goal({"name": "LMS topshiriq"}) == ns.GOAL_UNI
    assert anti_cheat.infer_task_goal({"name": "Ibrat: 20 daqiqa"}) == ns.GOAL_ENG
    assert anti_cheat.infer_task_goal({"name": "Xufton namozi"}) == ns.GOAL_IBODAT
    assert anti_cheat.infer_task_goal({"name": "HTML sahifa"}) is None  # "ml" inside a word is not ML
    assert anti_cheat.infer_task_goal({"name": "anything", "goal": ns.GOAL_UNI}) == ns.GOAL_UNI


def test_verifier_requires_a_literal_true(monkeypatch):
    import ai_service

    answers = iter(['{"approved": "true", "reason": "ok"}', '{"approved": true, "reason": "Kod natijasi ko\'rinadi."}'])
    seen = {}

    async def fake_ai(client, contents, system=None, deep_strategy=False, json_mode=False, temperature=None):
        seen.update(deep=deep_strategy, json=json_mode, system=system)
        return next(answers)

    monkeypatch.setattr(ai_service, "generate_ai_response", fake_ai)
    proof = "Bugun XGBoost baseline: AUC 0.81, commit github.com/u/r/commit/abc1234"
    first = run(strategist.verify_task_proof(ns.GOAL_ML, "Kaggle", text=proof, ai_client=object()))
    assert first["approved"] is False  # a string "true" is not an approval
    second = run(strategist.verify_task_proof(ns.GOAL_ML, "Kaggle", text=proof, ai_client=object()))
    assert second["approved"] is True and seen["deep"] is True and seen["json"] is True and "Nazoratchi" in seen["system"]

    async def boom(*args, **kwargs):
        raise RuntimeError("quota")

    monkeypatch.setattr(ai_service, "generate_ai_response", boom)
    failed = run(strategist.verify_task_proof(ns.GOAL_ML, "Kaggle", text=proof, ai_client=object()))
    assert failed["approved"] is False and failed.get("error") is True


# =========================================================================== Stage 5/6: rules, URLs, keyboard, UI

import hashlib  # noqa: E402

import webapp_url  # noqa: E402


def test_rules_json_notion_is_neutral_and_uncapped():
    with open(os.path.join(ROOT, "rules.json"), encoding="utf-8") as fh:
        raw = fh.read()
    cfg = json.loads(raw)
    assert cfg["notion"]["role"] == "neutral" and cfg["notion"]["restricted"] is False
    assert cfg["notion"]["reward"] == 0 and cfg["notion"]["penalty"] == 0
    assert "cap" not in raw.lower()


def test_notion_has_no_daily_cap(env):
    for mins_today in (0, 9, 10, 11, 500):
        assert ns.classify_activity("pc", "chrome.exe", "Notion - plan", "focus", None, None, mins_today) == (
            "utility", ns.NOTION_UTILITY)


@pytest.fixture
def url_env(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp_url, "WEBAPP_URL_FILE", str(tmp_path / "webapp_url.txt"))
    monkeypatch.setattr(webapp_url, "APP_VERSION_FILE", str(tmp_path / "app_version.txt"))
    html = tmp_path / "index.html"
    html.write_text("<html></html>")
    os.utime(str(html), (1700000000, 1700000000))
    monkeypatch.setattr(webapp_url, "WEBAPP_HTML", str(html))
    for key in ("WEBAPP_URL", "PUBLIC_URL", "WEBHOOK_SECRET"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def test_active_url_priority_and_dynamic_reads(url_env, monkeypatch):
    assert webapp_url.get_active_webapp_url() == webapp_url.DEFAULT_PUBLIC_URL
    monkeypatch.setenv("PUBLIC_URL", "https://public.example.com/")
    assert webapp_url.get_active_webapp_url() == "https://public.example.com"
    monkeypatch.setenv("WEBAPP_URL", "https://webapp.example.com/webapp")
    assert webapp_url.get_active_webapp_url() == "https://webapp.example.com"
    (url_env / "webapp_url.txt").write_text("https://abc-def.trycloudflare.com\n")
    assert webapp_url.get_active_webapp_url() == "https://abc-def.trycloudflare.com"
    # read fresh on every call: the sync script can rewrite the file while the bot is running
    (url_env / "webapp_url.txt").write_text("https://new-one.trycloudflare.com/\n")
    assert webapp_url.get_active_webapp_url() == "https://new-one.trycloudflare.com"
    (url_env / "webapp_url.txt").write_text("not-a-url\n")
    assert webapp_url.get_active_webapp_url() == "https://webapp.example.com"


def test_build_webapp_url_version_and_secret(url_env, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "s3 cret&x")
    (url_env / "webapp_url.txt").write_text("https://abc.trycloudflare.com")
    assert webapp_url.build_webapp_url() == "https://abc.trycloudflare.com/webapp?v=1700000000&secret=s3%20cret%26x"
    (url_env / "app_version.txt").write_text("v42\n")
    assert webapp_url.build_webapp_url().startswith("https://abc.trycloudflare.com/webapp?v=v42&secret=")
    monkeypatch.delenv("WEBHOOK_SECRET")
    assert "secret" not in webapp_url.build_webapp_url()


def test_kb_layout_and_signature(url_env):
    import lifeos_ui as ui

    kb = ui.build_main_reply_keyboard()
    assert [[b.text for b in row] for row in kb.keyboard] == [
        ["📋 Bugun", "⚡ Holat", "🎯 Maqsadlar"], ["😮‍💨 Reset", "🧠 Agent", "📊 Dashboard"]]
    assert kb.is_persistent and kb.resize_keyboard
    sig = ui.compute_kb_sig()
    assert len(sig) == 64 and sig == ui.compute_kb_sig()
    (url_env / "webapp_url.txt").write_text("https://changed.trycloudflare.com")
    assert ui.compute_kb_sig() != sig
    # a new secret / cache-busting version must NOT re-send keyboards
    (url_env / "app_version.txt").write_text("7")
    assert ui.compute_kb_sig() == hashlib.sha256(json.dumps(
        {"layout": [list(r) for r in ui.KEYBOARD_LAYOUT], "url": "https://changed.trycloudflare.com"},
        ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    ui.KEYBOARD_LAYOUT, old = (("a",),), ui.KEYBOARD_LAYOUT
    try:
        assert ui.compute_kb_sig() != hashlib.sha256(b"x").hexdigest()
        assert ui.compute_kb_sig() != sig
    finally:
        ui.KEYBOARD_LAYOUT = old


class FakeBot:
    def __init__(self, blocked=()):
        self.blocked = set(blocked)
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        if chat_id in self.blocked:
            raise RuntimeError("Forbidden: bot was blocked by the user")
        self.sent.append((chat_id, text, kwargs))


def test_sync_keyboards_silent_once_per_signature(env, url_env):
    import lifeos_ui as ui

    bot = FakeBot()
    assert run(ui.sync_keyboards(bot, ADMIN, delay=0)) == 1          # empty user_state -> admin still included
    chat_id, _text, kwargs = bot.sent[0]
    assert chat_id == ADMIN and kwargs["disable_notification"] is True
    assert kwargs["reply_markup"].keyboard[0][0].text == ui.BTN_TODAY
    assert ui.get_last_kb_sig(ADMIN) == ui.compute_kb_sig()
    assert run(ui.sync_keyboards(bot, ADMIN, delay=0)) == 0          # unchanged -> silence
    assert len(bot.sent) == 1
    (url_env / "webapp_url.txt").write_text("https://rotated.trycloudflare.com")
    assert run(ui.sync_keyboards(bot, ADMIN, delay=0)) == 1          # tunnel URL changed -> one more
    assert len(bot.sent) == 2


def test_sync_keyboards_skips_blocked_users(env, url_env):
    import lifeos_ui as ui

    ui.set_last_kb_sig(777, "old")
    ui.set_last_kb_sig(888, "old")
    bot = FakeBot(blocked={777})
    assert run(ui.sync_keyboards(bot, ADMIN, delay=0)) == 2          # admin + 888; 777 skipped, no crash
    assert sorted(c for c, _t, _k in bot.sent) == sorted([ADMIN, 888])
    assert ui.get_last_kb_sig(777) == "old"                          # retried at the next startup


def test_select_focus_task_priority_first_and_hidden_count():
    import lifeos_ui as ui

    tasks = [
        {"id": "1", "name": "Quizlet", "status": "To Do", "start": "08:00"},
        {"id": "2", "name": "[!] Kaggle", "status": "To Do", "start": "15:00"},
        {"id": "3", "name": "LMS", "status": "Done", "start": "07:00"},
        {"id": "4", "name": "Reading", "status": "To Do", "start": None},
    ]
    top, waiting = ui.select_focus_task(tasks)
    assert top["id"] == "2" and waiting == 2
    top, waiting = ui.select_focus_task([t for t in tasks if not t["name"].startswith("[!]")])
    assert top["id"] == "1" and waiting == 1                      # earliest start wins without [!]
    assert ui.select_focus_task([dict(t, status="Done") for t in tasks]) == (None, 0)
    assert ui.select_focus_task([]) == (None, 0)


def test_pick_goal_focus_top_goal_and_collapsed_rest():
    import lifeos_ui as ui

    weekly = [{"goal": g, "actual": 0, "target": 210} for g in ns.GOALS]   # 30 min a day each
    top, others = ui.pick_goal_focus(weekly, {ns.GOAL_ML: 12})
    assert top["goal"] == ns.GOALS[0] and top["minutes"] == 18
    assert [o["goal"] for o in others] == list(ns.GOALS[1:])
    top, others = ui.pick_goal_focus(weekly, {ns.GOAL_ML: 30})              # ML's share is done today
    assert top["goal"] == ns.GOALS[1] and len(others) == 3
    done = [{"goal": g, "actual": 210, "target": 210} for g in ns.GOALS]
    assert ui.pick_goal_focus(done, {}) == (None, [])


def test_device_health_and_pings(env):
    from datetime import timedelta, timezone

    assert ns.get_device_health() == {
        "pc_last_seen": None, "pc_mins_ago": None, "phone_last_seen": None, "phone_mins_ago": None,
        "commute_last_seen": None, "commute_mins_ago": None}
    ns.record_device_ping("phone")
    ns.record_device_ping("toaster")                                        # unknown devices are ignored
    add_focus(ns.GOAL_ML, 5)
    health = ns.get_device_health()
    assert health["phone_mins_ago"] == 0 and health["pc_mins_ago"] == 0 and health["commute_mins_ago"] is None
    later = datetime.now(timezone.utc) + timedelta(minutes=12)
    assert ns.get_device_health(later)["phone_mins_ago"] == 12


def _http(coro_fn):
    from aiohttp.test_utils import TestClient, TestServer
    import webhook_server as ws

    async def go():
        client = TestClient(TestServer(ws.create_webhook_app(object())))
        await client.start_server()
        try:
            return await coro_fn(client, ws)
        finally:
            await client.close()
    return run(go())


def test_http_healthz_rules_and_webapp_headers(env, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "unit-secret")
    monkeypatch.setenv("ADMIN_ID", str(ADMIN))

    async def check(client, ws):
        r = await client.get("/healthz")                                   # no secret needed
        assert r.status == 200 and await r.json() == {"ok": True}
        assert (await client.get("/api/rules")).status == 401
        r = await client.get("/api/rules", headers={"X-Webhook-Secret": "unit-secret"})
        body = await r.json()
        assert r.status == 200 and body["notion"]["role"] == "neutral" and body["goals"] == list(ns.GOALS)
        r = await client.get("/webapp?secret=unit-secret")
        assert r.status == 200
        assert r.headers["Cache-Control"] == "no-store, no-cache, must-revalidate, max-age=0"
        assert r.headers["Pragma"] == "no-cache" and r.headers["Expires"] == "0"
    _http(check)


def test_http_macrodroid_backward_compat_and_ping(env, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "unit-secret")
    monkeypatch.setenv("ADMIN_ID", str(ADMIN))

    async def check(client, ws):
        async def fake_lock():
            return {"balance": 12, "locked": False, "lock_reason": "unlocked", "pending_task": None}
        ws.get_lock_state = fake_lock
        headers = {"X-Webhook-Secret": "unit-secret", "User-Agent": "macrodroid/6.2.9"}
        r = await client.get("/api/token-balance", headers=headers)
        assert r.status == 200 and (await r.json())["balance"] == 12
        r = await client.post("/api/activity", json={"device": "phone", "app": "com.google.android.youtube",
                                                      "window_title": "", "mode": "bus"}, headers=headers)
        assert r.status in (200, 400)                                      # validation unchanged; never a 5xx
        assert (await client.get("/api/token-balance")).status == 401
    _http(check)
    assert ns.get_device_health()["phone_mins_ago"] == 0                    # the per-minute poll marks the phone online


def test_run_agent_roles(monkeypatch):
    import ai_service

    calls = []

    async def fake_ai(client, contents, system=None, deep_strategy=False, json_mode=False, temperature=None):
        calls.append((deep_strategy, json_mode, contents[0]))
        if json_mode:
            return '```json\n{"actions": [{"type": "add_task", "name": "X"}], "coach_reply": "ok"}\n```'
        return " reply "

    monkeypatch.setattr(ai_service, "generate_ai_response", fake_ai)
    ctx = {"rejected_proofs": 3}
    assert strategist.AGENT_ROLES == ("strateg", "nazoratchi", "xulosa", "kotib")
    out = run(strategist.run_agent("xulosa", ai_client=object(), context=ctx))
    assert out["reply"] == "reply" and out["actions"] == [] and "error" not in out
    assert calls[-1][0] is True and "rejected_proofs" in calls[-1][2]
    out = run(strategist.run_agent("nazoratchi", "Bugun nima qildim?", ai_client=object(), context=ctx))
    assert calls[-1][0] is False                                           # fast model for the watchdog
    out = run(strategist.run_agent("kotib", "vazifa qo'sh", ai_client=object(), context=ctx))
    assert out["reply"] == "ok" and out["actions"][0]["type"] == "add_task" and calls[-1][1] is True
    with pytest.raises(ValueError):
        run(strategist.run_agent("hacker", ai_client=object(), context=ctx))

    async def boom(*a, **k):
        raise RuntimeError("quota")
    monkeypatch.setattr(ai_service, "generate_ai_response", boom)
    out = run(strategist.run_agent("strateg", ai_client=object(), context=ctx))
    assert out["reply"] == "" and "quota" in out["error"]


# =========================================================================== XP, shop, gears, deadlines, slicer, SRS

from datetime import date, timedelta  # noqa: E402

import curriculum  # noqa: E402
import growth  # noqa: E402
import vocab  # noqa: E402


@pytest.fixture
def g_env(env, tmp_path, monkeypatch):
    """The anti-cheat env + a private curriculum copy and a clean Sunday-freedom cache."""
    monkeypatch.setattr(curriculum, "DATA_PATH", str(tmp_path / "data" / "curriculum.json"))
    monkeypatch.setattr(growth, "_freedom_cache", {})
    return env


def test_rules_json_xp_rules_and_deadlines():
    with open(os.path.join(ROOT, "rules.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    assert cfg["xp_rules"] == {"focus_xp_per_min": 1, "task_complete_xp": 25, "micro_step_xp": 5, "quiz_correct_xp": 3,
                               "gear1_survival_xp": 15, "weekly_freedom_ratio": 0.85, "honor_passes_per_week": 2}
    assert [d["id"] for d in cfg["deadlines"]] == ["ml_p1", "arab_200", "ibodat_90", "june_big"]
    assert all(d["goal"] in ns.GOALS for d in cfg["deadlines"])


def test_lifetime_xp_never_drops_when_redeeming(g_env):
    rewards = growth.list_rewards()
    assert [(r["title"], r["xp_cost"]) for r in rewards] == list(ns.STARTER_REWARDS)   # seeded once
    assert growth.add_xp(-50, "bad day") == 0 and growth.add_xp(0, "nothing") == 0  # lifetime never decreases
    assert growth.add_xp(400, "focus") == 400
    coffee = rewards[0]
    assert growth.redeem_reward(coffee["id"])["ok"] is True
    s = growth.xp_summary()
    assert (s["lifetime_xp"], s["spent_xp"], s["spendable_xp"], s["level"]) == (400, 300, 100, 1)
    poor = growth.redeem_reward(coffee["id"])
    assert poor["ok"] is False and poor["status"] == "insufficient" and growth.lifetime_xp() == 400
    assert growth.add_xp(200, "x", once_key="task:abc") == 200 and growth.add_xp(200, "x", once_key="task:abc") == 0
    assert growth.xp_summary()["level"] == 2 and growth.lifetime_xp() == 600          # 1 + floor(600 / 500)
    assert growth.redeem_reward(99999)["status"] == "not_found"


def test_rewards_are_editable_and_validated(g_env):
    custom = growth.add_reward("  Plov   do'stlar bilan ", 650)
    assert custom["title"] == "Plov do'stlar bilan" and custom["active"]
    updated = growth.update_reward(custom["id"], xp_cost=700, active=False)
    assert updated["xp_cost"] == 700 and not updated["active"] and custom["id"] not in [r["id"] for r in growth.list_rewards()]
    assert growth.find_reward("plov")["id"] == custom["id"]
    for bad in (("", 10), ("X", 0), ("X", "abc"), ("X", True)):
        with pytest.raises(ValueError):
            growth.add_reward(*bad)


def test_honor_pass_weekly_cap(g_env):
    monday = datetime(2026, 12, 14, 12, 0, tzinfo=ns.TZ)
    assert growth.week_key(monday) == "2026-W51" and growth.honor_passes_left(monday) == 2
    assert growth.consume_honor_pass("t-1", monday)["ok"] is True
    assert growth.consume_honor_pass("t-1", monday)["status"] == "already_used"
    assert growth.consume_honor_pass("t-2", monday + timedelta(days=3))["left"] == 0
    assert growth.consume_honor_pass("t-3", monday + timedelta(days=5))["status"] == "no_passes"   # 2/week
    next_week = monday + timedelta(days=7)
    assert growth.honor_passes_left(next_week) == 2 and growth.consume_honor_pass("t-3", next_week)["ok"]


def test_honor_pass_completes_task_without_telemetry(g_env):
    out = run(anti_cheat.use_honor_pass(ML_TASK["id"], ADMIN))
    assert out["ok"] and out["status"] == "approved" and out["method"] == "honor_pass" and out["xp"] == 25
    assert g_env.updates[0][:2] == (ML_TASK["id"], "Done") and growth.honor_passes_left() == 1
    assert run(anti_cheat.use_honor_pass(ARAB_TASK["id"], ADMIN))["ok"]
    g_env.tasks.append(dict(ML_TASK, id="99999999-2222-3333-4444-555555555555", name="Third"))
    third = run(anti_cheat.use_honor_pass("99999999-2222-3333-4444-555555555555", ADMIN))
    assert third["ok"] is False and third["status"] == "no_passes" and len(g_env.updates) == 2


def test_deadline_countdowns_exact_days(g_env):
    got = {d["id"]: d["days_left"] for d in growth.get_deadline_countdowns(date(2026, 12, 18))}
    assert got == {"ml_p1": 28, "arab_200": 45, "ibodat_90": 90, "june_big": 165}
    assert [d["id"] for d in growth.nearest_deadlines(2, date(2026, 12, 18))] == ["ml_p1", "arab_200"]
    later = growth.get_deadline_countdowns(date(2027, 1, 16))
    assert later[-1]["id"] == "ml_p1" and later[-1]["passed"] and later[-1]["days_left"] == -1
    assert growth.get_deadline_countdowns(date(2027, 1, 15))[0]["days_left"] == 0


def test_gear1_survival_mode_zero_penalty_and_protected_streak(g_env):
    import scheduler

    day = ns.token_day()
    assert growth.get_gear(ADMIN, day) == 3
    assert growth.complete_survival(ADMIN, day)["status"] == "not_gear1"
    assert growth.set_gear(ADMIN, 1, day) == 1 and growth.get_gear(ADMIN, day) == 1
    assert growth.get_gear(ADMIN, "2000-01-01") == 3                              # another day starts in 3-vites
    with pytest.raises(ValueError):
        growth.set_gear(ADMIN, 4)
    assert scheduler.unfinished_penalty(5, 3) == 0                                # rules.json: unfinished_penalty 0
    assert scheduler.unfinished_penalty(5, 3, {"unfinished_penalty": -15}) == 75
    assert scheduler.unfinished_penalty(5, 1, {"unfinished_penalty": -15}) == 0   # never in 1-/2-vites
    assert scheduler.unfinished_penalty(5, 2, {"unfinished_penalty": -15}) == 0
    first = growth.complete_survival(ADMIN, day)
    assert first["xp"] == 15 and growth.complete_survival(ADMIN, day)["xp"] == 0 and growth.survival_done(day)
    # a 3-day streak survives a protected survival day without spending a shield
    with ns.closing(ns._connect()) as conn, conn:
        conn.execute("INSERT INTO streak_state (date_str, current_streak, best_streak, freeze_shields) VALUES ('2000-01-01', 3, 3, 1)")
    state = run(ns.evaluate_streak(day, [dict(ML_TASK, name="[!] X")], gear=1, survival_done=True))
    assert state["protected"] and not state["qualified"]
    assert (state["current_streak"], state["freeze_shields"], state["used_freeze"]) == (3, 1, 0)
    missed = run(ns.evaluate_streak(day, [], gear=1, survival_done=False))        # checklist skipped -> shield
    assert not missed["protected"] and missed["used_freeze"] == 1 and missed["current_streak"] == 3


def test_gear2_keeps_forty_percent_and_defers_rest():
    tuesday = date(2026, 12, 15)
    assert ns.gear_requirement(tuesday, 3) == (120, 90)
    assert ns.gear_requirement(tuesday, 2) == (48, 36) and ns.gear_requirement(tuesday, 1) == (0, 0)
    tasks = [{"status": "Done"}, {"status": "To Do"}, {"status": "To Do"}]
    assert ns.completion_counts(tasks, 3) == (1, 3)
    assert ns.completion_counts(tasks, 2) == (1, 1)            # only the one kept task counts
    assert ns.completion_counts(tasks, 1, survival_done=True) == (1, 1)


def test_sunday_freedom_unlocks_after_good_week(g_env):
    ns._ensure_db()
    with ns.closing(ns._connect()) as conn, conn:
        for i, (done, planned) in enumerate([(3, 3), (2, 2), (3, 3), (2, 3), (3, 3), (4, 4)]):  # 17/18 = 94%
            conn.execute("INSERT INTO streak_state (date_str, tasks_done, tasks_planned) VALUES (?, ?, ?)",
                         ((date(2026, 12, 14) + timedelta(days=i)).isoformat(), done, planned))
    locked = {"balance": 0, "locked": True, "lock_reason": "priority_task_pending", "pending_task": "[!] X"}
    sunday = datetime(2026, 12, 20, 15, 0, tzinfo=ns.TZ)
    freed = growth.apply_sunday_freedom(locked, sunday)
    assert freed["locked"] is False and freed["lock_reason"] == "sunday_freedom" and freed["balance"] == 0
    assert growth.apply_sunday_freedom(locked, datetime(2026, 12, 20, 13, 59, tzinfo=ns.TZ)) == locked
    assert growth.apply_sunday_freedom(locked, datetime(2026, 12, 19, 15, 0, tzinfo=ns.TZ)) == locked   # Saturday
    with ns.closing(ns._connect()) as conn, conn:
        conn.execute("UPDATE streak_state SET tasks_done = 0 WHERE date_str = '2026-12-14'")
    assert growth.week_completion_ratio(sunday)["ratio"] == round(14 / 18, 3)
    assert growth.sunday_freedom(sunday, use_cache=False)["active"] is False


def test_light_note_for_short_tasks(g_env):
    out = run(anti_cheat.request_completion(ARAB_TASK["id"], ADMIN))       # 30 min < 45: no heavy AI proof
    assert out["status"] == "proof_required" and out["light"] is True
    assert anti_cheat.get_pending_proof(ADMIN)["light"] is True
    vague = run(anti_cheat.handle_proof(ADMIN, text="Bajarildi!"))
    assert vague["status"] == "rejected" and vague["penalty"] == 0
    ok = run(anti_cheat.handle_proof(ADMIN, text="12 ta so'z takrorladim"))
    assert ok["status"] == "approved" and ok["method"] == "note" and ok["xp"] == 25
    assert g_env.updates[-1][:2] == (ARAB_TASK["id"], "Done") and growth.lifetime_xp() == 25


def test_focus_telemetry_earns_permanent_xp(g_env, monkeypatch):
    async def no_sync(day):
        return {"reward": 0, "distraction_total": 0, "focus_total": 0}
    monkeypatch.setattr(ns, "_sync_effects", no_sync)
    run(ns.log_telemetry_event("pc", "code.exe", "focus", 12, event_id="e1"))
    run(ns.log_telemetry_event("pc", "code.exe", "focus", 12, event_id="e1"))   # duplicate: no XP twice
    run(ns.log_telemetry_event("pc", "notion.exe", "utility", 30, event_id="e2"))
    assert growth.lifetime_xp() == 12


def test_curriculum_next_item_add_and_done(g_env):
    data = curriculum.load()
    assert set(ns.GOALS) <= set(data["goals"])
    first = curriculum.next_item()
    assert first["goal"] == ns.GOAL_ML and first["id"] == "ml-001" and first["status"] == "pending"
    assert curriculum.next_item(ns.GOAL_IBODAT) is None                    # daily foundation is never "next"
    added = curriculum.add_item("ml", "EDA va feature engineering", week="keyingi hafta")
    assert added["goal"] == ns.GOAL_ML and added["id"] == "ml-007" and curriculum.add_item("ML", "eda va feature engineering")["duplicate"]
    assert curriculum.mark_done("ml-001")["status"] == "done"
    assert curriculum.next_item()["id"] == "ml-002"
    assert curriculum.mark_done(title="baseline")["id"] == "ml-003"
    assert curriculum.mark_done("nope") is None
    with pytest.raises(ValueError):
        curriculum.add_item("Workplace", "inventory")                     # only the 5 real goals
    assert os.path.exists(curriculum.DATA_PATH)                            # runtime edits never touch the repo file
    with open(curriculum.REPO_PATH, encoding="utf-8") as fh:
        assert "ml-007" not in fh.read()


def test_task_slicer_fallback_and_validation(monkeypatch):
    import ai_service

    async def boom(*a, **k):
        raise RuntimeError("quota")
    monkeypatch.setattr(ai_service, "generate_ai_response", boom)
    steps = run(strategist.slice_task_into_steps("Kaggle baseline", ns.GOAL_ML, 60, ai_client=object()))
    assert 3 <= len(steps) <= 5 and steps[0]["est_mins"] <= 5 and all(5 <= s["est_mins"] <= 15 for s in steps)
    assert len(strategist.fallback_micro_steps("x", "unknown", 10)) == 3

    async def wild(*a, **k):
        return json.dumps({"steps": [{"text": "Notebookni och", "est_mins": 12}, {"text": "Ma'lumotni yukla", "est_mins": 40},
                                     {"text": "Model", "est_mins": 1}, {"text": "A"}, {"text": "B"}, {"text": "C"}]})
    monkeypatch.setattr(ai_service, "generate_ai_response", wild)
    steps = run(strategist.slice_task_into_steps("Kaggle", ns.GOAL_ML, 60, ai_client=object()))
    assert [s["est_mins"] for s in steps] == [5, 15, 5, 5, 5] and len(steps) == 5


def test_micro_steps_one_at_a_time_with_xp(g_env):
    steps = [{"text": "Faylni och", "est_mins": 5}, {"text": "Kod yoz", "est_mins": 10}, {"text": "Commit", "est_mins": 5}]
    growth.save_steps(ML_TASK["id"], ML_TASK["name"], steps)
    growth.save_steps(ML_TASK["id"], ML_TASK["name"], steps[:1])            # never sliced twice
    state = growth.step_state(ML_TASK["id"])
    assert state["current"]["text"] == "Faylni och" and state["remaining"] == 2 and state["total"] == 3
    after = growth.complete_step(state["current"]["id"])
    assert after["xp"] == 5 and after["current"]["text"] == "Kod yoz" and after["remaining"] == 1
    assert growth.complete_step(state["current"]["id"])["xp"] == 0            # no double XP
    growth.complete_step(after["current"]["id"])
    last = growth.step_state(ML_TASK["id"])
    final = growth.complete_step(last["current"]["id"])
    assert final["all_done"] and final["current"] is None and growth.lifetime_xp() == 15
    assert growth.complete_step(424242) is None


def test_vocab_sm2_ladder_and_reset():
    reps, interval, ease, seen = 0, 1, 2.5, []
    for _ in range(6):
        reps, interval, ease = vocab.next_schedule(reps, interval, ease, True)
        seen.append(interval)
    assert seen[:5] == [1, 3, 7, 21, 60] and seen[5] == int(round(60 * ease))
    assert vocab.next_schedule(4, 21, 2.0, False) == (0, 1, 1.8)
    assert vocab.next_schedule(0, 1, 1.35, False)[2] == 1.3


def test_vocab_cards_dedupe_quiz_and_tsv_export(g_env):
    today = date(2026, 12, 18)
    added = vocab.add_cards([{"front": "كِتَابٌ", "back": "kitob"}, {"front": "كتاب", "back": "kitob (takror)"},
                             {"front": "قَلَم", "back": "qalam", "example": "هذا قلم"}, {"front": "", "back": "x"},
                             {"front": "bayt\tuy", "back": "uy\nxona"}], "ar", today)
    assert added == {"added": 3, "skipped": 2}                               # diacritics-insensitive duplicate
    due = vocab.due_cards(today)
    assert len(due) == 3 and vocab.deck_stats(today) == {"total": 3, "due": 3, "learned": 0}
    quiz = vocab.build_quiz(due[0], vocab.distractor_pool(due[0]["id"]))
    assert 2 <= len(quiz["options"]) <= 4 and quiz["options"][quiz["correct_option_id"]] == due[0]["back"]
    vocab.register_poll("p1", due[0]["id"], quiz["correct_option_id"])
    graded = vocab.answer_poll("p1", [quiz["correct_option_id"]], today)
    assert graded["correct"] and graded["card"]["next_review"] == "2026-12-19" and graded["card"]["reps"] == 1
    assert vocab.answer_poll("p1", [0], today) is None                       # answered once
    vocab.register_poll("p2", due[1]["id"], 1)
    assert vocab.answer_poll("p2", [0], today)["correct"] is False
    tsv = vocab.export_tsv()
    lines = tsv.splitlines()
    assert lines[0] == "كِتَابٌ\tkitob" and all(line.count("\t") == 1 for line in lines)
    assert "bayt uy\tuy xona" in lines and tsv.endswith("\n")


def test_vocab_intent_and_text_parser():
    for text in ("Yangi so'zlar: kitob - book", "lug‘at qo'sh", "so'z qo'sh: qalam", "new words today"):
        assert vocab.is_vocab_request(text), text
    assert not vocab.is_vocab_request("Bugungi jadval qanday?")
    pairs = vocab.parse_pairs_text("yangi so'zlar:\nكتاب - kitob\n2) قلم: qalam\nbayt = uy\nshunchaki gap")
    assert [(p["front"], p["back"]) for p in pairs] == [("كتاب", "kitob"), ("قلم", "qalam"), ("bayt", "uy")]


def test_kb_signature_for_2x3_layout(url_env):
    import lifeos_ui as ui

    (url_env / "webapp_url.txt").write_text("https://abc.trycloudflare.com")
    expected = hashlib.sha256(json.dumps(
        {"layout": [["📋 Bugun", "⚡ Holat", "🎯 Maqsadlar"], ["😮‍💨 Reset", "🧠 Agent", "📊 Dashboard"]],
         "url": "https://abc.trycloudflare.com"}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    assert ui.compute_kb_sig() == expected
    old_five_button = hashlib.sha256(json.dumps(
        {"layout": [["📋 Bugun", "⚡ Holat", "🎯 Maqsadlar"], ["🧠 Agent", "📊 Dashboard"]],
         "url": "https://abc.trycloudflare.com"}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    assert expected != old_five_button                                      # Stage 6 re-sends the keyboard silently


def test_reset_protocols():
    import resets

    kb = resets.build_reset_keyboard()
    assert [row[0].callback_data for row in kb.inline_keyboard] == ["reset:five", "reset:breath", "reset:ifthen",
                                                                    "reset:surf", "reset:gear1"]
    assert "2 ta qisqa nafas" in resets.card_text("breath") and "10 daqiqa" in resets.card_text("surf")
    card = resets.if_then_card("commute_bus", "Avtobus", {"start": "18:00", "label": "Arab tili"})
    assert card.startswith("🧭 Agar–Unda · hozir: Avtobus") and "/quiz" in card and "18:00" in card
    assert resets.random_tip() in resets.TIPS
    assert resets.tip_keyboard().inline_keyboard[0][0].callback_data == "reset:tip"


def test_http_growth_endpoints(g_env, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "unit-secret")
    monkeypatch.setenv("ADMIN_ID", str(ADMIN))
    H = {"X-Webhook-Secret": "unit-secret"}

    async def check(client, ws):
        assert (await client.get("/api/rewards")).status == 401
        body = await (await client.get("/api/rewards", headers=H)).json()
        assert body["xp"]["lifetime_xp"] == 0 and len(body["rewards"]) == 4
        r = await client.post("/api/rewards", json={"title": "Kino", "xp_cost": 10}, headers=H)
        new_id = (await r.json())["reward"]["id"]
        assert (await (await client.post("/api/rewards/%d/redeem" % new_id, headers=H)).json())["status"] == "insufficient"
        growth.add_xp(20, "test")
        redeemed = await (await client.post("/api/rewards/%d/redeem" % new_id, headers=H)).json()
        assert redeemed["ok"] and redeemed["xp"]["spendable_xp"] == 10 and redeemed["xp"]["lifetime_xp"] == 20
        assert (await client.post("/api/gear", json={"gear": 7}, headers=H)).status == 400
        gear = await (await client.post("/api/gear", json={"gear": 2}, headers=H)).json()
        assert gear["gear"]["gear"] == 2 and gear["requirement"]["focus"] <= 48
        assert (await (await client.post("/api/gear/survival", headers=H)).json())["status"] == "not_gear1"
        cur = await (await client.get("/api/curriculum", headers=H)).json()
        assert cur["next"][ns.GOAL_ML]["id"] == "ml-001"
        growth.save_steps(ML_TASK["id"], "x", [{"text": "a", "est_mins": 5}, {"text": "b", "est_mins": 5}, {"text": "c", "est_mins": 5}])
        sliced = await (await client.post("/api/tasks/%s/slice" % ML_TASK["id"], headers=H)).json()
        assert sliced["ok"] and sliced["current"]["text"] == "a" and len(sliced["steps"]) == 3
        done = await (await client.post("/api/micro-steps/%d/complete" % sliced["current"]["id"], headers=H)).json()
        assert done["xp"] == 5 and done["current"]["text"] == "b"
        hp = await (await client.post("/api/tasks/%s/honor-pass" % ARAB_TASK["id"], headers=H)).json()
        assert hp["ok"] and hp["verification"]["method"] == "honor_pass"
        dash = await (await client.get("/api/dashboard", headers=H)).json()
        g = dash["growth"]
        assert g["gear"]["gear"] == 2 and g["xp"]["honor_passes_left"] == 1 and len(g["deadlines"]) <= 2
        assert g["curriculum_next"][ns.GOAL_ML]["id"] == "ml-001" and len(g["rewards"]) == 5
    import webhook_server as ws_mod

    async def fake_dash():
        return {"today": {"tasks": []}, "errors": []}
    monkeypatch.setattr(ws_mod, "get_dashboard_data", fake_dash)
    monkeypatch.setattr(ws_mod, "get_today_tasks", g_env.get_today_tasks)
    _http(check)
