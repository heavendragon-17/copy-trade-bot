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


class Exchange(Protocol):
    """side is "BUY" / "SELL"; kind is "STOP_LOSS" / "TAKE_PROFIT"."""

    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def last_prices(self) -> dict[str, float]: ...
    async def balance(self) -> float: ...  # available balance (USD): what new margin can come from
    async def equity(self) -> float: ...  # account value (USD): what position sizes are a % of
    async def order_status(self, order_id: str) -> str | None: ...  # last known status, if any
    async def positions(self) -> dict[str, float]: ...  # symbol -> signed size
    async def set_leverage(self, symbol: str, leverage: float) -> None: ...
    async def ioc(self, symbol: str, side: str, qty: float, limit_price: float, reduce_only: bool) -> Fill: ...
    async def place_limit(self, symbol: str, side: str, qty: float, price: float) -> str | None: ...
    async def limit_filled(self, symbol: str, order_id: str) -> float: ...
    async def cancel(self, symbol: str, order_id: str) -> bool: ...
    async def place_stop(self, symbol: str, side: str, kind: str, qty: float, trigger: float) -> str | None: ...
    async def modify_stop(self, stop_id: str, symbol: str, side: str, kind: str, qty: float, trigger: float) -> str | None: ...
    async def cancel_stop(self, stop_id: str) -> bool: ...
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

    async def close(self) -> None:
        await self.http.aclose()
