from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re

from aiogram import Bot
from aiohttp import web
from dotenv import load_dotenv

import anti_cheat
import curriculum
import growth
import resets
import strategist
from notion_service import (
    BUS_NUDGE_TEXT,
    GOALS,
    get_dashboard_data,
    get_lock_state,
    get_today_tasks,
    get_token_balance,
    log_telemetry_event,
    record_device_ping,
    token_day,
)

load_dotenv()

log = logging.getLogger(__name__)

WEBHOOK_HOST = "0.0.0.0"
WEBHOOK_PORT = 8085
MAX_MINUTES = 24 * 60
MAX_EVENT_ID_LEN = 64
MAX_TITLE_LEN = 300
MAX_GOAL_LEN = 64

VALID_DEVICES = ("pc", "phone")
VALID_CATEGORIES = ("distraction", "focus", "commute", "utility")
VALID_MODES = ("walking", "bus")
NOTION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")

WEBAPP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp", "index.html")

BOT_KEY = web.AppKey("bot", Bot)


def _admin_id() -> int:
    return int(os.getenv("ADMIN_ID", "0"))


def _secret_ok(request: web.Request) -> bool:
    expected = os.getenv("WEBHOOK_SECRET", "")
    if not expected:
        # Fail closed: without a configured secret nothing is allowed through.
        return False
    supplied = request.headers.get("X-Webhook-Secret") or request.query.get("secret", "")
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _ping_device(request: web.Request) -> str | None:
    """Which device an authenticated request comes from: the X-Device header, or MacroDroid's user agent."""
    declared = request.headers.get("X-Device", "").strip().lower()
    if declared in VALID_DEVICES:
        return declared
    if "macrodroid" in request.headers.get("User-Agent", "").lower():
        return "phone"
    return None


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if request.path.startswith("/api/"):
        if not _secret_ok(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        device = _ping_device(request)
        if device:  # a live client counts as "connected" even while it only polls /api/token-balance
            try:
                await asyncio.to_thread(record_device_ping, device)
            except Exception:
                log.exception("recording the %s ping failed", device)
    return await handler(request)


async def handle_healthz(request: web.Request) -> web.Response:
    """Unauthenticated liveness probe (used by scripts/sync_tunnel_url.sh and the tunnel check)."""
    return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})


async def handle_rules(request: web.Request) -> web.Response:
    """rules.json (anti-cheat thresholds, proof rules, Notion neutrality) plus the five real goals."""
    rules = await asyncio.to_thread(strategist.load_rules)
    return web.json_response(dict(rules, goals=list(GOALS)), headers={"Cache-Control": "no-store"})


def _bad(message: str) -> web.Response:
    return web.json_response({"error": message}, status=400)


