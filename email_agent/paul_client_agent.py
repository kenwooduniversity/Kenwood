"""
Paul client-email drafting agent.

Scans connect@kenwoodusa.org for client/partner correspondence that needs a
reply and saves a drafted response in Gmail Drafts. Never sends anything.

"Paul" is Paul Lomanto's own name, so a bare keyword search for "Paul" also
matches huge amounts of noise (Zoom sign-in codes, calendar notifications,
meeting RSVPs). To avoid that, real client/partner threads are tracked with
the Gmail label PROCESSED_LABEL below, plus an automated-sender exclusion
list for anything not yet labeled.

Setup:
    pip install -r requirements.txt
    Place OAuth credentials at credentials.json (Gmail API, scopes:
    gmail.readonly, gmail.modify, gmail.compose) and run once interactively
    to generate token.json.
    Set ANTHROPIC_API_KEY in the environment.

Usage:
    python paul_client_agent.py
"""

from __future__ import annotations

import base64
import os
from email.mime.text import MIMEText

import anthropic
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
]

CLIENT_LABEL = "Paul"
PROCESSED_LABEL = "Paul-Agent-Drafted"
SIGNATURE = "Best,\nPaul Lomanto\nExecutive Director, Kenwood"

AUTOMATED_SENDER_MARKERS = (
    "no-reply@",
    "noreply@",
    "donotreply@",
    "mailer-daemon",
    "notifications@",
    "calendar-notification@google.com",
    "@zoom.us",
)

SELF_ADDRESS = "connect@kenwoodusa.org"

DRAFT_SYSTEM_PROMPT = f"""You draft email replies on behalf of Paul Lomanto, \
Executive Director of Kenwood, a nonprofit. You will be given an email \
thread. Decide whether the last inbound message needs a reply.

Rules:
- Ground the reply only in what is actually stated in the thread. Never \
invent facts, prices, dates, or decisions that aren't already there.
- If the message asks Paul to make a business decision, approve a price or \
contract term, or commit to something only a human should decide (money, \
contracts, hiring, legal terms), do not fabricate that decision. Instead \
write a warm acknowledgment that Paul will follow up with specifics soon.
- If the thread is already resolved (last message was sent by Kenwood, or \
is a pure closing remark / reaction needing no response), reply with \
exactly the string NO_REPLY_NEEDED and nothing else.
- If the thread is high-stakes or emotionally sensitive (legal dispute, \
complaint, etc.), reply with exactly the string SKIP_SENSITIVE and nothing \
else.
- Otherwise write a substantive, warm, professional reply in Paul's usual \
tone (friendly, first-name, concise), addressing what was actually raised.
- Always end the email body with exactly this signature on its own lines:

{SIGNATURE}

Return only the email body text (no subject line, no commentary)."""


def get_gmail_service():
    creds = None
    if os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open("token.json", "w") as f:
            f.write(creds.to_json())
    return build("gmail", "v1", credentials=creds)


def get_label_id(service, name: str) -> str:
    labels = service.users().labels().list(userId="me").execute()["labels"]
    for label in labels:
        if label["name"] == name:
            return label["id"]
    created = service.users().labels().create(
        userId="me", body={"labelListVisibility": "labelShow", "messageListVisibility": "show", "name": name}
    ).execute()
    return created["id"]


def is_automated_sender(sender: str) -> bool:
    sender = sender.lower()
    return any(marker in sender for marker in AUTOMATED_SENDER_MARKERS)


def find_candidate_threads(service, client_label_id: str, processed_label_id: str) -> list[dict]:
    candidates = []

    # Source A: curated backlog already labeled "Paul" but not yet handled.
    query_a = f"label:{CLIENT_LABEL} -label:{PROCESSED_LABEL}"
    candidates += list_threads(service, query_a)

    # Source B: new mail mentioning "Paul" not yet in the curated label.
    query_b = f"Paul -label:{PROCESSED_LABEL} -label:{CLIENT_LABEL} -in:draft -in:sent in:inbox newer_than:2d"
    candidates += list_threads(service, query_b)

    return candidates


