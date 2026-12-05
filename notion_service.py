from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo
from notion_client import AsyncClient
from dotenv import load_dotenv

load_dotenv()

notion = AsyncClient(auth=os.getenv("NOTION_TOKEN"), notion_version="2022-06-28")
TZ = ZoneInfo("Asia/Tashkent")

DB_GOALS = os.getenv("DB_GOALS_ID")
DB_TASKS = os.getenv("DB_TASKS_ID")
DB_LOGS = os.getenv("DB_LOGS_ID")
DB_TOKENS = os.getenv("DB_TOKENS_ID")


async def add_task_to_notion(
    task_name: str,
    planned_mins: int = 30,
    actual_mins: int = 0,
    context: str = "Kompyuter-Fokus",
    status: str = "To Do",
    proof_note: str = "",
    date_iso: str | None = None,
):
    if not date_iso:
        date_iso = datetime.now(TZ).isoformat()

    properties = {
        "Task Name": {"title": [{"text": {"content": task_name}}]},
        "Date": {"date": {"start": date_iso}},
        "Planned Mins": {"number": planned_mins},
        "Actual Mins": {"number": actual_mins},
        "Context": {"select": {"name": context}},
        "Status": {"status": {"name": status}},
    }
    if proof_note:
        properties["Proof Note"] = {"rich_text": [{"text": {"content": proof_note}}]}

    return await notion.pages.create(
        parent={"database_id": DB_TASKS},
        properties=properties,
    )


async def get_today_tasks():
    today_str = datetime.now(TZ).strftime("%Y-%m-%d")
    response = await notion.request(
        path=f"databases/{DB_TASKS}/query",
        method="POST",
        body={
            "filter": {
                "property": "Date",
                "date": {"on_or_after": f"{today_str}T00:00:00+05:00"},
            }
        },
    )
    tasks = []
    for page in response.get("results", []):
        props = page["properties"]
        title_list = props.get("Task Name", {}).get("title", [])
        name = title_list[0]["text"]["content"] if title_list else "Nomsiz vazifa"
        status = props.get("Status", {}).get("status", {}).get("name", "To Do")
        mins = props.get("Planned Mins", {}).get("number") or 0
        tasks.append({"id": page["id"], "name": name, "status": status, "mins": mins})
    return tasks


async def update_task_status(page_id: str, status: str = "Done", actual_mins: int = 0, proof_note: str = ""):
    props = {"Status": {"status": {"name": status}}}
    if actual_mins > 0:
        props["Actual Mins"] = {"number": actual_mins}
    if proof_note:
        props["Proof Note"] = {"rich_text": [{"text": {"content": proof_note}}]}
    await notion.pages.update(page_id=page_id, properties=props)


async def add_token_or_penalty(reason: str, entry_type: str, minutes: int):
    today_str = datetime.now(TZ).strftime("%Y-%m-%d")
    await notion.pages.create(
        parent={"database_id": DB_TOKENS},
        properties={
            "Reason": {"title": [{"text": {"content": reason}}]},
            "Date": {"date": {"start": today_str}},
            "Type": {"select": {"name": entry_type}},
            "Minutes Balance": {"number": minutes},
            "Active": {"checkbox": True},
        },
    )
