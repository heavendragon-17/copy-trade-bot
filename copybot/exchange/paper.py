"""Dry-run exchange: real QFEX prices, simulated fills, no orders sent."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from .base import Fill, QfexPublic


class PaperExchange:
    def __init__(self, public: QfexPublic, start_balance: float, state_file: str | Path | None = None):
        self.public = public
        self.state_file = Path(state_file) if state_file else None
        self.cash = start_balance  # deposit + realised pnl
        self.pos: dict[str, dict] = {}  # symbol -> {"qty": signed, "avg": price, "lev": x}
        self.leverage: dict[str, float] = {}
        self.limits: dict[str, dict] = {}  # order_id -> order
        self.stops: dict[str, dict] = {}  # stop_id -> order
        self.filled: dict[str, float] = {}
        self._prices: dict[str, float] = {}
        self._prices_at = 0.0
        self._load()

    # -- persistence -----------------------------------------------------------
    def _load(self) -> None:
        if self.state_file and self.state_file.exists():
            d = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.cash, self.pos = d["cash"], d["pos"]
            self.limits, self.stops = d.get("limits", {}), d.get("stops", {})
            self.filled, self.leverage = d.get("filled", {}), d.get("leverage", {})

    def _save(self) -> None:
        if self.state_file:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps({
                "cash": self.cash, "pos": self.pos, "limits": self.limits, "stops": self.stops,
                "filled": self.filled, "leverage": self.leverage,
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
        return None  # nothing outside the bot touches paper orders

    async def positions(self) -> dict[str, float]:
        return {s: p["qty"] for s, p in self.pos.items() if p["qty"]}

    async def set_leverage(self, symbol: str, leverage: float) -> None:
        self.leverage[symbol] = leverage

    async def ioc(self, symbol: str, side: str, qty: float, limit_price: float, reduce_only: bool) -> Fill:
        px = (await self.last_prices()).get(symbol)
        if px is None:
            return Fill(0, 0, "NO_PRICE")
        if (side == "BUY" and px > limit_price) or (side == "SELL" and px < limit_price):
            return Fill(0, 0, "IOC_CANCELLED")
        if reduce_only and qty > abs(self.pos.get(symbol, {}).get("qty", 0.0)) + 1e-9:
            # Be as strict as an exchange may be: reject a reduce-only order bigger than the position.
            return Fill(0, 0, "REJECTED_REDUCE_ONLY")
        filled = self._execute(symbol, side, qty, px, reduce_only)
        self._save()
        return Fill(filled, px, "FILLED" if filled else "REJECTED")

    async def place_limit(self, symbol: str, side: str, qty: float, price: float) -> str | None:
        oid = f"paper-{uuid.uuid4().hex[:12]}"
        self.limits[oid] = {"symbol": symbol, "side": side, "qty": qty, "price": price}
        self.filled[oid] = 0.0
        self._save()
        return oid

    async def limit_filled(self, symbol: str, order_id: str) -> float:
        return self.filled.get(order_id, 0.0)

    async def cancel(self, symbol: str, order_id: str) -> bool:
        self._save()
        return self.limits.pop(order_id, None) is not None

    async def place_stop(self, symbol: str, side: str, kind: str, qty: float, trigger: float) -> str | None:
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
        prices = await self.last_prices()
        for oid, o in list(self.limits.items()):
            px = prices.get(o["symbol"])
            if px is None:
                continue
            if (o["side"] == "BUY" and px <= o["price"]) or (o["side"] == "SELL" and px >= o["price"]):
                left = o["qty"] - self.filled[oid]
                self._execute(o["symbol"], o["side"], left, o["price"], False)
                self.filled[oid] += left
                del self.limits[oid]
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
