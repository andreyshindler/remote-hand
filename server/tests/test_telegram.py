"""Telegram command logic, with stub Update objects (no network)."""

from __future__ import annotations

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from remotehand.app import build_services
from remotehand.db import Run
from remotehand.telegram_bot import TelegramBot, describe_failure, format_run_result


class Msg:
    def __init__(self):
        self.texts: list[str] = []
        self.docs: list[tuple[str, bytes]] = []
        self.photos: list[bytes] = []

    async def reply_text(self, text, **kw):
        self.texts.append(text)

    async def reply_document(self, f, filename, caption=None, **kw):
        self.docs.append((filename, f.read()))

    async def reply_photo(self, photo, caption=None, **kw):
        self.photos.append(photo)


def update():
    m = Msg()
    return SimpleNamespace(effective_message=m, effective_user=SimpleNamespace(id=1)), m


def ctx(*args):
    return SimpleNamespace(args=list(args))


@pytest.fixture
def bot(settings):
    settings.telegram_bot_token = "123456:TEST-token"
    settings.telegram_allowed_users = {1}
    svc = build_services(settings)
    b = TelegramBot(svc)
    b.sent = []

    async def fake_broadcast(text, photo=None, markup=None):
        b.sent.append((text, photo, markup))
        return []

    b.broadcast = fake_broadcast
    return b


def run(coro):
    return asyncio.run(coro)


def test_flows_command_lists_flows_and_errors(bot, settings):
    (settings.flows_dir / "bad.yaml").write_text("name: bad\nsteps: [{nope: {}}]\n")
    bot.svc.flows.reload()
    u, m = update()
    run(bot.cmd_flows(u, ctx()))
    text = m.texts[0]
    assert "settings_display" in text and "coffee_morning" in text
    assert "asks for confirmation" in text
    assert "bad.yaml" in text and "unknown action" in text


def test_run_command_usage_and_rejection(bot):
    u, m = update()
    run(bot.cmd_run(u, ctx()))
    assert m.texts[0].startswith("Usage")
    u, m = update()
    run(bot.cmd_run(u, ctx("quick")))
    assert "not connected" in m.texts[0]
    u, m = update()
    run(bot.cmd_run(u, ctx("missing", "force")))
    assert "unknown flow" in m.texts[0]


def test_screen_offline(bot):
    u, m = update()
    run(bot.cmd_screen(u, ctx()))
    assert "not connected" in m.texts[0]


def test_pause_resume_status(bot):
    u, m = update()
    run(bot.cmd_pause(u, ctx()))
    assert bot.svc.scheduler.paused
    u, m = update()
    run(bot.cmd_status(u, ctx()))
    assert "tablet" in m.texts[0] and "PAUSED" in m.texts[0]
    u, m = update()
    run(bot.cmd_resume(u, ctx()))
    assert not bot.svc.scheduler.paused


def test_reload_command(bot, settings):
    (settings.flows_dir / "new_one.yaml").write_text("steps: [home]\n")
    u, m = update()
    run(bot.cmd_reload(u, ctx()))
    assert "new_one" in m.texts[0]


def test_run_report_texts(bot):
    flow = bot.svc.flows.get("coffee_morning")
    t0 = dt.datetime(2026, 12, 17, 5, 45, tzinfo=dt.timezone.utc)
    ok = Run(id="abc", flow="coffee_morning", device="tablet", source="schedule",
             status="success", created_at=t0, finished_at=t0 + dt.timedelta(seconds=42))
    assert format_run_result(ok, [], flow).startswith("✅ coffee_morning succeeded")
    assert "42s" in format_run_result(ok, [], flow)
    bad = Run(id="abc", flow="coffee_morning", device="tablet", status="failed",
              failed_index=6, error="element not found", created_at=t0)
    text = format_run_result(bad, [], flow)
    assert text.startswith("❌")
    assert "step 7 click(text='Pay'): element not found" in text
    assert describe_failure(Run(id="x", flow="f", device="d", error="offline"), None) == "offline"


def test_listeners_broadcast(bot):
    run_obj = Run(id="r1", flow="quick", device="tablet", source="schedule", status="running")
    run(bot.on_run_started(run_obj, bot.svc.flows.get("quick")))
    assert "Starting quick" in bot.sent[-1][0]
    run(bot.on_confirm_request(run_obj, "Pay?", b"jpeg"))
    text, photo, markup = bot.sent[-1]
    assert "Pay?" in text and photo == b"jpeg"
    datas = [b.callback_data for b in markup.inline_keyboard[0]]
    assert datas == ["cf:r1:1", "cf:r1:0"]
    # telegram-started runs don't get a duplicate "starting" message
    n = len(bot.sent)
    run(bot.on_run_started(Run(id="r2", flow="quick", device="tablet", source="telegram"), None))
    assert len(bot.sent) == n


