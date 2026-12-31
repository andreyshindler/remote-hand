"""Flow definitions: YAML files in ``flows/`` validated with pydantic.

A flow file looks like::

    name: coffee_morning
    description: Reorder my usual coffee for pickup
    device: tablet
    schedule:
      cron: "45 7 * * *"
      timezone: Asia/Jerusalem
      skip_days: [fri, sat]
    steps:
      - launch: { package: "com.example.coffee" }
      - wait_for: { text: "Reorder", timeout_ms: 15000 }
      - click: { text: "Reorder" }
      - confirm: { message: "Order usual coffee?" }
      - click: { text: "Pay" }

Each step is a one-key mapping ``{action: params}``. Steps without parameters may
also be written as a bare string (``- back``). ``launch`` and ``sleep`` accept a
scalar shorthand (``- launch: com.android.settings``, ``- sleep: 1500``).
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from apscheduler.triggers.cron import CronTrigger
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT_MS = 10_000
DEFAULT_CONFIRM_TIMEOUT_MS = 120_000
DEFAULT_RETRIES = 1

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_ALIASES = {
    "monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu",
    "friday": "fri", "saturday": "sat", "sunday": "sun",
    "tues": "tue", "thur": "thu", "thurs": "thu",
}
_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


class FlowError(ValueError):
    """A flow file is invalid. ``str()`` gives a human-readable explanation."""

    def __init__(self, source: str, problems: list[str]):
        self.source = source
        self.problems = problems
        super().__init__(f"{source}: " + "; ".join(problems))


# --------------------------------------------------------------------------
# Step parameter models
# --------------------------------------------------------------------------


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    timeout_ms: int = Field(DEFAULT_TIMEOUT_MS, gt=0, le=3_600_000)
    retries: int = Field(DEFAULT_RETRIES, ge=0, le=10)
    optional: bool = False


class Selector(BaseModel):
    """How to find a UI element. At least one criterion is required; when
    several are given, all must match."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    text: str | None = None
    text_contains: str | None = Field(None, alias="textContains")
    resource_id: str | None = Field(None, alias="resourceId")
    content_desc: str | None = Field(None, alias="contentDesc")
    desc_contains: str | None = Field(None, alias="descContains")
    class_name: str | None = Field(None, alias="className")
    index: int = Field(0, ge=0, description="Which match to use when several match")

    @model_validator(mode="after")
    def _need_one(self) -> "Selector":
        if not any(
            (self.text, self.text_contains, self.resource_id, self.content_desc,
             self.desc_contains, self.class_name)
        ):
            raise ValueError(
                "needs at least one of text, textContains, resourceId, contentDesc, "
                "descContains, className"
            )
        return self

    def selector_wire(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True, include=_SELECTOR_FIELDS)


_SELECTOR_FIELDS = {
    "text", "text_contains", "resource_id", "content_desc", "desc_contains",
    "class_name", "index",
}


class _SelectorParams(_Params):
    text: str | None = None
    text_contains: str | None = Field(None, alias="textContains")
    resource_id: str | None = Field(None, alias="resourceId")
    content_desc: str | None = Field(None, alias="contentDesc")
    desc_contains: str | None = Field(None, alias="descContains")
    class_name: str | None = Field(None, alias="className")
    index: int = Field(0, ge=0)

    @model_validator(mode="after")
    def _need_one(self) -> "_SelectorParams":
        Selector.model_validate(self.model_dump(by_alias=True, include=_SELECTOR_FIELDS))
        return self


class LaunchParams(_Params):
    package: str
    activity: str | None = None
    fresh: bool = Field(False, description="Clear the app's task so it starts on its main screen")

    @field_validator("package")
    @classmethod
    def _pkg(cls, v: str) -> str:
        if not _PACKAGE_RE.match(v):
            raise ValueError(f"{v!r} is not a valid Android package name")
        return v


class WaitForParams(_SelectorParams):
    gone: bool = Field(False, description="Wait until the element disappears instead")


class ClickParams(_SelectorParams):
    pass


class LongClickParams(_SelectorParams):
    pass


class SetTextParams(_SelectorParams):
    value: str


class ScrollParams(_Params):
    direction: Literal["up", "down", "left", "right"] = "down"
    until: Selector | None = None
    container: Selector | None = None
    max_swipes: int = Field(10, ge=1, le=100)