async def handle_activity(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except Exception:
        return _bad("invalid JSON body")
    if not isinstance(data, dict):
        return _bad("body must be a JSON object")

    device = str(data.get("device", "")).strip().lower()
    app_name = str(data.get("app", "")).strip()
    title = data.get("title") or ""
    category = str(data.get("category", "")).strip().lower()
    goal = data.get("goal")
    mode = data.get("mode")
    minutes = data.get("minutes")
    event_id = data.get("event_id")

    if device not in VALID_DEVICES:
        return _bad("device must be 'pc' or 'phone'")
    if category not in VALID_CATEGORIES:
        return _bad("category must be 'focus', 'distraction', 'utility' or 'commute'")
    if not app_name and category != "commute":
        return _bad("app is required")
    if not isinstance(title, str) or len(title) > MAX_TITLE_LEN:
        return _bad("title must be a string (max %d chars)" % MAX_TITLE_LEN)
    if goal is not None and (not isinstance(goal, str) or len(goal) > MAX_GOAL_LEN):
        return _bad("goal must be a string (max %d chars)" % MAX_GOAL_LEN)
    if category == "commute":
        mode = str(mode or "walking").strip().lower()
        if mode not in VALID_MODES:
            return _bad("mode must be 'walking' or 'bus'")
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_MINUTES:
        return _bad("minutes must be an integer between 1 and %d" % MAX_MINUTES)
    if event_id is not None and (
        not isinstance(event_id, str) or not event_id.strip() or len(event_id) > MAX_EVENT_ID_LEN
    ):
        return _bad("event_id must be a non-empty string (max 64 chars)")

    try:
        result = await log_telemetry_event(
            device, app_name or mode or "commute", category, minutes,
            event_id=event_id, title=title, goal=goal, mode=mode,
        )
    except Exception:
        log.exception("log_telemetry_event failed")
        # The event itself is stored first; a retry with the same event_id re-applies the token effects.
        return web.json_response({"error": "failed to apply event"}, status=502)

    balance = None
    bot = request.app[BOT_KEY]
    try:
        if result["bus_nudge"]:
            await bot.send_message(_admin_id(), BUS_NUDGE_TEXT)
        if result["crossed_distraction_block"] or result["reward"] > 0:
            balance = await get_token_balance()
        if result["crossed_distraction_block"]:
            await bot.send_message(
                _admin_id(),
                "⚠️ Chalg'ish davom etmoqda!\n"
                f"📱 {app_name} ({device})\n"
                f"➖ Bugun chalg'ish: -{result['distraction_total']} daq\n"
                f"💰 Token balansi: {balance} daq",
                reply_markup=resets.tip_keyboard(),
            )
        if result["reward"] > 0:
            await bot.send_message(
                _admin_id(),
                f"🎯 Fokus mukofoti: +{result['reward']} daq token\n💰 Token balansi: {balance} daq",
            )
    except Exception:
        # Stored and applied already; a failed notification must not fail the request.
        log.exception("failed to send telemetry notification")

    return web.json_response(
        {
            "ok": True,
            "duplicate": result["duplicate"],
            "category": result["category"],
            "goal": result["goal"],
            "deducted": result["deducted"],
            "reward": result["reward"],
            "distraction_today": result["distraction_total"],
            "focus_today": result["focus_total"],
            "notion_utility_today": result["notion_utility_total"],
            "commute_walking_today": result["commute_walking_total"],
            "commute_bus_today": result["commute_bus_total"],
            "balance": balance,
        }
    )


async def handle_token_balance(request: web.Request) -> web.Response:
    try:
        state = await get_lock_state()
    except Exception:
        log.exception("get_lock_state failed")
        return web.json_response({"error": "failed to read balance"}, status=502)
    return web.json_response(state)


async def _pending_proof() -> dict | None:
    try:
        return await asyncio.to_thread(anti_cheat.get_pending_proof, _admin_id())
    except Exception:
        log.exception("reading pending_proofs failed")
        return None


async def _attach_growth(data: dict) -> dict:
    """XP, gear, deadlines, micro-steps, rewards and the next curriculum topics (SQLite/JSON only)."""
    try:
        tasks = (data.get("today") or {}).get("tasks") or []
        block = await asyncio.to_thread(growth.dashboard_block, _admin_id(), tasks)
        block["requirement"] = await asyncio.to_thread(growth.requirement_for_gear, token_day(), block["gear"]["gear"])
        data["growth"] = block
    except Exception:
        log.exception("growth block failed")
        data.setdefault("errors", []).append("growth")
    return data


async def handle_dashboard(request: web.Request) -> web.Response:
    try:
        data = await get_dashboard_data()
    except Exception:
        log.exception("get_dashboard_data failed")
        return web.json_response({"error": "failed to build dashboard"}, status=502)
    data["pending_proof"] = await _pending_proof()
    await _attach_growth(data)
    return web.json_response(data, headers={"Cache-Control": "no-store"})


async def handle_task_complete(request: web.Request) -> web.Response:
    """Dashboard "✓ Bajarildi": the anti-cheat gate decides; the task is never marked Done unverified.

    proof_required / rejected -> 200 {"ok": false, "status": ..., "message": ...} (+ the request is also sent
    to the user's Telegram chat, where the proof is answered). approved / already_done -> the refreshed
    dashboard with ok=true and completed_task.
    """
    task_id = request.match_info["task_id"]
    if not NOTION_ID_RE.match(task_id):
        return _bad("invalid task id")
    try:
        outcome = await anti_cheat.request_completion(task_id, _admin_id())
    except Exception:
        log.exception("verification gate for task %s failed", task_id)
        return web.json_response({"error": "failed to update task"}, status=502)

    status = outcome["status"]
    if status == "not_found":
        return web.json_response({"ok": False, "status": "not_found", "message": outcome["message"]}, status=404)
    if not outcome["ok"]:
        if status == "proof_required":
            try:
                await request.app[BOT_KEY].send_message(_admin_id(), outcome["message"])
            except Exception:
                log.exception("failed to send the proof request to Telegram")
        body = {key: outcome.get(key) for key in ("status", "message", "logged_mins", "required_mins", "goal", "task_id", "light")}
        body["ok"] = False
        if status == "rejected":
            body["penalty"] = outcome.get("penalty", 0)
        return web.json_response(body, headers={"Cache-Control": "no-store"})

    # Done in Notion already; a failed dashboard refresh must not report a failed completion.
    data = await _fresh_dashboard()
    verification = {key: outcome.get(key) for key in ("status", "method", "reward", "xp", "logged_mins", "required_mins", "message")}
    return web.json_response(
        dict(data, ok=True, verification=verification,
             completed_task={"id": task_id, "status": "Done"}),
        headers={"Cache-Control": "no-store"},
    )


async def _fresh_dashboard() -> dict:
    try:
        data = await get_dashboard_data()
        data["pending_proof"] = await _pending_proof()
        return await _attach_growth(data)
    except Exception:
        log.exception("dashboard refresh failed")
        return {}


async def _json_body(request: web.Request) -> dict | None:
    try:
        data = await request.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _no_store(body: dict, status: int = 200) -> web.Response:
    return web.json_response(body, status=status, headers={"Cache-Control": "no-store"})


async def handle_task_proof_note(request: web.Request) -> web.Response:
    """Dashboard: answer the pending proof request of this task with a text (a 1-line note for short tasks)."""
    task_id = request.match_info["task_id"]
    if not NOTION_ID_RE.match(task_id):
        return _bad("invalid task id")
    data = await _json_body(request)
    note = str((data or {}).get("note") or "").strip()
    if not note or len(note) > 1000:
        return _bad("note must be 1..1000 characters")
    pending = await _pending_proof()
    if pending is None or growth.norm_task_id(pending["task_id"]) != growth.norm_task_id(task_id):
        return _no_store({"ok": False, "status": "no_pending", "message": "Bu vazifa uchun dalil kutilmayapti."})
    try:
        outcome = await anti_cheat.handle_proof(_admin_id(), text=note)
    except Exception:
        log.exception("proof note for %s failed", task_id)
        return web.json_response({"error": "failed to verify"}, status=502)
    if outcome is None:
        return _no_store({"ok": False, "status": "no_pending", "message": "Dalil so'rovi muddati o'tgan. Qayta bosing."})
    if outcome["status"] != "approved":
        return _no_store({"ok": False, "status": outcome["status"], "message": outcome["message"], "task_id": task_id})
    return _no_store(dict(await _fresh_dashboard(), ok=True, verification=outcome))


async def handle_honor_pass(request: web.Request) -> web.Response:
    task_id = request.match_info["task_id"]
    if not NOTION_ID_RE.match(task_id):
        return _bad("invalid task id")
    try:
        outcome = await anti_cheat.use_honor_pass(task_id, _admin_id())
    except Exception:
        log.exception("honor pass for %s failed", task_id)
        return web.json_response({"error": "failed to update task"}, status=502)
    if outcome["status"] == "not_found":
        return _no_store({"ok": False, "status": "not_found", "message": outcome["message"]}, status=404)
    if not outcome["ok"]:
        return _no_store({k: outcome.get(k) for k in ("ok", "status", "message", "honor_left")})
    return _no_store(dict(await _fresh_dashboard(), ok=True, verification=outcome))


async def handle_slice(request: web.Request) -> web.Response:
    """🔪 Bo'lakla: generate (once) and return the task's micro-steps — the client shows one at a time."""
    task_id = request.match_info["task_id"]
    if not NOTION_ID_RE.match(task_id):
        return _bad("invalid task id")
    try:
        tasks = await get_today_tasks()
        task = next((t for t in tasks if growth.norm_task_id(t["id"]) == growth.norm_task_id(task_id)), None)
        if task is None:
            return _no_store({"ok": False, "status": "not_found", "message": "Vazifa bugungi ro'yxatda topilmadi."}, 404)
        state = await growth.ensure_steps(task, anti_cheat.infer_task_goal(task))
        steps = await asyncio.to_thread(growth.get_steps, task["id"])
    except Exception:
        log.exception("slicing %s failed", task_id)
        return web.json_response({"error": "failed to slice task"}, status=502)
    return _no_store(dict(state, ok=True, task_id=task["id"], steps=steps))


async def handle_micro_step_complete(request: web.Request) -> web.Response:
    step_id = request.match_info["step_id"]
    if not step_id.isdigit():
        return _bad("invalid step id")
    state = await asyncio.to_thread(growth.complete_step, int(step_id))
    if state is None:
        return _no_store({"ok": False, "status": "not_found"}, 404)
    state["xp_summary"] = await asyncio.to_thread(growth.xp_summary)
    return _no_store(dict(state, ok=True))


async def handle_rewards(request: web.Request) -> web.Response:
    summary = await asyncio.to_thread(growth.xp_summary)
    rewards = await asyncio.to_thread(growth.list_rewards)
    return _no_store({"ok": True, "xp": summary, "rewards": rewards})


async def handle_reward_add(request: web.Request) -> web.Response:
    data = await _json_body(request)
    if data is None:
        return _bad("body must be a JSON object")
    try:
        reward = await asyncio.to_thread(growth.add_reward, data.get("title"), data.get("xp_cost"))
    except ValueError as exc:
        return _bad(str(exc))
    return _no_store({"ok": True, "reward": reward, "rewards": await asyncio.to_thread(growth.list_rewards)})


async def handle_reward_redeem(request: web.Request) -> web.Response:
    reward_id = request.match_info["reward_id"]
    if not reward_id.isdigit():
        return _bad("invalid reward id")
    result = await asyncio.to_thread(growth.redeem_reward, int(reward_id))
    result["xp"] = await asyncio.to_thread(growth.xp_summary)
    return _no_store(result, status=404 if result["status"] == "not_found" else 200)


async def handle_gear(request: web.Request) -> web.Response:
    data = await _json_body(request)
    if data is None:
        return _bad("body must be a JSON object")
    try:
        gear = await asyncio.to_thread(growth.set_gear, _admin_id(), data.get("gear"))
    except ValueError as exc:
        return _bad(str(exc))
    return _no_store({"ok": True, "gear": growth.gear_view(gear),
                      "requirement": await asyncio.to_thread(growth.requirement_for_gear, token_day(), gear)})


async def handle_survival(request: web.Request) -> web.Response:
    result = await asyncio.to_thread(growth.complete_survival, _admin_id())
    result["xp_summary"] = await asyncio.to_thread(growth.xp_summary)
    return _no_store(result)


async def handle_curriculum(request: web.Request) -> web.Response:
    data = await asyncio.to_thread(curriculum.load)
    return _no_store(dict(data, next=await asyncio.to_thread(curriculum.next_per_goal, data)))


def _read_webapp() -> bytes | None:
    try:
        with open(WEBAPP_PATH, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


async def handle_webapp(request: web.Request) -> web.Response:
    # Read on every request (no caching) so a redeployed page is live at once.
    body = await asyncio.to_thread(_read_webapp)
    if body is None:
        return web.Response(status=404, text="webapp/index.html not found")
    return web.Response(
        body=body,
        content_type="text/html",
        charset="utf-8",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
            # The page URL carries ?secret=; never leak it to the CDN through the Referer header.
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


def create_webhook_app(bot: Bot) -> web.Application:
    app = web.Application(middlewares=[auth_middleware])
    app[BOT_KEY] = bot
    app.router.add_get("/healthz", handle_healthz)
    app.router.add_get("/api/rules", handle_rules)
    app.router.add_post("/api/activity", handle_activity)
    app.router.add_get("/api/token-balance", handle_token_balance)
    app.router.add_get("/api/dashboard", handle_dashboard)
    app.router.add_post("/api/tasks/{task_id}/complete", handle_task_complete)
    app.router.add_post("/api/tasks/{task_id}/note", handle_task_proof_note)
    app.router.add_post("/api/tasks/{task_id}/honor-pass", handle_honor_pass)
    app.router.add_post("/api/tasks/{task_id}/slice", handle_slice)
    app.router.add_post("/api/micro-steps/{step_id}/complete", handle_micro_step_complete)
    app.router.add_get("/api/rewards", handle_rewards)
    app.router.add_post("/api/rewards", handle_reward_add)
    app.router.add_post("/api/rewards/{reward_id}/redeem", handle_reward_redeem)
    app.router.add_post("/api/gear", handle_gear)
    app.router.add_post("/api/gear/survival", handle_survival)
    app.router.add_get("/api/curriculum", handle_curriculum)
    app.router.add_get("/webapp", handle_webapp)
    return app


async def start_webhook_server(
    bot: Bot, host: str = WEBHOOK_HOST, port: int = WEBHOOK_PORT
) -> web.AppRunner:
    if not os.getenv("WEBHOOK_SECRET"):
        log.warning("WEBHOOK_SECRET is not set: every /api/* request will be rejected with 401")
    runner = web.AppRunner(create_webhook_app(bot))
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("Webhook server listening on %s:%s", host, port)
    return runner
