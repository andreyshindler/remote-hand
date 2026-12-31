# RemoteHand

Control apps on an Android tablet at home from your VPS: order coffee every
weekday morning, or tap through any app on a schedule, from a REST call, or from
Telegram.

* **No root, no ADB.** The tablet runs the RemoteHand agent app. It keeps an
  **outbound** WebSocket open to your VPS and taps through other apps using an
  Android **AccessibilityService**.
* **Flows** are small YAML files (`flows/*.yaml`): launch an app, wait for a
  button, tap it, ask you in Telegram before paying, take a screenshot.
* **Every run is reported** in Telegram with ✅/❌, the failed step and a final
  screenshot. Run history is kept in SQLite.

```
 Telegram ──┐                                      ┌──────────── tablet ─────────────┐
 cron  ─────┼─▶ server (FastAPI) ◀══ wss:// ═══════│ RemoteHand app                  │
 REST  ─────┘     + Caddy (TLS)     outbound only  │  AgentService (WebSocket)       │
                                                   │  HandService (Accessibility) ──▶│ coffee app
                                                   └─────────────────────────────────┘
```

| Folder | What |
|---|---|
| `android/` | Kotlin agent app (OkHttp WebSocket, AccessibilityService, Compose settings screen) |
| `server/` | Python 3.12 FastAPI server, Telegram bot, APScheduler, SQLite |
| `flows/` | Flow definitions (`settings_display.yaml` is the acceptance test; `coffee_morning.yaml` is the example) |
| `docs/protocol.md` | WebSocket message protocol |
| `docker-compose.yml`, `Caddyfile` | Deployment with automatic HTTPS |

---

## 1. Deploy the server on the VPS

You need: a VPS with Docker + the compose plugin, a domain name (or subdomain)
with an **A record pointing at the VPS**, and ports **80** and **443** open.

```bash
git clone <this repo> remotehand && cd remotehand
cp .env.example .env
openssl rand -hex 24    # run it twice: one value for API_TOKEN, one for the device token
nano .env
```

Fill in `.env`:

```ini
DOMAIN=hand.example.com
API_TOKEN=<random value #1>
DEVICE_TOKENS=tablet=<random value #2>
TELEGRAM_BOT_TOKEN=<from @BotFather, see section 2>
TELEGRAM_ALLOWED_USERS=<your numeric Telegram user id>
```

Start it:

```bash
docker compose up -d --build
docker compose logs -f server      # Ctrl-C to stop following
curl https://hand.example.com/health
# {"ok":true,"version":"0.1.0"}
```

Caddy gets a Let's Encrypt certificate on first start (this takes a few
seconds; if it fails, check that DNS points at the VPS and ports 80/443 are
open). The Python server is only reachable through Caddy.

Updating later: `git pull && docker compose up -d --build`.

### Already running nginx on the VPS?

Skip Caddy: nginx terminates TLS and forwards to the server on `127.0.0.1:8765`.

```bash
docker compose -f docker-compose.nginx.yml up -d --build      # server only, no Caddy
curl http://127.0.0.1:8765/health

sudo cp deploy/nginx-remotehand.conf /etc/nginx/sites-available/remotehand
sudo nano /etc/nginx/sites-available/remotehand              # replace hand.example.com
sudo ln -s /etc/nginx/sites-available/remotehand /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d hand.example.com                     # HTTPS certificate
curl https://hand.example.com/health
```

The config includes the WebSocket `Upgrade` headers and a 1-hour read timeout,
which the tablet's connection needs. If port 8765 is taken, set `RH_PORT` in
`.env` and change it in the nginx file too. Use `-f docker-compose.nginx.yml`
with every `docker compose` command (`logs`, `ps`, `up`).

### Auto-deploy (cron)

`deploy/autodeploy.sh` checks GitHub for new commits on the checked-out branch. On a
change it fast-forwards, rebuilds the container if `server/` changed (or just reloads
flows if only `flows/` changed), and sends a Telegram note. It never touches `.env`,
and it stops with an error instead of overwriting local edits to tracked files.

```bash
cd ~/projects/remote-hand
git fetch                       # must work without a password prompt (see below)
chmod +x deploy/autodeploy.sh
./deploy/autodeploy.sh          # silent when there is nothing new
crontab -e                      # add the line below
```
```
*/5 * * * * $HOME/projects/remote-hand/deploy/autodeploy.sh >> $HOME/projects/remote-hand/deploy/autodeploy.log 2>&1
```

