"""Run lifecycle: start, step results, confirmations, completion, watchdog."""

from __future__ import annotations

import asyncio
import base64
import binascii
import datetime as dt
import logging
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from . import protocol as P
from .db import Database, Run, RunStatus, StepRecord, utcnow
from .devices import DeviceHub, DeviceOffline
from .flows import Flow, FlowStore

log = logging.getLogger(__name__)

MAX_SCREENSHOT_BYTES = 10 * 1024 * 1024


class RunRejected(Exception):
    """A run could not be started. ``str()`` is shown to the user."""


def as_utc(t: dt.datetime) -> dt.datetime:
    """SQLite returns naive datetimes; everything we store is UTC."""
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


@dataclass
class PendingConfirm:
    message: str
    index: int | None
    requested_at: dt.datetime
    timeout_ms: int | None
    decided: bool = False


@dataclass
class ActiveRun:
    run_id: str
    flow: Flow
    device: str
    watchdog: asyncio.Task | None = None
    confirm: PendingConfirm | None = None
    last_step_screenshot: str | None = None
    params: dict[str, str] = field(default_factory=dict)


StartedCb = Callable[[Run, Flow], Awaitable[None]]
FinishedCb = Callable[[Run, list[StepRecord], bytes | None], Awaitable[None]]
ConfirmCb = Callable[[Run, str, bytes | None], Awaitable[None]]
ConfirmResolvedCb = Callable[[Run, bool, str], Awaitable[None]]
FollowupFailedCb = Callable[[Run, str, str], Awaitable[None]]

ON_CANCEL_SOURCE = "on_cancel"
SCAN_SOURCE = "scan"  # helper runs of a branch scan: not announced in Telegram
ON_CANCEL_DELAY_S = 1.5


@dataclass
class RunListeners:
    started: list[StartedCb] = field(default_factory=list)
    finished: list[FinishedCb] = field(default_factory=list)
    confirm: list[ConfirmCb] = field(default_factory=list)
    confirm_resolved: list[ConfirmResolvedCb] = field(default_factory=list)
    # (cancelled run, on_cancel flow name, why it could not start)
    followup_failed: list[FollowupFailedCb] = field(default_factory=list)


def decode_b64_image(b64: str) -> bytes | None:
    try:
        data = base64.b64decode(b64, validate=False)
    except (binascii.Error, ValueError):
        return None
    if not data or len(data) > MAX_SCREENSHOT_BYTES:
        return None
    return data


