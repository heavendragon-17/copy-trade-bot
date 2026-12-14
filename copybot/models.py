"""Messages in, actions out.

Parsers turn ChatMessage objects into Action objects. The trader executes
actions. Keeping these plain dataclasses lets the replay tool and the tests
run the parsers without Telegram or an exchange.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class ChatMessage:
    id: int
    date: datetime  # timezone-aware
    sender_id: int | None
    sender_name: str
    text: str
    reply_to: int | None = None
    forwarded_from: str | None = None


@dataclass
class OpenPosition:
    """Open a new position."""

    source: str  # "stock_bot" or "manual"
    ticker: str  # as written in the signal, upper-case (e.g. "SOXL", "XYZ100")
    side: str  # "long" | "short"
    msg_id: int
    ref_price: float | None = None  # price quoted by the signal
    entry_type: str = "market"  # "market" | "limit"
    entry_low: float | None = None  # limit zone (equal when a single price)
    entry_high: float | None = None
    stop_loss: float | None = None
    stop_loss_pct: float | None = None  # "stop 2%" -> 2.0, applied to the fill price
    take_profits: list[float] = field(default_factory=list)
    size_pct: float | None = None  # % of balance the signal says to use as margin
    small: bool = False  # caller said "vol nhỏ" / "nhẹ"
    tier: str | None = None  # STOCK bot strength tier, normalized ("manh", "yeu", "cao", "tham_do"); "cao+yeu" if its tier lines named two
    note: str = ""
    at: datetime | None = None  # when the signal was posted (set by the router)


@dataclass
class ClosePosition:
    """Close all of a position (bot exit signal or a "full tp" / "out" message)."""

    source: str
    ticker: str | None  # None = the most recently discussed symbol
    msg_id: int
    side: str | None = None  # only close if our position is on this side
    ref_price: float | None = None
    note: str = ""
    candidates: list[str] = field(default_factory=list)  # recent symbols, when ticker was implied
    at: datetime | None = None


@dataclass
class ResizePosition:
    """STOCK bot "TĂNG"/"GIẢM": change allocation from one % to another."""

    source: str
    ticker: str
    side: str
    from_pct: float
    to_pct: float
    msg_id: int
    ref_price: float | None = None
    at: datetime | None = None


@dataclass
class ManagePosition:
    """Caller's follow-up on an open trade (Trunk's messages)."""

    source: str
    ticker: str | None  # None = the most recently discussed symbol
    msg_id: int
    move_sl_to_entry: bool = False  # "stl be"
    stop_loss: float | None = None  # "stl 62.6"
    take_profit: float | None = None  # "tp 2 90" -> place/move a TP order
    tp_index: int | None = None
    partial: bool = False  # "tp 1 r", "tp 1/3", "té 66% r" -> take profit now
    close_fraction: float | None = None  # cumulative fraction of the position to have closed
    note: str = ""
    candidates: list[str] = field(default_factory=list)  # recent symbols, when ticker was implied
    at: datetime | None = None


@dataclass
class Skipped:
    """A message that looked like a signal but will not be traded (for logs / replay)."""

    msg_id: int
    reason: str


Action = OpenPosition | ClosePosition | ResizePosition | ManagePosition | Skipped
