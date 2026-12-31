"""FastAPI application: device WebSocket, REST API, background services."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import secrets
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError

from . import __version__
from . import protocol as P
from .config import Settings, is_placeholder
from .db import Database, Run, StepRecord
from .devices import DeviceError, DeviceHub, DeviceOffline
from .flows import FlowStore
from .runs import RunManager, RunRejected, as_utc
from .scheduler import FlowScheduler

log = logging.getLogger(__name__)

HELLO_TIMEOUT_SECONDS = 15


@dataclass
class Services:
    settings: Settings
    db: Database
    hub: DeviceHub
    flows: FlowStore
    runs: RunManager
    scheduler: FlowScheduler
    bot: Any = None  # TelegramBot | None


def build_services(settings: Settings) -> Services:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.db_path)
    hub = DeviceHub(settings.device_tokens, request_timeout=settings.request_timeout_seconds)
    flows = FlowStore(settings.flows_dir, settings.data_dir).reload()
    runs = RunManager(
        db, hub, flows, settings.screenshots_dir,
        default_device=settings.default_device,
        rate_limit_minutes=settings.rate_limit_minutes,
        max_run_seconds=settings.max_run_seconds,
    )
    scheduler = FlowScheduler(flows, runs, db, settings.timezone)
    return Services(settings, db, hub, flows, runs, scheduler)


# --------------------------------------------------------------------------
# Serialisation helpers
# --------------------------------------------------------------------------


def _iso(t) -> str | None:
    return as_utc(t).isoformat() if t else None


def run_to_dict(run: Run, steps: list[StepRecord] | None = None) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": run.id,
        "flow": run.flow,
        "device": run.device,
        "source": run.source,
        "forced": run.forced,
        "status": run.status,
        "step_count": run.step_count,
        "failed_index": run.failed_index,
        "error": run.error,
        "created_at": _iso(run.created_at),
        "finished_at": _iso(run.finished_at),
        "screenshot_url": f"/runs/{run.id}/screenshot" if run.screenshot else None,
    }
    if steps is not None:
        d["steps"] = [
            {
                "index": s.index, "action": s.action, "ok": s.ok, "skipped": s.skipped,
                "error": s.error, "duration_ms": s.duration_ms, "at": _iso(s.created_at),
            }
            for s in steps
        ]
    return d


def flow_to_dict(svc: Services, name: str) -> dict[str, Any]:
    f = svc.flows.flows[name]
    d: dict[str, Any] = {
        "name": f.name,
        "description": f.description,
        "device": svc.runs.resolve_device(f, None),
        "steps": len(f.steps),
        "has_confirm": f.has_confirm,
        "on_cancel": f.on_cancel,
        "voice_auto": f.voice_auto,
        "params": {k: {"default": p.default, "choices": list(p.choices)}
                   for k, p in f.params.items()},
        "source": f.source,
        "schedule": None,
    }
    if f.schedule:
        nxt = svc.scheduler.next_run(f)
        d["schedule"] = {
            "cron": f.schedule.cron,
            "timezone": f.schedule.timezone,
            "enabled": f.schedule.enabled,
            "skip_days": f.schedule.skip_days,
            "skip_dates": [
                r.start.isoformat() if r.start == r.end else f"{r.start}..{r.end}"
                for r in f.schedule.skip_dates
            ],
            "next_run": nxt.isoformat() if nxt else None,
        }
    return d


# --------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------


def create_app(settings: Settings | None = None, enable_telegram: bool = True) -> FastAPI:
    settings = settings or Settings.from_env()
    svc = build_services(settings)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        for problem in settings.validate():
            log.warning("Config: %s", problem)
        for src, err in svc.flows.errors.items():
            log.error("Flow %s is invalid: %s", src, err)
        svc.runs.recover()
        svc.scheduler.start()
        if enable_telegram and settings.telegram_bot_token:
            from .telegram_bot import TelegramBot

            svc.bot = TelegramBot(svc)
            try:
                await svc.bot.start()
            except Exception:  # noqa: BLE001
                log.exception("Telegram bot failed to start; continuing without it")
                svc.bot = None
        pinger = asyncio.create_task(_ping_loop(svc))
        try:
            yield
        finally:
            pinger.cancel()
            if svc.bot:
                await svc.bot.stop()
            svc.scheduler.shutdown()
            await svc.runs.shutdown()

    app = FastAPI(title="RemoteHand", version=__version__, lifespan=lifespan)
    app.state.svc = svc
    bearer = HTTPBearer(auto_error=False)

    def require_token(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
        if not settings.api_token or is_placeholder(settings.api_token):
            raise HTTPException(503, "API_TOKEN is not configured on the server")
        if creds is None or not secrets.compare_digest(creds.credentials, settings.api_token):
            raise HTTPException(401, "invalid or missing bearer token",
                                headers={"WWW-Authenticate": "Bearer"})

    auth = [Depends(require_token)]

    # -- device websocket ----------------------------------------------------

    @app.websocket("/ws/device")
    async def ws_device(ws: WebSocket) -> None:
        await ws.accept()
        try:
            raw = await asyncio.wait_for(ws.receive_text(), HELLO_TIMEOUT_SECONDS)
            hello = P.parse_device_message(raw)
        except (asyncio.TimeoutError, ValidationError, ValueError, WebSocketDisconnect, KeyError):
            with contextlib.suppress(Exception):
                await ws.close(P.CLOSE_PROTOCOL_ERROR, "expected hello")
            return
        if not isinstance(hello, P.Hello):
            await ws.close(P.CLOSE_PROTOCOL_ERROR, "expected hello")
            return
        if not svc.hub.check_token(hello.device, hello.token):
            log.warning("Rejected device %r: bad token", hello.device)
            await ws.close(P.CLOSE_AUTH_FAILED, "invalid device name or token")
            return

        conn = await svc.hub.register(hello, ws)
        await conn.send(P.Welcome(server_version=__version__))
        try:
            while True:
                raw = await ws.receive_text()
                svc.hub.touch(conn)
                try:
                    msg = P.parse_device_message(raw)
                except (ValidationError, ValueError) as e:
                    log.warning("Bad message from %s: %s", conn.name, e)
                    continue
                await _dispatch(svc, conn.name, conn, msg)
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: BLE001
            log.exception("Device connection %s crashed", conn.name)
        finally:
            if svc.hub.unregister(conn):
                await svc.runs.on_device_disconnected(conn.name)

    # -- REST ------------------------------------------------------------------

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__}

    @app.get("/devices", dependencies=auth)
    async def devices() -> list[dict[str, Any]]:
        out = []
        for d in svc.hub.list():
            active = svc.runs.active_for(d.name)
            out.append({
                "name": d.name,
                "connected": d.connected,
                "last_seen": _iso(d.last_seen),
                "connected_at": _iso(d.connected_at),
                "app_version": d.app_version,
                "android_sdk": d.android_sdk,
                "status": d.status,
                "active_run": active.run_id if active else None,
            })
        return out

    @app.get("/flows", dependencies=auth)
    async def flows() -> dict[str, Any]:
        return {
            "flows": [flow_to_dict(svc, n) for n in sorted(svc.flows.flows)],
            "errors": svc.flows.errors,
            "schedules_paused": svc.scheduler.paused,
        }

    @app.post("/flows/reload", dependencies=auth)
    async def reload_flows() -> dict[str, Any]:
        svc.flows.reload()
        svc.scheduler.sync()
        return {"flows": sorted(svc.flows.flows), "errors": svc.flows.errors}

    @app.post("/flows/{name}/run", dependencies=auth, status_code=202)
    async def run_flow(
        request: Request, name: str, device: str | None = None, force: bool = False
    ) -> dict[str, Any]:
        # Any other query parameter picks a flow parameter: ?branch=צומת בית קמה
        params = {k: v for k, v in request.query_params.items() if k not in ("device", "force")}
        try:
            run = await svc.runs.start(name, device=device, source="api", force=force,
                                       params=params or None)
        except RunRejected as e:
            code = 404 if str(e).startswith("unknown flow") else 409
            raise HTTPException(code, str(e)) from None
        return {"run_id": run.id, "status": run.status, "device": run.device}

    @app.get("/runs", dependencies=auth)
    async def runs(limit: int = Query(20, ge=1, le=500), flow: str | None = None) -> list[dict]:
        return [run_to_dict(r) for r in svc.db.recent_runs(limit=limit, flow=flow)]

    @app.get("/runs/{run_id}", dependencies=auth)
    async def get_run(run_id: str) -> dict[str, Any]:
        run = svc.db.get_run(run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        d = run_to_dict(run, svc.db.steps_of(run_id))
        active = svc.runs._find_active(run_id)
        if active and active.confirm and not active.confirm.decided:
            d["confirm"] = {"message": active.confirm.message, "index": active.confirm.index}
        return d

    @app.get("/runs/{run_id}/screenshot", dependencies=auth)
    async def run_screenshot(run_id: str) -> FileResponse:
        run = svc.db.get_run(run_id)
        path = svc.runs.screenshot_path(run.screenshot) if run else None
        if path is None:
            raise HTTPException(404, "no screenshot for this run")
        return FileResponse(path, media_type="image/jpeg")

    @app.post("/runs/{run_id}/confirm", dependencies=auth)
    async def confirm_run(run_id: str, approved: bool) -> dict[str, Any]:
        try:
            result = await svc.runs.respond_confirm(run_id, approved, by="api")
        except RunRejected as e:
            raise HTTPException(409, str(e)) from None
        return {"run_id": run_id, "result": result}

    @app.post("/devices/{name}/screenshot", dependencies=auth)
    async def device_screenshot(name: str) -> Response:
        b64 = await _device_request(svc, name, "screenshot")
        return Response(base64.b64decode(b64), media_type="image/jpeg")

    @app.post("/devices/{name}/dump_ui", dependencies=auth)
    async def device_dump(name: str) -> Any:
        return await _device_request(svc, name, "dump_ui")

    @app.post("/devices/{name}/abort", dependencies=auth)
    async def device_abort(name: str) -> dict[str, Any]:
        try:
            return {"result": await svc.runs.abort(name)}
        except RunRejected as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/schedules", dependencies=auth)
    async def schedules() -> dict[str, Any]:
        items = []
        for n in sorted(svc.flows.flows):
            f = svc.flows.flows[n]
            if f.schedule:
                items.append(flow_to_dict(svc, n)["schedule"] | {"flow": n})
        return {"paused": svc.scheduler.paused, "schedules": items}

    @app.post("/schedules/pause", dependencies=auth)
    async def pause() -> dict[str, bool]:
        svc.scheduler.pause()
        return {"paused": True}

    @app.post("/schedules/resume", dependencies=auth)
    async def resume() -> dict[str, bool]:
        svc.scheduler.resume()
        return {"paused": False}

    return app


async def _device_request(svc: Services, name: str, kind: str) -> Any:
    try:
        return await svc.hub.request(name, kind)
    except DeviceOffline as e:
        raise HTTPException(409, str(e)) from None
    except DeviceError as e:
        raise HTTPException(502, str(e)) from None


async def _dispatch(svc: Services, device: str, conn, msg: Any) -> None:
    if isinstance(msg, P.StepResult):
        await svc.runs.on_step_result(device, msg)
    elif isinstance(msg, P.FlowResult):
        await svc.runs.on_flow_result(device, msg)
    elif isinstance(msg, P.ConfirmRequest):
        await svc.runs.on_confirm_request(device, msg)
    elif isinstance(msg, (P.Screenshot, P.UiDump)):
        svc.hub.resolve(msg)
    elif isinstance(msg, P.DeviceStatus):
        conn.status = msg.model_dump(exclude={"type"}, exclude_none=True)
    elif isinstance(msg, P.Pong):
        pass
    elif isinstance(msg, P.Hello):
        log.debug("Duplicate hello from %s ignored", device)


async def _ping_loop(svc: Services) -> None:
    interval = max(5, svc.settings.ping_interval_seconds)
    while True:
        await asyncio.sleep(interval)
        await svc.hub.ping_all()


def dumps_tree(tree: Any) -> str:
    return json.dumps(tree, ensure_ascii=False, indent=1)
