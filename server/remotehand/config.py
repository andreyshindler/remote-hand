"""Runtime configuration, read from environment variables (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _parse_device_tokens(raw: str) -> dict[str, str]:
    """Parse ``DEVICE_TOKENS="tablet=secret1,phone=secret2"``."""
    tokens: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(
                f"DEVICE_TOKENS entry {part!r} must look like name=token"
            )
        name, token = part.split("=", 1)
        name, token = name.strip(), token.strip()
        if not name or not token:
            raise ValueError(f"DEVICE_TOKENS entry {part!r} has an empty name or token")
        tokens[name] = token
    return tokens


def _parse_int_list(raw: str) -> set[int]:
    out: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part:
            out.add(int(part))
    return out


PLACEHOLDER_MARKER = "change-me"

# Hebrew fine-tune of Whisper large-v3-turbo, converted for faster-whisper (~1.6 GB, int8 on CPU).
DEFAULT_VOICE_MODEL = "ivrit-ai/whisper-large-v3-turbo-ct2"


def is_placeholder(token: str) -> bool:
    """True for the example values from .env.example, which must never be accepted."""
    return PLACEHOLDER_MARKER in token.lower()


@dataclass
class Settings:
    api_token: str = ""
    device_tokens: dict[str, str] = field(default_factory=dict)
    telegram_bot_token: str = ""
    telegram_allowed_users: set[int] = field(default_factory=set)
    flows_dir: Path = Path("flows")
    data_dir: Path = Path("data")
    default_device: str = "tablet"
    timezone: str = "Asia/Jerusalem"
    rate_limit_minutes: float = 10.0
    max_run_seconds: int = 900
    ping_interval_seconds: int = 30
    request_timeout_seconds: int = 30
    voice_model: str = DEFAULT_VOICE_MODEL
    voice_language: str = "he"
    voice_threads: int = 0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "remotehand.db"

    @property
    def screenshots_dir(self) -> Path:
        return self.data_dir / "screenshots"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        s = cls(
            api_token=env.get("API_TOKEN", "").strip(),
            device_tokens=_parse_device_tokens(env.get("DEVICE_TOKENS", "")),
            telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_allowed_users=_parse_int_list(env.get("TELEGRAM_ALLOWED_USERS", "")),
            flows_dir=Path(env.get("FLOWS_DIR", "flows")),
            data_dir=Path(env.get("DATA_DIR", "data")),
            default_device=env.get("DEFAULT_DEVICE", "tablet").strip() or "tablet",
            timezone=env.get("TIMEZONE", "Asia/Jerusalem").strip() or "Asia/Jerusalem",
            rate_limit_minutes=float(env.get("RATE_LIMIT_MINUTES", "10")),
            max_run_seconds=int(env.get("MAX_RUN_SECONDS", "900")),
            ping_interval_seconds=int(env.get("PING_INTERVAL_SECONDS", "30")),
            request_timeout_seconds=int(env.get("REQUEST_TIMEOUT_SECONDS", "30")),
            voice_model=env.get("VOICE_MODEL", DEFAULT_VOICE_MODEL).strip(),
            voice_language=env.get("VOICE_LANGUAGE", "he").strip(),
            voice_threads=int(env.get("VOICE_THREADS", "0") or 0),
        )
        return s

    def validate(self) -> list[str]:
        """Return a list of human-readable configuration problems."""
        problems = []
        if is_placeholder(self.api_token):
            problems.append("API_TOKEN still has the example value from .env.example: "
                            "the REST API is disabled until you set a random token")
        for name, tok in self.device_tokens.items():
            if is_placeholder(tok):
                problems.append(f"device token for {name!r} still has the example value: "
                                "that device cannot connect until you set a random token")
        if not self.api_token:
            problems.append("API_TOKEN is not set: the REST API will reject every request")
        elif len(self.api_token) < 16:
            problems.append("API_TOKEN is shorter than 16 characters")
        if not self.device_tokens:
            problems.append("DEVICE_TOKENS is not set: no device can connect")
        for name, tok in self.device_tokens.items():
            if len(tok) < 16:
                problems.append(f"device token for {name!r} is shorter than 16 characters")
        if self.telegram_bot_token and not self.telegram_allowed_users:
            problems.append(
                "TELEGRAM_BOT_TOKEN is set but TELEGRAM_ALLOWED_USERS is empty: "
                "the bot will ignore everyone"
            )
        return problems
