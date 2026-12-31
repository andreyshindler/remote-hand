"""Aroma branches: read the app's branch list from the tablet, and compare it with
the branches the order flows can use (the shared choice set ``aroma_branches``).

A scan runs the helper flow ``aroma_branches_open`` (opens the branch list), then
reads the screen with ``dump_ui`` and runs ``aroma_branches_scroll`` until it has
read ``limit`` branches or the list stops moving. The result is kept in
``DATA_DIR/aroma_branches_catalog.json``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from .db import RunStatus
from .devices import DeviceError, DeviceOffline
from .flows import ParamChoice
from .runs import SCAN_SOURCE, RunRejected
from .uitree import iter_nodes
from .voice import normalize

if TYPE_CHECKING:
    from .app import Services

log = logging.getLogger(__name__)

CHOICE_SET = "aroma_branches"
OPEN_FLOW = "aroma_branches_open"
SCROLL_FLOW = "aroma_branches_scroll"
PACKAGE = "il.co.inmanage.aroma"
SCAN_LIMIT = 40
MAX_SCROLLS = 20
RUN_TIMEOUT_S = 240


class ScanError(Exception):
    """The scan could not finish. ``str()`` is shown to the user."""


@dataclass
class Branch:
    name: str
    address: str = ""
    distance_km: float | None = None
    closed: bool = False

    @property
    def city(self) -> str:
        """The town at the end of the address ("..., קרית-גת" -> "קרית-גת")."""
        return self.address.rsplit(",", 1)[-1].strip() if "," in self.address else ""

    def distance_text(self) -> str:
        return f"{self.distance_km:g} ק\"מ" if self.distance_km is not None else ""


@dataclass
class Catalog:
    scanned_at: dt.datetime
    branches: list[Branch]

    @property
    def stamp(self) -> str:
        """Short id of this scan, so a button from an older list is not misread."""
        return str(int(self.scanned_at.timestamp()) % 100000)


# -- reading the screen -------------------------------------------------------------

_DISTANCE = re.compile(r"(\d+(?:\.\d+)?)")


def _short_id(node: dict[str, Any]) -> str:
    return (node.get("resourceId") or "").rsplit("/", 1)[-1]


def parse_branch_list(tree: Any) -> list[Branch]:
    """The branch cards visible in a ``dump_ui`` tree of Aroma's branch list."""
    if not isinstance(tree, dict):
        return []
    out: list[Branch] = []
    for win in tree.get("windows") or []:
        if win.get("package") != PACKAGE or not isinstance(win.get("root"), dict):
            continue
        for _, node in iter_nodes(win["root"]):
            if _short_id(node) != "clStore":
                continue
            fields: dict[str, str] = {}
            for _, child in iter_nodes(node):
                sid = _short_id(child)
                if sid in ("tvName", "tvAddress", "tvDistance", "tvStatus") and child.get("text"):
                    fields.setdefault(sid, child["text"].strip())
            if not fields.get("tvName"):
                continue  # card cut off at the edge of the list
            m = _DISTANCE.search(fields.get("tvDistance", ""))
            out.append(Branch(
                name=fields["tvName"],
                address=fields.get("tvAddress", ""),
                distance_km=float(m.group(1)) if m else None,
                closed=fields.get("tvStatus") == "סגור",
            ))
    return out


# -- catalog file --------------------------------------------------------------------

def catalog_path(data_dir: Path) -> Path:
    return data_dir / f"{CHOICE_SET}_catalog.json"


def load_catalog(data_dir: Path) -> Catalog | None:
    path = catalog_path(data_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return Catalog(dt.datetime.fromisoformat(data["scanned_at"]),
                       [Branch(**b) for b in data["branches"]])
    except (ValueError, KeyError, TypeError) as e:
        log.warning("Ignoring unreadable %s: %s", path, e)
        return None


def save_catalog(data_dir: Path, catalog: Catalog) -> None:
    path = catalog_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"scanned_at": catalog.scanned_at.isoformat(),
                               "branches": [asdict(b) for b in catalog.branches]},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


