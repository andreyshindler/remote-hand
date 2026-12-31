import datetime as dt
from zoneinfo import ZoneInfo

import pytest
import yaml

from remotehand.flows import (
    DEFAULT_CONFIRM_TIMEOUT_MS,
    DEFAULT_RETRIES,
    DEFAULT_TIMEOUT_MS,
    FlowError,
    FlowStore,
    parse_date_spec,
    parse_flow,
    parse_step,
)

SPEC_EXAMPLE = """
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
  - wait_for: { textContains: "Checkout" }
  - click: { textContains: "Checkout" }
  - confirm: { message: "Order usual coffee?", timeout_ms: 120000 }
  - click: { text: "Pay" }
  - wait_for: { textContains: "Order received", timeout_ms: 20000 }
  - screenshot: {}
"""


def load(text: str):
    return parse_flow(yaml.safe_load(text), source="test.yaml", default_name="test")


def errors_of(text: str) -> str:
    with pytest.raises(FlowError) as ei:
        load(text)
    return str(ei.value)


# -- happy paths ---------------------------------------------------------------


def test_spec_example_parses():
    f = load(SPEC_EXAMPLE)
    assert f.name == "coffee_morning"
    assert f.device == "tablet"
    assert len(f.steps) == 9
    assert f.has_confirm
    assert f.schedule.skip_days == ["fri", "sat"]
    assert [s.action for s in f.steps][:3] == ["launch", "wait_for", "click"]


def test_wire_format_defaults():
    f = load(SPEC_EXAMPLE)
    w = f.to_wire()
    assert w["name"] == "coffee_morning"
    first, wait, click = w["steps"][:3]
    assert first == {
        "action": "launch",
        "params": {"package": "com.example.coffee", "fresh": False},
        "timeout_ms": DEFAULT_TIMEOUT_MS,
        "retries": DEFAULT_RETRIES,
        "optional": False,
    }
    assert wait["timeout_ms"] == 15000
    assert wait["params"]["text"] == "Reorder"
    # camelCase selector keys survive the round trip
    assert w["steps"][3]["params"]["textContains"] == "Checkout"
    confirm = w["steps"][5]
    assert confirm["action"] == "confirm"
    assert confirm["timeout_ms"] == 120000
    assert confirm["retries"] == 0


def test_confirm_default_timeout():
    s = parse_step({"confirm": {"message": "ok?"}})
    assert s.params.timeout_ms == DEFAULT_CONFIRM_TIMEOUT_MS


def test_shorthands():
    assert parse_step("back").action == "back"
    assert parse_step({"home": None}).action == "home"
    assert parse_step({"launch": "com.android.settings"}).params.package == "com.android.settings"
    assert parse_step({"sleep": 1500}).params.ms == 1500
    assert parse_step({"confirm": "Pay?"}).params.message == "Pay?"


def test_per_step_options():
    s = parse_step({"click": {"text": "OK", "timeout_ms": 500, "retries": 3, "optional": True}})
    w = s.to_wire()
    assert (w["timeout_ms"], w["retries"], w["optional"]) == (500, 3, True)
    assert w["params"] == {"text": "OK", "index": 0}


def test_scroll_until_and_coords():
    s = parse_step({"scroll": {"direction": "down", "until": {"text": "Display"}}})
    assert s.to_wire()["params"]["until"] == {"text": "Display", "index": 0}
    t = parse_step({"tap": {"x": 0.5, "y": 0.9}})
    assert t.to_wire()["params"] == {"x": 0.5, "y": 0.9}
    sw = parse_step({"swipe": {"x1": 100, "y1": 800, "x2": 100, "y2": 200}})
    assert sw.to_wire()["params"]["duration_ms"] == 300


def test_set_text():
    s = parse_step({"set_text": {"resourceId": "com.app:id/search", "value": "latte"}})
    assert s.to_wire()["params"] == {"resourceId": "com.app:id/search", "index": 0, "value": "latte"}


def test_name_defaults_to_file_stem():
    f = parse_flow({"steps": ["home"]}, source="x.yaml", default_name="x")
    assert f.name == "x"


def test_describe():
    assert parse_step({"click": {"text": "Pay"}}).describe() == "click(text='Pay')"
    assert parse_step("back").describe() == "back"


# -- errors ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "step, fragment",
    [
        ({"klick": {"text": "x"}}, "unknown action 'klick'"),
        ({"click": {"text": "x"}, "back": {}}, "exactly one action key"),
        ({"click": {}}, "needs at least one of"),
        ({"click": {"txt": "x"}}, "txt: unknown field"),
        ({"click": "Pay"}, "parameters must be a mapping"),
        ({"launch": {"package": "not a package"}}, "not a valid Android package"),
        ({"wait_for": {"text": "x", "timeout_ms": -1}}, "timeout_ms"),
        ({"click": {"text": "x", "retries": 99}}, "retries"),
        ({"sleep": {}}, "ms: Field required"),
        ({"tap": {"x": 1.5, "y": 0.5}}, "fractions of the screen"),
        ({"scroll": {"direction": "sideways"}}, "direction"),
        ({"confirm": {}}, "message"),
        ({"set_text": {"text": "x"}}, "value"),
        (42, "must be a mapping"),
    ],
)
def test_bad_steps(step, fragment):
    with pytest.raises(ValueError) as ei:
        parse_step(step)
    assert fragment in str(ei.value)


