"""How orders are worked on QFEX: capped taker orders, a patient close, and a log of every fill.

Taker orders are limit orders that fill right away (IOC) at most max_slippage_bps past the
best bid/ask read just before sending. They never sweep into a thin book; what the book
cannot fill within the cap is retried on a fresh book after retry_seconds, never at a worse
price than the first cap, and only for what the earlier tries really left unfilled. Exits can then
finish with a plain market order so a position is never left open.

The patient close (the /close command without "now") rests a limit order at the best
price on its own side of the book, moves it when someone else posts a better price, and
takes whatever is left once patient_close_seconds run out or when told to hurry.
"""
from __future__ import annotations

import asyncio
import csv
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .config import ExecutionCfg
from .exchange.base import Book, Exchange
from .symbols import SymbolInfo

log = logging.getLogger(__name__)

DEAD = {"CANCELLED", "CANCELLED_STP", "EXPIRED", "REJECTED", "FILLED"}


@dataclass
class ExecResult:
    side: str
    wanted: float
    qty: float = 0.0
    cost: float = 0.0  # sum of qty * price
    status: str = "NOT_SENT"
    bid: float | None = None  # book when the order was sent
    ask: float | None = None
    limit: float | None = None  # first capped price used
    maker_qty: float = 0.0  # filled by the resting order of a patient close
    market_qty: float = 0.0  # filled by the market-order fallback
    started: float = field(default_factory=time.time)

    @property
    def avg_price(self) -> float:
        return self.cost / self.qty if self.qty else 0.0

    @property
    def mid(self) -> float | None:
        if self.bid is not None and self.ask is not None:
            return (self.bid + self.ask) / 2
        return self.bid if self.bid is not None else self.ask

    def slip_bps(self, ref: float | None = None) -> float | None:
        """Cost against `ref` (default: the mid when the order was sent), in bp. Positive = paid more than ref."""
        ref = ref if ref else self.mid
        if not ref or not self.qty:
            return None
        diff = self.avg_price - ref if self.side == "BUY" else ref - self.avg_price
        return diff / ref * 1e4

    def add(self, qty: float, price: float) -> None:
        self.qty += qty
        self.cost += qty * price

    def note(self) -> str:
        """Short text for reports: "slip +2.1 bp" plus how it was filled when it wasn't plain."""
        parts = []
        s = self.slip_bps()
        if s is not None:
            parts.append(f"slip {s:+.1f} bp vs mid")
        if self.maker_qty:
            parts.append(f"{self.maker_qty:g} at our resting price")
        if self.market_qty:
            parts.append(f"{self.market_qty:g} at market")
        return ", ".join(parts)


