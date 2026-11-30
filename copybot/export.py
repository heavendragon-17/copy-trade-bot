"""Read a Telegram Desktop chat export (result.json) into ChatMessage objects."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .models import ChatMessage


def _text(m: dict) -> str:
    t = m.get("text")
    if isinstance(t, list):
        return "".join(x if isinstance(x, str) else x.get("text", "") for x in t)
    return t or ""


def _user_id(raw: str | None) -> int | None:
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    return int(digits) if digits else None


def topic_messages(path: str | Path, topic_id: int) -> Iterator[ChatMessage]:
    """Yield the messages of one forum topic, in order.

    In an export, a message posted in a topic replies to the topic's
    `topic_created` service message, either directly or through a reply chain.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    msgs = data["messages"]
    by_id = {m["id"]: m for m in msgs}

    def topic_of(m: dict) -> int | None:
        seen = 0
        while seen < 100:
            r = m.get("reply_to_message_id")
            if r is None or r not in by_id:
                return None
            parent = by_id[r]
            if parent.get("action") == "topic_created":
                return r
            m, seen = parent, seen + 1
        return None

    for m in msgs:
        if m.get("type") != "message" or topic_of(m) != topic_id:
            continue
        ts = int(m["date_unixtime"]) if m.get("date_unixtime") else None
        date = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else datetime.fromisoformat(m["date"]).replace(tzinfo=timezone.utc)
        yield ChatMessage(
            id=m["id"], date=date, sender_id=_user_id(m.get("from_id")), sender_name=m.get("from") or "",
            text=_text(m), reply_to=m.get("reply_to_message_id"), forwarded_from=m.get("forwarded_from"),
        )
