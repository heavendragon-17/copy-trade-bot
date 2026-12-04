"""Dry-run exchange: real QFEX prices and order books, simulated fills, no orders sent.

Taker orders walk the real QFEX order book, so dry runs show the slippage live
trading would get (the book is not depleted by our own fills). Resting limit
orders fill once the last trade price reaches them.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path

from .base import Book, Fill, QfexPublic, RestingStop

log = logging.getLogger(__name__)


class PaperExchange:
    def __init__(self, public: QfexPublic, start_balance: float, state_file: str | Path | None = None):
        self.public = public
        self.state_file = Path(state_file) if state_file else None
        self.cash = start_balance  # deposit + realised pnl
        self.pos: dict[str, dict] = {}  # symbol -> {"qty": signed, "avg": price, "lev": x}
        self.leverage: dict[str, float] = {}
        self.stops: dict[str, dict] = {}  # stop_id -> order
        self.orders: dict[str, dict] = {}  # resting limit orders (not persisted: they live seconds)
        self._prices: dict[str, float] = {}
        self._prices_at = 0.0
        self._load()

    # -- persistence -----------------------------------------------------------
    def _load(self) -> None:
        if self.state_file and self.state_file.exists():
            d = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.cash, self.pos = d["cash"], d["pos"]
            self.stops, self.leverage = d.get("stops", {}), d.get("leverage", {})

    def _save(self) -> None:
        if self.state_file:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps({
                "cash": self.cash, "pos": self.pos, "stops": self.stops, "leverage": self.leverage,
            }, indent=1), encoding="utf-8")

    # -- Exchange interface ----------------------------------------------------
    async def start(self) -> None:
        await self.last_prices()

    async def close(self) -> None:
        self._save()

    async def last_prices(self) -> dict[str, float]:
        if time.monotonic() - self._prices_at > 5:
            self._prices = await self.public.last_prices()
            self._prices_at = time.monotonic()
        return self._prices

    async def balance(self) -> float:
        prices = await self.last_prices()
        used = upnl = 0.0
        for sym, p in self.pos.items():
            px = prices.get(sym, p["avg"])
            used += abs(p["qty"]) * p["avg"] / p["lev"]
            upnl += p["qty"] * (px - p["avg"])
        return self.cash + min(upnl, 0.0) - used

    async def equity(self) -> float:
        prices = await self.last_prices()
        return self.cash + sum(p["qty"] * (prices.get(s, p["avg"]) - p["avg"]) for s, p in self.pos.items())

    async def order_status(self, order_id: str) -> str | None:
        o = self.orders.get(order_id)
        if o is None:
            return None  # stops: nothing outside the bot touches paper orders
        await self._check_orders()
        return o["status"]

    async def positions(self) -> dict[str, float]:
        return {s: p["qty"] for s, p in self.pos.items() if p["qty"]}

    async def set_leverage(self, symbol: str, leverage: float) -> None:
        self.leverage[symbol] = leverage

    async def orderbook(self, symbol: str) -> Book | None:
        """The real QFEX book; without one, a book with no spread and unlimited size at the last price."""
        try:
            book = await self.public.orderbook(symbol)
        except Exception:  # noqa: BLE001 - market data hiccup: fall back to the last price
            log.debug("No order book for %s", symbol, exc_info=True)
            book = None
        if book and book.bids and book.asks:
            return book
        px = (await self.last_prices()).get(symbol)
        return Book([(px, float("inf"))], [(px, float("inf"))]) if px else None

    async def market(self, symbol: str, side: str, qty: float, reduce_only: bool, ref_price: float) -> Fill:
        return await self._take(symbol, side, qty, None, reduce_only)

    async def limit_ioc(self, symbol: str, side: str, qty: float, price: float, reduce_only: bool) -> Fill:
        return await self._take(symbol, side, qty, price, reduce_only)

    async def _take(self, symbol: str, side: str, qty: float, limit: float | None, reduce_only: bool) -> Fill:
        book = await self.orderbook(symbol)
        if book is None:
            return Fill(0, 0, "NO_PRICE")
        if reduce_only and qty > abs(self.pos.get(symbol, {}).get("qty", 0.0)) + 1e-9:
            # Be as strict as an exchange may be: reject a reduce-only order bigger than the position.
            return Fill(0, 0, "REJECTED_REDUCE_ONLY")
        left, cost, levels = qty, 0.0, book.taker_levels(side)
        for px, q in levels:
            if limit is not None and (px > limit if side == "BUY" else px < limit):
                break
            take = min(q, left)
            cost, left = cost + take * px, left - take
            if left <= 1e-12:
                break
        if left > 1e-12 and limit is None and levels:  # market order past the visible book: the rest at the last level
            cost, left = cost + left * levels[-1][0], 0.0
        got = qty - left
        if got <= 1e-12:
            return Fill(0, 0, "IOC_CANCELLED")
        filled = self._execute(symbol, side, got, cost / got, reduce_only)
        self._save()
        return Fill(filled, cost / got, "FILLED" if left <= 1e-12 else "IOC_PARTIALLY_FILLED")

    async def place_limit(self, symbol: str, side: str, qty: float, price: float, reduce_only: bool) -> str | None:
        oid = f"paper-limit-{uuid.uuid4().hex[:12]}"
        self.orders[oid] = {"symbol": symbol, "side": side, "qty": qty, "price": price, "reduce_only": reduce_only,
                            "filled": 0.0, "status": "ACK"}
        await self._check_orders()
        return oid

    async def cancel(self, symbol: str, order_id: str) -> bool:
        o = self.orders.get(order_id)
        if not o or o["status"] != "ACK":
            return False
        o["status"] = "CANCELLED"
        return True

    async def order_fill(self, order_id: str) -> tuple[float, float]:
        await self._check_orders()
        o = self.orders.get(order_id)
        return (o["filled"], o["price"]) if o and o["filled"] else (0.0, 0.0)

    async def _check_orders(self) -> None:
        """A resting order fills in full once the last trade price reaches it."""
        if not any(o["status"] == "ACK" for o in self.orders.values()):
            return
        prices = await self.last_prices()
        for o in self.orders.values():
            px = prices.get(o["symbol"])
            if o["status"] != "ACK" or px is None:
                continue
            if px <= o["price"] if o["side"] == "BUY" else px >= o["price"]:
                o["filled"] = self._execute(o["symbol"], o["side"], o["qty"], o["price"], o["reduce_only"])
                o["status"] = "FILLED"
        self._save()

    async def resting_stops(self, symbol: str) -> list[RestingStop]:
        return [RestingStop(sid, s["side"], s["kind"], s["qty"], s["trigger"])
                for sid, s in self.stops.items() if s["symbol"] == symbol]

    async def place_stop(self, symbol: str, side: str, kind: str, qty: float, trigger: float) -> str | None:
        if kind == "STOP_LOSS":
            # Like QFEX: stops can only reduce the position, so a stop loss on top of others that
            # already cover it is refused.
            held = abs(self.pos.get(symbol, {}).get("qty", 0.0))
            others = sum(s["qty"] for s in self.stops.values()
                         if s["symbol"] == symbol and s["kind"] == kind and s["side"] == side)
            if others + qty > held + 1e-9:
                return None
        sid = f"paper-stop-{uuid.uuid4().hex[:12]}"
        self.stops[sid] = {"symbol": symbol, "side": side, "kind": kind, "qty": qty, "trigger": trigger}
        self._save()
        return sid

    async def modify_stop(self, stop_id: str, symbol: str, side: str, kind: str, qty: float, trigger: float) -> str | None:
        if stop_id not in self.stops:
            return None
        self.stops[stop_id].update(qty=qty, trigger=trigger)
        self._save()
        return stop_id

    async def cancel_stop(self, stop_id: str) -> bool:
        self._save()
        return self.stops.pop(stop_id, None) is not None

    async def tick(self) -> None:
        await self._check_orders()
        prices = await self.last_prices()
        for sid, s in list(self.stops.items()):
            px = prices.get(s["symbol"])
            if px is None:
                continue
            selling = s["side"] == "SELL"  # closing a long
            if s["kind"] == "STOP_LOSS":
                hit = px <= s["trigger"] if selling else px >= s["trigger"]
            else:
                hit = px >= s["trigger"] if selling else px <= s["trigger"]
            if hit:
                self._execute(s["symbol"], s["side"], s["qty"], px, True)
                del self.stops[sid]
        self._save()

    # -- internals -------------------------------------------------------------
    def _execute(self, symbol: str, side: str, qty: float, px: float, reduce_only: bool) -> float:
        signed = qty if side == "BUY" else -qty
        p = self.pos.get(symbol, {"qty": 0.0, "avg": px, "lev": self.leverage.get(symbol, 1.0)})
        cur = p["qty"]
        if reduce_only:
            if cur == 0 or (cur > 0) == (signed > 0):
                return 0.0
            signed = max(signed, -cur) if cur > 0 else min(signed, -cur)
        if cur == 0 or (cur > 0) == (signed > 0):  # open / add
            new = cur + signed
            p["avg"] = (abs(cur) * p["avg"] + abs(signed) * px) / abs(new)
            p["qty"] = new
        else:  # reduce / flip
            closing = min(abs(signed), abs(cur))
            self.cash += closing * (px - p["avg"]) * (1 if cur > 0 else -1)
            p["qty"] = cur + signed
            if p["qty"] and (p["qty"] > 0) != (cur > 0):
                p["avg"] = px
        if abs(p["qty"]) < 1e-12:
            self.pos.pop(symbol, None)
        else:
            self.pos[symbol] = p
        return abs(signed)