class Executor:
    def __init__(self, ex: Exchange, cfg: ExecutionCfg):
        self.ex = ex
        self.cfg = cfg

    async def book(self, symbol: str) -> Book | None:
        try:
            b = await self.ex.orderbook(symbol)
        except Exception:  # noqa: BLE001 - treated as "no book"; callers fall back
            log.warning("Could not read the %s order book", symbol, exc_info=True)
            return None
        return b if b and b.bids and b.asks else None

    def cap_price(self, info: SymbolInfo, side: str, book: Book) -> float:
        touch = book.touch(side)
        f = self.cfg.max_slippage_bps / 1e4
        return info.round_price(touch * (1 + f) if side == "BUY" else touch * (1 - f))

    async def take(self, info: SymbolInfo, side: str, qty: float, reduce_only: bool, *,
                   finish_at_market: bool, book: Book | None = None, ref_price: float = 0.0) -> ExecResult:
        """Capped taker order, retried on a fresh book; optionally finished at market.

        The cap is measured from the best bid/ask of the first book, so it bounds walking the book,
        not the spread: entries (reduce_only False) skip a book wider than max_spread_bps instead.
        A retry may use a better price when the book moved our way, but never a worse one than the
        first cap: in a thin book each retry would otherwise start from the hole the last one left
        (NET, 4 Dec: 10 bp cap, filled 53 bp from mid). What the cap leaves unfilled stays unfilled.
        """
        res = ExecResult(side=side, wanted=qty)
        book = book or await self.book(info.symbol)
        if book:
            res.bid, res.ask = book.bid, book.ask
            spread = (book.ask - book.bid) / book.mid * 1e4
            if not reduce_only and self.cfg.max_spread_bps and spread > self.cfg.max_spread_bps:
                res.status = f"spread {spread:.0f} bp is wider than max_spread_bps {self.cfg.max_spread_bps:g}"
                return res
        sent: dict[str, tuple[float, float]] = {}  # order id -> (qty, cost) counted for that attempt

        async def late_fills() -> None:
            """Count fills that were reported only after their attempt was booked, so they are not sent again."""
            for oid, (q0, c0) in list(sent.items()):
                try:
                    q, px = await self.ex.order_fill(oid)
                except Exception:  # noqa: BLE001 - keep what was counted
                    continue
                if q > q0 + info.half_lot:
                    log.warning("%s: %g more filled on an earlier attempt than first reported", info.symbol, q - q0)
                    res.qty, res.cost = res.qty + q - q0, res.cost + q * px - c0
                    sent[oid] = (q, q * px)

        for attempt in range(1 + max(0, self.cfg.retries)):
            if info.floor_qty(qty - res.qty) <= 0:
                break
            if attempt:
                await asyncio.sleep(self.cfg.retry_seconds)
                await late_fills()
                book = await self.book(info.symbol)
            left = info.floor_qty(qty - res.qty)
            if left <= 0 or not book:
                break
            limit = self.cap_price(info, side, book)
            if res.limit is not None:
                limit = min(limit, res.limit) if side == "BUY" else max(limit, res.limit)
            res.limit = res.limit or limit
            f = await self.ex.limit_ioc(info.symbol, side, left, limit, reduce_only)
            res.status = f.status
            if f.qty > 0:
                res.add(f.qty, f.avg_price)
            if f.order_id:
                sent[f.order_id] = (f.qty, f.qty * f.avg_price)
            if f.status.startswith(("ERROR", "REJECTED")):
                break
        await late_fills()
        left = info.floor_qty(qty - res.qty)
        if left > 0 and (finish_at_market or res.bid is None):
            if res.bid is None:
                log.warning("No %s order book: sending a plain market order", info.symbol)
            f = await self.ex.market(info.symbol, side, left, reduce_only, ref_price or res.mid or 0.0)
            res.status = f.status
            if f.qty > 0:
                res.add(f.qty, f.avg_price)
                res.market_qty += f.qty
        return res

    def maker_price(self, info: SymbolInfo, side: str, book: Book) -> float | None:
        """Best price on our own side of the book, one tick better when the spread leaves room."""
        tick = float(info.tick)
        if side == "SELL":
            px = book.ask - tick if book.ask - book.bid > tick * 1.5 else book.ask
        else:
            px = book.bid + tick if book.ask - book.bid > tick * 1.5 else book.bid
        return info.round_price(px) if px and px > 0 else None

    async def patient(self, info: SymbolInfo, side: str, qty: float, reduce_only: bool, *,
                      seconds: float, hurry: Callable[[], bool]) -> ExecResult:
        """Rest a limit order at the best price, then take what is left (see the module docstring)."""
        res = ExecResult(side=side, wanted=qty)
        first = await self.book(info.symbol)
        if first:
            res.bid, res.ask = first.bid, first.ask
        orders: list[str] = []
        oid: str | None = None
        our_px: float | None = None
        deadline = time.monotonic() + seconds

        async def filled() -> float:
            return sum([(await self.ex.order_fill(o))[0] for o in orders])

        try:
            while time.monotonic() < deadline and not hurry():
                left = info.floor_qty(qty - await filled())
                if left <= 0:
                    break
                book = await self.book(info.symbol)
                if book:
                    undercut = our_px is not None and (book.ask < our_px if side == "SELL" else book.bid > our_px)
                    dead = oid is not None and await self.ex.order_status(oid) in DEAD
                    if oid and (undercut or dead):
                        if not dead:
                            await self.ex.cancel(info.symbol, oid)
                            await asyncio.sleep(0.3)  # let fills that raced the cancel arrive before sizing the next one
                        oid = None
                    if oid is None:
                        left = info.floor_qty(qty - await filled())
                        our_px = self.maker_price(info, side, book)
                        if left > 0 and our_px:
                            oid = await self.ex.place_limit(info.symbol, side, left, our_px, reduce_only)
                            if oid:
                                orders.append(oid)
                await asyncio.sleep(max(0.0, min(self.cfg.requote_seconds, deadline - time.monotonic())))
        finally:
            if oid and await self.ex.order_status(oid) not in DEAD:
                await self.ex.cancel(info.symbol, oid)
                await asyncio.sleep(0.5)  # fills that raced the cancel
        for o in orders:
            q, px = await self.ex.order_fill(o)
            if q:
                res.add(q, px)
        res.maker_qty = res.qty
        res.status = "FILLED" if info.floor_qty(qty - res.qty) <= 0 else res.status
        left = info.floor_qty(qty - res.qty)
        if left > 0:
            rest = await self.take(info, side, left, reduce_only, finish_at_market=True)
            res.add(rest.qty, rest.avg_price)
            res.market_qty += rest.market_qty
            res.status = rest.status
            if res.bid is None:
                res.bid, res.ask = rest.bid, rest.ask
        return res


class FillLog:
    """data/fills.csv: one row per order, to see where slippage comes from."""

    COLUMNS = ["time_utc", "symbol", "side", "purpose", "msg_id", "signal_price", "signal_age_s", "bid", "ask", "mid",
               "limit", "wanted", "filled", "avg_price", "slip_bps_vs_mid", "slip_bps_vs_signal", "maker_qty",
               "market_qty", "seconds", "status"]

    def __init__(self, path: str | None):
        self.path = Path(path) if path else None

    def write(self, symbol: str, res: ExecResult, purpose: str, msg_id: int | None = None,
              signal_price: float | None = None, signal_at: datetime | None = None) -> None:
        if not self.path:
            return
        now = datetime.now(timezone.utc)
        r = lambda v, n=6: "" if v is None else round(v, n)  # noqa: E731
        row = {
            "time_utc": now.strftime("%Y-%m-%d %H:%M:%S"), "symbol": symbol, "side": res.side, "purpose": purpose,
            "msg_id": msg_id or "", "signal_price": r(signal_price),
            "signal_age_s": r((now - signal_at).total_seconds(), 1) if signal_at else "",
            "bid": r(res.bid), "ask": r(res.ask), "mid": r(res.mid), "limit": r(res.limit), "wanted": r(res.wanted),
            "filled": r(res.qty), "avg_price": r(res.avg_price if res.qty else None),
            "slip_bps_vs_mid": r(res.slip_bps(), 2), "slip_bps_vs_signal": r(res.slip_bps(signal_price) if signal_price else None, 2),
            "maker_qty": r(res.maker_qty), "market_qty": r(res.market_qty), "seconds": r(time.time() - res.started, 2),
            "status": res.status,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            new = not self.path.exists()
            with self.path.open("a", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=self.COLUMNS)
                if new:
                    w.writeheader()
                w.writerow(row)
        except OSError:
            log.warning("Could not write %s", self.path, exc_info=True)