class RunManager:
    def __init__(
        self,
        db: Database,
        hub: DeviceHub,
        flows: FlowStore,
        screenshots_dir: Path,
        default_device: str = "tablet",
        rate_limit_minutes: float = 10,
        max_run_seconds: int = 900,
    ):
        self.db = db
        self.hub = hub
        self.flows = flows
        self.screenshots_dir = screenshots_dir
        self.default_device = default_device
        self.rate_limit_minutes = rate_limit_minutes
        self.max_run_seconds = max_run_seconds
        self.active: dict[str, ActiveRun] = {}  # by device name
        self.listeners = RunListeners()
        self._tasks: set[asyncio.Task] = set()
        self._start_lock = asyncio.Lock()
        self._waiters: dict[str, list[asyncio.Future]] = {}
        screenshots_dir.mkdir(parents=True, exist_ok=True)

    # -- startup -------------------------------------------------------------

    def recover(self) -> None:
        """Mark runs left active by a previous server process as failed."""
        for run in self.db.active_runs():
            run.status = RunStatus.FAILED
            run.error = "server restarted while the run was in progress"
            run.finished_at = utcnow()
            self.db.save_run(run)

    # -- helpers -------------------------------------------------------------

    def _emit(self, coro: Awaitable[None]) -> None:
        async def wrapper() -> None:
            try:
                await coro
            except Exception:  # noqa: BLE001
                log.exception("Run listener failed")

        task = asyncio.create_task(wrapper())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _save_image(self, name: str, b64: str | None) -> str | None:
        if not b64:
            return None
        data = decode_b64_image(b64)
        if data is None:
            log.warning("Ignoring invalid screenshot %s", name)
            return None
        (self.screenshots_dir / name).write_bytes(data)
        return name

    def screenshot_path(self, name: str | None) -> Path | None:
        if not name:
            return None
        p = self.screenshots_dir / Path(name).name
        return p if p.is_file() else None

    def _find_active(self, run_id: str) -> ActiveRun | None:
        for a in self.active.values():
            if a.run_id == run_id:
                return a
        return None

    def active_for(self, device: str) -> ActiveRun | None:
        return self.active.get(device)

    def resolve_device(self, flow: Flow | None, device: str | None) -> str:
        return device or (flow.device if flow else None) or self.default_device

    def _run_budget_seconds(self, flow: Flow) -> float:
        budget = 30.0
        for s in flow.steps:
            p = s.params
            per_try = p.timeout_ms / 1000
            if s.action == "sleep":
                per_try = max(per_try, p.ms / 1000)  # type: ignore[attr-defined]
            budget += per_try * (p.retries + 1)
        return max(float(self.max_run_seconds), budget)

    # -- starting ------------------------------------------------------------

    async def start(
        self,
        flow_name: str,
        device: str | None = None,
        source: str = "api",
        force: bool = False,
        params: dict[str, str] | None = None,
    ) -> Run:
        async with self._start_lock:
            flow = self.flows.get(flow_name)
            if flow is None:
                if flow_name in {Path(k).stem for k in self.flows.errors}:
                    raise RunRejected(f"flow {flow_name!r} has errors and cannot run")
                raise RunRejected(f"unknown flow {flow_name!r}")
            try:
                values = flow.resolve_params(params)
            except ValueError as e:
                raise RunRejected(str(e)) from None
            device = self.resolve_device(flow, device)
            if not self.hub.is_connected(device):
                raise RunRejected(f"device {device!r} is not connected")
            busy = self.active.get(device)
            if busy is not None:
                raise RunRejected(
                    f"device {device!r} is busy with run {busy.run_id} ({busy.flow.name})"
                )
            if not force:
                limit = (
                    flow.rate_limit_minutes
                    if flow.rate_limit_minutes is not None
                    else self.rate_limit_minutes
                )
                # Only runs that succeeded count: a cancelled or failed attempt can
                # be tried again at once, a completed order blocks a repeat.
                last = self.db.last_success_of(flow.name)
                if last is not None and limit > 0:
                    age = utcnow() - as_utc(last.created_at)
                    if age < dt.timedelta(minutes=limit):
                        wait = dt.timedelta(minutes=limit) - age
                        raise RunRejected(
                            f"{flow.name} already succeeded {int(age.total_seconds() // 60)} min ago "
                            f"(limit: once per {limit:g} min; next allowed in "
                            f"{int(wait.total_seconds() // 60) + 1} min). Use force to override."
                        )

            run_id = secrets.token_hex(4)
            while self.db.get_run(run_id) is not None:
                run_id = secrets.token_hex(4)
            run = self.db.add_run(Run(
                id=run_id, flow=flow.name, device=device, source=source, forced=force,
                status=RunStatus.RUNNING, step_count=len(flow.steps),
            ))
            active = ActiveRun(run_id=run_id, flow=flow, device=device, params=values)
            self.active[device] = active

        try:
            await self.hub.send(device, P.RunFlow(run_id=run_id, flow=flow.to_wire(values)))
        except DeviceOffline as e:
            await self._finish(active, ok=False, error=str(e))
            raise RunRejected(str(e)) from None

        active.watchdog = asyncio.create_task(self._watchdog(active))
        log.info("Run %s started: %s on %s (source=%s, force=%s, params=%s)", run_id,
                 flow.name, device, source, force, values)
        for cb in self.listeners.started:
            self._emit(cb(run, flow))
        return run

    async def _watchdog(self, active: ActiveRun) -> None:
        try:
            await asyncio.sleep(self._run_budget_seconds(active.flow))
        except asyncio.CancelledError:
            return
        if self.active.get(active.device) is not active:
            return
        log.warning("Run %s timed out", active.run_id)
        try:
            await self.hub.send(active.device, P.Abort(run_id=active.run_id))
        except DeviceOffline:
            pass
        await self._finish(active, ok=False, error="timed out waiting for the device to finish")

    # -- device messages -----------------------------------------------------

    async def on_step_result(self, device: str, msg: P.StepResult) -> None:
        run = self.db.get_run(msg.run_id)
        if run is None:
            log.warning("step_result for unknown run %s", msg.run_id)
            return
        shot = self._save_image(f"{msg.run_id}_step{msg.index}.jpg",
                                msg.screenshot_b64)
        self.db.add_step(StepRecord(
            run_id=msg.run_id, index=msg.index, action=msg.action, ok=msg.ok,
            skipped=msg.skipped, error=msg.error, duration_ms=msg.duration_ms,
            screenshot=shot,
        ))
        active = self._find_active(msg.run_id)
        if active and shot:
            active.last_step_screenshot = shot

    async def on_confirm_request(self, device: str, msg: P.ConfirmRequest) -> None:
        active = self._find_active(msg.run_id)
        run = self.db.get_run(msg.run_id)
        if active is None or run is None or run.is_final:
            log.warning("confirm_request for inactive run %s; declining", msg.run_id)
            try:
                await self.hub.send(device, P.ConfirmResponse(run_id=msg.run_id, approved=False))
            except DeviceOffline:
                pass
            return
        active.confirm = PendingConfirm(
            message=msg.message, index=msg.index, requested_at=utcnow(),
            timeout_ms=msg.timeout_ms,
        )
        run.status = RunStatus.AWAITING_CONFIRM
        run = self.db.save_run(run)
        image = decode_b64_image(msg.screenshot_b64) if msg.screenshot_b64 else None
        if image:
            self._save_image(f"{msg.run_id}_confirm.jpg", msg.screenshot_b64)
        if not self.listeners.confirm:
            log.warning("Run %s is waiting for confirmation but nobody is listening "
                        "(Telegram disabled?). Use POST /runs/%s/confirm.", run.id, run.id)
        for cb in self.listeners.confirm:
            self._emit(cb(run, msg.message, image))

    async def respond_confirm(self, run_id: str, approved: bool, by: str = "") -> str:
        """Answer a pending confirmation. Returns a short status message.

        Raises :class:`RunRejected` if there is nothing to confirm.
        """
        active = self._find_active(run_id)
        if active is None or active.confirm is None:
            raise RunRejected("this run is not waiting for a confirmation (expired or finished)")
        if active.confirm.decided:
            raise RunRejected("this confirmation was already answered")
        active.confirm.decided = True
        try:
            await self.hub.send(active.device, P.ConfirmResponse(run_id=run_id, approved=approved))
        except DeviceOffline as e:
            active.confirm.decided = False
            raise RunRejected(f"could not reach the device: {e}") from None
        run = self.db.get_run(run_id)
        if run is not None and run.status == RunStatus.AWAITING_CONFIRM:
            run.status = RunStatus.RUNNING
            run = self.db.save_run(run)
        log.info("Run %s confirmation %s by %s", run_id, "approved" if approved else "declined", by)
        if run is not None:
            for cb in self.listeners.confirm_resolved:
                self._emit(cb(run, approved, by))
        return "approved" if approved else "cancelled"

    async def on_flow_result(self, device: str, msg: P.FlowResult) -> None:
        active = self._find_active(msg.run_id)
        if active is None:
            run = self.db.get_run(msg.run_id)
            if run is None or run.is_final:
                log.info("Late flow_result for run %s ignored", msg.run_id)
                return
            # Run from before a server restart: record it anyway.
            active = ActiveRun(run_id=msg.run_id, flow=self.flows.get(run.flow)
                               or Flow(name=run.flow, steps=[]), device=device)
        await self._finish(
            active, ok=msg.ok, error=msg.error, failed_index=msg.failed_index,
            screenshot_b64=msg.screenshot_b64, aborted=msg.aborted,
        )

    async def _finish(
        self,
        active: ActiveRun,
        ok: bool,
        error: str | None = None,
        failed_index: int | None = None,
        screenshot_b64: str | None = None,
        aborted: bool = False,
    ) -> Run | None:
        if self.active.get(active.device) is active:
            del self.active[active.device]
        if active.watchdog and active.watchdog is not asyncio.current_task():
            active.watchdog.cancel()
        run = self.db.get_run(active.run_id)
        if run is None or run.is_final:
            return run
        shot = self._save_image(f"{active.run_id}.jpg", screenshot_b64)
        run.screenshot = shot or active.last_step_screenshot
        run.status = (
            RunStatus.SUCCESS if ok else RunStatus.ABORTED if aborted else RunStatus.FAILED
        )
        run.error = None if ok else (error or "unknown error")
        run.failed_index = None if ok else failed_index
        run.finished_at = utcnow()
        run = self.db.save_run(run)
        log.info("Run %s finished: %s %s", run.id, run.status, run.error or "")
        steps = self.db.steps_of(run.id)
        image = None
        if run.screenshot:
            p = self.screenshot_path(run.screenshot)
            image = p.read_bytes() if p else None
        for fut in self._waiters.pop(run.id, []):
            if not fut.done():
                fut.set_result(run)
        for cb in self.listeners.finished:
            self._emit(cb(run, steps, image))
        if self._stopped_at_confirm(active.flow, run):
            self._emit(self._run_on_cancel(run, active.flow.on_cancel, active.device))
        return run

    @staticmethod
    def _stopped_at_confirm(flow: Flow, run: Run) -> bool:
        """True if *run* ended at its confirm step and *flow* names an ``on_cancel`` flow."""
        idx = run.failed_index
        return (
            flow.on_cancel is not None
            and run.status != RunStatus.SUCCESS
            and run.source != ON_CANCEL_SOURCE      # never chain clean-ups
            and idx is not None
            and 0 <= idx < len(flow.steps)
            and flow.steps[idx].action == "confirm"
        )

    async def _run_on_cancel(self, run: Run, flow_name: str, device: str) -> None:
        await asyncio.sleep(ON_CANCEL_DELAY_S)  # let the agent settle after its flow_result
        try:
            await self.start(flow_name, device=device, source=ON_CANCEL_SOURCE, force=True)
        except RunRejected as e:
            log.warning("on_cancel flow %s after run %s did not start: %s", flow_name, run.id, e)
            for cb in self.listeners.followup_failed:
                self._emit(cb(run, flow_name, str(e)))

    async def wait(self, run_id: str, timeout: float | None = None) -> Run:
        """Wait until run *run_id* has finished and return it.
        Raises ``asyncio.TimeoutError`` after *timeout* seconds."""
        run = self.db.get_run(run_id)
        if run is not None and run.is_final:
            return run
        fut = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(run_id, []).append(fut)
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            waiting = self._waiters.get(run_id)
            if waiting and fut in waiting:
                waiting.remove(fut)

    # -- control -------------------------------------------------------------

    async def abort(self, device: str) -> str:
        active = self.active.get(device)
        try:
            await self.hub.send(device, P.Abort(run_id=active.run_id if active else None))
        except DeviceOffline:
            if active is None:
                raise RunRejected(f"device {device!r} is not connected") from None
            await self._finish(active, ok=False, error="aborted (device offline)", aborted=True)
            return f"run {active.run_id} marked as aborted (device offline)"
        if active is None:
            return "abort sent (no run was active on the server)"
        return f"abort sent for run {active.run_id} ({active.flow.name})"

    async def on_device_disconnected(self, device: str) -> None:
        # Keep the run: the agent buffers results and flushes them on reconnect.
        # The watchdog fails the run if the device never comes back.
        active = self.active.get(device)
        if active:
            log.warning("Device %s disconnected during run %s", device, active.run_id)

    async def shutdown(self) -> None:
        for active in list(self.active.values()):
            if active.watchdog:
                active.watchdog.cancel()
        for t in list(self._tasks):
            t.cancel()