Coord = int | float


def _check_coord(v: Coord) -> Coord:
    if isinstance(v, float) and not (0.0 <= v <= 1.0):
        raise ValueError("float coordinates are fractions of the screen and must be in [0, 1]")
    if isinstance(v, int) and v < 0:
        raise ValueError("pixel coordinates must be >= 0")
    return v


class SwipeParams(_Params):
    x1: Coord
    y1: Coord
    x2: Coord
    y2: Coord
    duration_ms: int = Field(300, ge=1, le=10_000)

    @field_validator("x1", "y1", "x2", "y2")
    @classmethod
    def _coords(cls, v: Coord) -> Coord:
        return _check_coord(v)


class TapParams(_Params):
    x: Coord
    y: Coord

    @field_validator("x", "y")
    @classmethod
    def _coords(cls, v: Coord) -> Coord:
        return _check_coord(v)


class NoParams(_Params):
    pass


class SleepParams(_Params):
    ms: int = Field(gt=0, le=600_000)


class ScreenshotParams(_Params):
    pass


class ConfirmParams(_Params):
    message: str = Field(min_length=1)
    timeout_ms: int = Field(DEFAULT_CONFIRM_TIMEOUT_MS, gt=0, le=3_600_000)
    retries: int = Field(0, ge=0, le=0)


ACTIONS: dict[str, type[_Params]] = {
    "launch": LaunchParams,
    "wait_for": WaitForParams,
    "click": ClickParams,
    "long_click": LongClickParams,
    "set_text": SetTextParams,
    "scroll": ScrollParams,
    "swipe": SwipeParams,
    "tap": TapParams,
    "back": NoParams,
    "home": NoParams,
    "sleep": SleepParams,
    "screenshot": ScreenshotParams,
    "confirm": ConfirmParams,
}

_SCALAR_SHORTHAND = {"launch": "package", "sleep": "ms", "confirm": "message"}


class Step(BaseModel):
    action: str
    params: _Params

    def to_wire(self) -> dict[str, Any]:
        """Normalised form sent to the device."""
        p = self.params
        params = p.model_dump(
            by_alias=True, exclude_none=True, exclude={"timeout_ms", "retries", "optional"}
        )
        return {
            "action": self.action,
            "params": params,
            "timeout_ms": p.timeout_ms,
            "retries": p.retries,
            "optional": p.optional,
        }

    def describe(self) -> str:
        p = self.params.model_dump(
            by_alias=True, exclude_none=True, exclude_defaults=True,
            exclude={"timeout_ms", "retries", "optional"},
        )
        inner = ", ".join(f"{k}={v!r}" for k, v in p.items() if not isinstance(v, dict))
        return f"{self.action}({inner})" if inner else self.action


def _fmt_validation_error(e: ValidationError) -> list[str]:
    out = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err["loc"] if x != "__root__")
        msg = err["msg"].removeprefix("Value error, ")
        if err["type"] == "extra_forbidden":
            msg = "unknown field"
        out.append(f"{loc}: {msg}" if loc else msg)
    return out


def parse_step(raw: Any) -> Step:
    """Parse one step. Raises ``ValueError`` with a readable message."""
    if isinstance(raw, str):
        action, params = raw, {}
    elif isinstance(raw, dict):
        if len(raw) != 1:
            raise ValueError(
                f"a step must have exactly one action key, got {sorted(map(str, raw))}"
            )
        action, params = next(iter(raw.items()))
    else:
        raise ValueError(f"a step must be a mapping like '- click: {{text: OK}}', got {raw!r}")

    action = str(action)
    if action not in ACTIONS:
        raise ValueError(
            f"unknown action {action!r}; known actions: {', '.join(sorted(ACTIONS))}"
        )
    if params is None:
        params = {}
    if not isinstance(params, dict):
        key = _SCALAR_SHORTHAND.get(action)
        if key is None:
            raise ValueError(f"{action}: parameters must be a mapping, got {params!r}")
        params = {key: params}

    try:
        model = ACTIONS[action].model_validate(params)
    except ValidationError as e:
        raise ValueError(f"{action}: " + "; ".join(_fmt_validation_error(e))) from None
    return Step(action=action, params=model)


# --------------------------------------------------------------------------
# Schedule
# --------------------------------------------------------------------------