# -- voice / text triggers -------------------------------------------------------


class Status:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, reply_markup=None, **kw):
        self.edits.append((text, reply_markup))


class VoiceMsg(Msg):
    def __init__(self, duration=3):
        super().__init__()
        self.markups = []
        self.status = Status()

        async def get_file():
            async def download_as_bytearray():
                return bytearray(b"OGG")
            return SimpleNamespace(download_as_bytearray=download_as_bytearray)

        self.voice = SimpleNamespace(duration=duration, get_file=get_file)
        self.audio = None
        self.text = None

    async def reply_text(self, text, reply_markup=None, **kw):
        self.texts.append(text)
        self.markups.append(reply_markup)
        return self.status


def _buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def test_voice_message_offers_matching_flow(bot, settings):
    (settings.flows_dir / "coffee_morning.yaml").write_text(
        "name: coffee_morning\nvoice: [קפה, ארומה]\nsteps:\n  - launch: x.y\n")
    # The real Aroma flow says "קפה" too; drop it so only one flow matches here.
    (settings.flows_dir / "aroma_cappuccino.yaml").unlink(missing_ok=True)
    bot.svc.flows.reload()
    heard = {}

    async def fake_transcribe(audio, prompt=None):
        heard.update(audio=audio, prompt=prompt)
        return "תזמין לי קפה בבקשה"

    bot.transcriber.transcribe = fake_transcribe
    bot.transcriber._model = object()          # pretend it's loaded
    msg = VoiceMsg()
    run(bot.on_voice(SimpleNamespace(effective_message=msg), ctx()))
    assert msg.texts == ["🎙 Listening…"]
    assert heard["audio"] == b"OGG" and "קפה" in heard["prompt"]
    text, markup = msg.status.edits[-1]
    assert 'תזמין לי קפה בבקשה' in text and "Run coffee_morning?" in text
    assert _buttons(markup) == [("▶️ coffee_morning", "vr:coffee_morning"), ("✖️ Cancel", "vr:")]


def test_long_voice_message_is_refused(bot):
    msg = VoiceMsg(duration=120)
    run(bot.on_voice(SimpleNamespace(effective_message=msg), ctx()))
    assert "under a minute" in msg.texts[0]


def test_text_without_match_lists_phrases(bot):
    msg = VoiceMsg()
    msg.text = "מה המצב"
    run(bot.on_text(SimpleNamespace(effective_message=msg), ctx()))
    assert "No flow matches" in msg.texts[0] and "settings_display" in msg.texts[0]
    assert msg.markups[0] is None


class Query:
    def __init__(self, data, text="Run coffee_morning?"):
        self.data = data
        self.message = SimpleNamespace(text=text)
        self.answers, self.edits = [], []

    async def answer(self, text=None, **kw):
        self.answers.append(text)

    async def edit_message_text(self, text, reply_markup=None, **kw):
        self.edits.append(text)


def test_voice_button_starts_run_or_reports_rejection(bot):
    started = {}

    async def fake_start(name, device=None, source="api", force=False, params=None):
        started.update(name=name, source=source)
        return SimpleNamespace(flow=name, device="tablet", id="abc123")

    bot.svc.runs.start = fake_start
    q = Query("vr:settings_display")
    run(bot.on_voice_choice(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=1)), ctx()))
    assert started == {"name": "settings_display", "source": "voice"}
    assert "Started settings_display" in q.edits[0]

    q = Query("vr:")
    run(bot.on_voice_choice(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=1)), ctx()))
    assert q.edits[0].endswith("✖️ Cancelled")

    async def reject(*a, **kw):
        from remotehand.runs import RunRejected
        raise RunRejected("ran 2 min ago")

    bot.svc.runs.start = reject
    q = Query("vr:coffee_morning")
    run(bot.on_voice_choice(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=1)), ctx()))
    assert "ran 2 min ago" in q.edits[0] and "force" in q.edits[0]

    q = Query("vr:coffee_morning")
    run(bot.on_voice_choice(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=99)), ctx()))
    assert q.edits == []


def test_voice_auto_flow_starts_without_a_button(bot):
    started = {}

    async def fake_start(name, device=None, source="api", force=False, params=None):
        started.update(name=name, source=source, force=force, params=params)
        return SimpleNamespace(flow=name, device="tablet", id="abc123", is_final=False)

    bot.svc.runs.start = fake_start
    msg = VoiceMsg()
    msg.text = "תזמין לי קפוצ'ינו"
    run(bot.on_text(SimpleNamespace(effective_message=msg), ctx()))
    assert started == {"name": "aroma_cappuccino", "source": "voice", "force": False,
                       "params": None}
    assert "Running aroma_cappuccino" in msg.texts[0] and "approve" in msg.texts[0]
    assert _buttons(msg.markups[0]) == [("⏹ Stop", "st:abc123")]


