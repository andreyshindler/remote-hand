"""Telegram bot: commands, run reports and Approve/Cancel buttons for ``confirm`` steps."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import io
import json
import logging
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters,
)

from . import branches as B
from .db import Run, StepRecord
from .devices import DeviceError, DeviceOffline
from .flows import Flow
from .runs import ON_CANCEL_SOURCE, SCAN_SOURCE, RunRejected, as_utc
from .uitree import count_nodes, render_outline
from .voice import (
    Transcriber, VoiceDisabled, choice_phrases, flow_phrases, match_flows, normalize, pick_params,
    prompt_for,
)

if TYPE_CHECKING:
    from .app import Services

log = logging.getLogger(__name__)

CAPTION_LIMIT = 1024
MESSAGE_LIMIT = 4096

COMMANDS = [
    ("flows", "List flows"),
    ("run", "Run a flow: /run <flow> [force]"),
    ("screen", "Screenshot of the device now"),
    ("dump", "UI tree of the current screen (file)"),
    ("abort", "Abort the running flow"),
    ("status", "Devices, active run, schedules, recent runs"),
    ("pause", "Pause all schedules"),
    ("resume", "Resume all schedules"),
    ("reload", "Reload flows from disk"),
    ("branches", "Aroma branches: which can be ordered, add more"),
    ("help", "Show help"),
]

HELP = """RemoteHand bot

/flows – list flows
/run <flow> [force] [device] – run a flow now (force skips the rate limit)
/screen [device] – screenshot now
/dump [device] – UI tree as a file, for writing flows
/abort [device] – abort the running flow
/status – devices, running flow, schedules, recent runs
/pause, /resume – pause or resume all schedules
/reload – reload flow files after editing them
/branches – Aroma branches: which can be ordered, add more (or say "איזה סניפים")