class DateRange(BaseModel):
    start: dt.date
    end: dt.date

    def contains(self, d: dt.date) -> bool:
        return self.start <= d <= self.end


def parse_date_spec(v: Any) -> DateRange:
    """``2026-12-25`` or ``2026-08-01..2026-08-14`` (inclusive)."""
    if isinstance(v, dt.datetime):
        v = v.date()
    if isinstance(v, dt.date):
        return DateRange(start=v, end=v)
    if not isinstance(v, str):
        raise ValueError(f"invalid date {v!r}")
    s = v.strip()
    try:
        if ".." in s:
            a, b = (x.strip() for x in s.split("..", 1))
            r = DateRange(start=dt.date.fromisoformat(a), end=dt.date.fromisoformat(b))
            if r.end < r.start:
                raise ValueError(f"date range {s!r} ends before it starts")
            return r
        d = dt.date.fromisoformat(s)
    except ValueError as e:
        if "ends before" in str(e):
            raise
        raise ValueError(f"invalid date {s!r}; use YYYY-MM-DD or YYYY-MM-DD..YYYY-MM-DD") from None
    return DateRange(start=d, end=d)


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cron: str
    timezone: str = "Asia/Jerusalem"
    skip_days: list[str] = Field(default_factory=list)
    skip_dates: list[DateRange] = Field(default_factory=list)
    enabled: bool = True

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown timezone {v!r}") from None
        return v

    @field_validator("skip_days", mode="before")
    @classmethod
    def _days(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        out = []
        for d in v:
            key = str(d).strip().lower()
            key = _WEEKDAY_ALIASES.get(key, key)
            if key not in WEEKDAYS:
                raise ValueError(f"unknown day {d!r}; use one of {', '.join(WEEKDAYS)}")
            out.append(key)
        return out

    @field_validator("skip_dates", mode="before")
    @classmethod
    def _dates(cls, v: Any) -> list[DateRange]:
        if v is None:
            return []
        if not isinstance(v, list):
            v = [v]
        return [parse_date_spec(x) for x in v]

    @model_validator(mode="after")
    def _cron(self) -> "Schedule":
        try:
            self.trigger()
        except ValueError as e:
            raise ValueError(f"invalid cron {self.cron!r}: {e}") from None
        return self

    def trigger(self) -> CronTrigger:
        return CronTrigger.from_crontab(self.cron, timezone=ZoneInfo(self.timezone))

    def skip_reason(self, when: dt.datetime) -> str | None:
        """Why a run at ``when`` should be skipped, or ``None``."""
        local = when.astimezone(ZoneInfo(self.timezone))
        day = WEEKDAYS[local.weekday()]
        if day in self.skip_days:
            return f"{day} is in skip_days"
        d = local.date()
        for r in self.skip_dates:
            if r.contains(d):
                return f"{d.isoformat()} is in skip_dates"
        return None


# --------------------------------------------------------------------------
# Flow
# --------------------------------------------------------------------------


_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?:\.([A-Za-z_][A-Za-z0-9_]*))?\}")


class ParamChoice(BaseModel):
    """One value of a flow parameter. Besides ``voice`` it may carry any text fields,
    used in steps as ``{param.field}``; ``{param}`` alone is the choice's label."""

    model_config = ConfigDict(extra="allow")

    voice: list[str] = Field(default_factory=list,
                             description="Words that pick this choice in a message")

    @model_validator(mode="after")
    def _text_fields(self) -> "ParamChoice":
        for k, v in (self.model_extra or {}).items():
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f"{k}: must be non-empty text")
        if any(not p.strip() for p in self.voice):
            raise ValueError("voice: phrases must not be empty")
        return self

    def field(self, name: str) -> str | None:
        return (self.model_extra or {}).get(name)


class FlowParam(BaseModel):
    """A value picked per run, e.g. which branch to order from.

    ``choices`` may be written in the flow, or shared between flows with
    ``choices_from: <set>``: ``flows/choices/<set>.yaml`` plus the ones added from
    Telegram (``DATA_DIR/choices/<set>.yaml``), merged in that order when flows load.
    """

    model_config = ConfigDict(extra="forbid")

    default: str
    choices: dict[str, ParamChoice] = Field(default_factory=dict)
    choices_from: str | None = None

    @model_validator(mode="after")
    def _default_is_a_choice(self) -> "FlowParam":
        if self.choices_from is not None:
            if not _NAME_RE.match(self.choices_from):
                raise ValueError("choices_from: may only contain letters, digits, '_' and '-'")
            return self  # checked once the shared choices are merged in
        if not self.choices:
            raise ValueError("needs choices (or choices_from)")
        if self.default not in self.choices:
            raise ValueError(f"default {self.default!r} is not one of the choices")
        return self


