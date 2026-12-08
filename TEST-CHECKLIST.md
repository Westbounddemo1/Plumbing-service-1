# 10-minute deployment and test checklist

## Minutes 0–3: install and configure

Put `server.py` and `index.html` in one directory. Use Python 3.10+.

```bash
python -m venv .venv
source .venv/bin/activate
pip install fastapi "uvicorn[standard]" httpx "pydantic[email]"
```

Set these five secret names in your hosting provider's secret manager (never in HTML or source control): `LLM_API_KEY`, `MAIL_API_KEY`, `MAIL_INBOX_ID`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID`. Enter the actual credentials in the hosting provider secret settings; do not paste them into this checklist or the source files.

The LLM uses the OpenAI-compatible Chat Completions API with `gpt-4o-mini`. AgentMail sends customer acknowledgements, emergency owner email alerts and the daily digest. The app looks up the AgentMail inbox metadata to resolve the inbox email address for owner notifications. Confirm the inbox GET response contains an email address and outbound sending is enabled.

Start one worker (the in-process morning scheduler must not run in multiple workers):

```bash
uvicorn server:app --host 0.0.0.0 --port 8000 --workers 1
```

Deploy behind HTTPS. Do not expose `plumbing.sqlite3` publicly.

## Minutes 3–4: open the pages

- Customer page: `the deployed HTTPS origin + `/``
- Self-check console: `the deployed HTTPS origin + `/`test`
- Run T1, T2, T3, T4, T5 in that order. T4 must be last because it consumes the 10/minute IP rate bucket.

## Minutes 4–8: exact endpoint tests

Set your base URL:

```bash
BASE="http://127.0.0.1:8000"  # for the local deployment started above; change to the actual HTTPS origin after deployment
```

### T1 — health

```bash
curl -i "$BASE/health"
```

Expected HTTP 200: `{"status":"online"}`.

### T2 — valid capture (routine)

```bash
curl -i -X POST "$BASE/api/event" -H "Content-Type: application/json" -d '{
"name":"Demo Customer","email":"demo.customer@example.com","phone":"+1 212 555 0188",
"address":"123 Example Street, Manhattan, New York, NY 10001",
"problem":"Water is leaking under the kitchen sink and the cabinet is getting wet.",
"hazard":"water","urgency":"routine"}'
```

Expected HTTP 200 with record `id` and category. This routine event is stored and queued; it does not send an immediate owner email or Telegram alert. The customer acknowledgement email is attempted.

### T3 — URL/spam drop

```bash
curl -i -X POST "$BASE/api/event" -H "Content-Type: application/json" -d '{
"name":"Spam Test","email":"spam@example.com","phone":"+1 212 555 0100",
"address":"123 Example Street, Manhattan, New York, NY 10001",
"problem":"Please visit https://spam.example for cheap backlinks.",
"hazard":"neither","urgency":"routine"}'
```

Expected HTTP 400: `{"detail":"submission dropped: contains URLs"}`. For spam-only rejection, submit the problem `SEO services backlinks for sale` without a URL; expected `submission dropped: contains spam`. Rejected submissions are not stored.

### Emergency alert test (before T4)

```bash
curl -i -X POST "$BASE/api/event" -H "Content-Type: application/json" -d '{
"name":"Emergency Demo","email":"demo.customer@example.com","phone":"+1 212 555 0199",
"address":"456 Sample Avenue, Brooklyn, New York, NY 11201",
"problem":"There is a strong smell of gas in the kitchen. We are outside now.",
"hazard":"gas","urgency":"emergency"}'
```

Expected HTTP 200 and `EMERGENCY`. The AI result and inquiry row are committed before notification attempts. Both owner email and Telegram are attempted; customer acknowledgement is also attempted. For suspected gas leak, leave the building and call 911 from outside. The form is not emergency dispatch.

### T4 — rate-limit flood (run last)

The service allows 10 requests per 60 seconds per IP. This makes 11 valid submissions:

```bash
for i in $(seq 1 11); do
  curl -s -o /tmp/plumb-$i.json -w "attempt $i: HTTP %{http_code}\n" \
    -X POST "$BASE/api/event" -H "Content-Type: application/json" \
    -d "{\"name\":\"Flood Test $i\",\"email\":\"flood$i@example.com\",\"phone\":\"+1 212 555 0188\",\"address\":\"123 Example Street, Manhattan, New York, NY 10001\",\"problem\":\"Routine faucet drip, test submission number $i.\",\"hazard\":\"water\",\"urgency\":\"routine\"}"
done
```

Expected: up to 10 requests return HTTP 200 (prior requests in that same minute count too); the next returns HTTP 429. Wait 60 seconds before more POST tests.

### T5 — view rows

```bash
curl -i "$BASE/api/inquiries?limit=100"
curl -i "$BASE/api/summary"
```

Expected JSON `items`. `/api/inquiries` lists latest records first and omits phone, email and address. `/api/summary` lists routine records awaiting digest.

## Minutes 8–9: verify delivery and database

SQLite file: `plumbing.sqlite3` beside `server.py`. Accepted inquiries store timestamp, customer fields, category, complete AI JSON, acknowledgement, and email/Telegram/customer-ack status. Rejected and rate-limited requests do not create rows.

Inspect locally:

```bash
python -c "import sqlite3; c=sqlite3.connect('plumbing.sqlite3'); print(c.execute('select id,created_at,category,email_status,telegram_status,customer_ack_status,summary_sent from inquiries order by id desc limit 20').fetchall())"
```

- **Owner inbox:** Emergency creates an AgentMail message with subject `EMERGENCY plumbing inquiry #...`. Routine does not create an immediate owner alert. The 08:00 America/New_York digest sends queued routine inquiries.
- **Telegram:** Emergency message starts `🚨 EMERGENCY PLUMBING INQUIRY`; routine creates no immediate message.
- **Customer:** Check the submitted email address for the acknowledgement. The website also displays the inquiry reference.

## Minute 10: reset demo records

In `/test`, click **Reset SQLite demo data**, or run:

```bash
curl -i -X POST "$BASE/api/demo/reset" -H "Content-Type: application/json" -d '{"confirm":"RESET DEMO DATA"}'
```

Expected HTTP 200: `{"status":"reset","deleted":"all demo inquiry records"}`. This clears SQLite inquiry rows and resets the ID counter; it cannot delete messages already sent. It does not clear the in-memory rate limiter, so wait 60 seconds after T4.

## Production cautions

- Secrets are read with `os.getenv`; the app does not display environment values or log request bodies/credentials.
- The included rate limiter is in-memory and per process. For multiple app instances use a shared Redis limiter.
- Protect `/api/inquiries`, `/api/summary`, `/test`, and `/api/demo/reset` with authentication before public production use. The reset phrase is a demo guard, not authentication.
- The sample page branding is generic; edit the business display name in `index.html` before client use.
- Morning digest runs only while this single-worker process is alive. For sleeping/serverless hosting, schedule `morning_summary()` with a trusted daily scheduler.
- If LLM is unavailable, conservative local rules classify and store a fallback result. Gas/both selections and clear emergency signals are escalated. A human responder must assess and dispatch.
