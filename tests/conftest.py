from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from copybot.config import STOCK_BOT_ID, TRUNK_ID, Config
from copybot.models import ChatMessage

T0 = datetime(2026, 11, 22, 5, 25, tzinfo=timezone.utc)


def _row(symbol, tick="0.01", lot="0.001", minq="0.01", maxlev=20):
    return {"symbol": symbol, "base_asset": symbol.split("-")[0], "tick_size": tick, "lot_size": lot,
            "min_quantity": minq, "max_quantity": "1000000", "default_max_leverage": maxlev, "status": "ACTIVE"}


REFDATA = [
    _row("SOXL-USD", maxlev=10), _row("NVDA-USD", minq="0.1", maxlev=30), _row("MU-USD"), _row("MSTR-USD", lot="0.01", minq="0.1"),
    _row("ANTHROPIC-USD", maxlev=50), _row("US100-USD", tick="1", lot="0.0001", minq="0.001", maxlev=40),
    _row("SNDK-USD"), _row("SOXS-USD", lot="0.01", minq="0.1", maxlev=10), _row("NBIS-USD", maxlev=10),
    _row("AMD-USD"), _row("BE-USD"), _row("NOW-USD"), _row("TSLA-USD"), _row("HOOD-USD"),
    _row("AAPL-USD"),
]


class Clock:
    def __init__(self):
        self.t = T0
        self.next_id = 1000

    def msg(self, text: str, sender: int = TRUNK_ID, after: float = 10, name: str = "TrunK2510", fwd: str | None = None) -> ChatMessage:
        self.t += timedelta(seconds=after)
        self.next_id += 1
        return ChatMessage(id=self.next_id, date=self.t, sender_id=sender, sender_name=name, text=text, forwarded_from=fwd)

    def bot(self, text: str, after: float = 10) -> ChatMessage:
        return self.msg(text, sender=STOCK_BOT_ID, after=after, name="STOCK bot")


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def cfg() -> Config:
    c = Config()
    c.state_file = ""
    c.telegram.notify_saved_messages = False
    c.execution.fills_log = ""
    c.execution.retry_seconds = 0
    c.execution.patient_close_seconds = 0.3
    c.execution.requote_seconds = 0.05
    return c