If `git fetch` asks for a password, cron can't answer it. Use a read-only deploy key:
`ssh-keygen -t ed25519 -f ~/.ssh/remotehand_deploy -N ""`, add the `.pub` file in
GitHub → repo → Settings → Deploy keys (leave "write access" off), then
`git remote set-url origin git@github.com-remotehand:OWNER/remote-hand.git` with this in
`~/.ssh/config`:
```
Host github.com-remotehand
    HostName github.com
    IdentityFile ~/.ssh/remotehand_deploy
    IdentitiesOnly yes
```
A new APK still has to be installed on the tablet by hand; the Telegram note says when.

## 2. Create the Telegram bot

1. In Telegram, open **@BotFather** → `/newbot` → choose a name and a username.
   Copy the token into `TELEGRAM_BOT_TOKEN`.
2. Get your numeric user id from **@userinfobot** (send it any message) and put it
   in `TELEGRAM_ALLOWED_USERS` (several ids: comma separated).
3. `docker compose up -d` to apply, then open your bot and send **/start**.
   The bot can only message you after you have started it. It ignores anyone else.

Commands:

| Command | What it does |
|---|---|
| `/flows` | List flows, their schedules and next run |
| `/run <flow> [force]` | Run a flow now (`force` skips the 10-minute rate limit) |
| `/screen` | Screenshot of the tablet right now |
| `/dump` | UI tree of the current screen as files (readable outline + JSON) |
| `/abort` | Stop the running flow |
| `/status` | Device online/offline, battery, running flow, schedules, recent runs |
| `/pause`, `/resume` | Pause / resume **all** schedules (survives restarts) |
| `/reload` | Re-read `flows/*.yaml` after editing them |

**Voice and text messages.** Send a voice note (or just type) something like
"תזמין לי קפה". The bot transcribes it on the VPS, finds the flow whose `voice:` phrase
(or name) it contains, and replies with a **▶️ Run** button. Nothing starts until you tap
it, and a flow's own `confirm` step still asks before paying.

