"""Run history in SQLite (via SQLModel)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from sqlalchemy import Engine
from sqlmodel import Field, Session, SQLModel, create_engine, select


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class RunStatus:
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_CONFIRM = "awaiting_confirm"
    SUCCESS = "success"
    FAILED = "failed"
    ABORTED = "aborted"

    FINAL = {SUCCESS, FAILED, ABORTED}
    ACTIVE = {QUEUED, RUNNING, AWAITING_CONFIRM}


class Run(SQLModel, table=True):
    id: str = Field(primary_key=True)
    flow: str = Field(index=True)
    device: str
    source: str = "api"  # api | telegram | voice | schedule
    forced: bool = False
    status: str = Field(default=RunStatus.QUEUED, index=True)
    step_count: int = 0
    failed_index: int | None = None
    error: str | None = None
    screenshot: str | None = None  # file name under data/screenshots
    created_at: dt.datetime = Field(default_factory=utcnow, index=True)
    finished_at: dt.datetime | None = None

    @property
    def is_final(self) -> bool:
        return self.status in RunStatus.FINAL


class StepRecord(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    run_id: str = Field(index=True, foreign_key="run.id")
    index: int
    action: str | None = None
    ok: bool
    skipped: bool = False
    error: str | None = None
    duration_ms: int | None = None
    screenshot: str | None = None
    created_at: dt.datetime = Field(default_factory=utcnow)


class KeyValue(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: str


class Database:
    def __init__(self, path: Path | str):
        url = "sqlite://" if str(path) == ":memory:" else f"sqlite:///{path}"
        kwargs: dict = {"connect_args": {"check_same_thread": False}}
        if url == "sqlite://":
            from sqlalchemy.pool import StaticPool

            kwargs["poolclass"] = StaticPool
        self.engine: Engine = create_engine(url, **kwargs)
        SQLModel.metadata.create_all(self.engine)

    def session(self) -> Session:
        return Session(self.engine, expire_on_commit=False)

    # -- runs ---------------------------------------------------------------

    def add_run(self, run: Run) -> Run:
        with self.session() as s:
            s.add(run)
            s.commit()
            s.refresh(run)
            return run

    def save_run(self, run: Run) -> Run:
        with self.session() as s:
            merged = s.merge(run)
            s.commit()
            s.refresh(merged)
            return merged

    def get_run(self, run_id: str) -> Run | None:
        with self.session() as s:
            return s.get(Run, run_id)

    def recent_runs(self, limit: int = 20, flow: str | None = None) -> list[Run]:
        with self.session() as s:
            q = select(Run).order_by(Run.created_at.desc()).limit(limit)
            if flow:
                q = q.where(Run.flow == flow)
            return list(s.exec(q))

    def last_run_of(self, flow: str) -> Run | None:
        runs = self.recent_runs(limit=1, flow=flow)
        return runs[0] if runs else None

    def last_success_of(self, flow: str) -> Run | None:
        with self.session() as s:
            q = (select(Run).where(Run.flow == flow, Run.status == RunStatus.SUCCESS)
                 .order_by(Run.created_at.desc()).limit(1))
            return s.exec(q).first()

    def active_runs(self) -> list[Run]:
        with self.session() as s:
            return list(s.exec(select(Run).where(Run.status.in_(RunStatus.ACTIVE))))

    def add_step(self, step: StepRecord) -> StepRecord:
        with self.session() as s:
            s.add(step)
            s.commit()
            s.refresh(step)
            return step

    def steps_of(self, run_id: str) -> list[StepRecord]:
        with self.session() as s:
            q = select(StepRecord).where(StepRecord.run_id == run_id).order_by(StepRecord.id)
            return list(s.exec(q))

    # -- key/value settings ---------------------------------------------------

    def get_value(self, key: str, default: str | None = None) -> str | None:
        with self.session() as s:
            kv = s.get(KeyValue, key)
            return kv.value if kv else default

    def set_value(self, key: str, value: str) -> None:
        with self.session() as s:
            s.merge(KeyValue(key=key, value=value))
            s.commit()
