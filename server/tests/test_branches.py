"""Aroma branch list: reading the screen, the scan, and the shared choice list."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from types import SimpleNamespace

import pytest

from remotehand import branches as B
from remotehand.db import RunStatus
from remotehand.flows import FlowStore, ParamChoice

PKG = "il.co.inmanage.aroma"


def card(name, address="", distance="", closed=False):
    kids = [{"resourceId": f"{PKG}:id/tvName", "text": name}]
    if address:
        kids.append({"resourceId": f"{PKG}:id/tvAddress", "text": address})
    if distance:
        kids.append({"resourceId": f"{PKG}:id/tvDistance", "text": distance})
    if closed:
        kids.append({"resourceId": f"{PKG}:id/flStatusWrapper", "children": [
            {"resourceId": f"{PKG}:id/tvStatus", "text": "סגור"}]})
    return {"class": "android.widget.Button", "resourceId": f"{PKG}:id/clStore", "children": kids}


def screen(*cards):
    return {"windows": [
        {"package": "com.android.systemui", "root": {"children": [card("not a branch")]}},
        {"package": PKG, "active": True, "root": {"children": [
            {"resourceId": f"{PKG}:id/lvBranches", "children": list(cards)
             + [{"resourceId": f"{PKG}:id/clStore"}]}]}},   # a card cut off at the edge
    ]}


def test_parse_branch_list():
    got = B.parse_branch_list(screen(
        card("קרית גת", "כיכר פז 3 קניון לב העיר , קרית-גת", '1.35 ק"מ', closed=True),
        card("סטאר סנטר אשדוד", "סטאר סנטר וויצמן פינת בן-גוריון , אשדוד", '23.72 ק"מ'),
    ))
    assert got == [
        B.Branch("קרית גת", "כיכר פז 3 קניון לב העיר , קרית-גת", 1.35, True),
        B.Branch("סטאר סנטר אשדוד", "סטאר סנטר וויצמן פינת בן-גוריון , אשדוד", 23.72, False),
    ]
    assert got[1].city == "אשדוד" and got[1].distance_text() == '23.72 ק"מ'
    assert B.parse_branch_list(None) == []


CHOICES = {
    "קרית גת": ParamChoice(search="קרית גת", voice=["קרית גת"]),
    "גלובוס סנטר אשקלון": ParamChoice(search="גלובוס", voice=["גלובוס"]),
    "קניון גירון": ParamChoice(search="גירון", voice=["גירון"]),
}


def test_split_catalog():
    cat = B.Catalog(dt.datetime.now(dt.timezone.utc), [
        B.Branch("קרית גת", distance_km=1.4),
        B.Branch("גלובוס סנטר חוף אשקלון", distance_km=18.3),
        B.Branch("ביג גדרה", distance_km=19.7),
    ])
    matched, missing = B.split_catalog(cat, CHOICES)
    assert matched["קרית גת"].name == "קרית גת"
    assert matched["גלובוס סנטר אשקלון"].name == "גלובוס סנטר חוף אשקלון"
    assert matched["קניון גירון"] is None
    assert [b.name for b in missing] == ["ביג גדרה"]
    assert B.split_catalog(None, CHOICES) == ({k: None for k in CHOICES}, [])


def test_suggest_choice():
    names = ["סטאר סנטר אשדוד", "ביג גדרה", "ביג באר שבע", "צומת בית קמה"]
    assert B.suggest_choice(B.Branch("סטאר סנטר אשדוד", "וויצמן , אשדוד"), names) == {
        "search": "סטאר סנטר אשדוד", "voice": ["סטאר סנטר אשדוד", "סטאר סנטר"]}
    # "ביג" alone would also name ביג גדרה, "צומת" is too general: name only
    assert B.suggest_choice(B.Branch("ביג באר שבע", "דרך חברון , באר שבע"), names)["voice"] \
        == ["ביג באר שבע"]
    assert B.suggest_choice(B.Branch("צומת בית קמה", "תחנת פז , בית קמה"), names)["voice"] \
        == ["צומת בית קמה"]


def test_catalog_round_trip(tmp_path: Path):
    assert B.load_catalog(tmp_path) is None
    cat = B.Catalog(dt.datetime(2026, 12, 31, 9, 0, tzinfo=dt.timezone.utc),
                    [B.Branch("עד הלום", "צומת עד הלום", 19.18)])
    B.save_catalog(tmp_path, cat)
    again = B.load_catalog(tmp_path)
    assert again == cat and again.stamp == cat.stamp
    B.catalog_path(tmp_path).write_text("{bad", encoding="utf-8")
    assert B.load_catalog(tmp_path) is None


# -- shared choices -----------------------------------------------------------------

def test_shared_choices_and_added_ones(tmp_path: Path, repo_flows_dir: Path):
    import shutil
    flows = tmp_path / "flows"
    shutil.copytree(repo_flows_dir, flows)
    store = FlowStore(flows, tmp_path / "data").reload()
    assert store.errors == {}
    f = store.get("aroma_cappuccino")
    assert "צומת בית קמה" in f.params["branch"].choices
    assert store.choice_origin["aroma_branches"]["צומת בית קמה"] == "repo"

    store.add_choice("aroma_branches", "סטאר סנטר אשדוד",
                     {"search": "סטאר סנטר אשדוד", "voice": ["סטאר סנטר"]})
    f = store.get("aroma_cappuccino")
    assert "סטאר סנטר אשדוד" in f.params["branch"].choices
    assert store.choice_origin["aroma_branches"]["סטאר סנטר אשדוד"] == "added"
    assert (tmp_path / "data/choices/aroma_branches.yaml").is_file()
    steps = f.to_wire({"branch": "סטאר סנטר אשדוד"})["steps"]
    assert any(s["params"].get("value") == "סטאר סנטר אשדוד" for s in steps)
    # survives a reload (e.g. after a deploy replaced flows/)
    assert "סטאר סנטר אשדוד" in FlowStore(flows, tmp_path / "data").reload() \
        .get("aroma_cappuccino").params["branch"].choices


def test_missing_choice_set_is_reported(tmp_path: Path):
    (tmp_path / "f.yaml").write_text("""
