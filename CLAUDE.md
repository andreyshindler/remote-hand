# RemoteHand — Remote Android App Automation (VPS → Android tablet)

## Goal
Build a system that lets me control apps on an Android tablet at home from my VPS.
Main use case: order coffee (or anything else) automatically by having the tablet tap through
real apps (e.g. open coffee app → "reorder last" → "pay"), triggered by a schedule,
a REST call, or a Telegram command.

No root. No ADB. The tablet runs my own app, which keeps an **outbound** connection to the VPS
and performs UI actions in other apps through an Android **AccessibilityService**.

## Components (monorepo)
```
remotehand/
  android/        # Kotlin Android app (the "agent")
  server/         # Python FastAPI server (the "brain") + Telegram bot + scheduler
  flows/          # Flow definitions (YAML), e.g. coffee_morning.yaml
  docker-compose.yml
  Caddyfile       # TLS reverse proxy (wss://)
  README.md       # Setup guide (tablet + VPS), step by step
```

---

## 1. Android agent app (`android/`)

**Stack:** Kotlin, minSdk 26, targetSdk latest stable, Gradle KTS, OkHttp WebSocket,
kotlinx.serialization, Coroutines. Single simple settings Activity (Jetpack Compose).

### Settings screen
- Server URL (`wss://...`), device token, device name.
- Status indicators: WebSocket connected?, Accessibility enabled?, battery optimization ignored?
- Buttons: "Open Accessibility settings", "Request ignore battery optimization", "Test connection".
- Note in UI for Android 13+: sideloaded apps need *App info → ⋮ → Allow restricted settings*
  before Accessibility can be enabled.

### Foreground service (`AgentService`)
- Persistent foreground notification; keeps WebSocket alive.
- Auto-reconnect with exponential backoff (1s → 60s max), ping every 30s.
- Starts on boot (`BOOT_COMPLETED`) and after app update.
- Authenticates with device token on connect (`hello` message).

### AccessibilityService (`HandService`)
Executes actions inside other apps:
- `launch` (by package name), `wait_for` (element by text / textContains / resourceId /
  contentDesc, with timeout), `click`, `long_click`, `set_text`, `scroll` (up/down, until element
  visible), `swipe` (coords), `tap` (coords, fallback only), `back`, `home`, `sleep`,
  `screenshot` (API 30+ `takeScreenshot`, JPEG, sent as base64), `dump_ui` (JSON tree of current
  window: class, text, desc, resourceId, bounds, clickable).
- If the target node isn't clickable, walk up to the nearest clickable parent; fall back to a
  gesture tap at the node's center.
- Before running a flow: wake the screen (wake lock + transparent activity with
  `setTurnScreenOn`/`setShowWhenLocked`). Assume the tablet has **no secure lock screen**.
  If a secure keyguard is detected, fail fast with a clear error.

### Flow engine (on device)
- Receives a full flow (JSON) from server and runs steps sequentially.
- Per-step: `timeout_ms` (default 10000), `retries` (default 1), `optional` (default false).
- Sends a `step_result` after each step and a `flow_result` at the end
  (success/fail, failed step index, error, final screenshot).
- Supports `confirm` step: pauses and sends `confirm_request` to server, continues only on
  `confirm_response: approved` (timeout → abort). Used before payment taps.
- Only one flow at a time; `abort` command cancels the running flow.

---

## 2. Server (`server/`)

**Stack:** Python 3.12, FastAPI, uvicorn, websockets (via FastAPI), APScheduler,
python-telegram-bot, PyYAML, pydantic. SQLite (via SQLModel) for run history.

### Device WebSocket — `/ws/device`
- Validates device token (from env / config). Tracks connected devices by name.

### REST API (Bearer token auth)
- `GET  /devices` — connected devices + last seen.
- `GET  /flows` — list flows from `flows/`.
- `POST /flows/{name}/run?device=tablet` — run a flow; returns run id.
- `GET  /runs/{id}` — status, step results, screenshot URL.
- `POST /devices/{name}/screenshot`, `POST /devices/{name}/dump_ui` — for authoring flows.
- `POST /devices/{name}/abort`.

