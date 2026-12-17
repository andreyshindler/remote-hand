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