🎙 Send a voice message (or plain text) such as "תזמין לי קפה": the bot picks the
flow whose `voice:` phrase it hears and asks before running it."""

# Telegram allows 64 bytes of callback data; flow names are short identifiers.
VOICE_CB = "vr"
STOP_CB = "st"   # st:<run_id> – stop a run that a voice/text message started on its own


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fmt_age(t: dt.datetime | None) -> str:
    if t is None:
        return "never"
    secs = int((dt.datetime.now(dt.timezone.utc) - as_utc(t)).total_seconds())
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def describe_failure(run: Run, flow: Flow | None) -> str:
    if run.failed_index is None:
        return run.error or "unknown error"
    step = ""
    if flow and 0 <= run.failed_index < len(flow.steps):
        step = " " + flow.steps[run.failed_index].describe()
    return f"step {run.failed_index + 1}{step}: {run.error or 'failed'}"


def format_run_result(run: Run, steps: list[StepRecord], flow: Flow | None) -> str:
    dur = ""
    if run.finished_at:
        secs = (as_utc(run.finished_at) - as_utc(run.created_at)).total_seconds()
        dur = f", {secs:.0f}s"
    head = f"run {run.id} on {run.device}, via {run.source}{dur}"
    if run.status == "success":
        return f"✅ {run.flow} succeeded\n{head}"
    if run.status == "aborted":
        return f"⏹ {run.flow} aborted\n{head}\n{describe_failure(run, flow)}"
    return f"❌ {run.flow} failed\n{head}\n{describe_failure(run, flow)}"


ADD_BRANCH_CB = "ba"
SCAN_BRANCHES_CB = "bs"
# Words that ask for the branch list / a fresh scan (checked as whole phrases)
BRANCHES_PHRASES = ["איזה סניפים", "אילו סניפים", "איזה סניף", "רשימת סניפים", "רשימת הסניפים"]
SCAN_PHRASES = ["רענן סניפים", "רענון סניפים", "סרוק סניפים", "סריקת סניפים"]


def _says(text: str, phrases: list[str]) -> bool:
    norm = f" {normalize(text)} "
    return any(f" {normalize(p)} " in norm for p in phrases)


def param_note(flow: Flow, picked: dict[str, str]) -> str:
    """' · צומת בית קמה' for the parameters of a run (picked or default), or ''."""
    if not flow.params:
        return ""
    return "".join(f" · {v}" for v in flow.resolve_params(picked).values())


def encode_params(flow: Flow, picked: dict[str, str]) -> str:
    """Choice indexes in parameter order, e.g. '3.0' (fits Telegram's 64-byte callback data)."""
    out = []
    for pname, param in flow.params.items():
        labels = list(param.choices)
        out.append(str(labels.index(picked[pname])) if pname in picked else "")
    return ".".join(out)


def decode_params(flow: Flow, code: str) -> dict[str, str]:
    picked: dict[str, str] = {}
    parts = code.split(".") if code else []
    for (pname, param), part in zip(flow.params.items(), parts):
        labels = list(param.choices)
        if part.isdigit() and int(part) < len(labels):
            picked[pname] = labels[int(part)]
    return picked


class TelegramBot:
    def __init__(self, svc: "Services"):
        self.svc = svc
        s = svc.settings
        self.allowed = set(s.telegram_allowed_users)
        self.tz = ZoneInfo(s.timezone)
        self.app = Application.builder().token(s.telegram_bot_token).build()
        # run_id -> [(chat_id, message_id, has_photo)]
        self.confirm_messages: dict[str, list[tuple[int, int, bool]]] = {}
        # run_id -> (chat_id, message_id) of the message carrying its Stop button
        self.stop_messages: dict[str, tuple[int, int]] = {}
        self._scan_lock = asyncio.Lock()

        only_allowed = filters.User(user_id=list(self.allowed))
        handlers = {
            "start": self.cmd_help, "help": self.cmd_help, "flows": self.cmd_flows,
            "run": self.cmd_run, "screen": self.cmd_screen, "dump": self.cmd_dump,
            "abort": self.cmd_abort, "pause": self.cmd_pause, "resume": self.cmd_resume,
            "status": self.cmd_status, "reload": self.cmd_reload,
            "branches": self.cmd_branches,
        }
        for name, fn in handlers.items():
            self.app.add_handler(CommandHandler(name, fn, filters=only_allowed))
        self.app.add_handler(CallbackQueryHandler(self.on_callback, pattern=r"^cf:"))
        self.app.add_handler(CallbackQueryHandler(self.on_voice_choice, pattern=rf"^{VOICE_CB}:"))
        self.app.add_handler(CallbackQueryHandler(self.on_stop, pattern=rf"^{STOP_CB}:"))
        self.app.add_handler(CallbackQueryHandler(self.on_add_branch, pattern=rf"^{ADD_BRANCH_CB}:"))
        self.app.add_handler(CallbackQueryHandler(self.on_scan_branches,
                                                  pattern=rf"^{SCAN_BRANCHES_CB}$"))
        self.app.add_handler(MessageHandler((filters.VOICE | filters.AUDIO) & only_allowed, self.on_voice))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & only_allowed, self.on_text))
        self.transcriber = Transcriber(s.voice_model, s.voice_language, s.data_dir, s.voice_threads)
        self.app.add_error_handler(self.on_error)

        svc.runs.listeners.started.append(self.on_run_started)
        svc.runs.listeners.finished.append(self.on_run_finished)
        svc.runs.listeners.confirm.append(self.on_confirm_request)
        svc.runs.listeners.confirm_resolved.append(self.on_confirm_resolved)
        svc.runs.listeners.followup_failed.append(self.on_followup_failed)
        svc.scheduler.notify.append(self.broadcast)

    # -- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        await self.app.initialize()
        try:
            await self.app.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])
        except TelegramError as e:
            log.warning("Could not set bot commands: %s", e)
        await self.app.start()
        await self.app.updater.start_polling(drop_pending_updates=True)
        log.info("Telegram bot started (allowed users: %s)", sorted(self.allowed))

    async def stop(self) -> None:
        try:
            if self.app.updater and self.app.updater.running:
                await self.app.updater.stop()
            if self.app.running:
                await self.app.stop()
            await self.app.shutdown()
        except Exception:  # noqa: BLE001
            log.exception("Error while stopping the Telegram bot")

    # -- helpers ---------------------------------------------------------------

    async def broadcast(self, text: str, photo: bytes | None = None, markup=None) -> list:
        sent = []
        for chat_id in self.allowed:
            try:
                if photo:
                    m = await self.app.bot.send_photo(
                        chat_id, photo=photo, caption=_clip(text, CAPTION_LIMIT),
                        reply_markup=markup,
                    )
                else:
                    m = await self.app.bot.send_message(
                        chat_id, _clip(text, MESSAGE_LIMIT), reply_markup=markup
                    )
                sent.append(m)
            except TelegramError as e:
                log.warning("Telegram send to %s failed: %s "
                            "(has this user sent /start to the bot?)", chat_id, e)
        return sent

    def _device_arg(self, args: list[str]) -> str:
        return args[0] if args else self.svc.settings.default_device

    def _local(self, t: dt.datetime | None) -> str:
        if t is None:
            return "—"
        return as_utc(t).astimezone(self.tz).strftime("%a %d %b %H:%M")

    # -- commands --------------------------------------------------------------

    async def cmd_help(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(HELP)

    async def cmd_flows(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        store = self.svc.flows
        lines = []
        for name in sorted(store.flows):
            f = store.flows[name]
            line = f"• {name}"
            if f.description:
                line += f" – {f.description}"
            if f.schedule:
                if f.schedule.enabled:
                    nxt = self.svc.scheduler.next_run(f)
                    line += f"\n   ⏰ {f.schedule.cron} ({f.schedule.timezone}), next: {self._local(nxt)}"
                else:
                    line += "\n   ⏰ schedule disabled"
            if f.has_confirm:
                line += "\n   🟡 asks for confirmation"
            if f.on_cancel:
                line += f"\n   ↩️ on cancel runs {f.on_cancel}"
            if f.voice_auto:
                line += "\n   🎙 starts straight from a voice/text message"
            for pname, param in f.params.items():
                others = [c for c in param.choices if c != param.default]
                line += (f"\n   📍 {pname}: {param.default} (default)"
                         + (f" + {len(others)} more" if others else ""))
            lines.append(line)
        if not lines:
            lines.append(f"No flows in {store.directory}.")
        for src, err in store.errors.items():
            lines.append(f"⚠️ {src}: {err}")
        if self.svc.scheduler.paused:
            lines.append("\n⏸ Schedules are paused (/resume).")
        await update.effective_message.reply_text(_clip("\n".join(lines), MESSAGE_LIMIT))

    async def cmd_run(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        args = list(ctx.args or [])
        if not args:
            names = ", ".join(sorted(self.svc.flows.flows)) or "none"
            await update.effective_message.reply_text(f"Usage: /run <flow> [force]\nFlows: {names}")
            return
        name = args.pop(0)
        force = False
        device = None
        words = []
        for a in args:
            if a.lower() in ("force", "-f", "--force"):
                force = True
            elif a in self.svc.settings.device_tokens:
                device = a
            else:
                words.append(a)
        flow = self.svc.flows.get(name)
        params: dict[str, str] = {}
        if words:
            text = " ".join(words)
            if flow is not None and flow.params:
                params = pick_params(flow, text)
            if not params:
                hint = ""
                if flow is not None and flow.params:
                    hint = "\nKnown: " + "; ".join(
                        f"{p}: " + ", ".join(param.choices) for p, param in flow.params.items())
                await update.effective_message.reply_text(
                    _clip(f"🚫 I don't know {text!r} for {name}.{hint}", MESSAGE_LIMIT))
                return
        try:
            run = await self.svc.runs.start(name, device=device, source="telegram", force=force,
                                            params=params or None)
        except RunRejected as e:
            await update.effective_message.reply_text(f"🚫 {e}")
            return
        note = param_note(flow, params) if flow else ""
        await update.effective_message.reply_text(
            f"▶️ Started {run.flow}{note} on {run.device} (run {run.id})"
        )

    async def cmd_screen(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        device = self._device_arg(ctx.args or [])
        try:
            b64 = await self.svc.hub.request(device, "screenshot")
        except (DeviceOffline, DeviceError) as e:
            await update.effective_message.reply_text(f"🚫 {e}")
            return
        await update.effective_message.reply_photo(
            base64.b64decode(b64), caption=f"{device} · {self._local(dt.datetime.now(dt.timezone.utc))}"
        )

    async def cmd_dump(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        device = self._device_arg(ctx.args or [])
        try:
            tree = await self.svc.hub.request(device, "dump_ui")
        except (DeviceOffline, DeviceError) as e:
            await update.effective_message.reply_text(f"🚫 {e}")
            return
        stamp = dt.datetime.now(self.tz).strftime("%Y%m%d-%H%M%S")
        outline = render_outline(tree)
        pkg = ""
        if isinstance(tree, dict):
            wins = tree.get("windows") or []
            active = next((w for w in wins if w.get("active")), wins[0] if wins else {})
            pkg = active.get("package") or ""
        msg = update.effective_message
        await msg.reply_document(
            io.BytesIO(outline.encode()), filename=f"ui-{stamp}.txt",
            caption=f"{device} · {pkg} · {count_nodes(tree)} nodes (readable outline)",
        )
        await msg.reply_document(
            io.BytesIO(json.dumps(tree, ensure_ascii=False, indent=1).encode()),
            filename=f"ui-{stamp}.json", caption="full tree (JSON)",
        )

    async def cmd_abort(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        device = self._device_arg(ctx.args or [])
        try:
            result = await self.svc.runs.abort(device)
        except RunRejected as e:
            result = f"🚫 {e}"
        await update.effective_message.reply_text(result)

    async def cmd_pause(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        self.svc.scheduler.pause()
        await update.effective_message.reply_text("⏸ All schedules paused. /resume to turn them back on.")

    async def cmd_resume(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        self.svc.scheduler.resume()
        await update.effective_message.reply_text("▶️ Schedules resumed.")

    async def cmd_reload(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        store = self.svc.flows.reload()
        self.svc.scheduler.sync()
        text = f"🔄 Loaded {len(store.flows)} flow(s): {', '.join(sorted(store.flows)) or '—'}"
        for src, err in store.errors.items():
            text += f"\n⚠️ {src}: {err}"
        await update.effective_message.reply_text(_clip(text, MESSAGE_LIMIT))

    async def cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        svc = self.svc
        lines = ["📟 Devices"]
        for d in svc.hub.list():
            if d.connected:
                extra = []
                if d.app_version:
                    extra.append(f"app {d.app_version}")
                st = d.status
                if "battery" in st:
                    extra.append(f"🔋{st['battery']}%" + ("⚡" if st.get("charging") else ""))
                if st.get("accessibility") is False:
                    extra.append("⚠️ accessibility OFF")
                lines.append(f"🟢 {d.name} – online, seen {_fmt_age(d.last_seen)}"
                             + (f" ({', '.join(extra)})" if extra else ""))
            else:
                lines.append(f"🔴 {d.name} – offline, last seen {_fmt_age(d.last_seen)}")
            active = svc.runs.active_for(d.name)
            if active:
                state = "waiting for confirmation" if (
                    active.confirm and not active.confirm.decided) else "running"
                lines.append(f"   ▶️ {active.flow.name} (run {active.run_id}) – {state}")

        lines.append("")
        lines.append("⏸ Schedules PAUSED" if svc.scheduler.paused else "⏰ Schedules active")
        for f in svc.flows.flows.values():
            if f.schedule and f.schedule.enabled:
                lines.append(f"   {f.name}: next {self._local(svc.scheduler.next_run(f))}")

        recent = svc.db.recent_runs(limit=5)
        if recent:
            lines.append("")
            lines.append("🕘 Recent runs")
            icons = {"success": "✅", "failed": "❌", "aborted": "⏹",
                     "running": "▶️", "awaiting_confirm": "🟡"}
            for r in recent:
                lines.append(f"{icons.get(r.status, '•')} {r.flow} · {self._local(r.created_at)}"
                             f" · {r.source} · {r.id}")
        await update.effective_message.reply_text(_clip("\n".join(lines), MESSAGE_LIMIT))

    # -- voice and text triggers ----------------------------------------------------

    async def on_voice(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        media = msg.voice or msg.audio
        if not self.transcriber.enabled:
            await msg.reply_text("🎙 Voice messages are turned off (VOICE_MODEL=off in .env).")
            return
        if media.duration and media.duration > 60:
            await msg.reply_text("🎙 Please keep voice messages under a minute.")
            return
        note = "🎙 Listening…"
        if not self.transcriber.loaded:
            note += ("\n(first voice message since the server started: loading the speech model, "
                     "which can take a minute, or several minutes the very first time while it downloads)")
        status = await msg.reply_text(note)
        file = await media.get_file()
        audio = bytes(await file.download_as_bytearray())
        try:
            text = await self.transcriber.transcribe(audio, prompt_for(self.svc.flows.flows.values()))
        except VoiceDisabled as e:
            await status.edit_text(f"🎙 {e}")
            return
        except Exception as e:  # noqa: BLE001 - model download/decode problems go back to the user
            log.exception("Transcription failed")
            await status.edit_text(f"⚠️ Could not transcribe the message: {e}")
            return
        if not text:
            await status.edit_text("🎙 I couldn't hear any words in that message.")
            return
        await self.offer_flows(msg, text, heard=True, edit=status)

    async def on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        await self.offer_flows(msg, msg.text or "", heard=False)

    async def offer_flows(self, msg, text: str, heard: bool, edit=None) -> None:
        """Reply with the flow(s) matching *text* as Run buttons.

        A single match on a ``voice_auto`` flow starts at once (such a flow always
        has a confirm step, so nothing is bought without Approve); everything else
        waits for a tap.
        """
        quote = f"🎙 \"{text}\"\n" if heard else ""
        if _says(text, SCAN_PHRASES):
            await self.scan_branches(msg, quote, edit)
            return
        if _says(text, BRANCHES_PHRASES):
            await self.show_branches(msg, quote, edit)
            return
        flows = self.svc.flows.flows
        matches = match_flows(text, flows.values())
        if len(matches) == 1 and matches[0].flow.voice_auto:
            f = matches[0].flow
            await self._auto_start(msg, f, quote, edit, pick_params(f, text))
            return
        if not matches:
            known = []
            for name in sorted(flows):
                phrases = ", ".join(flow_phrases(flows[name])[:4])
                known.append(f"• {name}: {phrases}")
            reply = (quote + "🤔 No flow matches that. Say or type one of these phrases:\n"
                     + ("\n".join(known) or "(no flows loaded)"))
            markup = None
        else:
            if len(matches) == 1:
                f = matches[0].flow
                reply = (quote + f"Run {f.name}{param_note(f, pick_params(f, text))}?"
                         + (f"\n{f.description}" if f.description else ""))
            else:
                reply = quote + "Which flow?"
            buttons = []
            for m in matches:
                data = f"{VOICE_CB}:{m.flow.name}"
                if m.flow.params:
                    data += ":" + encode_params(m.flow, pick_params(m.flow, text))
                buttons.append(InlineKeyboardButton(f"▶️ {m.flow.name}", callback_data=data))
            markup = InlineKeyboardMarkup([buttons, [
                InlineKeyboardButton("✖️ Cancel", callback_data=f"{VOICE_CB}:")]])
        reply = _clip(reply, MESSAGE_LIMIT)
        if edit is not None:
            await edit.edit_text(reply, reply_markup=markup)
        else:
            await msg.reply_text(reply, reply_markup=markup)

    async def _auto_start(self, msg, flow: Flow, quote: str, edit=None,
                          params: dict[str, str] | None = None) -> None:
        async def say(text: str, markup=None):
            text = _clip(text, MESSAGE_LIMIT)
            if edit is not None:
                return await edit.edit_text(text, reply_markup=markup)
            return await msg.reply_text(text, reply_markup=markup)

        try:
            run = await self.svc.runs.start(flow.name, source="voice", params=params or None)
        except RunRejected as e:
            await say(quote + f"🚫 {flow.name}: {e}\n(/run {flow.name} force skips the rate limit)")
            return
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("⏹ Stop", callback_data=f"{STOP_CB}:{run.id}")]])
        note = param_note(flow, params or {})
        sent = await say(quote + f"▶️ Running {run.flow}{note} on {run.device} (run {run.id})\n"
                         "You'll be asked to approve before anything is paid.", markup)
        if run.is_final:
            return  # already over (e.g. the device dropped): nothing to stop
        if hasattr(sent, "chat_id") and hasattr(sent, "message_id"):
            self.stop_messages[run.id] = (sent.chat_id, sent.message_id)

    async def on_stop(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        user = update.effective_user
        if user is None or user.id not in self.allowed:
            await q.answer("Not allowed", show_alert=True)
            return
        run_id = (q.data or "").split(":", 1)[1]
        self.stop_messages.pop(run_id, None)
        active = next((a for a in self.svc.runs.active.values() if a.run_id == run_id), None)
        if active is None:
            await q.answer("That run has already ended")
            await q.edit_message_reply_markup(reply_markup=None)
            return
        try:
            result = await self.svc.runs.abort(active.device)
        except RunRejected as e:
            result = str(e)
        await q.answer("Stopping")
        original = (q.message.text or "") if q.message else ""
        await q.edit_message_text(_clip(original + f"\n⏹ {result}", MESSAGE_LIMIT), reply_markup=None)

    async def on_voice_choice(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        user = update.effective_user
        if user is None or user.id not in self.allowed:
            await q.answer("Not allowed", show_alert=True)
            return
        _, name, *rest = (q.data or "").split(":", 2)
        original = (q.message.text or "") if q.message else ""
        if not name:
            await q.answer("Cancelled")
            await q.edit_message_text(original + "\n✖️ Cancelled", reply_markup=None)
            return
        flow = self.svc.flows.get(name)
        params = decode_params(flow, rest[0]) if (flow and rest) else {}
        try:
            run = await self.svc.runs.start(name, source="voice", params=params or None)
        except RunRejected as e:
            await q.answer()
            await q.edit_message_text(original + f"\n🚫 {e}\n(/run {name} force skips the rate limit)",
                                      reply_markup=None)
            return
        await q.answer("Started")
        await q.edit_message_text(original + f"\n▶️ Started {run.flow} on {run.device} (run {run.id})",
                                  reply_markup=None)

    # -- confirm buttons ---------------------------------------------------------

    async def on_callback(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        user = update.effective_user
        if user is None or user.id not in self.allowed:
            await q.answer("Not allowed", show_alert=True)
            return
        try:
            _, run_id, choice = (q.data or "").split(":", 2)
        except ValueError:
            await q.answer("Bad button")
            return
        approved = choice == "1"
        who = user.username or user.first_name or str(user.id)
        try:
            result = await self.svc.runs.respond_confirm(run_id, approved, by=who)
        except RunRejected as e:
            await q.answer(str(e), show_alert=True)
            await self._close_confirm(run_id, "⌛ no longer pending")
            return
        await q.answer("Approved ✅" if result == "approved" else "Cancelled")

    async def _close_confirm(self, run_id: str, note: str) -> None:
        for chat_id, message_id, _has_photo in self.confirm_messages.pop(run_id, []):
            try:
                await self.app.bot.edit_message_reply_markup(chat_id, message_id, reply_markup=None)
                await self.app.bot.send_message(chat_id, note, reply_to_message_id=message_id)
            except TelegramError as e:
                log.debug("Could not update confirm message: %s", e)

    # -- run listeners -------------------------------------------------------------

    async def on_run_started(self, run: Run, flow: Flow) -> None:
        if run.source in ("telegram", "voice", SCAN_SOURCE):
            return  # the command, button or branch scan already replied
        if run.source == ON_CANCEL_SOURCE:
            await self.broadcast(f"↩️ Running {run.flow} to undo the cancelled run on "
                                 f"{run.device} (run {run.id})")
            return
        icon = "⏰" if run.source == "schedule" else "▶️"
        await self.broadcast(f"{icon} Starting {run.flow} on {run.device} (run {run.id}, via {run.source})")

    async def on_confirm_request(self, run: Run, message: str, image: bytes | None) -> None:
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Approve", callback_data=f"cf:{run.id}:1"),
            InlineKeyboardButton("✖️ Cancel", callback_data=f"cf:{run.id}:0"),
        ]])
        text = f"🟡 {run.flow}: {message}\n(run {run.id} on {run.device})"
        sent = await self.broadcast(text, photo=image, markup=markup)
        self.confirm_messages[run.id] = [(m.chat_id, m.message_id, bool(image)) for m in sent]

    async def on_confirm_resolved(self, run: Run, approved: bool, by: str) -> None:
        note = f"✅ Approved by {by}" if approved else f"✖️ Cancelled by {by}"
        await self._close_confirm(run.id, note)

    # -- Aroma branches ------------------------------------------------------------

    def branches_view(self, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
        """The "איזה סניפים" message: configured branches, and scanned ones to add."""
        store = self.svc.flows
        choices = store.choice_sets.get(B.CHOICE_SET, {})
        catalog = B.load_catalog(self.svc.settings.data_dir)
        matched, missing = B.split_catalog(catalog, choices)
        defaults = {p.default for f in store.flows.values() for p in f.params.values()
                    if p.choices_from == B.CHOICE_SET}
        lines = [f"✅ אפשר להזמין ({len(choices)}):"]
        for label in choices:
            b = matched[label]
            extra = " (ברירת מחדל)" if label in defaults else ""
            if b is not None:
                extra += f" · {b.distance_text()}" if b.distance_km is not None else ""
                if normalize(b.name) != normalize(label):
                    extra += f" · באפליקציה: {b.name}"
            elif catalog is not None:
                extra += " · ❔ לא נמצא בסריקה"
            lines.append(f"• {label}{extra}")
        rows: list[list[InlineKeyboardButton]] = []
        if catalog is None:
            lines += ["", "עוד לא נסרקה רשימת הסניפים מהאפליקציה.",
                      "🔄 סריקה פותחת בטאבלט את רשימת הסניפים בארומה וקוראת את "
                      f"{B.SCAN_LIMIT} הקרובים (דקה-שתיים, לא מזמינה כלום)."]
        else:
            when = as_utc(catalog.scanned_at).astimezone(self.tz).strftime("%d.%m %H:%M")
            lines += ["", f"➕ עוד לא נוספו ({len(missing)}), מתוך {len(catalog.branches)} "
                          f"הקרובים בסריקה מ-{when}:"]
            if missing:
                lines.append("לחץ על סניף כדי להוסיף אותו.")
            for b in missing:
                i = catalog.branches.index(b)
                label = f"➕ {b.name}" + (f" · {b.distance_text()}" if b.distance_km is not None
                                         else "") + (" · סגור עכשיו" if b.closed else "")
                rows.append([InlineKeyboardButton(
                    label[:60], callback_data=f"{ADD_BRANCH_CB}:{catalog.stamp}:{i}")])
            if any(matched[k] is None for k in choices):
                lines.append("❔ = השם לא נמצא בין הקרובים: אולי רחוק, ואולי השם שגוי "
                             "(אז ההזמנה תיעצר בבדיקת הסניף בלי להזמין).")
        rows.append([InlineKeyboardButton("🔄 סרוק סניפים מחדש" if catalog else "🔄 סרוק סניפים",
                                          callback_data=SCAN_BRANCHES_CB)])
        text = (note + "\n\n" if note else "") + "📍 סניפי ארומה\n" + "\n".join(lines)
        return _clip(text, MESSAGE_LIMIT), InlineKeyboardMarkup(rows)

    async def show_branches(self, msg, quote: str = "", edit=None) -> None:
        text, markup = self.branches_view()
        if edit is not None:  # the "transcribing…" message of a voice note
            await edit.edit_text(quote + text, reply_markup=markup)
        else:
            await msg.reply_text(quote + text, reply_markup=markup)

    async def cmd_branches(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if ctx.args and _says(" ".join(ctx.args), SCAN_PHRASES + ["scan", "refresh"]):
            await self.scan_branches(update.effective_message)
        else:
            await self.show_branches(update.effective_message)

    async def scan_branches(self, msg, quote: str = "", edit=None) -> None:
        if self._scan_lock.locked():
            await msg.reply_text(quote + "🔄 סריקת סניפים כבר רצה, רגע…")
            return
        async with self._scan_lock:
            start = quote + (f"🔄 סורק את רשימת הסניפים של ארומה בטאבלט ({B.SCAN_LIMIT} "
                             "הקרובים, דקה-שתיים). לא מזמין כלום.")
            if edit is not None:
                status = edit
                await status.edit_text(start)
            else:
                status = await msg.reply_text(start)
            last = [0]

            async def progress(n: int) -> None:
                if n - last[0] >= 8:
                    last[0] = n
                    try:
                        await status.edit_text(start + f"\nנקראו {n} סניפים…")
                    except TelegramError:
                        pass

            try:
                catalog = await B.scan_branches(self.svc, progress=progress)
            except B.ScanError as e:
                await status.edit_text(_clip(quote + f"❌ סריקת הסניפים נכשלה: {e}",
                                             MESSAGE_LIMIT))
                return
            text, markup = self.branches_view(f"✅ נסרקו {len(catalog.branches)} סניפים.")
            await status.edit_text(_clip(quote + text, MESSAGE_LIMIT), reply_markup=markup)

    async def on_scan_branches(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        user = update.effective_user
        if user is None or user.id not in self.allowed:
            await q.answer("Not allowed", show_alert=True)
            return
        await q.answer("סורק…")
        await self.scan_branches(q.message)

    async def on_add_branch(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        user = update.effective_user
        if user is None or user.id not in self.allowed:
            await q.answer("Not allowed", show_alert=True)
            return
        _, stamp, idx = (q.data or "").split(":", 2)
        catalog = B.load_catalog(self.svc.settings.data_dir)
        if catalog is None or catalog.stamp != stamp or not idx.isdigit() \
                or int(idx) >= len(catalog.branches):
            await q.answer("הרשימה הזאת ישנה: שלח שוב 'איזה סניפים'", show_alert=True)
            return
        branch = catalog.branches[int(idx)]
        store = self.svc.flows
        choices = store.choice_sets.get(B.CHOICE_SET, {})
        label = B.configured_label(branch.name, choices)
        if label is None:
            others = [b.name for b in catalog.branches] + list(choices)
            choice = B.suggest_choice(branch, others)
            try:
                store.add_choice(B.CHOICE_SET, branch.name, choice)
            except (ValueError, OSError) as e:
                await q.answer(f"לא נוסף: {e}", show_alert=True)
                return
            self.svc.scheduler.sync()
            words = " / ".join(choice["voice"])
            note = f"✅ נוסף {branch.name}. להזמנה: \"קפוצ'ינו ב{choice['voice'][-1]}\" ({words})"
            for src, err in store.errors.items():
                note += f"\n⚠️ {src}: {err}"
        else:
            note = f"✅ {branch.name} כבר ברשימה ({label})"
        await q.answer("נוסף ✅")
        text, markup = self.branches_view(note)
        try:
            await q.edit_message_text(text, reply_markup=markup)
        except TelegramError as e:
            log.debug("Could not update the branch list: %s", e)

    async def on_run_finished(self, run: Run, steps: list[StepRecord], image: bytes | None) -> None:
        stop = self.stop_messages.pop(run.id, None)
        if stop is not None:
            try:
                await self.app.bot.edit_message_reply_markup(*stop, reply_markup=None)
            except TelegramError as e:
                log.debug("Could not remove Stop button: %s", e)
        if run.id in self.confirm_messages:
            await self._close_confirm(run.id, "⌛ confirmation closed: the run ended")
        if run.source == SCAN_SOURCE:
            return  # the branch scan reports for its helper runs
        text = format_run_result(run, steps, self.svc.flows.get(run.flow))
        await self.broadcast(text, photo=image)

    async def on_followup_failed(self, run: Run, flow_name: str, reason: str) -> None:
        await self.broadcast(f"⚠️ Could not start {flow_name} after run {run.id} stopped: "
                             f"{reason}\nRun /run {flow_name} or fix it by hand.")

    async def on_error(self, update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Telegram handler error: %s", ctx.error, exc_info=ctx.error)
        if isinstance(update, Update) and update.effective_message:
            try:
                await update.effective_message.reply_text(f"⚠️ Error: {ctx.error}")
            except TelegramError:
                pass
