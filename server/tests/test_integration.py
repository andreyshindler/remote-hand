"""End-to-end tests: REST API + device WebSocket with a simulated agent."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import datetime as dt
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from remotehand import protocol as P
from remotehand.app import create_app
from remotehand.db import RunStatus

from .conftest import API_TOKEN, DEVICE_TOKEN

AUTH = {"Authorization": f"Bearer {API_TOKEN}"}
JPEG = b"\xff\xd8\xff\xe0fake-jpeg\xff\xd9"
JPEG_B64 = base64.b64encode(JPEG).decode()


@pytest.fixture
def app(settings):
    return create_app(settings, enable_telegram=False)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def connect(client, device="tablet", token=DEVICE_TOKEN):
    ws = client.websocket_connect("/ws/device")
    sock = ws.__enter__()
    sock.send_json({"type": "hello", "device": device, "token": token, "app_version": "test",
                    "android_sdk": 34})
    return ws, sock


def wait_until(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def run_status(client, run_id):
    return client.get(f"/runs/{run_id}", headers=AUTH).json()


# -- auth ------------------------------------------------------------------------


def test_health_needs_no_auth(client):
    assert client.get("/health").json()["ok"] is True


@pytest.mark.parametrize("path", ["/devices", "/flows", "/runs"])
def test_rest_requires_bearer(client, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get(path, headers=AUTH).status_code == 200


def test_device_bad_token_is_rejected(client):
    ws, sock = connect(client, token="wrong-token")
    with pytest.raises(WebSocketDisconnect) as ei:
        sock.receive_json()
    assert ei.value.code == P.CLOSE_AUTH_FAILED
    ws.__exit__(None, None, None)


def test_device_unknown_name_is_rejected(client):
    ws, sock = connect(client, device="toaster")
    with pytest.raises(WebSocketDisconnect) as ei:
        sock.receive_json()
    assert ei.value.code == P.CLOSE_AUTH_FAILED
    ws.__exit__(None, None, None)


def test_first_message_must_be_hello(client):
    with client.websocket_connect("/ws/device") as sock:
        sock.send_json({"type": "pong"})
        with pytest.raises(WebSocketDisconnect) as ei:
            sock.receive_json()
        assert ei.value.code == P.CLOSE_PROTOCOL_ERROR


# -- connection & devices -----------------------------------------------------------


def test_connect_lists_device(client):
    devices = client.get("/devices", headers=AUTH).json()
    assert devices == [{**devices[0], "name": "tablet", "connected": False}]
    ws, sock = connect(client)
    welcome = sock.receive_json()
    assert welcome["type"] == "welcome" and welcome["protocol"] == P.PROTOCOL_VERSION
    sock.send_json({"type": "status", "battery": 77, "charging": True, "accessibility": True})
    sock.send_json({"type": "pong"})
    wait_until(lambda: client.get("/devices", headers=AUTH).json()[0]["status"].get("battery") == 77)
    d = client.get("/devices", headers=AUTH).json()[0]
    assert d["connected"] is True and d["app_version"] == "test" and d["android_sdk"] == 34
    ws.__exit__(None, None, None)
    wait_until(lambda: client.get("/devices", headers=AUTH).json()[0]["connected"] is False)
    assert client.get("/devices", headers=AUTH).json()[0]["last_seen"] is not None


def test_reconnect_replaces_old_connection(client):
    ws1, s1 = connect(client)
    s1.receive_json()
    ws2, s2 = connect(client)
    s2.receive_json()
    with pytest.raises(WebSocketDisconnect) as ei:
        s1.receive_json()
    assert ei.value.code == P.CLOSE_REPLACED
    ws1.__exit__(None, None, None)
    assert client.get("/devices", headers=AUTH).json()[0]["connected"] is True
    ws2.__exit__(None, None, None)


def test_garbage_message_does_not_kill_connection(client):
    ws, sock = connect(client)
    sock.receive_json()
    sock.send_text("{not json")
    sock.send_json({"type": "mystery"})
    sock.send_json({"type": "status", "battery": 5})
    wait_until(lambda: client.get("/devices", headers=AUTH).json()[0]["status"].get("battery") == 5)
    ws.__exit__(None, None, None)


# -- flows ---------------------------------------------------------------------------


def test_list_flows(client):
    data = client.get("/flows", headers=AUTH).json()
    names = [f["name"] for f in data["flows"]]
    assert {"settings_display", "coffee_morning", "quick", "confirmed"} <= set(names)
    coffee = next(f for f in data["flows"] if f["name"] == "coffee_morning")
    assert coffee["has_confirm"] is True
    assert coffee["schedule"]["cron"] == "45 7 * * *"
    assert coffee["schedule"]["skip_days"] == ["fri", "sat"]
    assert data["errors"] == {}


def test_reload_reports_errors(client, settings):
    (settings.flows_dir / "oops.yaml").write_text("name: oops\nsteps: [{jump: {}}]\n")
    data = client.post("/flows/reload", headers=AUTH).json()
    assert "unknown action 'jump'" in data["errors"]["oops.yaml"]
    assert "quick" in data["flows"]


def test_run_rejected_when_offline_or_unknown(client):
    r = client.post("/flows/quick/run", headers=AUTH)
    assert r.status_code == 409 and "not connected" in r.json()["detail"]
    r = client.post("/flows/nope/run", headers=AUTH)
    assert r.status_code == 404


# -- runs ----------------------------------------------------------------------------


def test_full_run_success_with_screenshot(client, settings):
    ws, sock = connect(client)
    sock.receive_json()  # welcome

    r = client.post("/flows/quick/run", headers=AUTH)
    assert r.status_code == 202, r.text
    run_id = r.json()["run_id"]

    msg = sock.receive_json()
    assert msg["type"] == "run_flow" and msg["run_id"] == run_id
    assert msg["flow"]["name"] == "quick"
    assert [s["action"] for s in msg["flow"]["steps"]] == ["launch", "screenshot"]

    assert run_status(client, run_id)["status"] == RunStatus.RUNNING
    # device is busy now
    r2 = client.post("/flows/settings_display/run", headers=AUTH)
    assert r2.status_code == 409 and "busy" in r2.json()["detail"]

    sock.send_json({"type": "step_result", "run_id": run_id, "index": 0, "ok": True,
                    "action": "launch", "duration_ms": 120})
    sock.send_json({"type": "step_result", "run_id": run_id, "index": 1, "ok": True,
                    "action": "screenshot", "screenshot_b64": JPEG_B64})
    sock.send_json({"type": "flow_result", "run_id": run_id, "ok": True,
                    "screenshot_b64": JPEG_B64})

    wait_until(lambda: run_status(client, run_id)["status"] == RunStatus.SUCCESS)
    run = run_status(client, run_id)
    assert run["source"] == "api" and run["error"] is None
    assert [s["action"] for s in run["steps"]] == ["launch", "screenshot"]
    assert run["steps"][0]["duration_ms"] == 120
    shot = client.get(run["screenshot_url"], headers=AUTH)
    assert shot.status_code == 200 and shot.content == JPEG
    assert shot.headers["content-type"] == "image/jpeg"
    assert client.get(run["screenshot_url"]).status_code == 401

    # rate limit: same flow again within 10 minutes is refused unless forced
    r3 = client.post("/flows/quick/run", headers=AUTH)
    assert r3.status_code == 409 and "force" in r3.json()["detail"]
    r4 = client.post("/flows/quick/run?force=true", headers=AUTH)
    assert r4.status_code == 202
    assert sock.receive_json()["run_id"] == r4.json()["run_id"]

    listing = client.get("/runs?flow=quick", headers=AUTH).json()
    assert [x["id"] for x in listing][:2] == [r4.json()["run_id"], run_id]
    ws.__exit__(None, None, None)


def test_failed_run_reports_step(client):
    ws, sock = connect(client)
    sock.receive_json()
    run_id = client.post("/flows/settings_display/run", headers=AUTH).json()["run_id"]
    sock.receive_json()
    sock.send_json({"type": "step_result", "run_id": run_id, "index": 0, "ok": True})
    sock.send_json({"type": "step_result", "run_id": run_id, "index": 1, "ok": False,
                    "error": "element not found: textContains='Settings'"})
    sock.send_json({"type": "flow_result", "run_id": run_id, "ok": False, "failed_index": 1,
                    "error": "element not found: textContains='Settings'",
                    "screenshot_b64": JPEG_B64})
    wait_until(lambda: run_status(client, run_id)["status"] == RunStatus.FAILED)
    run = run_status(client, run_id)
    assert run["failed_index"] == 1 and "not found" in run["error"]
    assert run["screenshot_url"]
    # rate_limit_minutes: 0 on this flow, so it can run again right away
    assert client.post("/flows/settings_display/run", headers=AUTH).status_code == 202
    ws.__exit__(None, None, None)


def test_confirm_flow_via_api(client, app):
    approvals = []

    async def on_confirm(run, message, image):
        approvals.append((run.id, message, image))

    app.state.svc.runs.listeners.confirm.append(on_confirm)

    ws, sock = connect(client)
    sock.receive_json()
    run_id = client.post("/flows/confirmed/run", headers=AUTH).json()["run_id"]
    sock.receive_json()
    sock.send_json({"type": "step_result", "run_id": run_id, "index": 0, "ok": True})
    sock.send_json({"type": "confirm_request", "run_id": run_id, "message": "Pay now?",
                    "index": 1, "screenshot_b64": JPEG_B64, "timeout_ms": 120000})
    wait_until(lambda: run_status(client, run_id)["status"] == RunStatus.AWAITING_CONFIRM)
    wait_until(lambda: approvals)
    assert approvals[0] == (run_id, "Pay now?", JPEG)
    assert run_status(client, run_id)["confirm"]["message"] == "Pay now?"

    r = client.post(f"/runs/{run_id}/confirm?approved=true", headers=AUTH)
    assert r.status_code == 200 and r.json()["result"] == "approved"
    assert sock.receive_json() == {"type": "confirm_response", "run_id": run_id, "approved": True}
    assert run_status(client, run_id)["status"] == RunStatus.RUNNING
    # answering twice is refused
    assert client.post(f"/runs/{run_id}/confirm?approved=false", headers=AUTH).status_code == 409

    sock.send_json({"type": "flow_result", "run_id": run_id, "ok": True})
    wait_until(lambda: run_status(client, run_id)["status"] == RunStatus.SUCCESS)
    ws.__exit__(None, None, None)


def test_confirm_for_unknown_run_is_declined(client):
    ws, sock = connect(client)
    sock.receive_json()
    sock.send_json({"type": "confirm_request", "run_id": "deadbeef", "message": "?"})
    assert sock.receive_json() == {"type": "confirm_response", "run_id": "deadbeef",
                                   "approved": False}
    ws.__exit__(None, None, None)


def test_abort(client):
    ws, sock = connect(client)
    sock.receive_json()
    run_id = client.post("/flows/confirmed/run", headers=AUTH).json()["run_id"]
    sock.receive_json()
    r = client.post("/devices/tablet/abort", headers=AUTH)
    assert run_id in r.json()["result"]
    assert sock.receive_json() == {"type": "abort", "run_id": run_id}
    sock.send_json({"type": "flow_result", "run_id": run_id, "ok": False, "aborted": True,
                    "error": "aborted", "failed_index": 1})
    wait_until(lambda: run_status(client, run_id)["status"] == RunStatus.ABORTED)
    ws.__exit__(None, None, None)


def test_results_after_reconnect_are_accepted(client):
    ws, sock = connect(client)
    sock.receive_json()
    run_id = client.post("/flows/confirmed/run", headers=AUTH).json()["run_id"]
    sock.receive_json()
    ws.__exit__(None, None, None)  # network drop mid-run
    ws2, sock2 = connect(client)
    sock2.receive_json()
    sock2.send_json({"type": "flow_result", "run_id": run_id, "ok": True})
    wait_until(lambda: run_status(client, run_id)["status"] == RunStatus.SUCCESS)
    ws2.__exit__(None, None, None)


# -- screenshot / dump requests ----------------------------------------------------------


def _answer_requests(sock, kind_to_reply):
    msg = sock.receive_json()
    reply = kind_to_reply[msg["type"]]
    sock.send_json({**reply, "req_id": msg["req_id"]})


def test_screenshot_and_dump(client):
    ws, sock = connect(client)
    sock.receive_json()
    replies = {
        "screenshot_req": {"type": "screenshot", "b64": JPEG_B64},
        "dump_ui_req": {"type": "ui_dump", "tree": {"windows": [{"package": "x", "root": {
            "class": "android.widget.FrameLayout", "children": [
                {"class": "android.widget.Button", "text": "Pay", "clickable": True}]}}]}},
    }
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        fut = pool.submit(client.post, "/devices/tablet/screenshot", headers=AUTH)
        _answer_requests(sock, replies)
        r = fut.result(5)
        assert r.status_code == 200 and r.content == JPEG

        fut = pool.submit(client.post, "/devices/tablet/dump_ui", headers=AUTH)
        _answer_requests(sock, replies)
        r = fut.result(5)
        assert r.json()["windows"][0]["root"]["children"][0]["text"] == "Pay"

        fut = pool.submit(client.post, "/devices/tablet/screenshot", headers=AUTH)
        msg = sock.receive_json()
        sock.send_json({"type": "screenshot", "req_id": msg["req_id"],
                        "error": "screenshots need Android 11+"})
        r = fut.result(5)
        assert r.status_code == 502 and "Android 11" in r.json()["detail"]
    ws.__exit__(None, None, None)


def test_screenshot_offline(client):
    r = client.post("/devices/tablet/screenshot", headers=AUTH)
    assert r.status_code == 409


# -- scheduler ---------------------------------------------------------------------------


def test_schedule_pause_resume_and_skips(client, app):
    svc = app.state.svc
    assert client.post("/schedules/pause", headers=AUTH).json() == {"paused": True}
    assert client.get("/schedules", headers=AUTH).json()["paused"] is True

    async def fire(name, when):
        return await svc.scheduler._fire(name, when)

    tz = dt.timezone(dt.timedelta(hours=2))
    sunday = dt.datetime(2026, 12, 20, 7, 45, tzinfo=tz)
    friday = dt.datetime(2026, 12, 18, 7, 45, tzinfo=tz)
    assert client.portal.call(fire, "coffee_morning", sunday) == "paused"
    client.post("/schedules/resume", headers=AUTH)
    assert client.portal.call(fire, "coffee_morning", friday).startswith("skipped: fri")
    vacation = dt.datetime(2027, 8, 1, 7, 45, tzinfo=tz)  # a Sunday inside the range
    assert "skip_dates" in client.portal.call(fire, "coffee_morning", vacation)
    # not skipped, but the tablet is offline
    assert "not connected" in client.portal.call(fire, "coffee_morning", sunday)

    ws, sock = connect(client)
    sock.receive_json()
    result = client.portal.call(fire, "coffee_morning", sunday)
    assert result.startswith("started ")
    msg = sock.receive_json()
    assert msg["type"] == "run_flow" and msg["flow"]["name"] == "coffee_morning"
    run = run_status(client, msg["run_id"])
    assert run["source"] == "schedule"
    ws.__exit__(None, None, None)


def test_pause_survives_restart(settings):
    with TestClient(create_app(settings, enable_telegram=False)) as c:
        c.post("/schedules/pause", headers=AUTH)
    with TestClient(create_app(settings, enable_telegram=False)) as c:
        assert c.get("/schedules", headers=AUTH).json()["paused"] is True


def test_restart_fails_dangling_runs(settings):
    with TestClient(create_app(settings, enable_telegram=False)) as c:
        ws, sock = connect(c)
        sock.receive_json()
        run_id = c.post("/flows/quick/run", headers=AUTH).json()["run_id"]
        ws.__exit__(None, None, None)
    with TestClient(create_app(settings, enable_telegram=False)) as c:
        run = run_status(c, run_id)
        assert run["status"] == RunStatus.FAILED and "restarted" in run["error"]


def test_watchdog_times_out_runs(settings):
    settings.max_run_seconds = 0
    app = create_app(settings, enable_telegram=False)
    svc = app.state.svc
    svc.runs._run_budget_seconds = lambda flow: 0.2  # type: ignore[method-assign]
    with TestClient(app) as c:
        ws, sock = connect(c)
        sock.receive_json()
        run_id = c.post("/flows/quick/run", headers=AUTH).json()["run_id"]
        sock.receive_json()  # run_flow
        assert sock.receive_json() == {"type": "abort", "run_id": run_id}
        wait_until(lambda: run_status(c, run_id)["status"] == RunStatus.FAILED)
        assert "timed out" in run_status(c, run_id)["error"]
        ws.__exit__(None, None, None)


def test_placeholder_tokens_are_refused(settings):
    settings.api_token = "change-me-to-a-long-random-string"
    settings.device_tokens = {"tablet": "change-me-to-another-long-random-string"}
    assert any("example value" in p for p in settings.validate())
    with TestClient(create_app(settings, enable_telegram=False)) as c:
        r = c.get("/devices", headers={"Authorization": f"Bearer {settings.api_token}"})
        assert r.status_code == 503
        ws, sock = connect(c, token=settings.device_tokens["tablet"])
        with pytest.raises(WebSocketDisconnect) as ei:
            sock.receive_json()
        assert ei.value.code == P.CLOSE_AUTH_FAILED
        ws.__exit__(None, None, None)


# -- on_cancel -------------------------------------------------------------------------


def _start_undoable(client, sock):
    run_id = client.post("/flows/undoable/run", headers=AUTH).json()["run_id"]
    assert sock.receive_json()["flow"]["name"] == "undoable"
    return run_id


def test_cancel_at_confirm_runs_on_cancel_flow(client, app):
    ws, sock = connect(client)
    sock.receive_json()
    # undo ran recently: its rate limit must not stop the clean-up
    client.post("/flows/undo/run", headers=AUTH)
    undo0 = sock.receive_json()["run_id"]
    sock.send_json({"type": "flow_result", "run_id": undo0, "ok": True})
    wait_until(lambda: run_status(client, undo0)["status"] == RunStatus.SUCCESS)

    run_id = _start_undoable(client, sock)
    sock.send_json({"type": "flow_result", "run_id": run_id, "ok": False, "aborted": True,
                    "failed_index": 1, "error": "confirmation declined"})
    msg = sock.receive_json()
    assert msg["type"] == "run_flow" and msg["flow"]["name"] == "undo"
    undo = run_status(client, msg["run_id"])
    assert undo["source"] == "on_cancel" and undo["forced"] is True
    assert run_status(client, run_id)["status"] == RunStatus.ABORTED

    # the clean-up stopping somewhere never starts another clean-up
    sock.send_json({"type": "flow_result", "run_id": msg["run_id"], "ok": False,
                    "failed_index": 0, "error": "element not found"})
    wait_until(lambda: run_status(client, msg["run_id"])["status"] == RunStatus.FAILED)
    ws.__exit__(None, None, None)


def test_confirm_timeout_also_runs_on_cancel_flow(client):
    ws, sock = connect(client)
    sock.receive_json()
    run_id = _start_undoable(client, sock)
    sock.send_json({"type": "flow_result", "run_id": run_id, "ok": False, "aborted": True,
                    "failed_index": 1, "error": "confirmation timed out after 120 s"})
    assert sock.receive_json()["flow"]["name"] == "undo"
    ws.__exit__(None, None, None)


@pytest.mark.parametrize("result", [
    {"ok": True},
    {"ok": False, "failed_index": 0, "error": "element not found"},   # before the confirm
    {"ok": False, "failed_index": 2, "error": "element not found"},   # after Approve
])
def test_on_cancel_only_after_stopping_at_confirm(client, app, result):
    ws, sock = connect(client)
    sock.receive_json()
    run_id = _start_undoable(client, sock)
    sock.send_json({"type": "flow_result", "run_id": run_id, **result})
    wait_until(lambda: run_status(client, run_id)["status"] != RunStatus.RUNNING)
    time.sleep(2.0)  # longer than the clean-up delay
    assert app.state.svc.runs.active_for("tablet") is None
    ws.__exit__(None, None, None)


def test_on_cancel_that_cannot_start_is_reported(client, app):
    failures = []

    async def on_failed(run, flow_name, reason):
        failures.append((run.id, flow_name, reason))

    app.state.svc.runs.listeners.followup_failed.append(on_failed)
    ws, sock = connect(client)
    sock.receive_json()
    run_id = _start_undoable(client, sock)
    sock.send_json({"type": "flow_result", "run_id": run_id, "ok": False, "aborted": True,
                    "failed_index": 1, "error": "confirmation declined"})
    ws.__exit__(None, None, None)   # the tablet goes offline before the clean-up starts
    wait_until(lambda: failures, timeout=5)
    assert failures[0][:2] == (run_id, "undo") and "not connected" in failures[0][2]


def test_rate_limit_counts_only_successful_runs(client):
    ws, sock = connect(client)
    sock.receive_json()
    first = client.post("/flows/quick/run", headers=AUTH).json()["run_id"]
    sock.receive_json()
    sock.send_json({"type": "flow_result", "run_id": first, "ok": False, "failed_index": 0,
                    "error": "element not found"})
    wait_until(lambda: run_status(client, first)["status"] == RunStatus.FAILED)
    # a failed (or cancelled) attempt does not use up the 10 minutes
    r = client.post("/flows/quick/run", headers=AUTH)
    assert r.status_code == 202
    second = r.json()["run_id"]
    sock.receive_json()
    sock.send_json({"type": "flow_result", "run_id": second, "ok": True})
    wait_until(lambda: run_status(client, second)["status"] == RunStatus.SUCCESS)
    # a success does
    r = client.post("/flows/quick/run", headers=AUTH)
    assert r.status_code == 409 and "succeeded" in r.json()["detail"]
    ws.__exit__(None, None, None)


def test_run_with_a_branch(client):
    ws, sock = connect(client)
    sock.receive_json()
    r = client.post("/flows/aroma_cappuccino/run",
                    params={"branch": "צומת בית קמה", "force": "true"}, headers=AUTH)
    assert r.status_code == 202, r.text
    msg = sock.receive_json()
    params = [s["params"] for s in msg["flow"]["steps"]]
    assert {"text": "חיפוש סניף", "resourceId": "svSearch", "index": 0,
            "value": "בית קמה"} in params
    assert any("מארומה צומת בית קמה" in p.get("message", "") for p in params)
    client.post("/devices/tablet/abort", headers=AUTH)
    ws.__exit__(None, None, None)


def test_run_with_unknown_branch_is_refused(client):
    ws, sock = connect(client)
    sock.receive_json()
    r = client.post("/flows/aroma_cappuccino/run", params={"branch": "תל אביב"}, headers=AUTH)
    assert r.status_code == 409 and "not a known branch" in r.json()["detail"]
    ws.__exit__(None, None, None)
