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
