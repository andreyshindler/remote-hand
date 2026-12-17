"""A pretend Android agent, for trying the server without a tablet.

    python tools/fake_device.py --url ws://localhost:8000/ws/device \
        --device tablet --token "$DEVICE_TOKEN" [--fail-step 2] [--approve]

It answers screenshot/dump requests with a placeholder image and a tiny UI tree,
and "runs" flows by reporting every step as successful (or failing at
--fail-step). For confirm steps it waits for the server's confirm_response.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json

import websockets

# 1x1 white JPEG
PIXEL = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4n"
    "ICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/E"
    "ABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AKp//2Q=="
)
PIXEL_B64 = base64.b64encode(PIXEL).decode()

TREE = {
    "screen": [1200, 1920],
    "windows": [{
        "package": "com.android.settings", "title": "Settings", "type": "application",
        "active": True,
        "root": {"class": "android.widget.FrameLayout", "bounds": [0, 0, 1200, 1920], "children": [
            {"class": "android.widget.TextView", "text": "Settings", "bounds": [40, 80, 400, 140]},
            {"class": "android.widget.LinearLayout", "clickable": True,
             "bounds": [0, 300, 1200, 420], "children": [
                 {"class": "android.widget.TextView", "text": "Display",
                  "resourceId": "android:id/title", "bounds": [120, 320, 600, 380]}]},
        ]},
    }],
}


async def run(args: argparse.Namespace) -> None:
    async for ws in websockets.connect(args.url):
        try:
            await ws.send(json.dumps({"type": "hello", "device": args.device, "token": args.token,
                                      "app_version": "fake-0.1", "android_sdk": 34}))
            confirm_waiters: dict[str, asyncio.Future] = {}
            async for raw in ws:
                msg = json.loads(raw)
                t = msg.get("type")
                print("<-", t, {k: v for k, v in msg.items() if k not in ("type", "flow")})
                if t == "ping":
                    await ws.send('{"type":"pong"}')
                elif t == "screenshot_req":
                    await ws.send(json.dumps({"type": "screenshot", "req_id": msg["req_id"],
                                              "b64": PIXEL_B64}))
                elif t == "dump_ui_req":
                    await ws.send(json.dumps({"type": "ui_dump", "req_id": msg["req_id"],
                                              "tree": TREE}))
                elif t == "confirm_response":
                    fut = confirm_waiters.pop(msg["run_id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg["approved"])
                elif t == "run_flow":
                    asyncio.create_task(fake_flow(ws, msg, args, confirm_waiters))
        except websockets.ConnectionClosed as e:
            print(f"connection closed ({e.code} {e.reason}); reconnecting…")
            if e.code == 4401:
                print("authentication failed: check --device/--token")
                return
            continue


async def fake_flow(ws, msg, args, confirm_waiters) -> None:
    run_id = msg["run_id"]
    steps = msg["flow"]["steps"]
    for i, step in enumerate(steps):
        await asyncio.sleep(args.step_delay)
        if step["action"] == "confirm":
            fut = asyncio.get_running_loop().create_future()
            confirm_waiters[run_id] = fut
            await ws.send(json.dumps({"type": "confirm_request", "run_id": run_id, "index": i,
                                      "message": step["params"]["message"],
                                      "screenshot_b64": PIXEL_B64,
                                      "timeout_ms": step["timeout_ms"]}))
            try:
                approved = await asyncio.wait_for(fut, step["timeout_ms"] / 1000)
            except asyncio.TimeoutError:
                approved = False
            if not approved:
                await ws.send(json.dumps({"type": "step_result", "run_id": run_id, "index": i,
                                          "ok": False, "action": "confirm",
                                          "error": "not approved"}))
                await ws.send(json.dumps({"type": "flow_result", "run_id": run_id, "ok": False,
                                          "failed_index": i, "error": "confirmation declined",
                                          "screenshot_b64": PIXEL_B64}))
                return
        ok = (i + 1) != args.fail_step
        await ws.send(json.dumps({"type": "step_result", "run_id": run_id, "index": i, "ok": ok,
                                  "action": step["action"],
                                  "error": None if ok else "element not found (simulated)"}))
        if not ok and not step.get("optional"):
            await ws.send(json.dumps({"type": "flow_result", "run_id": run_id, "ok": False,
                                      "failed_index": i, "error": "element not found (simulated)",
                                      "screenshot_b64": PIXEL_B64}))
            return
    await ws.send(json.dumps({"type": "flow_result", "run_id": run_id, "ok": True,
                              "screenshot_b64": PIXEL_B64}))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="ws://localhost:8000/ws/device")
    ap.add_argument("--device", default="tablet")
    ap.add_argument("--token", required=True)
    ap.add_argument("--fail-step", type=int, default=0, help="1-based step to fail (0 = none)")
    ap.add_argument("--step-delay", type=float, default=0.3)
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