name: f
params:
  branch: { default: A, choices_from: nowhere }
steps:
  - set_text: { resourceId: x, value: "{branch.search}" }
""", encoding="utf-8")
    store = FlowStore(tmp_path).reload()
    assert "f" not in store.flows and "choices/nowhere.yaml" in store.errors["f.yaml"]


def test_shared_choice_missing_a_field_is_reported(tmp_path: Path):
    (tmp_path / "choices").mkdir()
    (tmp_path / "choices/places.yaml").write_text("A: { search: a }\nB: { voice: [b] }\n",
                                                  encoding="utf-8")
    (tmp_path / "f.yaml").write_text("""
name: f
params:
  place: { default: A, choices_from: places }
steps:
  - set_text: { resourceId: x, value: "{place.search}" }
""", encoding="utf-8")
    store = FlowStore(tmp_path).reload()
    assert "{place.search} is not set for B" in store.errors["f.yaml"]


# -- the scan -----------------------------------------------------------------------

class FakeSvc:
    def __init__(self, tmp_path, pages, fail=None):
        self.pages = list(pages)
        self.started = []
        self.dumps = 0
        self.fail = fail
        svc = self

        async def start(name, device=None, source="api", force=False):
            svc.started.append((name, source, force))
            return SimpleNamespace(id=f"r{len(svc.started)}")

        async def wait(run_id, timeout=None):
            bad = svc.fail is not None and svc.started[-1][0] == svc.fail
            return SimpleNamespace(status=RunStatus.FAILED if bad else RunStatus.SUCCESS,
                                   device="tablet", failed_index=3 if bad else None,
                                   error="timed out" if bad else None)

        async def request(device, kind):
            page = svc.pages[min(svc.dumps, len(svc.pages) - 1)]
            svc.dumps += 1
            return screen(*page)

        self.runs = SimpleNamespace(start=start, wait=wait)
        self.hub = SimpleNamespace(request=request)
        self.settings = SimpleNamespace(data_dir=tmp_path)


def test_scan_reads_until_the_list_stops(tmp_path):
    svc = FakeSvc(tmp_path, [
        [card("קרית גת", distance='1.35 ק"מ'), card("ביג קסטינה", distance='12.1 ק"מ')],
        [card("ביג קסטינה", distance='12.1 ק"מ'), card("עד הלום", distance='19.18 ק"מ')],
        [card("עד הלום", distance='19.18 ק"מ')],          # end of the list
    ])
    cat = asyncio.run(B.scan_branches(svc))
    assert [b.name for b in cat.branches] == ["קרית גת", "ביג קסטינה", "עד הלום"]
    assert [s[0] for s in svc.started] == ["aroma_branches_open", "aroma_branches_scroll",
                                           "aroma_branches_scroll"]
    assert all(s[1] == "scan" and s[2] for s in svc.started)
    assert B.load_catalog(tmp_path).branches == cat.branches


def test_scan_stops_at_the_limit(tmp_path):
    pages = [[card(f"סניף {i}", distance=f'{i}.5 ק"מ'), card(f"סניף {i + 1}", distance=f'{i + 1}.5 ק"מ')]
             for i in range(0, 100, 2)]
    svc = FakeSvc(tmp_path, pages)
    cat = asyncio.run(B.scan_branches(svc, limit=5))
    assert [b.name for b in cat.branches] == [f"סניף {i}" for i in range(5)]
    assert svc.dumps == 3


def test_scan_reports_a_failed_helper(tmp_path):
    svc = FakeSvc(tmp_path, [[card("קרית גת")]], fail="aroma_branches_open")
    with pytest.raises(B.ScanError, match="aroma_branches_open failed \\(step 4\\): timed out"):
        asyncio.run(B.scan_branches(svc))
    svc = FakeSvc(tmp_path, [[]])
    with pytest.raises(B.ScanError, match="no branches were read"):
        asyncio.run(B.scan_branches(svc))


def test_run_manager_wait(tmp_path, repo_flows_dir):
    from remotehand import protocol as P
    from remotehand.db import Database
    from remotehand.runs import RunManager

    sent = []
    hub = SimpleNamespace(is_connected=lambda d: True,
                          send=lambda d, m: asyncio.sleep(0, sent.append(m)))
    runs = RunManager(Database(":memory:"), hub, FlowStore(repo_flows_dir).reload(),
                      tmp_path / "shots")

    async def go():
        run = await runs.start("aroma_branches_scroll", source="scan", force=True)
        waiter = asyncio.create_task(runs.wait(run.id, 5))
        await asyncio.sleep(0)
        await runs.on_flow_result("tablet", P.FlowResult(run_id=run.id, ok=True))
        done = await waiter
        assert done.status == RunStatus.SUCCESS
        assert (await runs.wait(run.id, 1)).status == RunStatus.SUCCESS  # already final
        other = await runs.start("aroma_branches_scroll", source="scan", force=True)
        with pytest.raises(asyncio.TimeoutError):
            await runs.wait(other.id, 0.05)
        assert runs._waiters.get(other.id) == []
        await runs.shutdown()

    asyncio.run(go())
    assert isinstance(sent[0], P.RunFlow)
