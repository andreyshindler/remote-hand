"""Voice/text triggers: phrase matching, flow 'voice' field, bot buttons (no model, no network)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from remotehand.flows import FlowError, parse_flow
from remotehand.voice import Transcriber, VoiceDisabled, match_flows, normalize, prompt_for

STEPS = [{"launch": {"package": "x.y"}}]


def flow(name, voice=(), description=""):
    return parse_flow({"name": name, "description": description, "voice": list(voice), "steps": STEPS})


COFFEE = flow("coffee_morning", ["קפה", "ארומה", "הזמנה הרגילה", "coffee"])
SETTINGS = flow("settings_display", ["הגדרות", "settings"])
CONFIRM = flow("confirm_test", ["בדיקה", "בדיקת אישור"])
ALL = [COFFEE, SETTINGS, CONFIRM]


def names(text, flows=ALL):
    return [m.flow.name for m in match_flows(text, flows)]


def test_normalize_drops_niqqud_punctuation_and_finals():
    assert normalize("קָפֶה!") == "קפה"
    assert normalize("  Order   COFFEE, please. ") == "order coffee please"
    assert normalize("הזמנה_קודמת") == "הזמנה קודמת"
    assert normalize("שלום") == normalize("שלומ")


@pytest.mark.parametrize("text", [
    "תזמין לי קפה", "קפה בבקשה", "והקפה?", "בוקר טוב, תזמין מארומה",
    "את ההזמנה הרגילה", "order my coffee",
])
def test_matches_coffee(text):
    assert names(text) == ["coffee_morning"]


def test_whole_words_only():
    assert names("brunch tonight") == []          # 'run' is not a phrase anyway
    assert names("קפהלה") == []                     # phrase must end at a word boundary
    assert names("settingsx") == []


def test_flow_name_works_without_voice_phrases():
    plain = flow("open_gate")
    assert names("open gate now", [plain]) == ["open_gate"]
    assert names("open_gate", [plain]) == ["open_gate"]


def test_longest_phrase_wins_and_ties_are_ambiguous():
    assert names("בדיקת אישור") == ["confirm_test"]
    a = flow("a_flow", ["בוקר"])
    b = flow("b_flow", ["בוקר"])
    assert sorted(names("בוקר טוב", [a, b])) == ["a_flow", "b_flow"]
    c = flow("c_flow", ["קפה של בוקר"])
    assert names("קפה של בוקר", [a, c]) == ["c_flow"]


def test_no_match():
    assert names("מה מזג האוויר") == []
    assert names("") == []


def test_voice_field_validation():
    with pytest.raises(FlowError) as ei:
        parse_flow({"name": "x", "voice": ["ok", "  "], "steps": STEPS})
    assert "voice" in str(ei.value)
    assert flow("x", [" קפה "]).voice == ["קפה"]


def test_prompt_lists_phrases_once():
    p = prompt_for([COFFEE, flow("dup", ["קפה"])])
    assert p.count("קפה") == 1 and "ארומה" in p


def test_transcriber_disabled_and_fake_model(tmp_path):
    off = Transcriber("off", "he", tmp_path)
    assert not off.enabled
    with pytest.raises(VoiceDisabled):
        asyncio.run(off.transcribe(b"x"))

    t = Transcriber("some-model", "he", tmp_path)
    calls = {}

    class FakeModel:
        def transcribe(self, audio, **kw):
            calls.update(kw, audio=audio.read())
            return iter([SimpleNamespace(text=" תזמין "), SimpleNamespace(text="קפה ")]), None

    t._load = lambda: FakeModel()
    assert asyncio.run(t.transcribe(b"OGG", prompt="קפה")) == "תזמין קפה"
    assert calls["audio"] == b"OGG" and calls["language"] == "he" and calls["initial_prompt"] == "קפה"
    assert t.loaded


def test_pick_params_from_message(repo_flows_dir):
    from remotehand.flows import FlowStore
    from remotehand.voice import pick_params
    f = FlowStore(repo_flows_dir).reload().get("aroma_cappuccino")
    assert pick_params(f, "תזמין לי קפוצ׳ינו") == {}
    assert pick_params(f, "תזמין לי קפוצ׳ינו בבית קמה") == {"branch": "צומת בית קמה"}
    assert pick_params(f, "קפוצינו בשכונה ט׳ בבאר שבע") == {"branch": "שכונה ט' באר שבע"}
    assert pick_params(f, "קפוצ׳ינו בביג בבאר שבע") == {"branch": "ביג באר שבע"}
    assert pick_params(f, "קפוצ׳ינו בקריית גת") == {"branch": "קרית גת"}
    assert pick_params(f, "קפוצ׳ינו בתל אביב") == {}
