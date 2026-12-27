"""Connected devices and request/response correlation."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any, Protocol

from pydantic import BaseModel

from . import protocol as P
from .config import is_placeholder
from .db import utcnow

log = logging.getLogger(__name__)


class Sender(Protocol):
    async def send_text(self, data: str) -> None: ...
    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...


class DeviceError(RuntimeError):
    pass


class DeviceOffline(DeviceError):
    pass


@dataclass
class DeviceConnection:
    name: str
    ws: Sender
    app_version: str = "unknown"
    android_sdk: int | None = None
    connected_at: dt.datetime = field(default_factory=utcnow)
    last_seen: dt.datetime = field(default_factory=utcnow)
    status: dict[str, Any] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send(self, msg: BaseModel) -> None:
        async with self._lock:
            await self.ws.send_text(P.dump(msg))


@dataclass
class DeviceInfo:
    name: str
    connected: bool
    last_seen: dt.datetime | None
    connected_at: dt.datetime | None = None
    app_version: str | None = None
    android_sdk: int | None = None
    status: dict[str, Any] = field(default_factory=dict)


class DeviceHub:
    """Tracks connected devices by name and correlates request/response pairs
    (``screenshot_req`` -> ``screenshot``, ``dump_ui_req`` -> ``ui_dump``)."""

    def __init__(self, device_tokens: dict[str, str], request_timeout: float = 30):
        self.device_tokens = device_tokens
        self.request_timeout = request_timeout
        self.connections: dict[str, DeviceConnection] = {}
        self.last_seen: dict[str, dt.datetime] = {}
        self._pending: dict[str, asyncio.Future] = {}

    # -- auth / registry -----------------------------------------------------

    def check_token(self, device: str, token: str) -> bool:
        expected = self.device_tokens.get(device)
        if expected is None or is_placeholder(expected):
            return False
        return secrets.compare_digest(expected, token)

    async def register(self, hello: P.Hello, ws: Sender) -> DeviceConnection:
        old = self.connections.get(hello.device)
        conn = DeviceConnection(
            name=hello.device, ws=ws, app_version=hello.app_version,
            android_sdk=hello.android_sdk,
        )
        self.connections[hello.device] = conn
        self.last_seen[hello.device] = conn.last_seen
        if old is not None and old.ws is not ws:
            log.info("Device %s reconnected; closing the previous connection", hello.device)
            try:
                await old.ws.close(P.CLOSE_REPLACED, "replaced by a newer connection")
            except Exception:  # noqa: BLE001 - old socket may already be dead
                pass
        log.info("Device %s connected (app %s, sdk %s)", hello.device, hello.app_version,
                 hello.android_sdk)
        return conn

    def unregister(self, conn: DeviceConnection) -> bool:
        """Remove ``conn`` if it is still the current connection for its name."""
        self.last_seen[conn.name] = utcnow()
        if self.connections.get(conn.name) is conn:
            del self.connections[conn.name]
            log.info("Device %s disconnected", conn.name)
            return True
        return False

    def touch(self, conn: DeviceConnection) -> None:
        conn.last_seen = utcnow()
        self.last_seen[conn.name] = conn.last_seen

    def get(self, name: str) -> DeviceConnection:
        conn = self.connections.get(name)
        if conn is None:
            raise DeviceOffline(f"device {name!r} is not connected")
        return conn

    def is_connected(self, name: str) -> bool:
        return name in self.connections

    def list(self) -> list[DeviceInfo]:
        names = sorted(set(self.device_tokens) | set(self.last_seen) | set(self.connections))
        out = []
        for name in names:
            c = self.connections.get(name)
            out.append(DeviceInfo(
                name=name,
                connected=c is not None,
                last_seen=c.last_seen if c else self.last_seen.get(name),
                connected_at=c.connected_at if c else None,
                app_version=c.app_version if c else None,
                android_sdk=c.android_sdk if c else None,
                status=dict(c.status) if c else {},
            ))
        return out

    # -- sending -------------------------------------------------------------

    async def send(self, device: str, msg: BaseModel) -> None:
        conn = self.get(device)
        try:
            await conn.send(msg)
        except Exception as e:  # noqa: BLE001
            raise DeviceOffline(f"could not send to {device!r}: {e}") from e

    async def ping_all(self) -> None:
        for conn in list(self.connections.values()):
            try:
                await conn.send(P.Ping())
            except Exception as e:  # noqa: BLE001
                log.warning("Ping to %s failed: %s", conn.name, e)

    # -- request / response ----------------------------------------------------

    async def request(self, device: str, kind: str, timeout: float | None = None) -> Any:
        """Send ``screenshot_req`` or ``dump_ui_req`` and wait for the reply.

        Returns the base64 JPEG (``screenshot``) or the tree (``dump_ui``).
        """
        req_id = secrets.token_hex(8)
        if kind == "screenshot":
            msg: BaseModel = P.ScreenshotReq(req_id=req_id)
        elif kind == "dump_ui":
            msg = P.DumpUiReq(req_id=req_id)
        else:
            raise ValueError(kind)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self.send(device, msg)
            reply = await asyncio.wait_for(fut, timeout or self.request_timeout)
        except asyncio.TimeoutError:
            raise DeviceError(f"device {device!r} did not answer the {kind} request in time") from None
        finally:
            self._pending.pop(req_id, None)
        if reply.error:
            raise DeviceError(f"{kind} failed on device: {reply.error}")
        if isinstance(reply, P.Screenshot):
            if not reply.b64:
                raise DeviceError("device returned an empty screenshot")
            return reply.b64
        return reply.tree

    def resolve(self, reply: P.Screenshot | P.UiDump) -> None:
        fut = self._pending.get(reply.req_id)
        if fut is not None and not fut.done():
            fut.set_result(reply)
        else:
            log.debug("Reply for unknown request %s", reply.req_id)