def list_threads(service, query: str) -> list[dict]:
    threads = []
    page_token = None
    while True:
        resp = service.users().threads().list(userId="me", q=query, pageToken=page_token).execute()
        threads += resp.get("threads", [])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return threads


def get_full_thread(service, thread_id: str) -> dict:
    return service.users().threads().get(userId="me", id=thread_id, format="full").execute()


def extract_text(message: dict) -> str:
    payload = message["payload"]
    parts = payload.get("parts") or [payload]
    for part in parts:
        if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
            return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="ignore")
    return ""


def header(message: dict, name: str) -> str:
    for h in message["payload"]["headers"]:
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def draft_reply(client: anthropic.Anthropic, thread_text: str) -> str:
    resp = client.messages.create(
        model="claude-sonnet-5",
        max_tokens=1000,
        system=DRAFT_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": thread_text}],
    )
    return resp.content[0].text.strip()


def build_thread_text(service, thread: dict) -> tuple[str, dict, bool]:
    """Returns (rendered thread text, last inbound message, thread already answered)."""
    messages = thread["messages"]
    last = messages[-1]
    last_from = header(last, "From")
    already_answered = SELF_ADDRESS in last_from

    last_inbound = None
    for m in reversed(messages):
        if SELF_ADDRESS not in header(m, "From"):
            last_inbound = m
            break

    rendered = []
    for m in messages:
        rendered.append(f"From: {header(m, 'From')}\nSubject: {header(m, 'Subject')}\n\n{extract_text(m)}")
    return "\n\n---\n\n".join(rendered), last_inbound, already_answered


def create_draft(service, to_addr: str, subject: str, body: str, thread_id: str, reply_to_message_id: str) -> None:
    message = MIMEText(body)
    message["to"] = to_addr
    message["subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    message["In-Reply-To"] = reply_to_message_id
    message["References"] = reply_to_message_id
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    service.users().drafts().create(
        userId="me",
        body={"message": {"raw": raw, "threadId": thread_id}},
    ).execute()


def main() -> None:
    service = get_gmail_service()
    client = anthropic.Anthropic()

    client_label_id = get_label_id(service, CLIENT_LABEL)
    processed_label_id = get_label_id(service, PROCESSED_LABEL)

    scanned = drafted = skipped = 0

    for thread_ref in find_candidate_threads(service, client_label_id, processed_label_id):
        scanned += 1
        thread = get_full_thread(service, thread_ref["id"])
        thread_text, last_inbound, already_answered = build_thread_text(service, thread)

        labels_to_add = [processed_label_id]
        if is_automated_sender(header(last_inbound or thread["messages"][-1], "From")):
            skipped += 1
            continue

        if already_answered or last_inbound is None:
            service.users().threads().modify(
                userId="me", id=thread["id"], body={"addLabelIds": labels_to_add}
            ).execute()
            skipped += 1
            continue

        reply_text = draft_reply(client, thread_text)
        if reply_text in ("NO_REPLY_NEEDED", "SKIP_SENSITIVE"):
            service.users().threads().modify(
                userId="me", id=thread["id"], body={"addLabelIds": labels_to_add}
            ).execute()
            skipped += 1
            continue

        sender_addr = header(last_inbound, "From")
        subject = header(last_inbound, "Subject")
        rfc_message_id = header(last_inbound, "Message-ID")
        create_draft(service, sender_addr, subject, reply_text, thread["id"], rfc_message_id)

        service.users().threads().modify(
            userId="me", id=thread["id"], body={"addLabelIds": labels_to_add + [client_label_id]}
        ).execute()
        drafted += 1

    print(f"Scanned {scanned} threads, drafted {drafted} replies, skipped {skipped}.")


if __name__ == "__main__":
    main()
