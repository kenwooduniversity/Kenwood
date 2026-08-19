"""
Weekly Agenda Agent.

Every Monday at 9am ET, scans the Notion "Project Tracker" database, builds a
per-division meeting agenda (overview + talking points) grounded only in the
open tasks tagged to that division, and DMs it to that division's meeting
host on Slack from the Kenwood app.

Setup:
    pip install -r requirements.txt
    Set NOTION_API_KEY   (Notion internal integration token, shared with the
                           Project Tracker page)
    Set SLACK_BOT_TOKEN  (Slack bot token for the "Kenwood" app, scopes:
                           chat:write, im:write, users:read)
    Set ANTHROPIC_API_KEY

Usage:
    python agenda_agent.py            # only runs if it's ~9am ET on a Monday
    python agenda_agent.py --force    # ignore the day/time gate (manual/testing)
    python agenda_agent.py --dry-run  # print agendas instead of sending to Slack
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import anthropic
import requests

NOTION_API_KEY = os.environ.get("NOTION_API_KEY", "")
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN", "")

NOTION_VERSION = "2025-09-03"
NOTION_API_BASE = "https://api.notion.com/v1"

# "Project Tracker" data source in the Kenwood Notion workspace.
PROJECT_TRACKER_DATA_SOURCE_ID = "31618212-f29c-808e-a639-000bce63b66b"

ET_ZONE = ZoneInfo("America/New_York")

# One entry per weekly division meeting. `divisions` lists the values of the
# Notion "Divisions" multi-select property to pull tasks from; `keyword`
# is an extra Task name/Description text filter used when a meeting doesn't
# have a matching Divisions tag yet (see notes below).
#
# NOTE: "AI" and "weekly meeting" are not options on the Project Tracker's
# Divisions property today. AI falls back to a keyword search on task text;
# weekly meeting is treated as a cross-division leadership overview. Add an
# "AI" Divisions option in Notion and set divisions=["AI"] below once it
# exists, for a more precise agenda.
# NOTE: "Kenny" only matched one Slack account (Kenneth Ocasio) — confirm
# that's the right person for Project Management before relying on this.
MEETINGS = [
    {
        "meeting_name": "Marketing",
        "host_name": "Zac",
        "host_slack_id": "U0AAVTLCZ2Q",
        "divisions": ["Marketing"],
        "keyword": None,
    },
    {
        "meeting_name": "Project Management",
        "host_name": "Kenny",
        "host_slack_id": "U09F9QVL144",
        "divisions": ["Project Management"],
        "keyword": None,
    },
    {
        "meeting_name": "Real Estate",
        "host_name": "Dr. Arcuri",
        "host_slack_id": "U0A1WSFBQ4T",
        "divisions": ["Real Estate"],
        "keyword": None,
    },
    {
        "meeting_name": "Weekly Leadership Meeting",
        "host_name": "Paul",
        "host_slack_id": "U09TTTKK3FV",
        "divisions": None,  # None = pull open tasks across every division
        "keyword": None,
    },
    {
        "meeting_name": "KPI",
        "host_name": "Joe",
        "host_slack_id": "U0BB8DYJP8Q",
        "divisions": ["KPI"],
        "keyword": None,
    },
    {
        "meeting_name": "AI",
        "host_name": "Hammad",
        "host_slack_id": "U0BALSN1A7J",
        "divisions": [],
        "keyword": "AI",
    },
    {
        "meeting_name": "Curriculum",
        "host_name": "Eason",
        "host_slack_id": "U09U0C55BBL",
        "divisions": ["Curriculum"],
        "keyword": None,
    },
    {
        "meeting_name": "Grants",
        "host_name": "Michael",
        "host_slack_id": "U0AAHRYUFL5",
        "divisions": ["Grants"],
        "keyword": None,
    },
]

AGENDA_SYSTEM_PROMPT = """You are the Agenda Agent for Kenwood, a nonprofit. \
You write the weekly agenda a division meeting host reads at the start of \
their meeting.

