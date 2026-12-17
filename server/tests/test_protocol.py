import json

import pytest
from pydantic import ValidationError

from remotehand import protocol as P
from remotehand.config import Settings, _parse_device_tokens


@pytest.mark.parametrize(
    "raw, cls",
    [
        ({"type": "hello", "device": "tablet", "token": "t", "app_version": "1.0"}, P.Hello),
        ({"type": "step_result", "run_id": "r", "index": 0, "ok": True}, P.StepResult),
        ({"type": "step_result", "run_id": "r", "index": 2, "ok": False, "error": "x"}, P.StepResult),
        ({"type": "flow_result", "run_id": "r", "ok": False, "failed_index": 1,
          "error": "boom", "screenshot_b64": "AAAA"}, P.FlowResult),
        ({"type": "confirm_request", "run_id": "r", "message": "Pay?",
          "screenshot_b64": "AAAA"}, P.ConfirmRequest),
        ({"type": "screenshot", "req_id": "q", "b64": "AAAA"}, P.Screenshot),
        ({"type": "screenshot", "req_id": "q", "error": "API < 30"}, P.Screenshot),
        ({"type": "ui_dump", "req_id": "q", "tree": {"windows": []}}, P.UiDump),
        ({"type": "pong"}, P.Pong),
        ({"type": "status", "battery": 80, "accessibility": True}, P.DeviceStatus),
    ],
)
def test_parse_device_messages(raw, cls):
    assert isinstance(P.parse_device_message(json.dumps(raw)), cls)
    assert isinstance(P.parse_device_message(raw), cls)


def test_unknown_fields_are_ignored():
    m = P.parse_device_message({"type": "pong", "future_field": 1})
    assert isinstance(m, P.Pong)


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "nope"},
        {"device": "tablet"},
        {"type": "hello", "device": "", "token": "x"},
        {"type": "step_result", "run_id": "r", "index": -1, "ok": True},
        {"type": "flow_result", "ok": True},
    ],
)
def test_invalid_device_messages(raw):
    with pytest.raises(ValidationError):
        P.parse_device_message(raw)


def test_invalid_json():
    with pytest.raises(ValidationError):
        P.parse_device_message("{not json")


def test_server_messages_serialise_with_type_and_without_nulls():
    assert json.loads(P.dump(P.Ping())) == {"type": "ping"}
    assert json.loads(P.dump(P.Abort())) == {"type": "abort"}
    assert json.loads(P.dump(P.ScreenshotReq(req_id="a"))) == {"type": "screenshot_req", "req_id": "a"}
    assert json.loads(P.dump(P.DumpUiReq(req_id="a"))) == {"type": "dump_ui_req", "req_id": "a"}
    assert json.loads(P.dump(P.ConfirmResponse(run_id="r", approved=True))) == {
        "type": "confirm_response", "run_id": "r", "approved": True}
    rf = json.loads(P.dump(P.RunFlow(run_id="r", flow={"name": "x", "steps": []})))
    assert rf == {"type": "run_flow", "run_id": "r", "flow": {"name": "x", "steps": []}}


# -- config -------------------------------------------------------------------------


def test_device_tokens_parsing():
    assert _parse_device_tokens("tablet=abc, phone = def ,") == {"tablet": "abc", "phone": "def"}
    assert _parse_device_tokens("") == {}
    with pytest.raises(ValueError):
        _parse_device_tokens("tablet")
    with pytest.raises(ValueError):
        _parse_device_tokens("=abc")


def test_settings_from_env():
    s = Settings.from_env({
        "API_TOKEN": "x" * 20,
        "DEVICE_TOKENS": "tablet=" + "y" * 20,
        "TELEGRAM_ALLOWED_USERS": "123, 456",
        "RATE_LIMIT_MINUTES": "5",
    })
    assert s.telegram_allowed_users == {123, 456}
    assert s.rate_limit_minutes == 5
    assert s.validate() == []


def test_settings_validation_warnings():
    s = Settings.from_env({"API_TOKEN": "short", "TELEGRAM_BOT_TOKEN": "x"})
    problems = " | ".join(s.validate())
    assert "shorter than 16" in problems
    assert "DEVICE_TOKENS" in problems
    assert "TELEGRAM_ALLOWED_USERS" in problems
