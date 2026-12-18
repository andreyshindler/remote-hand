# RemoteHand WebSocket protocol

One WebSocket per device: the Android agent connects **out** to
`wss://<domain>/ws/device`. Every frame is a JSON object with a `type` field.
Unknown fields are ignored on both sides, so either side can be upgraded first.

## Handshake

1. Agent connects and sends `hello` as its first message (within 15 s).
2. Server checks `device` + `token` against `DEVICE_TOKENS`.
   * OK → server replies `welcome` and the device is "connected".
   * Bad token / unknown device → socket closed with code **4401**.
   * First message not a `hello` → closed with **4400**.
3. If a device with the same name connects again, the older socket is closed
   with **4409** (the newer one wins).

## Device → server

| type | fields | notes |
|---|---|---|
| `hello` | `device`, `token`, `app_version`, `android_sdk?` | first message |
| `step_result` | `run_id`, `index`, `ok`, `action?`, `error?`, `skipped?`, `duration_ms?`, `screenshot_b64?` | after every step; `skipped` = optional step failed; `screenshot_b64` set by `screenshot` steps |
| `flow_result` | `run_id`, `ok`, `failed_index?`, `error?`, `screenshot_b64?`, `aborted?` | end of a run, with final screenshot (Android 11+) |
| `confirm_request` | `run_id`, `message`, `screenshot_b64?`, `index?`, `timeout_ms?` | a `confirm` step is waiting |
| `screenshot` | `req_id`, `b64?`, `error?` | reply to `screenshot_req` (JPEG, base64) |
| `ui_dump` | `req_id`, `tree?`, `error?` | reply to `dump_ui_req` |
| `pong` | | reply to `ping` |
| `status` | `accessibility?`, `battery?`, `charging?`, `busy?` | after connecting and every 5 min |

`step_result`, `flow_result` and `confirm_request` are queued on the device
while it is offline and sent after the next `welcome`, so a short network drop
does not lose a run.

## Server → device

| type | fields | notes |
|---|---|---|
| `welcome` | `server_version`, `protocol` | handshake accepted |
| `run_flow` | `run_id`, `flow` | see below |
| `confirm_response` | `run_id`, `approved` | answer to `confirm_request` |
| `abort` | `run_id?` | cancel the running flow |
| `screenshot_req` | `req_id` | |
| `dump_ui_req` | `req_id` | |
| `ping` | | every 30 s (plus WebSocket-level pings from OkHttp) |

## Flow as sent to the device

The server validates the YAML and sends a normalised form:

```json
{
  "name": "settings_display",
  "steps": [
    {"action": "launch", "params": {"package": "com.android.settings", "fresh": true},
     "timeout_ms": 10000, "retries": 1, "optional": false},
    {"action": "click", "params": {"text": "Display", "index": 0},
     "timeout_ms": 10000, "retries": 1, "optional": false}
  ]
}
```

Selector keys inside `params`: `text`, `textContains`, `resourceId`,
`contentDesc`, `descContains`, `className`, `index`.

## UI tree (`ui_dump.tree`)

```json
{
  "screen": [1200, 1920],
  "windows": [
    {"package": "com.android.settings", "title": "Settings", "type": "application",
     "layer": 1, "active": true,
     "root": {"class": "android.widget.FrameLayout", "bounds": [0, 0, 1200, 1920],
              "children": [
                {"class": "android.widget.TextView", "text": "Display",
                 "resourceId": "android:id/title", "bounds": [120, 320, 600, 380]}
              ]}}
  ]
}
```

Node keys (omitted when empty/false): `class`, `text`, `desc`, `resourceId`,
`hint`, `bounds` `[left, top, right, bottom]`, `clickable`, `longClickable`,
`scrollable`, `editable`, `checked`, `selected`, `focused`, `enabled` (only
`false` is sent), `children`.
