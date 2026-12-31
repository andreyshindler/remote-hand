"""Voice and free-text triggers: transcribe a Telegram voice message, pick a flow by phrase.

Each flow may list ``voice:`` phrases in its YAML. A message (typed, or transcribed from a
voice note) matches a flow when one of those phrases, or the flow's name, appears in it as
whole words. Hebrew one-letter prefixes (ו, ה, ב, ל, מ, ש, כ) are allowed in front of a
phrase, so "והקפה" still matches "קפה". The longest matching phrase wins.

Transcription runs locally with faster-whisper. The model is loaded on the first voice
message (and downloaded into DATA_DIR/models the very first time), then kept in memory.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .flows import Flow

log = logging.getLogger(__name__)

# Hebrew points and cantillation marks (niqqud), U+0591..U+05C7.
_NIQQUD = re.compile("[\u0591-\u05C7]")
_FINALS = str.maketrans("ךםןףץ", "כמנפצ")
_NON_WORD = re.compile(r"[^\w]+", re.UNICODE)
_HEB_PREFIX = "[והבלמשכ]{0,2}"


def normalize(text: str) -> str:
    """Lower-case, drop niqqud and punctuation, unify Hebrew final letters, collapse spaces."""
    text = unicodedata.normalize("NFC", text).lower()
    text = _NIQQUD.sub("", text).translate(_FINALS)
    text = _NON_WORD.sub(" ", text.replace("_", " "))
    return " ".join(text.split())


def flow_phrases(flow: Flow) -> list[str]:
    """The phrases that trigger *flow*: its ``voice`` list plus its name (with spaces)."""
    phrases = list(flow.voice) + [flow.name, flow.name.replace("_", " ").replace("-", " ")]
    seen, out = set(), []
    for p in phrases:
        n = normalize(p)
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


@dataclass
class Match:
    flow: Flow
    phrase: str


def _contains(norm: str, phrase: str) -> bool:
    return re.search(rf"(?:^| ){_HEB_PREFIX}{re.escape(phrase)}(?= |$)", norm) is not None


def choice_phrases(label: str, choice: Any) -> list[str]:
    """Normalised words that pick a parameter choice: its ``voice`` list plus its label."""
    return list(dict.fromkeys(n for n in (normalize(p) for p in [*choice.voice, label]) if n))


def pick_params(flow: Flow, text: str) -> dict[str, str]:
    """The parameter choices named in *text* (longest matching phrase wins per parameter).
    Parameters not mentioned are left out, so the run uses their default."""
    norm = normalize(text)
    picked: dict[str, str] = {}
    for pname, param in flow.params.items():
        best: tuple[int, str] | None = None
        for label, choice in param.choices.items():
            for phrase in choice_phrases(label, choice):
                if _contains(norm, phrase) and (best is None or len(phrase) > best[0]):
                    best = (len(phrase), label)
        if best is not None:
            picked[pname] = best[1]
    return picked


def match_flows(text: str, flows: Iterable[Flow]) -> list[Match]:
    """Flows whose phrase appears in *text*, best (longest phrase) first, one entry per flow.

    Several entries mean the message is ambiguous; an empty list means nothing matched.
    """
    norm = normalize(text)
    if not norm:
        return []
    best: dict[str, Match] = {}
    for flow in flows:
        for phrase in flow_phrases(flow):
            if _contains(norm, phrase):
                cur = best.get(flow.name)
                if cur is None or len(phrase) > len(cur.phrase):
                    best[flow.name] = Match(flow, phrase)
    ranked = sorted(best.values(), key=lambda m: len(m.phrase), reverse=True)
    if len(ranked) > 1 and len(ranked[0].phrase) > len(ranked[1].phrase):
        return ranked[:1]       # a strictly longer phrase settles it
    top = len(ranked[0].phrase) if ranked else 0
    return [m for m in ranked if len(m.phrase) == top]


class VoiceDisabled(Exception):
    pass


class Transcriber:
    """Local speech-to-text with faster-whisper, loaded lazily and run off the event loop."""

    def __init__(self, model: str, language: str | None, data_dir: Path, threads: int = 0):
        self.model_name = model
        self.language = language or None
        self.download_root = data_dir / "models"
        self.threads = threads
        self._model: Any = None
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.model_name) and self.model_name.lower() not in ("off", "none", "0", "false")

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _load(self) -> Any:
        from faster_whisper import WhisperModel  # heavy import, only when voice is used

        self.download_root.mkdir(parents=True, exist_ok=True)
        log.info("Loading speech model %s (first use may download it)", self.model_name)
        model = WhisperModel(self.model_name, device="cpu", compute_type="int8",
                             cpu_threads=self.threads, download_root=str(self.download_root))
        log.info("Speech model %s loaded", self.model_name)
        return model

    def _transcribe_sync(self, audio: bytes, prompt: str | None) -> str:
        if self._model is None:
            self._model = self._load()
        segments, _info = self._model.transcribe(
            io.BytesIO(audio), language=self.language, beam_size=5, vad_filter=True,
            initial_prompt=prompt or None,
        )
        return " ".join(seg.text.strip() for seg in segments).strip()

    async def transcribe(self, audio: bytes, prompt: str | None = None) -> str:
        """Text of *audio* (any format ffmpeg/PyAV reads, e.g. Telegram's OGG/Opus)."""
        if not self.enabled:
            raise VoiceDisabled("voice messages are turned off (VOICE_MODEL=off)")
        async with self._lock:  # one at a time: the model is CPU-bound and not re-entrant
            return await asyncio.to_thread(self._transcribe_sync, audio, prompt)


def prompt_for(flows: Iterable[Flow]) -> str:
    """A short hint for the speech model: the trigger phrases, so it spells them the same way."""
    flows = list(flows)
    words: list[str] = []
    for f in flows:
        words.extend(p for p in f.voice)
    for f in flows:
        for param in f.params.values():
            for label, choice in param.choices.items():
                words.extend(choice.voice or [label])
    return ", ".join(dict.fromkeys(words))[:400]