### Scheduler
- Each flow YAML may have a `schedule` block (cron, timezone `Asia/Jerusalem`).
- `skip_days` (e.g. `[fri, sat]`) and a `skip_dates` list (holidays / vacation).
- Telegram command to pause/resume all schedules.

### Telegram bot
- Only responds to allowed user IDs (from env).
- Commands: `/flows`, `/run <flow>`, `/screen` (screenshot now), `/dump` (UI tree as file),
  `/abort`, `/pause`, `/resume`, `/status`.
- Sends result of every run: ✅/❌ + final screenshot + failed step if any.
- For `confirm` steps: message with screenshot and inline buttons **Approve / Cancel**.

### Security
- Only `wss://` (Caddy with automatic TLS). Tokens in `.env`, never in code.
- No arbitrary shell execution on device — only the defined action set.
- Rate limit flow runs (e.g. same flow max once per 10 min unless forced).

---

## 3. Flow format (`flows/*.yaml`)
```yaml
name: coffee_morning
description: Reorder my usual coffee for pickup
device: tablet
schedule:
  cron: "45 7 * * *"
  timezone: Asia/Jerusalem
  skip_days: [fri, sat]
steps:
  - launch: { package: "com.example.coffee" }
  - wait_for: { text: "Reorder", timeout_ms: 15000 }
  - click: { text: "Reorder" }
  - wait_for: { textContains: "Checkout" }
  - click: { textContains: "Checkout" }
  - confirm: { message: "Order usual coffee?", timeout_ms: 120000 }
  - click: { text: "Pay" }
  - wait_for: { textContains: "Order received", timeout_ms: 20000 }
  - screenshot: {}
```
Server validates flows with pydantic on load and reports errors clearly.

---

## 4. Message protocol (JSON over WebSocket)
Device → server: `hello {device, token, app_version}`, `step_result {run_id, index, ok, error?}`,
`flow_result {run_id, ok, failed_index?, error?, screenshot_b64?}`,
`confirm_request {run_id, message, screenshot_b64}`, `screenshot {req_id, b64}`,
`ui_dump {req_id, tree}`, `pong`.

Server → device: `run_flow {run_id, flow}`, `confirm_response {run_id, approved}`,
`abort {}`, `screenshot_req {req_id}`, `dump_ui_req {req_id}`, `ping`.

---

## 5. Build phases
1. **Skeleton:** server WebSocket + Android foreground service connect, auth, reconnect, `/status`.
2. **Accessibility actions:** `launch`, `wait_for`, `click`, `back`, `screenshot`, `dump_ui`;
   Telegram `/screen` and `/dump` working end to end.
3. **Flow engine + YAML flows + `/run`**, run history in SQLite.
4. **Confirm step + Telegram approve buttons.**
5. **Scheduler** with skip days/dates, pause/resume.
6. **Hardening:** boot start, battery optimization, screen wake, error messages, README.

## 6. Acceptance criteria
- After tablet reboot, agent reconnects to the VPS on its own within 1 minute.
- `/screen` in Telegram returns a current screenshot of the tablet.
- `/dump` returns the UI tree so I can write flows without guessing.
- A sample flow (open Settings → tap "Display" → screenshot) runs successfully from Telegram.
- Every run reports success/failure with a screenshot.
- A `confirm` step blocks until I approve in Telegram.

## Notes for Claude Code
- Work phase by phase; make each phase runnable and tested before moving on.
- Write unit tests for flow parsing/validation and protocol models (server side).
- Keep the README practical: exact steps to install the APK, enable Accessibility (incl.
  restricted settings), disable battery optimization, remove screen lock, deploy server with
  docker compose, and create the Telegram bot.
- Ask me before adding new dependencies beyond those listed.
