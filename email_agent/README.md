# Paul client-email drafting agent

Scans `connect@kenwoodusa.org` for client/partner correspondence that needs a
reply and saves a drafted response in Gmail Drafts. It never sends anything.

## Why not a bare "contains Paul" search

"Paul" is Paul Lomanto's own name, so a raw keyword search also matches
Zoom sign-in codes, calendar notifications, meeting RSVPs, and self-forwards
addressed to him. To avoid drafting replies to that noise, the agent:

- Treats the existing Gmail label `Paul` as the curated set of real
  client/partner threads.
- Only considers *new* keyword matches from real human senders (excluding
  `no-reply@`, `calendar-notification@google.com`, `@zoom.us`, and similar
  automated senders).
- Tracks handled threads with a `Paul-Agent-Drafted` label so nothing is
  redrafted on the next run.
- Reads the *full* thread (not just the search snippet) before deciding,
  and skips threads that are already answered, already closed out with a
  reaction/closing remark, or that need a business/legal/financial decision
  only a human should make.

## Setup

1. `pip install -r requirements.txt`
2. Create a Google Cloud OAuth client (Desktop app) with the Gmail API
   enabled, download it as `credentials.json` in this directory.
3. Set `ANTHROPIC_API_KEY` in the environment.
4. Run `python paul_client_agent.py` once interactively to complete the
   OAuth flow (creates `token.json`); subsequent runs are unattended.

## Running on a schedule

Run `paul_client_agent.py` hourly (e.g. cron, a scheduled Cloud Function, or
a GitHub Actions workflow) with `credentials.json` / `token.json` mounted
and `ANTHROPIC_API_KEY` set as a secret.

## Signature

Every drafted reply ends with:

```
Best,
Paul Lomanto
Executive Director, Kenwood
```