def test_flow_error_reports_step_numbers():
    msg = errors_of(
        """
name: bad
steps:
  - launch: com.android.settings
  - klick: { text: OK }
  - click: {}
"""
    )
    assert "test.yaml" in msg
    assert "step 2: unknown action 'klick'" in msg
    assert "step 3: click: needs at least one of" in msg


def test_flow_requires_steps():
    assert "steps" in errors_of("name: empty\nsteps: []\n")
    assert "steps" in errors_of("name: nothing\n")


def test_flow_unknown_top_level_field():
    assert "stepz: unknown field" in errors_of("name: x\nstepz: []\nsteps: [home]\n")


def test_flow_bad_name():
    assert "name" in errors_of("name: 'has space'\nsteps: [home]\n")


def test_not_a_mapping():
    with pytest.raises(FlowError):
        parse_flow(["home"], source="list.yaml")


@pytest.mark.parametrize(
    "schedule, fragment",
    [
        ({"cron": "61 7 * * *"}, "invalid cron"),
        ({"cron": "45 7 * *"}, "invalid cron"),
        ({"cron": "45 7 * * *", "timezone": "Mars/Base"}, "unknown timezone"),
        ({"cron": "45 7 * * *", "skip_days": ["funday"]}, "unknown day"),
        ({"cron": "45 7 * * *", "skip_dates": ["2026-13-01"]}, "invalid date"),
        ({"cron": "45 7 * * *", "skip_dates": ["2026-08-10..2026-08-01"]}, "ends before"),
        ({"cron": "45 7 * * *", "every": "day"}, "unknown field"),
    ],
)
def test_bad_schedules(schedule, fragment):
    data = {"name": "s", "schedule": schedule, "steps": ["home"]}
    with pytest.raises(FlowError) as ei:
        parse_flow(data, source="s.yaml")
    assert fragment in str(ei.value)


# -- schedule skipping -------------------------------------------------------------

TZ = ZoneInfo("Asia/Jerusalem")


def sched(**kw):
    data = {"name": "s", "schedule": {"cron": "45 7 * * *", **kw}, "steps": ["home"]}
    return parse_flow(data, source="s.yaml").schedule


def test_skip_days_in_local_time():
    s = sched(skip_days=["Friday", "sat"])
    assert s.skip_days == ["fri", "sat"]
    fri = dt.datetime(2026, 12, 18, 7, 45, tzinfo=TZ)  # a Friday
    sun = dt.datetime(2026, 12, 20, 7, 45, tzinfo=TZ)
    assert "fri" in s.skip_reason(fri)
    assert s.skip_reason(sun) is None
    # 23:30 UTC on Thursday is already Friday in Jerusalem
    thu_utc = dt.datetime(2026, 12, 17, 23, 30, tzinfo=dt.timezone.utc)
    assert s.skip_reason(thu_utc) is not None


def test_skip_dates_and_ranges():
    s = sched(skip_dates=["2026-12-25", "2027-08-01..2027-08-14", dt.date(2027, 1, 1)])
    assert s.skip_reason(dt.datetime(2026, 12, 25, 7, 45, tzinfo=TZ))
    assert s.skip_reason(dt.datetime(2027, 8, 1, 7, 45, tzinfo=TZ))
    assert s.skip_reason(dt.datetime(2027, 8, 14, 7, 45, tzinfo=TZ))
    assert s.skip_reason(dt.datetime(2027, 8, 15, 7, 45, tzinfo=TZ)) is None
    assert s.skip_reason(dt.datetime(2027, 1, 1, 7, 45, tzinfo=TZ))


def test_date_spec():
    r = parse_date_spec("2026-08-01..2026-08-03")
    assert r.contains(dt.date(2026, 8, 2)) and not r.contains(dt.date(2026, 8, 4))


def test_trigger_uses_timezone():
    s = sched()
    nxt = s.trigger().get_next_fire_time(None, dt.datetime(2026, 12, 17, 0, 0, tzinfo=TZ))
    assert nxt == dt.datetime(2026, 12, 17, 7, 45, tzinfo=TZ)


# -- FlowStore ---------------------------------------------------------------------


def test_repo_flows_are_valid(repo_flows_dir):
    store = FlowStore(repo_flows_dir).reload()
    assert store.errors == {}
    assert {"settings_display", "coffee_morning"} <= set(store.flows)


def test_store_collects_errors(tmp_path):
    (tmp_path / "good.yaml").write_text("name: good\nsteps: [home]\n")
    (tmp_path / "dup.yml").write_text("name: good\nsteps: [back]\n")
    (tmp_path / "broken.yaml").write_text("name: broken\nsteps: [\n")
    (tmp_path / "invalid.yaml").write_text("name: invalid\nsteps: [{fly: {}}]\n")
    (tmp_path / "_ignored.yaml").write_text("garbage: [")
    (tmp_path / "notes.txt").write_text("not a flow")
    store = FlowStore(tmp_path).reload()
    assert set(store.flows) == {"good"}
    assert "duplicate flow name" in store.errors["good.yaml"] or "duplicate" in store.errors["dup.yml"]
    assert "YAML syntax error" in store.errors["broken.yaml"]
    assert "unknown action 'fly'" in store.errors["invalid.yaml"]
    assert "_ignored.yaml" not in store.errors