def _choices_problems(params: dict[str, FlowParam]) -> list[str]:
    problems = []
    for name, p in params.items():
        if not p.choices:
            problems.append(f"params.{name}: no choices")
        elif p.default not in p.choices:
            problems.append(f"params.{name}: default {p.default!r} is not one of the choices")
    return problems


def load_choice_set(path: Path) -> dict[str, ParamChoice]:
    """A shared choice set: a mapping ``label: {field: text, voice: [...]}``."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise FlowError(path.name, [f"YAML syntax error: {e}"]) from None
    if not isinstance(data, dict):
        raise FlowError(path.name, ["must be a mapping of label: {fields}"])
    out: dict[str, ParamChoice] = {}
    problems = []
    for label, body in data.items():
        try:
            out[str(label)] = ParamChoice.model_validate(body or {})
        except ValidationError as e:
            problems += [f"{label}: {p}" for p in _fmt_validation_error(e)]
    if problems:
        raise FlowError(path.name, problems)
    return out


def _substitute(obj: Any, params: dict[str, FlowParam], values: dict[str, str]) -> Any:
    if isinstance(obj, str):
        def repl(m: re.Match) -> str:
            param = params[m.group(1)]
            label = values.get(m.group(1), param.default)
            if m.group(2) is None:
                return label
            text = param.choices[label].field(m.group(2))
            assert text is not None  # checked when the flow was loaded
            return text
        return _PLACEHOLDER.sub(repl, obj)
    if isinstance(obj, list):
        return [_substitute(x, params, values) for x in obj]
    if isinstance(obj, dict):
        return {k: _substitute(v, params, values) for k, v in obj.items()}
    return obj


def _placeholder_problems(steps: list[Step], params: dict[str, FlowParam]) -> list[str]:
    problems: list[str] = []

    def walk(obj: Any, where: str) -> None:
        if isinstance(obj, str):
            for m in _PLACEHOLDER.finditer(obj):
                name, fld = m.group(1), m.group(2)
                if name not in params:
                    problems.append(f"{where}: unknown parameter {{{name}}}")
                elif fld is not None:
                    missing = [c for c, ch in params[name].choices.items() if ch.field(fld) is None]
                    if missing:
                        problems.append(f"{where}: {{{name}.{fld}}} is not set for "
                                        + ", ".join(missing))
        elif isinstance(obj, list):
            for x in obj:
                walk(x, where)
        elif isinstance(obj, dict):
            for v in obj.values():
                walk(v, where)

    for i, step in enumerate(steps):
        walk(step.to_wire()["params"], f"step {i + 1}")
    return problems


class Flow(BaseModel):
    name: str
    description: str = ""
    device: str | None = None
    schedule: Schedule | None = None
    rate_limit_minutes: float | None = Field(None, ge=0)
    voice: list[str] = Field(default_factory=list)
    on_cancel: str | None = None
    voice_auto: bool = False
    params: dict[str, FlowParam] = Field(default_factory=dict)
    steps: list[Step]
    source: str = ""

    @property
    def has_confirm(self) -> bool:
        return any(s.action == "confirm" for s in self.steps)

    def resolve_params(self, chosen: dict[str, str] | None = None) -> dict[str, str]:
        """Every parameter's choice for a run: *chosen* where given, else the default.
        Raises ``ValueError`` for an unknown parameter or choice."""
        chosen = dict(chosen or {})
        for k, v in chosen.items():
            if k not in self.params:
                raise ValueError(f"{self.name} has no parameter {k!r}")
            if v not in self.params[k].choices:
                raise ValueError(f"{v!r} is not a known {k} for {self.name}")
        return {k: chosen.get(k, p.default) for k, p in self.params.items()}

    def to_wire(self, values: dict[str, str] | None = None) -> dict[str, Any]:
        steps = [s.to_wire() for s in self.steps]
        if self.params:
            steps = _substitute(steps, self.params, self.resolve_params(values))
        return {"name": self.name, "steps": steps}


class _FlowHeader(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str = ""
    device: str | None = None
    schedule: Schedule | None = None
    rate_limit_minutes: float | None = Field(None, ge=0)
    voice: list[str] = Field(default_factory=list,
                             description="Phrases that start this flow from a Telegram voice or text message")
    on_cancel: str | None = Field(
        None, description="Flow to run right after this one stops at its confirm step "
                          "(Cancel pressed, or no answer in time), e.g. to cancel a pending order")
    voice_auto: bool = Field(
        False, description="Start right away when a voice/text message matches only this flow, "
                           "without a Run button. Needs a confirm step.")
    params: dict[str, FlowParam] = Field(default_factory=dict)
    steps: list[Any] = Field(min_length=1)

    @field_validator("voice")
    @classmethod
    def _voice(cls, v: list[str]) -> list[str]:
        out = [p.strip() for p in v]
        if any(not p for p in out):
            raise ValueError("phrases must not be empty")
        return out

    @field_validator("name", "on_cancel")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        if v is not None and not _NAME_RE.match(v):
            raise ValueError("may only contain letters, digits, '_' and '-'")
        return v


def parse_flow(data: Any, source: str = "<flow>", default_name: str | None = None) -> Flow:
    """Validate a loaded YAML document. Raises :class:`FlowError`."""
    if not isinstance(data, dict):
        raise FlowError(source, ["the file must contain a mapping with 'name' and 'steps'"])
    try:
        header = _FlowHeader.model_validate(data)
    except ValidationError as e:
        problems = _fmt_validation_error(e)
        # Still try to report step problems in the same pass.
        steps = data.get("steps")
        if isinstance(steps, list):
            problems += _step_problems(steps)
        raise FlowError(source, problems) from None

    problems = _step_problems(header.steps)
    if problems:
        raise FlowError(source, problems)

    name = header.name or default_name
    if not name:
        raise FlowError(source, ["name: required"])
    steps = [parse_step(s) for s in header.steps]
    if header.on_cancel is not None:
        if header.on_cancel == name:
            raise FlowError(source, ["on_cancel: must name a different flow"])
        if not any(s.action == "confirm" for s in steps):
            raise FlowError(source, ["on_cancel: the flow has no confirm step, so it never applies"])
    for pname in header.params:
        if not _NAME_RE.match(pname) or "-" in pname:
            raise FlowError(source, [f"params: {pname!r} may only contain letters, digits and '_'"])
    # Parameters with shared choices are checked again by FlowStore once merged.
    inline = {k: p for k, p in header.params.items() if p.choices_from is None}
    placeholder_problems = _placeholder_problems(steps, inline)
    placeholder_problems = [p for p in placeholder_problems
                            if not any(f"{{{k}" in p for k in header.params if k not in inline)]
    if placeholder_problems:
        raise FlowError(source, placeholder_problems)
    if header.voice_auto and not any(s.action == "confirm" for s in steps):
        raise FlowError(source, ["voice_auto: only allowed for a flow with a confirm step, "
                                 "so a misheard message can never finish a run on its own"])
    return Flow(
        name=name,
        description=header.description,
        device=header.device,
        schedule=header.schedule,
        rate_limit_minutes=header.rate_limit_minutes,
        voice=header.voice,
        on_cancel=header.on_cancel,
        voice_auto=header.voice_auto,
        params=header.params,
        steps=steps,
        source=source,
    )


def _step_problems(steps: list[Any]) -> list[str]:
    problems = []
    for i, raw in enumerate(steps):
        try:
            parse_step(raw)
        except ValueError as e:
            problems.append(f"step {i + 1}: {e}")
    return problems


def load_flow_file(path: Path) -> Flow:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise FlowError(path.name, [f"YAML syntax error: {e}"]) from None
    return parse_flow(data, source=path.name, default_name=path.stem)


CHOICES_DIR = "choices"


class FlowStore:
    """All flows loaded from a directory, plus any load errors.

    Shared parameter choices come from ``<directory>/choices/<set>.yaml`` and, for
    ones added at runtime (Telegram), ``<data_dir>/choices/<set>.yaml``.
    """

    def __init__(self, directory: Path, data_dir: Path | None = None):
        self.directory = directory
        self.data_dir = data_dir
        self.flows: dict[str, Flow] = {}
        self.errors: dict[str, str] = {}
        # set name -> label -> choice, and where each label came from ("repo"/"added")
        self.choice_sets: dict[str, dict[str, ParamChoice]] = {}
        self.choice_origin: dict[str, dict[str, str]] = {}

    def _added_path(self, set_name: str) -> Path | None:
        return self.data_dir / CHOICES_DIR / f"{set_name}.yaml" if self.data_dir else None

    def _load_choice_sets(self, errors: dict[str, str]) -> None:
        sets: dict[str, dict[str, ParamChoice]] = {}
        origin: dict[str, dict[str, str]] = {}
        dirs = [(self.directory / CHOICES_DIR, "repo")]
        if self.data_dir is not None:
            dirs.append((self.data_dir / CHOICES_DIR, "added"))
        for d, kind in dirs:
            if not d.is_dir():
                continue
            for path in sorted(d.glob("*.y*ml")):
                try:
                    choices = load_choice_set(path)
                except FlowError as e:
                    errors[f"{CHOICES_DIR}/{path.name}"] = "; ".join(e.problems)
                    continue
                target = sets.setdefault(path.stem, {})
                where = origin.setdefault(path.stem, {})
                for label, choice in choices.items():
                    if label not in target:          # the repo's entry wins
                        target[label] = choice
                        where[label] = kind
        self.choice_sets, self.choice_origin = sets, origin

    def _resolve_params(self, flow: Flow) -> list[str]:
        """Merge shared choices into *flow*'s params; returns problems."""
        if not any(p.choices_from for p in flow.params.values()):
            return []
        problems = []
        params = {}
        for name, p in flow.params.items():
            if p.choices_from is None:
                params[name] = p
                continue
            shared = self.choice_sets.get(p.choices_from)
            if shared is None:
                problems.append(f"params.{name}: no choice list {CHOICES_DIR}/{p.choices_from}.yaml")
                continue
            params[name] = p.model_copy(update={"choices": {**p.choices, **{
                k: v for k, v in shared.items() if k not in p.choices}}})
        if problems:
            return problems
        problems = _choices_problems(params) or _placeholder_problems(flow.steps, params)
        if not problems:
            flow.params = params
        return problems

    def add_choice(self, set_name: str, label: str, choice: dict[str, Any]) -> None:
        """Add a choice to a shared set (stored under DATA_DIR) and reload."""
        path = self._added_path(set_name)
        if path is None:
            raise ValueError("no data directory to store added choices in")
        ParamChoice.model_validate(choice)
        data: dict[str, Any] = {}
        if path.is_file():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        data[label] = choice
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("# Added from Telegram. Safe to edit by hand.\n"
                       + yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                       encoding="utf-8")
        tmp.replace(path)
        self.reload()

    def reload(self) -> "FlowStore":
        flows: dict[str, Flow] = {}
        errors: dict[str, str] = {}
        self._load_choice_sets(errors)
        if not self.directory.is_dir():
            errors[str(self.directory)] = "flows directory does not exist"
        else:
            files = sorted(
                p for p in self.directory.iterdir()
                if p.suffix in (".yaml", ".yml") and not p.name.startswith(("_", "."))
            )
            for path in files:
                try:
                    flow = load_flow_file(path)
                except FlowError as e:
                    errors[path.name] = "; ".join(e.problems)
                    log.warning("Invalid flow %s", e)
                    continue
                if flow.name in flows:
                    errors[path.name] = (
                        f"duplicate flow name {flow.name!r} (also in {flows[flow.name].source})"
                    )
                    continue
                flows[flow.name] = flow
            for name, flow in list(flows.items()):
                problems = self._resolve_params(flow)
                if problems:
                    errors[flow.source] = "; ".join(problems)
                    del flows[name]
            for name, flow in list(flows.items()):
                if flow.on_cancel is not None and flow.on_cancel not in flows:
                    # A flow that pays must not run without the cleanup it relies on.
                    errors[flow.source] = f"on_cancel: there is no flow named {flow.on_cancel!r}"
                    del flows[name]
        self.flows, self.errors = flows, errors
        log.info("Loaded %d flow(s), %d error(s)", len(flows), len(errors))
        return self

    def get(self, name: str) -> Flow | None:
        return self.flows.get(name)
