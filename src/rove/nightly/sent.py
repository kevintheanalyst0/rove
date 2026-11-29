"""Applications the nightly runner actually sent (EATP-037).

The inbox forgets a vacancy once it is applied to, and Indeed vacancies are never in it, so this is
the one place Kevin can see where he already applied and what was answered in his name. Append-only
JSONL, latest entry per URL wins.
"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

from rove import config
from rove.storage import append_jsonl, read_jsonl


class SentEntry(BaseModel):
    url: str = Field(max_length=2000)
    title: str = Field(default="", max_length=300)
    company: str = Field(default="", max_length=300)
    source: str = Field(default="", max_length=80)
    answers: str = Field(default="", max_length=4000)
    sent_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("url")
    @classmethod
    def _http_only(cls, value: str) -> str:
        # The dashboard renders this as a link: refuse javascript:, data: etc.
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("url must be an absolute http(s) URL")
        return value


def record(entry: SentEntry) -> SentEntry:
    append_jsonl(config.NIGHTLY_SENT_FILE, entry.model_dump(mode="json"))
    return entry


def list_all() -> list[SentEntry]:
    """Every application sent, newest first."""
    latest: dict[str, SentEntry] = {}
    for raw in read_jsonl(config.NIGHTLY_SENT_FILE):
        try:
            entry = SentEntry(**raw)
        except (TypeError, ValueError):
            continue
        latest[entry.url] = entry
    return sorted(latest.values(), key=lambda e: e.sent_at, reverse=True)