You will be given the meeting name and a JSON list of open tasks from the \
Notion Project Tracker (each with task name, status, priority, assignee, \
due date, and whether it's past due). Some tasks may have no due date or \
no assignee.

Rules:
- Ground everything only in the tasks provided. Never invent tasks, \
deadlines, names, or outcomes that aren't in the data.
- If the list is empty, say so plainly and suggest using the meeting to set \
new priorities for the division instead of inventing talking points.
- Write in a concise, professional tone suitable for a Slack message.

Output exactly two sections, in Slack markdown:

*Overview*
1-3 sentences: how many open tasks, how many are past due, and the overall \
state of the division's work right now.

*Talking Points*
A bulleted list (3-6 items) of what's worth discussing in the meeting: \
past-due or blocked items, upcoming deadlines, high-priority/urgent tasks, \
and anything worth flagging. Skip routine on-track tasks unless the list \
is short.

Return only those two sections, nothing else."""


def notion_headers() -> dict:
    return {
        "Authorization": f"Bearer {NOTION_API_KEY}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def query_tasks(divisions: list[str] | None, keyword: str | None) -> list[dict]:
    """Queries the Project Tracker for open (non-Done) tasks matching the
    given Divisions tags and/or a Task name/Description keyword."""
    filters = [{"property": "Status", "status": {"does_not_equal": "Done"}}]

    if divisions:
        division_filters = [
            {"property": "Divisions", "multi_select": {"contains": d}} for d in divisions
        ]
        filters.append({"or": division_filters} if len(division_filters) > 1 else division_filters[0])

    if keyword:
        filters.append(
            {
                "or": [
                    {"property": "Task name", "title": {"contains": keyword}},
                    {"property": "Description", "rich_text": {"contains": keyword}},
                ]
            }
        )

    body = {"filter": {"and": filters}, "sorts": [{"property": "Due date", "direction": "ascending"}]}

    tasks = []
    cursor = None
    while True:
        if cursor:
            body["start_cursor"] = cursor
        resp = requests.post(
            f"{NOTION_API_BASE}/data_sources/{PROJECT_TRACKER_DATA_SOURCE_ID}/query",
            headers=notion_headers(),
            json=body,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        tasks += [simplify_task(page) for page in data.get("results", [])]
        cursor = data.get("next_cursor")
        if not data.get("has_more"):
            break

    return tasks


def simplify_task(page: dict) -> dict:
    props = page["properties"]
    due = props.get("Due date", {}).get("date")
    return {
        "task_name": "".join(t["plain_text"] for t in props.get("Task name", {}).get("title", [])),
        "status": (props.get("Status", {}).get("status") or {}).get("name"),
        "priority": (props.get("Priority", {}).get("select") or {}).get("name"),
        "divisions": [o["name"] for o in props.get("Divisions", {}).get("multi_select", [])],
        "due_date": due.get("start") if due else None,
        "past_due": bool((props.get("Past due", {}).get("formula") or {}).get("boolean")),
        "url": page.get("url"),
    }


def build_agenda(client: anthropic.Anthropic, meeting_name: str, tasks: list[dict]) -> str:
    user_content = json.dumps({"meeting": meeting_name, "tasks": tasks}, indent=2)
    resp = client.messages.create(
        model="claude-sonnet-5",
        max_tokens=800,
        system=AGENDA_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_content}],
    )
    return resp.content[0].text.strip()


def slack_headers() -> dict:
    return {"Authorization": f"Bearer {SLACK_BOT_TOKEN}", "Content-Type": "application/json"}


def open_dm_channel(user_id: str) -> str:
    resp = requests.post(
        "https://slack.com/api/conversations.open",
        headers=slack_headers(),
        json={"users": user_id},
        timeout=15,
    )
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"conversations.open failed for {user_id}: {data.get('error')}")
    return data["channel"]["id"]


def send_dm(user_id: str, text: str) -> None:
    channel_id = open_dm_channel(user_id)
    resp = requests.post(
        "https://slack.com/api/chat.postMessage",
        headers=slack_headers(),
        json={"channel": channel_id, "text": text},
        timeout=15,
    )
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"chat.postMessage failed for {user_id}: {data.get('error')}")


def is_scheduled_run_time() -> bool:
    now = datetime.now(ET_ZONE)
    return now.weekday() == 0 and now.hour == 9


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="ignore the Monday 9am ET gate")
    parser.add_argument("--dry-run", action="store_true", help="print agendas instead of sending to Slack")
    args = parser.parse_args()

    if not args.force and not is_scheduled_run_time():
        print("Not Monday 9am ET; exiting without action. Use --force to override.")
        sys.exit(0)

    client = anthropic.Anthropic()
    sent = 0

    for meeting in MEETINGS:
        tasks = query_tasks(meeting["divisions"], meeting["keyword"])
        agenda_body = build_agenda(client, meeting["meeting_name"], tasks)
        header = f"*{meeting['meeting_name']} — Weekly Agenda*\n"
        message = header + agenda_body

        if args.dry_run:
            print(f"\n===== DM to {meeting['host_name']} ({meeting['host_slack_id']}) =====")
            print(message)
            continue

        send_dm(meeting["host_slack_id"], message)
        sent += 1
        print(f"Sent {meeting['meeting_name']} agenda to {meeting['host_name']}.")

    if not args.dry_run:
        print(f"Sent {sent}/{len(MEETINGS)} agendas.")


if __name__ == "__main__":
    if not NOTION_API_KEY or not SLACK_BOT_TOKEN:
        sys.exit("Set NOTION_API_KEY and SLACK_BOT_TOKEN in the environment.")
    main()
