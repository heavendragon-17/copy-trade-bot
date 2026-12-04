"""What the trader needs from an exchange, plus QFEX's public (no-auth) market data."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import httpx


@dataclass
class Fill:
    qty: float
    avg_price: float
    status: str
    order_id: str = ""  # lets the executor ask again later (order_fill) for fills reported late


@dataclass
class RestingStop:
    """A stop-loss or take-profit order waiting on the exchange, whoever placed it."""

    id: str
    side: str  # BUY | SELL
    kind: str  # STOP_LOSS | TAKE_PROFIT
    qty: float
    trigger: float


@dataclass
class Book:
    """Order book levels as (price, qty), best first. Empty levels are dropped."""

    bids: list[tuple[float, float]]
    asks: list[tuple[float, float]]

    @classmethod
    def from_json(cls, d: dict) -> "Book":
        def levels(rows, best_high: bool) -> list[tuple[float, float]]:
            out = [(float(p), float(q)) for p, q in rows or [] if float(q) > 0]
            return sorted(out, key=lambda lv: -lv[0] if best_high else lv[0])
        return cls(bids=levels(d.get("bids"), True), asks=levels(d.get("asks"), False))

    @property
    def bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.bid is not None and self.ask is not None:
            return (self.bid + self.ask) / 2
        return self.bid if self.bid is not None else self.ask

    def touch(self, side: str) -> float | None:
        """Best price a taker on this side gets: the ask for a BUY, the bid for a SELL."""
        return self.ask if side == "BUY" else self.bid

    def taker_levels(self, side: str) -> list[tuple[float, float]]:
        return self.asks if side == "BUY" else self.bids


class Exchange(Protocol):
    """side is "BUY" / "SELL"; kind is "STOP_LOSS" / "TAKE_PROFIT"."""

    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def last_prices(self) -> dict[str, float]: ...
    async def orderbook(self, symbol: str) -> Book | None: ...
    async def balance(self) -> float: ...  # available balance (USD): what new margin can come from
    async def equity(self) -> float: ...  # account value (USD): what position sizes are a % of
    async def order_status(self, order_id: str) -> str | None: ...  # last known status, if any
    async def positions(self) -> dict[str, float]: ...  # symbol -> signed size
    async def set_leverage(self, symbol: str, leverage: float) -> None: ...
    async def market(self, symbol: str, side: str, qty: float, reduce_only: bool, ref_price: float) -> Fill: ...
    # Limit order that fills what it can at `price` or better right away and cancels the rest (a capped taker order).
    async def limit_ioc(self, symbol: str, side: str, qty: float, price: float, reduce_only: bool) -> Fill: ...
    # Resting (GTC) limit order; its fills are read with order_fill.
    async def place_limit(self, symbol: str, side: str, qty: float, price: float, reduce_only: bool) -> str | None: ...
    async def cancel(self, symbol: str, order_id: str) -> bool: ...
    async def order_fill(self, order_id: str) -> tuple[float, float]: ...  # (filled qty, average price) so far
    async def place_stop(self, symbol: str, side: str, kind: str, qty: float, trigger: float) -> str | None: ...
    async def modify_stop(self, stop_id: str, symbol: str, side: str, kind: str, qty: float, trigger: float) -> str | None: ...
    async def cancel_stop(self, stop_id: str) -> bool: ...
    async def resting_stops(self, symbol: str) -> list[RestingStop]: ...  # all of them, also ones placed outside the bot
    async def tick(self) -> None: ...  # periodic housekeeping (paper fills)


class QfexPublic:
    """Unauthenticated QFEX REST endpoints."""

    def __init__(self, rest_url: str = "https://api.qfex.com"):
        self.http = httpx.AsyncClient(base_url=rest_url, timeout=15)

    async def refdata(self) -> list[dict]:
        r = await self.http.get("/refdata")
        r.raise_for_status()
        d = r.json()
        return d["data"] if isinstance(d, dict) else d

    async def last_prices(self) -> dict[str, float]:
        r = await self.http.get("/md/contracts")
        r.raise_for_status()
        d = r.json()
        rows = d.get("data", d) if isinstance(d, dict) else d
        out = {}
        for row in rows:
            px = row.get("last_price") or row.get("index_price")
            if px not in (None, ""):
                out[row["ticker_id"]] = float(px)
        return out

    async def orderbook(self, symbol: str) -> Book:
        r = await self.http.get(f"/md/orderbook/{symbol}")
        r.raise_for_status()
        return Book.from_json(r.json())

    async def close(self) -> None:
        await self.http.aclose()