# -- the scan ------------------------------------------------------------------------

async def _run_helper(svc: "Services", flow: str, device: str | None) -> str:
    try:
        run = await svc.runs.start(flow, device=device, source=SCAN_SOURCE, force=True)
    except RunRejected as e:
        raise ScanError(f"{flow}: {e}") from None
    try:
        run = await svc.runs.wait(run.id, RUN_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise ScanError(f"{flow} did not finish in {RUN_TIMEOUT_S} s") from None
    if run.status != RunStatus.SUCCESS:
        step = f" (step {run.failed_index + 1})" if run.failed_index is not None else ""
        raise ScanError(f"{flow} failed{step}: {run.error}")
    return run.device


async def scan_branches(
    svc: "Services",
    device: str | None = None,
    limit: int = SCAN_LIMIT,
    progress: Callable[[int], Awaitable[None]] | None = None,
) -> Catalog:
    """Read up to *limit* branches, nearest first, from the app on the tablet."""
    device = await _run_helper(svc, OPEN_FLOW, device)
    found: dict[str, Branch] = {}
    for i in range(MAX_SCROLLS + 1):
        try:
            tree = await svc.hub.request(device, "dump_ui")
        except (DeviceOffline, DeviceError) as e:
            raise ScanError(str(e)) from None
        before = len(found)
        for b in parse_branch_list(tree):
            found.setdefault(b.name, b)
        if i == 0 and not found:
            raise ScanError("the branch list is open but no branches were read")
        if progress is not None:
            await progress(len(found))
        if len(found) >= limit + 1 or (i > 0 and len(found) == before):
            break  # enough (the first card is the home branch), or the end of the list
        if i < MAX_SCROLLS:
            await _run_helper(svc, SCROLL_FLOW, device)
    branches = sorted(found.values(),
                      key=lambda b: b.distance_km if b.distance_km is not None else 1e9)
    catalog = Catalog(dt.datetime.now(dt.timezone.utc), branches[:limit])
    save_catalog(svc.settings.data_dir, catalog)
    return catalog


# -- comparing with the configured branches -----------------------------------------

def configured_label(branch_name: str, choices: dict[str, ParamChoice]) -> str | None:
    """The configured choice that orders from *branch_name*: its label is the app
    name, or its ``search`` text appears in the app name."""
    name = normalize(branch_name)
    for label, choice in choices.items():
        search = normalize(choice.field("search") or "")
        if normalize(label) == name or (search and search in name):
            return label
    return None


def split_catalog(catalog: Catalog | None, choices: dict[str, ParamChoice]
                  ) -> tuple[dict[str, Branch | None], list[Branch]]:
    """(configured label -> the branch it matched in the scan, or None;
    scanned branches that no configured choice orders from)."""
    matched: dict[str, Branch | None] = {label: None for label in choices}
    missing: list[Branch] = []
    for b in catalog.branches if catalog else []:
        label = configured_label(b.name, choices)
        if label is None:
            missing.append(b)
        elif matched[label] is None:
            matched[label] = b
    return matched, missing


# Words too general to pick a branch on their own
_GENERIC = {normalize(w) for w in ["צומת", "ביג", "קניון", "סנטר", "פאואר סנטר", "תחנה",
                                   "תחנה מרכזית", "מרכז", "קריון", "עזריאלי", "גרנד"]}


def suggest_choice(branch: Branch, other_names: list[str]) -> dict[str, Any]:
    """The choice to store for a branch added from Telegram: the app name is the
    search text; the voice words are the name, plus the name without its town
    ("סטאר סנטר אשדוד" -> "סטאר סנטר") when no other branch uses those words."""
    voice = [branch.name]
    city = normalize(branch.city)
    name = normalize(branch.name)
    if city and name.endswith(" " + city):
        short = name[: -len(city) - 1].strip()
        others = [normalize(n) for n in other_names if normalize(n) != name]
        if len(short) >= 3 and short not in _GENERIC and not any(short in o for o in others):
            voice.append(short)
    return {"search": branch.name, "voice": voice}