def test_voice_auto_flow_reports_rejection(bot):
    async def reject(*a, **kw):
        from remotehand.runs import RunRejected
        raise RunRejected("aroma_cappuccino already succeeded 3 min ago")

    bot.svc.runs.start = reject
    msg = VoiceMsg()
    msg.text = "קפוצינו"
    run(bot.on_text(SimpleNamespace(effective_message=msg), ctx()))
    assert "already succeeded" in msg.texts[0] and "force" in msg.texts[0]
    assert msg.markups[0] is None


def test_flows_without_voice_auto_still_ask(bot):
    msg = VoiceMsg()
    msg.text = "הגדרות"
    run(bot.on_text(SimpleNamespace(effective_message=msg), ctx()))
    assert msg.texts[0].startswith("Run settings_display?")


class StopQuery(Query):
    def __init__(self, data):
        super().__init__(data, text="▶️ Running aroma_cappuccino")
        self.markup_cleared = False

    async def edit_message_reply_markup(self, reply_markup=None, **kw):
        self.markup_cleared = True


def test_stop_button_aborts_the_run(bot):
    aborted = []

    async def fake_abort(device):
        aborted.append(device)
        return "abort sent for run abc123 (aroma_cappuccino)"

    bot.svc.runs.abort = fake_abort
    bot.svc.runs.active["tablet"] = SimpleNamespace(run_id="abc123", device="tablet")
    who = SimpleNamespace(id=1)
    q = StopQuery("st:abc123")
    run(bot.on_stop(SimpleNamespace(callback_query=q, effective_user=who), ctx()))
    assert aborted == ["tablet"] and "⏹ abort sent" in q.edits[0]

    bot.svc.runs.active.clear()
    q = StopQuery("st:abc123")
    run(bot.on_stop(SimpleNamespace(callback_query=q, effective_user=who), ctx()))
    assert q.answers == ["That run has already ended"] and q.markup_cleared

    q = StopQuery("st:abc123")
    run(bot.on_stop(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=99)), ctx()))
    assert q.edits == [] and aborted == ["tablet"]


def _capture_start(bot):
    started = {}

    async def fake_start(name, device=None, source="api", force=False, params=None):
        started.update(name=name, device=device, source=source, force=force, params=params)
        return SimpleNamespace(flow=name, device="tablet", id="abc123", is_final=False)

    bot.svc.runs.start = fake_start
    return started


def test_voice_picks_the_branch(bot):
    started = _capture_start(bot)
    msg = VoiceMsg()
    msg.text = "תזמין לי קפוצ'ינו בבית קמה"
    run(bot.on_text(SimpleNamespace(effective_message=msg), ctx()))
    assert started["params"] == {"branch": "צומת בית קמה"}
    assert "Running aroma_cappuccino · צומת בית קמה" in msg.texts[0]

    msg = VoiceMsg()
    msg.text = "קפוצ'ינו בתל אביב"            # unknown branch: the default, shown in the reply
    run(bot.on_text(SimpleNamespace(effective_message=msg), ctx()))
    assert started["params"] is None and "· קרית גת" in msg.texts[0]


def test_run_command_with_branch(bot):
    started = _capture_start(bot)
    up, m = update()
    run(bot.cmd_run(up, ctx("aroma_cappuccino", "בית", "קמה", "force")))
    assert started["params"] == {"branch": "צומת בית קמה"} and started["force"] is True
    assert "· צומת בית קמה" in m.texts[0]

    started.clear()
    up, m = update()
    run(bot.cmd_run(up, ctx("aroma_cappuccino", "tablet")))
    assert started["device"] == "tablet" and started["params"] is None

    started.clear()
    up, m = update()
    run(bot.cmd_run(up, ctx("aroma_cappuccino", "חיפה")))
    assert started == {} and "don't know 'חיפה'" in m.texts[0] and "צומת בית קמה" in m.texts[0]


def test_param_buttons_round_trip(bot):
    from remotehand.telegram_bot import decode_params, encode_params
    f = bot.svc.flows.get("aroma_cappuccino")
    code = encode_params(f, {"branch": "צומת בית קמה"})
    assert decode_params(f, code) == {"branch": "צומת בית קמה"}
    assert decode_params(f, encode_params(f, {})) == {}
    assert len(f"vr:{f.name}:{code}".encode()) <= 64
