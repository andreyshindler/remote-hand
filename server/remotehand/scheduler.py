"""Cron schedules for flows, with skip days/dates and a global pause switch."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .db import Database
from .flows import Flow, FlowStore
from .runs import RunManager, RunRejected

log = logging.getLogger(__name__)

PAUSED_KEY = "schedules_paused"

NotifyCb = Callable[[str], Awaitable[None]]


class FlowScheduler:
    def __init__(self, flows: FlowStore, runs: RunManager, db: Database, timezone: str):
        self.flows = flows
        self.runs = runs
        self.db = db
        self.scheduler = AsyncIOScheduler(timezone=timezone)
        self.notify: list[NotifyCb] = []

    # -- pause / resume (persisted) -------------------------------------------

    @property
    def paused(self) -> bool:
        return self.db.get_value(PAUSED_KEY, "0") == "1"

    def pause(self) -> None:
        self.db.set_value(PAUSED_KEY, "1")
        log.info("Schedules paused")

    def resume(self) -> None:
        self.db.set_value(PAUSED_KEY, "0")
        log.info("Schedules resumed")

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        self.sync()
        if not self.scheduler.running:
            self.scheduler.start()

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    def sync(self) -> None:
        """(Re)create one job per scheduled flow from the current FlowStore."""
        self.scheduler.remove_all_jobs()
        for flow in self.flows.flows.values():
            sch = flow.schedule
            if sch is None or not sch.enabled:
                continue
            self.scheduler.add_job(
                self._fire,
                trigger=sch.trigger(),
                args=[flow.name],
                id=f"flow:{flow.name}",
                name=flow.name,
                misfire_grace_time=300,
                coalesce=True,
                max_instances=1,
                replace_existing=True,
            )
            log.info("Scheduled %s: %s (%s)", flow.name, sch.cron, sch.timezone)

    def upcoming(self) -> list[tuple[str, dt.datetime | None]]:
        out = []
        for job in self.scheduler.get_jobs():
            out.append((job.name, getattr(job, "next_run_time", None)))
        out.sort(key=lambda x: (x[1] is None, x[1] or dt.datetime.max.replace(tzinfo=dt.timezone.utc)))
        return out

    def next_run(self, flow: Flow) -> dt.datetime | None:
        """Next fire time that is not skipped (looks ahead up to ~400 fires)."""
        if flow.schedule is None or not flow.schedule.enabled:
            return None
        trig = flow.schedule.trigger()
        now = dt.datetime.now(dt.timezone.utc)
        prev = None
        t = trig.get_next_fire_time(None, now)
        for _ in range(400):
            if t is None:
                return None
            if flow.schedule.skip_reason(t) is None:
                return t
            prev = t
            t = trig.get_next_fire_time(prev, t + dt.timedelta(seconds=1))
        return None

    # -- firing ----------------------------------------------------------------

    async def _say(self, text: str) -> None:
        for cb in self.notify:
            try:
                await cb(text)
            except Exception:  # noqa: BLE001
                log.exception("Schedule notification failed")

    async def _fire(self, flow_name: str, now: dt.datetime | None = None) -> str:
        """Run a scheduled flow (unless paused / skipped). Returns what happened."""
        now = now or dt.datetime.now(dt.timezone.utc)
        flow = self.flows.get(flow_name)
        if flow is None or flow.schedule is None:
            return "gone"
        if self.paused:
            log.info("Skipping scheduled %s: schedules are paused", flow_name)
            return "paused"
        reason = flow.schedule.skip_reason(now)
        if reason:
            log.info("Skipping scheduled %s: %s", flow_name, reason)
            return f"skipped: {reason}"
        try:
            run = await self.runs.start(flow_name, source="schedule")
        except RunRejected as e:
            log.warning("Scheduled run of %s not started: %s", flow_name, e)
            await self._say(f"⏰ Scheduled run of {flow_name} did not start: {e}")
            return f"rejected: {e}"
        return f"started {run.id}"
