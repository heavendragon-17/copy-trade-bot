"""Positions the bot opened, persisted so a restart does not forget them."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path


@dataclass
class TpOrder:
    idx: int
    price: float
    qty: float
    id: str | None = None


@dataclass
class Position:
    symbol: str  # QFEX symbol
    ticker: str  # as the signal wrote it
    side: str  # long | short
    source: str  # stock_bot | manual
    msg_id: int
    opened_at: float
    qty: float = 0.0  # currently open
    orig_qty: float = 0.0  # size once fully entered; fractions refer to this
    closed_qty: float = 0.0  # closed by partials / take-profits
    entry_price: float = 0.0
    margin: float = 0.0
    leverage: float = 1.0
    sl_price: float | None = None
    sl_pct: float | None = None  # applied to the fill price once filled
    sl_id: str | None = None
    sl_qty: float = 0.0
    sl_outside: bool = False  # a stop loss placed outside the bot covers the position; the bot holds its own back
    tp_prices: list[float] = field(default_factory=list)
    tps: list[TpOrder] = field(default_factory=list)
    pending_price: float | None = None  # limit-zone call: enter at market once the price gets here
    pending_qty: float = 0.0
    pending_expires: float | None = None

    @property
    def waiting(self) -> bool:
        """A limit-zone call the bot is watching; nothing is on QFEX yet."""
        return self.pending_price is not None and self.qty <= 0

    @property
    def is_long(self) -> bool:
        return self.side == "long"

    @property
    def entry_side(self) -> str:
        return "BUY" if self.is_long else "SELL"

    @property
    def exit_side(self) -> str:
        return "SELL" if self.is_long else "BUY"


class StateStore:
    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None

    def load(self) -> dict[str, Position]:
        if not self.path or not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        known = {f.name for f in fields(Position)}
        out = {}
        for sym, d in raw.get("positions", {}).items():
            d = {k: v for k, v in d.items() if k in known}  # tolerate fields from older versions
            d["tps"] = [TpOrder(**t) for t in d.get("tps", [])]
            out[sym] = Position(**d)
        return out

    def save(self, positions: dict[str, Position]) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"positions": {s: asdict(p) for s, p in positions.items()}}, indent=1), encoding="utf-8")
        tmp.replace(self.path)