def test_store_missing_dir(tmp_path):
    store = FlowStore(tmp_path / "nope").reload()
    assert store.flows == {} and store.errors


# -- on_cancel ------------------------------------------------------------------------

PAYS = """
name: pays
on_cancel: undo
steps:
  - launch: com.example.coffee
  - confirm: Pay now?
  - click: { text: Pay }
"""


def test_on_cancel_parses():
    assert load(PAYS).on_cancel == "undo"
    assert load("steps: [home]").on_cancel is None


@pytest.mark.parametrize("text, fragment", [
    ("name: a\non_cancel: a\nsteps: [{confirm: \"ok\"}]", "different flow"),
    ("name: a\non_cancel: b\nsteps: [home]", "no confirm step"),
    ("name: a\non_cancel: 'b c'\nsteps: [{confirm: \"ok\"}]", "letters, digits"),
])
def test_bad_on_cancel(text, fragment):
    with pytest.raises(FlowError) as e:
        load(text)
    assert fragment in str(e.value)


def test_store_drops_flow_whose_on_cancel_is_missing(tmp_path):
    (tmp_path / "pays.yaml").write_text(PAYS)
    store = FlowStore(tmp_path).reload()
    assert "pays" not in store.flows
    assert "no flow named 'undo'" in store.errors["pays.yaml"]
    (tmp_path / "undo.yaml").write_text("name: undo\nsteps: [back]\n")
    store.reload()
    assert set(store.flows) == {"pays", "undo"} and store.errors == {}


def test_aroma_flow_cancels_in_the_app(repo_flows_dir):
    store = FlowStore(repo_flows_dir).reload()
    assert store.get("aroma_cappuccino").on_cancel == "aroma_cancel"


def test_voice_auto_needs_a_confirm_step():
    assert load(PAYS.replace("on_cancel: undo", "voice_auto: true")).voice_auto is True
    assert load("steps: [home]").voice_auto is False
    with pytest.raises(FlowError) as e:
        load("voice_auto: true\nsteps: [home]")
    assert "confirm step" in str(e.value)


def test_aroma_flow_starts_from_voice(repo_flows_dir):
    assert FlowStore(repo_flows_dir).reload().get("aroma_cappuccino").voice_auto is True


# -- params ------------------------------------------------------------------------

BRANCHY = """
name: branchy
params:
  branch:
    default: Home
    choices:
      Home: { search: "home", voice: [house] }
      Far Away: { search: "far", voice: [far away] }
steps:
  - set_text: { resourceId: svSearch, value: "{branch.search}" }
  - wait_for: { textContains: "{branch.search}" }
  - confirm: "Order from {branch}?"
"""


def test_params_fill_steps():
    f = load(BRANCHY)
    assert f.resolve_params() == {"branch": "Home"}
    wire = f.to_wire({"branch": "Far Away"})["steps"]
    assert wire[0]["params"]["value"] == "far"
    assert wire[1]["params"]["textContains"] == "far"
    assert wire[2]["params"]["message"] == "Order from Far Away?"
    assert f.to_wire()["steps"][2]["params"]["message"] == "Order from Home?"
    # the stored flow keeps its placeholders
    assert f.steps[0].params.value == "{branch.search}"


def test_resolve_params_rejects_unknown():
    f = load(BRANCHY)
    with pytest.raises(ValueError, match="not a known branch"):
        f.resolve_params({"branch": "Mars"})
    with pytest.raises(ValueError, match="no parameter"):
        f.resolve_params({"size": "big"})


@pytest.mark.parametrize("text, fragment", [
    (BRANCHY.replace("default: Home", "default: Nowhere"), "not one of the choices"),
    (BRANCHY.replace('"{branch.search}" }\n  - wait', '"{place}" }\n  - wait'), "unknown parameter {place}"),
    (BRANCHY.replace('{ search: "far", voice: [far away] }', '{ voice: [far away] }'),
     "{branch.search} is not set for Far Away"),
    (BRANCHY.replace('search: "home"', 'search: ""'), "non-empty text"),
])
def test_bad_params(text, fragment):
    with pytest.raises(FlowError) as e:
        load(text)
    assert fragment in str(e.value)


def test_aroma_branches(repo_flows_dir):
    f = FlowStore(repo_flows_dir).reload().get("aroma_cappuccino")
    branch = f.params["branch"]
    assert branch.default == "קרית גת" and "צומת בית קמה" in branch.choices
    steps = f.to_wire({"branch": "צומת בית קמה"})["steps"]
    texts = [str(s["params"]) for s in steps]
    assert not any("{branch" in t for t in texts)
    assert any("'value': 'בית קמה'" in t for t in texts)
    assert any("מארומה צומת בית קמה" in t for t in texts)
