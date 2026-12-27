# EventFlow

A FastAPI webhook sandbox for meeting and messaging events. Send the same request twice, simulate a timeout, or inspect a failed delivery without connecting a real customer account.

## Try it locally

Use Python 3.12 with a fresh virtual environment. In Windows PowerShell run

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:EVENTFLOW_KEY = python -c "import secrets; print(secrets.token_hex(24))"
$env:EVENTFLOW_KEY
python -m uvicorn app:app
```

On Linux or macOS use `source .venv/bin/activate` and `export EVENTFLOW_KEY=$(python -c "import secrets; print(secrets.token_hex(24))")` instead of the PowerShell activation and assignment. Keep the key local.

Open http://127.0.0.1:8000 and enter the key. Choose **Timeout once**, send a test event and repeat it. Watch the duplicate count increase while the activity feed gets one entry. Choose **Persistent outage** and click **Diagnose** after three failed attempts. Interactive API documentation lives at /docs.

## Request contract

Use the X-API-Key header on all data routes. POST /webhooks accepts a synthetic event like this one.

```json
{"id":"meeting-42","kind":"meeting.started","room":"studio","mode":"normal"}
```

Supported kinds are meeting.started, meeting.ended and message.created. Mode defaults to normal. The server returns 202 after persisting the event. An identical repeat returns duplicate=true. Reusing an ID with different content returns 409. GET /events lists the latest 50 events and all-time counters. POST /events/{id}/diagnose provides read-only suggestions for retrying or dead events.

## How delivery works

```mermaid
flowchart LR
  A[Webhook] --> B[(Unique inbox)]
  B --> C[Two polling workers]
  C --> D[(Local activity feed)]
  C --> E[Retry after 2 or 4 seconds]
  E --> B
  C --> F[Dead letter]
  F --> G[Human review]
```

Workers claim rows with a conditional update and a 30-second lease. A later claim increments the attempt number, which prevents the previous worker from committing stale results. The local feed write and state transition share one transaction. External effects would need their own idempotency keys. Events can complete out of order.

## Reproduce the checks

Run `python -m unittest -v` for eight tests. The default suite uses temporary SQLite databases. Only set TEST_DATABASE_URL for a disposable PostgreSQL test database because the suite clears its inbox and feed tables. GitHub Actions includes both backends.

With the server running, set the same EVENTFLOW_KEY in a second terminal and run `python demo.py`. The demo sends each event twice and checks the results. A local SQLite run produced the following results.

| Scenario | Final state | Attempts | Duplicates suppressed |
| --- | --- | ---: | ---: |
| Normal | done | 1 | 1 |
| Timeout once | done | 2 | 1 |
| Outage | dead | 3 | 1 |

## Optional services

For PostgreSQL, set PG_PASSWORD to a random alphanumeric value and EVENTFLOW_KEY to a separate random key, then run `docker compose up --build`. The database uses a named volume. SQLite is the default for direct Python runs.

To enable model suggestions set LLM_URL to a trusted OpenAI-compatible chat completions endpoint, LLM_MODEL to its model name and optionally LLM_KEY. Restart the server. Only state, attempt count and error code go to the model on a diagnosis request. Review suggestions manually. The model has no execution tools. The service falls back to local guidance if unconfigured or unavailable. Tests mock the model response and timeout.

## Scope

This local prototype uses a custom webhook format and a simulated downstream service. It does not connect to Webex. Use synthetic data only. Before public deployment add provider-specific signature verification, rate limits, separate operator permissions and retention controls.
