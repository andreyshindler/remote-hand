from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
sys.path.insert(0, str(ROOT))

from remotehand.config import Settings  # noqa: E402

API_TOKEN = "test-api-token-0123456789"
DEVICE_TOKEN = "test-device-token-0123456789"


@pytest.fixture
def repo_flows_dir() -> Path:
    return REPO / "flows"


@pytest.fixture
def flows_dir(tmp_path: Path, repo_flows_dir: Path) -> Path:
    d = tmp_path / "flows"
    shutil.copytree(repo_flows_dir, d)
    (d / "quick.yaml").write_text(
        """
name: quick
description: two steps, used by the tests
steps:
  - launch: com.android.settings
  - screenshot
"""
    )
    (d / "confirmed.yaml").write_text(
        """
name: confirmed
rate_limit_minutes: 0
steps:
  - launch: com.example.coffee
  - confirm: { message: "Pay now?" }
  - click: { text: "Pay" }
"""
    )
    (d / "undoable.yaml").write_text(
        """
name: undoable
rate_limit_minutes: 0
on_cancel: undo
steps:
  - launch: com.example.coffee
  - confirm: { message: "Pay now?" }
  - click: { text: "Pay" }
"""
    )
    (d / "undo.yaml").write_text(
        """
name: undo
rate_limit_minutes: 60
steps:
  - click: { text: "Cancel order" }
"""
    )
    return d


@pytest.fixture
def settings(tmp_path: Path, flows_dir: Path) -> Settings:
    return Settings(
        api_token=API_TOKEN,
        device_tokens={"tablet": DEVICE_TOKEN},
        flows_dir=flows_dir,
        data_dir=tmp_path / "data",
        rate_limit_minutes=10,
    )
