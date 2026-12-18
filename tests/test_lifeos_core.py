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
    assert cfg["repeat_reject_penalty"] == -10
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


@pytest.mark.parametrize("count,penalize", [(0, False), (1, False), (2, True), (3, True)])
def test_should_penalize(count, penalize):
    assert anti_cheat.should_penalize(count) is penalize


def test_repeat_rejection_penalty(env, monkeypatch):
    run(anti_cheat.request_completion(ARAB_TASK["id"], ADMIN))  # no telemetry -> proof_required
    assert anti_cheat.get_pending_proof(ADMIN)["task_id"] == ARAB_TASK["id"]

    async def reject(*args, **kwargs):
        return {"approved": False, "reason": "Rasm vazifaga tegishli emas."}

    monkeypatch.setattr(strategist, "verify_task_proof", reject)
    first = run(anti_cheat.handle_proof(ADMIN, image_bytes=b"\x89PNG..."))
    assert first["status"] == "rejected" and first["rejections"] == 1 and first["penalty"] == 0
    assert env.tokens == []
    second = run(anti_cheat.handle_proof(ADMIN, image_bytes=b"\x89PNG..."))
    assert second["rejections"] == 2 and second["penalty"] == 10
    assert env.tokens == [("Jazo-Cheklov", -10, env.tokens[0][2])]
    assert anti_cheat.rejected_today(ns.token_day()) == 2
    assert anti_cheat.get_pending_proof(ADMIN) is not None  # still waiting for a real proof

    async def approve(*args, **kwargs):
        return {"approved": True, "reason": "Quizlet natijasi ko'rinmoqda."}

    monkeypatch.setattr(strategist, "verify_task_proof", approve)
    done = run(anti_cheat.handle_proof(ADMIN, image_bytes=b"\x89PNG..."))
    assert done["status"] == "approved" and done["method"] == "ai_photo"
    assert env.updates[-1][:2] == (ARAB_TASK["id"], "Done")
    assert anti_cheat.get_pending_proof(ADMIN) is None
    assert [r[3] for r in log_rows()] == ["rejected", "rejected", "approved"]


def test_ai_failure_is_not_a_rejection(env, monkeypatch):
    run(anti_cheat.request_completion(ARAB_TASK["id"], ADMIN))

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
        ["📋 Bugun", "⚡ Holat", "🎯 Maqsadlar"], ["🧠 Agent", "📊 Dashboard"]]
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
