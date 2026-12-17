"""JSON message protocol between the server and the Android agent.

Every WebSocket frame is a JSON object with a ``type`` field. See
``docs/protocol.md`` for the full description.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

PROTOCOL_VERSION = 1


class _Msg(BaseModel):
    # Ignore unknown fields so that newer agents can talk to older servers.
    model_config = ConfigDict(extra="ignore")


# --------------------------------------------------------------------------
# Device -> server
# --------------------------------------------------------------------------


class Hello(_Msg):
    type: Literal["hello"] = "hello"
    device: str = Field(min_length=1, max_length=64)
    token: str
    app_version: str = "unknown"
    android_sdk: int | None = None


class StepResult(_Msg):
    type: Literal["step_result"] = "step_result"
    run_id: str
    index: int = Field(ge=0)
    ok: bool
    action: str | None = None
    error: str | None = None
    skipped: bool = False  # optional step that failed and was skipped
    duration_ms: int | None = None
    screenshot_b64: str | None = None  # set by the `screenshot` step


class FlowResult(_Msg):
    type: Literal["flow_result"] = "flow_result"
    run_id: str
    ok: bool
    failed_index: int | None = None
    error: str | None = None
    screenshot_b64: str | None = None
    aborted: bool = False


class ConfirmRequest(_Msg):
    type: Literal["confirm_request"] = "confirm_request"
    run_id: str
    message: str
    screenshot_b64: str | None = None
    index: int | None = None
    timeout_ms: int | None = None


class Screenshot(_Msg):
    type: Literal["screenshot"] = "screenshot"
    req_id: str
    b64: str | None = None
    error: str | None = None


class UiDump(_Msg):
    type: Literal["ui_dump"] = "ui_dump"
    req_id: str
    tree: Any = None
    error: str | None = None


class Pong(_Msg):
    type: Literal["pong"] = "pong"


class DeviceStatus(_Msg):
    """Optional periodic status from the agent (battery, accessibility)."""

    type: Literal["status"] = "status"
    accessibility: bool | None = None
    battery: int | None = None
    charging: bool | None = None
    busy: bool | None = None


DeviceMessage = Annotated[
    Union[
        Hello,
        StepResult,
        FlowResult,
        ConfirmRequest,
        Screenshot,
        UiDump,
        Pong,
        DeviceStatus,
    ],
    Field(discriminator="type"),
]

_device_adapter: TypeAdapter[DeviceMessage] = TypeAdapter(DeviceMessage)


def parse_device_message(data: str | bytes | dict) -> DeviceMessage:
    """Parse a raw frame from a device. Raises ``pydantic.ValidationError``."""
    if isinstance(data, dict):
        return _device_adapter.validate_python(data)
    return _device_adapter.validate_json(data)


# --------------------------------------------------------------------------
# Server -> device
# --------------------------------------------------------------------------


class Welcome(_Msg):
    """Sent after a successful ``hello``. Not in the original spec, but lets the
    agent show "connected & authenticated" rather than just "socket open"."""

    type: Literal["welcome"] = "welcome"
    server_version: str
    protocol: int = PROTOCOL_VERSION


class RunFlow(_Msg):
    type: Literal["run_flow"] = "run_flow"
    run_id: str
    flow: dict[str, Any]


class ConfirmResponse(_Msg):
    type: Literal["confirm_response"] = "confirm_response"
    run_id: str
    approved: bool


class Abort(_Msg):
    type: Literal["abort"] = "abort"
    run_id: str | None = None


class ScreenshotReq(_Msg):
    type: Literal["screenshot_req"] = "screenshot_req"
    req_id: str


class DumpUiReq(_Msg):
    type: Literal["dump_ui_req"] = "dump_ui_req"
    req_id: str


class Ping(_Msg):
    type: Literal["ping"] = "ping"


ServerMessage = Union[Welcome, RunFlow, ConfirmResponse, Abort, ScreenshotReq, DumpUiReq, Ping]


def dump(msg: BaseModel) -> str:
    return msg.model_dump_json(exclude_none=True)


# WebSocket close codes used by the server.
CLOSE_AUTH_FAILED = 4401
CLOSE_PROTOCOL_ERROR = 4400
CLOSE_REPLACED = 4409  # another connection with the same device name took over