If the flow has `params`, the message can also name a choice: "קפוצ'ינו בבית קמה" picks the
`branch` choice whose `voice` words (or label) appear in it; otherwise the default is used.
The same works as `/run aroma_cappuccino בית קמה` and `POST /flows/{name}/run?branch=...`
(those two refuse a choice they don't know).

**Aroma branches.** The branch list is shared by the Aroma flows (`choices_from: aroma_branches`
→ `flows/choices/aroma_branches.yaml`). Say or type **"איזה סניפים"** (or `/branches`) to see
which branches can be ordered from and which of the 40 nearest are not added yet; tap one to
add it (stored in the data volume, `data/choices/aroma_branches.yaml`, so deploys keep it).
**"רענן סניפים"** (or `/branches scan`) makes the tablet open Aroma's branch list and read the
40 nearest (helper flows `aroma_branches_open` and `aroma_branches_scroll`; nothing is
ordered). Scan during opening hours: at night the app lists fewer branches.

A flow with `voice_auto: true` skips the Run button: when a message matches only that
flow, it starts at once and the reply carries a **⏹ Stop** button in case the message was
misheard. `voice_auto` is only accepted on flows that have a `confirm` step, so the one
tap left is the Approve before paying.

Transcription runs locally with [faster-whisper](https://github.com/SYSTRAN/faster-whisper),
using `VOICE_MODEL` from `.env` (default `ivrit-ai/whisper-large-v3-turbo-ct2`, a Hebrew
model of about 1.6 GB that needs roughly 2 GB of free RAM). It downloads into the data
volume on the first voice message, so that first reply takes a few minutes; after that a
short message takes a few seconds, depending on the CPU. On a small VPS set
`VOICE_MODEL=small`; `VOICE_MODEL=off` turns voice off (typed messages still work).

## 3. Install and set up the tablet

The agent needs Android 8.0+. Screenshots (`/screen`, the `screenshot` step and
run screenshots) need **Android 11+**.

### 3.1 Install the APK

Build it (section 6) or download the `remotehand-agent` artifact from the
latest GitHub Actions run, then copy `app-debug.apk` to the tablet and open it.
Allow "Install unknown apps" for your file manager or browser when asked.

### 3.2 Connect it to the server

Open **RemoteHand** and fill in:

* **Server URL:** `wss://hand.example.com/ws/device`
* **Device name:** `tablet` (must match the name in `DEVICE_TOKENS`)
* **Device token:** the value after `tablet=` in `DEVICE_TOKENS`

Tap **Save & test connection**. You should see "✅ Connected and
authenticated", and a permanent "RemoteHand: Connected to server" notification.
On Android 13+ tap **Allow notifications** so you can see that notification.

### 3.3 Enable the Accessibility service

**Android 13 and newer.** Android blocks Accessibility for apps installed from
an APK until you allow it:

1. In RemoteHand tap **Open App info** (or Settings → Apps → RemoteHand).
2. Tap **⋮** (top right) → **Allow restricted settings** → confirm with your PIN/fingerprint.
   If the menu item isn't there, first try to enable RemoteHand in Accessibility once.
   Android will block it, and then the menu item appears.
3. Back in RemoteHand tap **Open Accessibility settings** → **Installed apps** /
   **Downloaded apps** → **RemoteHand** → turn it **on** → **Allow**.

On Android 8–12 only step 3 is needed. The status row "Accessibility service"
turns green.

### 3.4 Keep it alive

* Tap **Request ignore battery optimization** → **Allow**. The status row turns green.
* **Samsung:** Settings → Battery → Background usage limits → **Never sleeping
  apps** → add RemoteHand. **Xiaomi/Redmi:** Settings → Apps → RemoteHand →
  **Autostart** on, Battery saver → **No restrictions**. Other brands: see
  <https://dontkillmyapp.com>.
* Settings → Apps → RemoteHand → turn off **Pause app activity if unused** /
  **Remove permissions if app is unused**.
* Keep the tablet plugged in.

### 3.5 Remove the screen lock

Flows wake the screen and dismiss a swipe lock screen, but they **cannot**
unlock a PIN, pattern or password. Settings → Security (or Lock screen) →
**Screen lock** → **None** (or **Swipe**). If a secure lock is set, runs fail
immediately with a clear error, and the app shows "Secure lock set".

The tablet sits at home, so anyone holding it can use your apps. Decide whether
that is acceptable for the apps you automate, and keep payment confirmations
(`confirm` steps) in your flows.

### 3.6 Check it

* Reboot the tablet. Within about a minute the notification shows "Connected"
  again, and `/status` in Telegram shows 🟢 tablet.
* `/screen` returns a screenshot. `/dump` returns the UI tree.
* `/run settings_display` opens Settings → Display and sends ✅ with a screenshot.

## 4. Writing flows

1. Open the target app on the tablet on the screen you want to automate, or use
   `/run` with a partial flow to get there.
2. Send `/dump` in Telegram. Open the `.txt` outline:
   ```
   == window: com.example.coffee «Coffee» [application] (active)
     [Button] text="Reorder" id=com.example.coffee:id/reorder {clickable} @(40,1500,1160,1640)
     [ImageView] desc="Cart" {clickable} @(1080,60,1160,140)
   ```
3. Write `flows/<name>.yaml` on the VPS, then send `/reload` (errors are listed
   with the file and step number), and `/run <name>`.

```yaml
name: coffee_morning
description: Reorder my usual coffee for pickup
device: tablet                 # optional, defaults to DEFAULT_DEVICE
rate_limit_minutes: 10         # optional, overrides RATE_LIMIT_MINUTES; 0 = no limit
                               #   (only successful runs count)
voice: ["קפה", "ארומה"]       # optional: phrases that start it from a voice/text message
on_cancel: coffee_undo         # optional: flow to run when the run stops at its confirm step
voice_auto: true               # optional: a matching voice/text message starts it without a
                               #   Run button (needs a confirm step)
params:                        # optional: values picked per run, used in steps as
  branch:                      #   {branch} (the label) or {branch.<field>}
    default: Home
    choices:
      Home: { search: "home", voice: ["home"] }
      Beit Kama: { search: "בית קמה", voice: ["בית קמה"] }
                               # or: choices_from: <set>  (flows/choices/<set>.yaml)
schedule:                      # optional
  cron: "45 7 * * *"           # min hour day month weekday
  timezone: Asia/Jerusalem
  skip_days: [fri, sat]
  skip_dates: [2026-12-25, 2027-08-01..2027-08-14]   # days or inclusive ranges
  enabled: true
steps:
  - launch: { package: "com.example.coffee" }  # fresh: true would clear its task first
  - wait_for: { text: "Reorder", timeout_ms: 15000 }
  - click: { text: "Reorder" }
  - wait_for: { textContains: "Checkout" }
  - click: { textContains: "Checkout" }
  - confirm: { message: "Order usual coffee?", timeout_ms: 120000 }
  - click: { text: "Pay" }
  - wait_for: { textContains: "Order received", timeout_ms: 20000 }
  - screenshot: {}
```

### Actions

| Action | Parameters | Notes |
|---|---|---|
| `launch` | `package`, `activity?`, `fresh?` | `fresh: true` clears the app's task so it starts from its main screen. Waits until the app is in front. Shorthand: `- launch: com.android.settings` |
| `wait_for` | selector, `gone?` | Waits until the element is visible (or, with `gone: true`, until it disappears) |
| `click` / `long_click` | selector | Uses the nearest clickable parent. Falls back to a real tap at the element's centre |
| `set_text` | selector, `value` | Sets the text of an input field |
| `scroll` | `direction` (`down`/`up`/`left`/`right`), `until?` (selector), `container?` (selector), `max_swipes?` (10) | Without `until`, scrolls once |
| `swipe` | `x1`, `y1`, `x2`, `y2`, `duration_ms?` (300) | Coordinates: integers are pixels, decimals between 0 and 1 are fractions of the screen (`0.5` = middle) |
| `tap` | `x`, `y` | Fallback only: prefer `click` with a selector |
| `back`, `home` | – | Write them as `- back` |
| `sleep` | `ms` | `- sleep: 1500` |
| `screenshot` | – | Attached to the run (Android 11+) |
| `confirm` | `message`, `timeout_ms?` (120000) | Pauses and sends you the message with a screenshot and **Approve / Cancel** buttons. Cancel or timeout aborts the run, then the flow named in `on_cancel` (if any) runs at once, e.g. to cancel an order left waiting in the app |

**Selectors** (at least one; all given criteria must match):
`text` (exact, case-insensitive; falls back to the accessibility label for
icon buttons), `textContains`, `resourceId` (`com.app:id/name` or just `name`),
`contentDesc`, `descContains`, `className` (`Button` or the full name), and
`index` (which match to use if several match, default 0).

**Every step** also accepts `timeout_ms` (default 10000), `retries` (extra
attempts after a failure, default 1, `confirm` never retries) and `optional`
(default false: when true, a failure is reported and the flow continues).

Tips:

* Prefer `resourceId` or exact `text` over coordinates. Texts change with the
  app language.
* Put a `wait_for` before a `click` when a screen takes long to load. `click`
  also waits up to its `timeout_ms` for the element.
* Put `confirm` right before the step that spends money. Runs triggered by the
  schedule wait for your approval too.
* `retries` re-runs a step only when it *failed* (element not found, action
  refused), never after a successful tap.

## 5. REST API

All endpoints except `/health` need `Authorization: Bearer $API_TOKEN`.

```bash
H="Authorization: Bearer $API_TOKEN"; B=https://hand.example.com
curl -H "$H" $B/devices                                  # connected devices + last seen
curl -H "$H" $B/flows                                    # flows, schedules, load errors
curl -X POST -H "$H" "$B/flows/coffee_morning/run?device=tablet"   # → {"run_id": "..."}
curl -X POST -H "$H" "$B/flows/coffee_morning/run?force=true"      # ignore the rate limit
curl -H "$H" $B/runs/<run_id>                            # status, steps, screenshot_url
curl -H "$H" $B/runs/<run_id>/screenshot -o run.jpg
curl -X POST -H "$H" "$B/runs/<run_id>/confirm?approved=true"     # answer a confirm without Telegram
curl -X POST -H "$H" $B/devices/tablet/screenshot -o now.jpg
curl -X POST -H "$H" $B/devices/tablet/dump_ui > ui.json
curl -X POST -H "$H" $B/devices/tablet/abort
curl -X POST -H "$H" $B/flows/reload
curl -H "$H" $B/runs?limit=20 ; curl -H "$H" $B/schedules
curl -X POST -H "$H" $B/schedules/pause ; curl -X POST -H "$H" $B/schedules/resume
```

`POST /flows/{name}/run` returns `202` with a run id, `404` for an unknown flow, or
`409` if the device is offline, busy, or the flow last *succeeded* less than
`rate_limit_minutes` ago (failed or cancelled runs don't count).

## 6. Build the Android app

With **Android Studio**: open the `android/` folder, wait for Gradle sync, then
*Build → Build App Bundle(s) / APK(s) → Build APK(s)*.

From the command line (JDK 17+ and the Android SDK; set `ANDROID_HOME` or
create `android/local.properties` with `sdk.dir=...`):

```bash
cd android
./gradlew assembleDebug testDebugUnitTest
# → app/build/outputs/apk/debug/app-debug.apk
```

The GitHub Actions workflow (`.github/workflows/ci.yml`) runs the server tests,
builds the APK on every push, and uploads it as the `remotehand-agent` artifact.

> **Updating the app:** Android only installs an update signed with the same key.
> Debug builds from different machines (or CI runs) use different keys. Stick to
> one build machine, or uninstall first. Uninstalling also turns off the
> Accessibility service and the restricted-settings permission, so you'll need to
> repeat section 3.3.

## 7. Development

```bash
cd server
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest                                  # unit + end-to-end tests (simulated device)

# run locally without TLS and try it with a simulated tablet:
export API_TOKEN=dev-api-token-123456 DEVICE_TOKENS=tablet=dev-device-token-123456 FLOWS_DIR=../flows DATA_DIR=./data
python -m remotehand &
python tools/fake_device.py --url ws://localhost:8000/ws/device --token dev-device-token-123456 &
curl -X POST -H "Authorization: Bearer $API_TOKEN" localhost:8000/flows/settings_display/run
```

Configuration (`.env`):

| Variable | Default | Meaning |
|---|---|---|
| `API_TOKEN` | – | Bearer token for the REST API |
| `DEVICE_TOKENS` | – | `name=token,name2=token2` |
| `TELEGRAM_BOT_TOKEN` | empty (bot off) | From @BotFather |
| `TELEGRAM_ALLOWED_USERS` | – | Comma-separated numeric user ids |
| `DEFAULT_DEVICE` | `tablet` | Device used when a flow/command doesn't name one |
| `TIMEZONE` | `Asia/Jerusalem` | Time zone the bot uses to show times (each schedule has its own `timezone`) |
| `RATE_LIMIT_MINUTES` | `10` | Same flow at most once per N minutes after a successful run, unless forced |
| `MAX_RUN_SECONDS` | `900` | Watchdog: fail a run the device never finishes |
| `LOG_LEVEL` | `INFO` | |

## 8. Security

* Only `wss://`. Caddy terminates TLS with an automatic Let's Encrypt
  certificate. The app refuses `ws://` URLs.
* Tokens live in `.env` on the VPS (git-ignored) and in the app's private
  storage on the tablet. The REST API, the device socket and Telegram each have
  their own credential. Telegram only answers `TELEGRAM_ALLOWED_USERS`.
* The device can only perform the fixed set of actions listed above. There is
  no shell or arbitrary code execution.
* The same flow runs at most once per 10 minutes unless forced. Each device runs
  one flow at a time.
* Use `confirm` steps before anything that spends money.

## 9. Troubleshooting

| Symptom | Fix |
|---|---|
| App says "Rejected: wrong device name or token" | Name and token must match an entry in `DEVICE_TOKENS`; restart the server after editing `.env` |
| App says "Disconnected: HTTP 404" / "HTTP 502" | URL must end in `/ws/device`; check `docker compose ps` and `docker compose logs caddy` |
| Can't enable RemoteHand in Accessibility (greyed out / "Restricted setting") | Section 3.3, step 2 |
| "Accessibility service is not enabled on the device" | It got turned off (often after an app update on some phones). Enable it again |
| Run fails with "secure lock screen" | Section 3.5 |
| `/screen` says "screenshots need Android 11 or newer" | The tablet is on Android 8–10. Flows work, screenshots don't |
| Disconnects after a while with the screen off | Section 3.4 (battery optimization / OEM app killers) |
| Telegram bot silent | Send `/start` to it, check `TELEGRAM_ALLOWED_USERS` and `docker compose logs server` |
| Flow can't find an element that is clearly on screen | Use `/dump`. The text may differ (spaces, capitals, a label in `desc` instead of `text`). Try `textContains` or `resourceId` |
