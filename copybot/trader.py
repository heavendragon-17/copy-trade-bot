"""Turn parsed actions into QFEX orders, with sizing and safety checks."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .config import Config
from .exchange.base import Book, Exchange, RestingStop
from .execution import ExecResult, Executor, FillLog
from .models import Action, ClosePosition, ManagePosition, OpenPosition, ResizePosition, Skipped
from .state import Position, StateStore, TpOrder
from .symbols import SymbolBook, SymbolInfo

log = logging.getLogger(__name__)

# Buttons shown under a report: rows of (label, callback data). Only the control bot draws them.
Buttons = list[list[tuple[str, str]]]
Notify = Callable[[str, Buttons | None], Awaitable[object]]

MAX_STOP_DISTANCE = 0.25  # a stop further than 25% from price is assumed to be for another symbol
# Order statuses meaning "gone without filling" (e.g. cancelled by hand or by another connection).
DEAD_STATUSES = {"CANCELLED", "CANCELLED_STP", "EXPIRED", "REJECTED"}


@dataclass
class _CloseJob:
    """A patient /close in progress (it runs without holding the trader lock)."""

    hurry: bool = False  # take the rest at market now
    done: asyncio.Event = field(default_factory=asyncio.Event)


def close_data(pos: Position, pct: int, now: bool) -> str:
    """Callback data of a Close button: c|SYMBOL|PCT|n(ow) or p(atient)|opened_at."""
    return f"c|{pos.symbol}|{pct}|{'n' if now else 'p'}|{int(pos.opened_at)}"


class Trader:
    def __init__(self, cfg: Config, exchange: Exchange, book: SymbolBook, store: StateStore,
                 notify: Notify | None = None):
        self.cfg = cfg
        self.ex = exchange
        self.book = book
        self.store = store
        self.notify = notify
        self.positions: dict[str, Position] = store.load()
        self.exec = Executor(exchange, cfg.execution)
        self.fills = FillLog(cfg.execution.fills_log or None)
        self._closing: dict[str, _CloseJob] = {}
        self._leverage_set: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._prices: dict[str, float] = {}
        self._prices_at = 0.0
        self.tag = "" if cfg.live else "[DRY RUN] "

    # -- entry points ----------------------------------------------------------
    async def handle(self, actions: list[Action]) -> None:
        for a in actions:
            if isinstance(a, OpenPosition) and a.source == "stock_bot" and self.cfg.stock_bot.entry_delay_seconds > 0:
                asyncio.create_task(self._delayed(a, self.cfg.stock_bot.entry_delay_seconds))
                continue
            async with self._lock:
                try:
                    await self._dispatch(a)
                except Exception:  # noqa: BLE001 - one bad action must not stop the bot
                    log.exception("Failed to handle %s", a)
                    await self._report(f"⚠️ Error handling message #{a.msg_id}; see the log.")

    async def poll(self) -> None:
        async with self._lock:
            try:
                await self._poll()
            except Exception:  # noqa: BLE001
                log.exception("Poll failed")

    # -- dispatch --------------------------------------------------------------
    async def _delayed(self, a: OpenPosition, delay: float) -> None:
        log.info("Waiting %ss before entering %s %s (#%s)", delay, a.side, a.ticker, a.msg_id)
        await asyncio.sleep(delay)
        await self.handle_now(a)

    async def handle_now(self, a: Action) -> None:
        async with self._lock:
            try:
                await self._dispatch(a)
            except Exception:  # noqa: BLE001
                log.exception("Failed to handle %s", a)

    async def _dispatch(self, a: Action) -> None:
        if not isinstance(a, Skipped):
            info = self._info(a.ticker)
            job = self._closing.get(info.symbol) if info else None
            if job:  # a patient /close is working this symbol: finish it at market, then handle this
                job.hurry = True
                asyncio.create_task(self._after_close(job, a))
                return
        if isinstance(a, Skipped):
            log.info("Skip #%s: %s", a.msg_id, a.reason)
        elif isinstance(a, OpenPosition):
            await self._open(a)
        elif isinstance(a, ClosePosition):
            await self._close(a)
        elif isinstance(a, ResizePosition):
            await self._resize(a)
        elif isinstance(a, ManagePosition):
            await self._manage(a)

    async def _after_close(self, job: _CloseJob, a: Action) -> None:
        await job.done.wait()
        await self.handle_now(a)

    # -- helpers ---------------------------------------------------------------
    async def _report(self, text: str, buttons: Buttons | None = None) -> None:
        text = self.tag + text
        log.info(text)
        if self.notify:
            try:
                await self.notify(text, buttons)
            except Exception:  # noqa: BLE001
                log.warning("Could not send notification", exc_info=True)

    @staticmethod
    def close_buttons(pos: Position) -> Buttons:
        return [[("Close 50%", close_data(pos, 50, False)), ("Close all", close_data(pos, 100, False)),
                 ("Close now", close_data(pos, 100, True))]]

    async def _skip(self, a: Action, reason: str) -> None:
        await self._report(f"⏭ Not copying #{a.msg_id} ({getattr(a, 'ticker', '')}): {reason}")

    async def _price(self, symbol: str) -> float | None:
        if time.monotonic() - self._prices_at > 3:
            self._prices = await self.ex.last_prices()
            self._prices_at = time.monotonic()
        return self._prices.get(symbol)

    def _save(self) -> None:
        self.store.save(self.positions)

    def _info(self, ticker: str | None) -> SymbolInfo | None:
        return self.book.resolve(ticker) if ticker else None

    def _position_for(self, ticker: str | None) -> Position | None:
        info = self._info(ticker)
        return self.positions.get(info.symbol) if info else None

    async def _ensure_leverage(self, symbol: str, lev: float) -> None:
        if self._leverage_set.get(symbol) != lev:
            await self.ex.set_leverage(symbol, lev)
            self._leverage_set[symbol] = lev

    @staticmethod
    def _deviation_pct(price: float, ref: float) -> float:
        return abs(price - ref) / ref * 100

    @staticmethod
    def _valid_stop(pos_long: bool, stop: float, price: float) -> bool:
        """Right side of the price, and close enough to plausibly belong to this symbol."""
        ok_side = stop < price if pos_long else stop > price
        return ok_side and abs(stop - price) / price <= MAX_STOP_DISTANCE

    async def _pick_position(self, a: ManagePosition) -> Position | None:
        """For an implied symbol, the most recent symbol that a quoted price level fits.

        Symbols the bot does not hold count too: "tp ở 416" right after talk about TSLA (at 418)
        is about TSLA even if the bot skipped that call, and must not land on an older AAPL position.
        """
        level = a.stop_loss if a.stop_loss is not None else a.take_profit
        if level is not None and len(a.candidates) > 1:
            for t in a.candidates:
                info = self._info(t)
                if not info:
                    continue
                pos = self.positions.get(info.symbol)
                if not pos:
                    price = await self._price(info.symbol)
                    if price and abs(level - price) / price <= MAX_STOP_DISTANCE:
                        return None  # about a symbol the bot doesn't hold
                    continue
                price = await self._price(pos.symbol) or pos.entry_price
                fits = (self._valid_stop(pos.is_long, level, price) if a.stop_loss is not None
                        else self._valid_tp(pos.is_long, level, pos.entry_price))
                if fits:
                    return pos
        return self._position_for(a.ticker)

    @staticmethod
    def _valid_tp(pos_long: bool, tp: float, entry: float) -> bool:
        if not entry:
            return False
        ok_side = tp > entry if pos_long else tp < entry
        return ok_side and abs(tp - entry) / entry <= 0.5

    # -- open ------------------------------------------------------------------
    async def _open(self, a: OpenPosition) -> None:
        info = self._info(a.ticker)
        if not info:
            return await self._skip(a, f"no QFEX market for '{a.ticker}' (map it under symbols: in config.yaml)")
        if info.status != "ACTIVE":
            return await self._skip(a, f"{info.symbol} is {info.status}")
        if info.symbol in self.positions:
            return await self._skip(a, f"already have a {self.positions[info.symbol].side} {info.symbol} position from the bot")
        if len(self.positions) >= self.cfg.risk.max_open_positions:
            return await self._skip(a, f"max_open_positions ({self.cfg.risk.max_open_positions}) reached")

        is_long = a.side == "long"
        lev = min(self.cfg.risk.leverage, info.max_leverage)
        # Everything the order needs, read at once: one round-trip to QFEX instead of four in a row.
        book, equity, balance, _ = await asyncio.gather(
            self.exec.book(info.symbol), self.ex.equity(), self.ex.balance(), self._ensure_leverage(info.symbol, lev))
        price = book.mid if book else await self._price(info.symbol)
        if not price:
            return await self._skip(a, f"no QFEX price for {info.symbol}")
        ref = a.ref_price
        if a.entry_low is not None and a.entry_high is not None:
            ref = min(max(price, a.entry_low), a.entry_high)  # nearest point of the entry zone
        if ref and self._deviation_pct(price, ref) > self.cfg.risk.max_price_deviation_pct:
            return await self._skip(a, f"QFEX {info.symbol} is at {price:g}, {self._deviation_pct(price, ref):.1f}% from the signal's {ref} "
                                       f"(max {self.cfg.risk.max_price_deviation_pct}%)")
        chase = self.cfg.risk.max_chase_pct
        if chase and a.ref_price and a.entry_type != "limit":
            ran = (price - a.ref_price) / a.ref_price * 100 * (1 if is_long else -1)
            if ran > chase:
                return await self._skip(a, f"{info.symbol} already ran {ran:.1f}% past the signal's {a.ref_price:g} "
                                           f"(now {price:g}; max_chase_pct {chase:g}%)")

        # Stop loss
        sl_price, sl_pct = a.stop_loss, a.stop_loss_pct
        if sl_price is None and sl_pct is None:
            sl_pct = self.cfg.stock_bot.stop_loss_pct if a.source == "stock_bot" else self.cfg.manual.default_stop_loss_pct
        if sl_price is not None and not self._valid_stop(is_long, sl_price, price):
            return await self._skip(a, f"stop loss {sl_price} does not fit {info.symbol} at {price} "
                                       f"(wrong side, or more than {MAX_STOP_DISTANCE:.0%} away)")

        # Market now, or wait for the price to reach the caller's entry zone (then market)
        use_limit = False
        limit_px = None
        if a.entry_type == "limit" and a.entry_low is not None:
            tol = self.cfg.manual.entry_tolerance_pct / 100
            at_entry = price <= a.entry_high * (1 + tol) if is_long else price >= a.entry_low * (1 - tol)
            if not at_entry:
                use_limit = True
                limit_px = info.round_price(a.entry_high if is_long else a.entry_low)
        entry_px = limit_px or price

        # Size: position value as % of account equity. Leverage only decides how much margin it ties up.
        size_pct = self._size_pct(a)
        stop_dist = abs(entry_px - sl_price) / entry_px if sl_price is not None else (sl_pct / 100 if sl_pct else None)
        notional, notes = self._fit_notional(equity * size_pct / 100, equity, lev, stop_dist, balance)
        qty = info.floor_qty(notional / entry_px)
        if qty < float(info.min_qty):
            return await self._skip(a, f"size {qty} is below the {info.symbol} minimum {info.min_qty} "
                                       f"(${notional:,.0f} of ${equity:,.0f} equity{'; ' + '; '.join(notes) if notes else ''})")
        size_note = (f"${qty * entry_px:,.0f} = {qty * entry_px / equity * 100:.0f}% of ${equity:,.0f} equity, {lev:g}x"
                     + (f" ({'; '.join(notes)})" if notes else ""))

        pos = Position(symbol=info.symbol, ticker=a.ticker, side=a.side, source=a.source, msg_id=a.msg_id,
                       opened_at=time.time(), margin=qty * entry_px / lev, leverage=lev,
                       sl_price=sl_price, sl_pct=sl_pct, tp_prices=list(a.take_profits))
        tier = f" {a.tier.upper()}" if a.tier else ""
        if a.source == "stock_bot" and a.tier not in self.cfg.stock_bot.tier_size_pct:
            tier += f" ⚠️ no single known tier in the signal, sized at the default {self.cfg.stock_bot.size_pct:g}%"
        if use_limit:
            pos.pending_price, pos.pending_qty = limit_px, qty
            pos.pending_expires = time.time() + self.cfg.manual.limit_order_ttl_minutes * 60
            pos.entry_price = limit_px
            self.positions[info.symbol] = pos
            self._save()
            return await self._report(
                f"🕒 WAITING to {a.side.upper()} {info.symbol} {qty:g} at market once it reaches {limit_px} (now {price})"
                f" · SL {sl_price or f'{sl_pct}%'} · TP {a.take_profits or '-'} · {size_note} · {a.source}{tier} #{a.msg_id}")

        res = await self._enter(pos, qty, book, a)
        if res:
            await self._report(
                f"✅ OPEN {a.side.upper()} {info.symbol} {pos.qty:g} @ {pos.entry_price:g} · {size_note}"
                f" · SL {pos.sl_price if pos.sl_price else '-'} · TP {pos.tp_prices or '-'} · {a.source}{tier} #{a.msg_id}"
                f"{self._fill_note(res, qty, info)}", self.close_buttons(pos))

    def _fill_note(self, res: ExecResult, wanted: float, info: SymbolInfo) -> str:
        note = res.note()
        out = f" · {note}" if note else ""
        if wanted - res.qty > info.half_lot:
            out += f" · ⚠️ filled {res.qty:g} of {wanted:g}: the book had no more within {self.cfg.execution.max_slippage_bps:g} bp"
        return out

    async def _enter(self, pos: Position, qty: float, book: Book | None, signal: OpenPosition | None) -> ExecResult | None:
        """Capped taker entry, then the protective stop and take-profit orders. None if nothing filled."""
        info = self.book.by_symbol[pos.symbol]
        zone = pos.pending_price
        res = await self.exec.take(info, pos.entry_side, qty, reduce_only=False, finish_at_market=False, book=book)
        self.fills.write(pos.symbol, res, "zone entry" if zone is not None else "open", pos.msg_id,
                         signal.ref_price if signal else zone, signal.at if signal else None)
        if res.qty <= 0:
            why = (f"nothing on the book within {self.cfg.execution.max_slippage_bps:g} bp of the best price"
                   if res.status.startswith("IOC") else res.status)
            await self._report(f"⏭ {pos.symbol} entry not filled ({why}) · #{pos.msg_id}")
            self.positions.pop(pos.symbol, None)
            self._save()
            return None
        pos.qty = pos.orig_qty = res.qty
        pos.entry_price = res.avg_price
        pos.margin = res.qty * res.avg_price / pos.leverage
        pos.pending_price = pos.pending_expires = None
        pos.pending_qty = 0.0
        self._apply_sl_pct(pos)
        pos.tp_prices = [tp for tp in pos.tp_prices if self._valid_tp(pos.is_long, tp, pos.entry_price)]
        self.positions[pos.symbol] = pos
        self._save()
        await self._sync_orders(pos, place_tps=True)
        if zone is not None:
            await self._report(f"✅ OPEN {pos.side.upper()} {pos.symbol} {pos.qty:g} @ {pos.entry_price:g} (zone {zone:g} reached)"
                               f" · SL {pos.sl_price if pos.sl_price else '-'} · TP {pos.tp_prices or '-'} · #{pos.msg_id}"
                               f"{self._fill_note(res, qty, info)}", self.close_buttons(pos))
        return res

    # -- limit-zone calls: watch the price, enter at market -------------------
    def _has_waiting(self) -> bool:
        return any(p.waiting for p in self.positions.values())

    async def check_triggers(self) -> None:
        """Enter waiting zone calls whose price has been reached; drop expired ones."""
        if not self._has_waiting():
            return
        async with self._lock:
            try:
                await self._check_triggers()
            except Exception:  # noqa: BLE001
                log.exception("Zone check failed")

    async def _check_triggers(self) -> None:
        self._prices_at = 0  # fresh prices
        tol = self.cfg.manual.entry_tolerance_pct / 100
        for pos in [p for p in self.positions.values() if p.waiting]:
            if pos.pending_expires is not None and time.time() > pos.pending_expires:
                self.positions.pop(pos.symbol, None)
                self._save()
                await self._report(f"⌛ {pos.symbol} never reached {pos.pending_price:g}; dropped the waiting entry · #{pos.msg_id}")
                continue
            price = await self._price(pos.symbol)
            if not price:
                continue
            reached = price <= pos.pending_price * (1 + tol) if pos.is_long else price >= pos.pending_price * (1 - tol)
            if not reached:
                continue
            if pos.sl_price is not None and not self._valid_stop(pos.is_long, pos.sl_price, price):
                self.positions.pop(pos.symbol, None)
                self._save()
                await self._report(f"⏭ {pos.symbol} reached the zone but {price:g} is already past the stop {pos.sl_price:g}; dropped")
                continue
            await self._enter(pos, pos.pending_qty, None, None)

    def _size_pct(self, a: OpenPosition) -> float:
        """Position value per trade, % of equity."""
        if a.source == "stock_bot":
            sb = self.cfg.stock_bot
            pct = sb.tier_size_pct.get(a.tier or "", sb.size_pct)
        else:
            pct = self.cfg.manual.size_pct * (self.cfg.manual.small_size_factor if a.small else 1.0)
        return min(pct, self.cfg.risk.max_size_pct_per_trade)

    @staticmethod
    def _notional(pos: Position) -> float:
        return (pos.qty if pos.qty > 0 else pos.pending_qty) * pos.entry_price

    def _fit_notional(self, notional: float, equity: float, lev: float, stop_dist: float | None,
                      balance: float) -> tuple[float, list[str]]:
        """Shrink a wanted position value to the risk caps and the margin available."""
        r = self.cfg.risk
        notes: list[str] = []
        if stop_dist and r.max_loss_pct_per_trade:
            cap = equity * r.max_loss_pct_per_trade / 100 / stop_dist
            if notional > cap:
                notional = cap
                notes.append(f"cut so the {stop_dist:.1%} stop loses at most {r.max_loss_pct_per_trade:g}%")
        room = equity * r.max_total_size_pct / 100 - sum(self._notional(p) for p in self.positions.values())
        if notional > room:
            notional = max(room, 0.0)
            notes.append(f"max_total_size_pct {r.max_total_size_pct:g}% reached")
        by_margin = balance * 0.9 * lev
        if notional > by_margin:
            notional = by_margin
            notes.append("limited by available margin")
        return notional, notes

    def _apply_sl_pct(self, pos: Position) -> None:
        if pos.sl_price is None and pos.sl_pct:
            f = 1 - pos.sl_pct / 100 if pos.is_long else 1 + pos.sl_pct / 100
            info = self.book.by_symbol[pos.symbol]
            pos.sl_price = info.round_price(pos.entry_price * f)

    # -- close / reduce ----------------------------------------------------------
    async def _close(self, a: ClosePosition) -> None:
        pos = self._position_for(a.ticker)
        if not pos:
            return log.info("#%s close %s: no bot position, nothing to do", a.msg_id, a.ticker)
        if a.side and a.side != pos.side:
            return await self._skip(a, f"exit is for a {a.side} but the bot holds a {pos.side} {pos.symbol}")
        if pos.waiting:
            await self._cleanup(pos)
            return await self._report(f"❌ Dropped the waiting {pos.symbol} entry ({a.note or a.source} #{a.msg_id})")
        if not await self._refresh_from_exchange(pos, f"before {a.note or 'the close signal'} #{a.msg_id}; nothing left to close"):
            return
        await self._reduce(pos, pos.qty, f"{a.note or 'close'} #{a.msg_id}", a)

    async def _refresh_from_exchange(self, pos: Position, context: str) -> bool:
        """Bring pos.qty in line with what is actually open on QFEX before acting on it.

        A stop or take-profit may have filled since the last poll; acting on the stale size would
        send a close bigger than the position (which QFEX may reject) or over-count partials.
        Returns False when nothing is left (the position is then cleaned up).
        """
        if pos.qty <= 0:
            return True  # unfilled limit entry: nothing on the exchange to compare with yet
        try:
            held = abs((await self.ex.positions()).get(pos.symbol, 0.0))
        except Exception:  # noqa: BLE001 - fall back to the last known size; closes are reduce-only anyway
            log.warning("Could not read QFEX positions; using the last known size of %s", pos.symbol, exc_info=True)
            return True
        return await self._apply_exchange_size(pos, held, context)

    async def _apply_exchange_size(self, pos: Position, held: float, context: str = "") -> bool:
        """Record that QFEX holds less than the bot thought (a stop or take-profit filled)."""
        info = self.book.by_symbol[pos.symbol]
        if held >= pos.qty - info.half_lot:
            return True
        diff = pos.qty - held
        pos.qty = held
        pos.closed_qty += diff
        suffix = f" · {context}" if context else ""
        if held <= info.half_lot:
            await self._report(f"🏁 {pos.symbol} position already closed on QFEX (stop loss / take-profit hit){suffix}")
            await self._cleanup(pos)  # cancels any stop / take-profit orders left over
            return False
        # Take-profits fill in order: drop the ones this reduction used up.
        consumed = diff
        for tp in sorted(pos.tps, key=lambda t: t.idx):
            if tp.qty <= consumed + info.half_lot:
                consumed -= tp.qty
                pos.tps.remove(tp)
        await self._report(f"💰 {pos.symbol} take-profit filled {diff:g} on QFEX; {held:g} left{suffix}")
        if self.cfg.risk.move_sl_to_entry_after_tp1:
            price = await self._price(pos.symbol) or 0
            if (price > pos.entry_price) if pos.is_long else (price < pos.entry_price):
                pos.sl_price = pos.entry_price
        await self._sync_orders(pos)
        return True

    def _close_qty(self, pos: Position, qty: float) -> float:
        info = self.book.by_symbol[pos.symbol]
        qty = info.floor_qty(min(qty, pos.qty))
        if pos.qty - qty < float(info.min_qty):
            qty = pos.qty  # do not leave a remainder too small to trade
        return qty

    async def _reduce(self, pos: Position, qty: float, reason: str, signal: Action | None = None) -> None:
        info = self.book.by_symbol[pos.symbol]
        qty = self._close_qty(pos, qty)
        if qty <= 0:
            return
        res = await self.exec.take(info, pos.exit_side, qty, reduce_only=True,
                                   finish_at_market=self.cfg.execution.exit_market_fallback, ref_price=pos.entry_price)
        self.fills.write(pos.symbol, res, "close", getattr(signal, "msg_id", None), getattr(signal, "ref_price", None),
                         getattr(signal, "at", None))
        await self._book_exit(pos, res, reason)

    async def _book_exit(self, pos: Position, res: ExecResult, reason: str) -> None:
        """Record a closing fill: size, PnL report, then cancel or shrink the stop / take-profit orders."""
        info = self.book.by_symbol[pos.symbol]
        if res.qty <= 0:
            return await self._report(f"⚠️ Could not close {res.wanted:g} {pos.symbol} ({res.status}); it is still open, check qfex.com")
        pnl = (res.avg_price - pos.entry_price) * res.qty * (1 if pos.is_long else -1)
        pos.qty = max(0.0, pos.qty - res.qty)
        pos.closed_qty += res.qty
        done = pos.qty <= info.half_lot
        short = f" · ⚠️ only {res.qty:g} of {res.wanted:g} closed" if res.wanted - res.qty > info.half_lot else ""
        note = res.note()
        await self._report(f"{'🏁 CLOSED' if done else '💰 PARTIAL'} {pos.symbol} {res.qty:g} @ {res.avg_price:g} "
                           f"(entry {pos.entry_price:g}, PnL ${pnl:+,.2f}) · {reason}{' · ' + note if note else ''}{short}",
                           None if done else self.close_buttons(pos))
        if done:
            await self._cleanup(pos)
        else:
            self._save()
            await self._sync_orders(pos)

    async def _cleanup(self, pos: Position) -> None:
        if pos.sl_id:
            await self.ex.cancel_stop(pos.sl_id)
        for tp in pos.tps:
            if tp.id:
                await self.ex.cancel_stop(tp.id)
        self.positions.pop(pos.symbol, None)
        self._save()

    # -- resize (STOCK bot TĂNG / GIẢM) -----------------------------------------
    async def _resize(self, a: ResizePosition) -> None:
        pos = self._position_for(a.ticker)
        if not pos or pos.side != a.side or pos.qty <= 0:
            return await self._skip(a, f"resize {a.from_pct}%→{a.to_pct}% but the bot holds no {a.side} {a.ticker}")
        if not await self._refresh_from_exchange(pos, f"before STOCK bot resize #{a.msg_id}"):
            return
        info = self.book.by_symbol[pos.symbol]
        if a.to_pct < a.from_pct:
            frac = 1 - a.to_pct / a.from_pct
            return await self._reduce(pos, pos.qty * frac, f"STOCK bot reduce {a.from_pct}%→{a.to_pct}% #{a.msg_id}", a)
        book, equity, balance = await asyncio.gather(self.exec.book(pos.symbol), self.ex.equity(), self.ex.balance())
        price = book.mid if book else await self._price(pos.symbol)
        if not price:
            return
        # Scale the position like the signal does (1.7% → 5.0% = ×2.9), within the per-trade cap.
        current = pos.qty * price
        target = min(current * a.to_pct / a.from_pct, equity * self.cfg.risk.max_size_pct_per_trade / 100)
        stop_dist = abs(price - pos.sl_price) / price if pos.sl_price else None
        add, notes = self._fit_notional(max(0.0, target - current), equity, pos.leverage, None, balance)
        if stop_dist and self.cfg.risk.max_loss_pct_per_trade:
            add = min(add, max(0.0, equity * self.cfg.risk.max_loss_pct_per_trade / 100 / stop_dist - current))
        qty = info.floor_qty(add / price)
        if qty < float(info.min_qty):
            return await self._skip(a, f"increase {a.from_pct}%→{a.to_pct}% too small to trade, or already at the size caps "
                                       f"{'; '.join(notes)}".rstrip())
        res = await self.exec.take(info, pos.entry_side, qty, reduce_only=False, finish_at_market=False, book=book)
        self.fills.write(pos.symbol, res, "add", a.msg_id, a.ref_price, a.at)
        if res.qty <= 0:
            return await self._skip(a, f"add order not filled ({res.status})")
        pos.entry_price = (pos.entry_price * pos.qty + res.avg_price * res.qty) / (pos.qty + res.qty)
        pos.qty += res.qty
        pos.orig_qty += res.qty
        pos.margin += res.qty * res.avg_price / pos.leverage
        self._save()
        await self._sync_orders(pos)
        await self._report(f"➕ ADD {pos.symbol} {res.qty:g} @ {res.avg_price:g} → {pos.qty:g} total · STOCK bot "
                           f"{a.from_pct}%→{a.to_pct}% #{a.msg_id}{self._fill_note(res, qty, info)}", self.close_buttons(pos))

    # -- caller follow-ups ------------------------------------------------------
    async def _manage(self, a: ManagePosition) -> None:
        pos = await self._pick_position(a)
        if not pos:
            return log.info("#%s follow-up for %s: no bot position, nothing to do", a.msg_id, a.ticker)
        if not await self._refresh_from_exchange(pos, f"before caller follow-up #{a.msg_id}"):
            return
        price = await self._price(pos.symbol) or pos.entry_price
        filled = pos.qty > 0

        if a.partial and filled:
            frac = a.close_fraction or self.cfg.manual.tp1_close_fraction
            to_close = frac * pos.orig_qty - pos.closed_qty
            if to_close > self.book.by_symbol[pos.symbol].half_lot:
                await self._reduce(pos, to_close, f"caller took {frac:.0%} profit #{a.msg_id}", a)
                if pos.symbol not in self.positions:
                    return
            else:
                log.info("#%s partial %.0f%%: already %.0f%% closed", a.msg_id, frac * 100, pos.closed_qty / pos.orig_qty * 100)

        if a.move_sl_to_entry and filled:
            in_profit = price > pos.entry_price if pos.is_long else price < pos.entry_price
            if not in_profit:
                await self._skip(a, f"stop to breakeven: {pos.symbol} at {price} is not above/below entry {pos.entry_price}")
            elif pos.sl_price != self.book.by_symbol[pos.symbol].round_price(pos.entry_price):
                pos.sl_price = pos.entry_price  # _sync_orders rounds it to the tick
                await self._sync_orders(pos)
                await self._report(f"🛡 {pos.symbol} stop loss moved to entry {pos.entry_price:g} · #{a.msg_id}")

        if a.stop_loss is not None:
            if not self._valid_stop(pos.is_long, a.stop_loss, price):
                await self._skip(a, f"stop {a.stop_loss} is on the wrong side of {pos.symbol} price {price}")
            else:
                pos.sl_price = a.stop_loss
                await self._sync_orders(pos)
                await self._report(f"🛡 {pos.symbol} stop loss set to {a.stop_loss:g} · #{a.msg_id}")

        if a.take_profit is not None:
            if not self._valid_tp(pos.is_long, a.take_profit, pos.entry_price):
                log.info("#%s ignoring take-profit %s for %s (entry %s)", a.msg_id, a.take_profit, pos.symbol, pos.entry_price)
            elif not filled:
                if a.take_profit not in pos.tp_prices:
                    pos.tp_prices.append(a.take_profit)
                    self._save()
            else:
                await self._set_tp(pos, a.tp_index or (1 if not pos.tps else max(t.idx for t in pos.tps) + 1), a.take_profit)
                await self._report(f"🎯 {pos.symbol} take-profit {a.tp_index or ''} at {a.take_profit:g} · #{a.msg_id}")
        self._save()

    async def _set_tp(self, pos: Position, idx: int, price: float) -> None:
        info = self.book.by_symbol[pos.symbol]
        price = info.round_price(price)
        existing = next((t for t in pos.tps if t.idx == idx), None)
        others = sum(t.qty for t in pos.tps if t is not existing)
        if idx == 1:
            qty = info.floor_qty(min(pos.orig_qty * self.cfg.manual.tp1_close_fraction, pos.qty - others))
        else:
            qty = info.floor_qty(pos.qty - others)
        if qty <= 0:
            return
        if existing and existing.id:
            new_id = await self.ex.modify_stop(existing.id, pos.symbol, pos.exit_side, "TAKE_PROFIT", qty, price)
            if new_id:
                existing.id, existing.price, existing.qty = new_id, price, qty
                return
            await self.ex.cancel_stop(existing.id)
            pos.tps.remove(existing)
        elif existing:
            pos.tps.remove(existing)
        tp_id = await self.ex.place_stop(pos.symbol, pos.exit_side, "TAKE_PROFIT", qty, price)
        pos.tps.append(TpOrder(idx=idx, price=price, qty=qty, id=tp_id))
        self._save()

    # -- exchange-side protective orders ----------------------------------------
    async def _sync_orders(self, pos: Position, place_tps: bool = False) -> None:
        """Make the SL order match pos.qty / pos.sl_price; keep TP orders within pos.qty."""
        info = self.book.by_symbol[pos.symbol]
        if pos.qty <= 0:
            return
        if pos.sl_price is not None:
            # An average fill price (stop moved to entry) or a typed stop need not be on the tick,
            # and QFEX rejects such a price outright, which would leave the position with no stop.
            pos.sl_price = info.round_price(pos.sl_price)
            if pos.sl_outside:
                # Standing down for a stop placed outside the bot. Unless that stop is seen to be gone
                # (not merely unreadable), leave it in charge and send nothing.
                outside = await self._outside_stops(pos)
                if outside is not None and not self._covered(pos, outside):
                    pos.sl_outside = False
                    await self._report(f"⚠️ {pos.symbol}: the stop loss placed outside the bot is gone; "
                                       f"placing the bot's own at {pos.sl_price:g}")
            if not pos.sl_outside:
                await self._place_sl(pos)

        if place_tps and pos.tp_prices and not pos.tps:
            # TP1 closes tp1_close_fraction; later TPs split the rest. A single TP leaves the
            # rest running (the caller usually moves the stop to entry after TP1).
            prices = pos.tp_prices
            first = info.floor_qty(pos.qty * self.cfg.manual.tp1_close_fraction)
            plan = [first]
            if len(prices) > 1:
                rest = pos.qty - first
                each = info.floor_qty(rest / (len(prices) - 1))
                plan += [each] * (len(prices) - 2) + [info.floor_qty(rest - each * (len(prices) - 2))]
            for i, (px, q) in enumerate(zip(prices, plan), start=1):
                if q > 0:
                    px = info.round_price(px)
                    tp_id = await self.ex.place_stop(pos.symbol, pos.exit_side, "TAKE_PROFIT", q, px)
                    pos.tps.append(TpOrder(idx=i, price=px, qty=q, id=tp_id))

        # Shrink take-profits (last first) if the position is now smaller than they add up to.
        excess = sum(t.qty for t in pos.tps) - pos.qty
        for tp in sorted(pos.tps, key=lambda t: -t.idx):
            if excess <= info.half_lot:
                break
            new_q = info.floor_qty(tp.qty - excess)
            if new_q <= 0:
                if tp.id:
                    await self.ex.cancel_stop(tp.id)
                excess -= tp.qty
                pos.tps.remove(tp)
            else:
                if tp.id:
                    tp.id = await self.ex.modify_stop(tp.id, pos.symbol, pos.exit_side, "TAKE_PROFIT", new_q, tp.price) or tp.id
                excess -= tp.qty - new_q
                tp.qty = new_q
        self._save()

    async def _place_sl(self, pos: Position) -> None:
        if pos.sl_id:
            new_id = await self.ex.modify_stop(pos.sl_id, pos.symbol, pos.exit_side, "STOP_LOSS", pos.qty, pos.sl_price)
            if new_id is None:  # modify failed: replace it
                await self.ex.cancel_stop(pos.sl_id)
                new_id = await self.ex.place_stop(pos.symbol, pos.exit_side, "STOP_LOSS", pos.qty, pos.sl_price)
            pos.sl_id = new_id
        else:
            pos.sl_id = await self.ex.place_stop(pos.symbol, pos.exit_side, "STOP_LOSS", pos.qty, pos.sl_price)
        pos.sl_qty = pos.qty
        if pos.sl_id:
            return
        # QFEX lets stops cover a position only once: with a stop loss from the QFEX UI already on
        # all of it, ours is cancelled on arrival. Retrying every poll cannot work, and QFEX's docs
        # allow it to cancel the other stop instead, so stand down and say so once.
        outside = await self._outside_stops(pos)
        if outside and self._covered(pos, outside):
            pos.sl_outside = True
            theirs = ", ".join(f"{s.qty:g} @ {s.trigger:g}" for s in outside)
            await self._report(f"🛡 {pos.symbol}: a stop loss placed outside the bot already covers this position ({theirs}), "
                               f"and QFEX refuses a second one. The bot leaves that stop in charge and will place "
                               f"its own ({pos.sl_price:g}) if it goes away.")
        else:
            await self._report(f"⚠️ Could not place the stop loss for {pos.symbol}; it will be retried")

    async def _outside_stops(self, pos: Position) -> list[RestingStop] | None:
        """Stop losses on this position's exit side that the bot did not place; None if they cannot be read."""
        try:
            stops = await self.ex.resting_stops(pos.symbol)
        except Exception:  # noqa: BLE001
            log.warning("Could not list the stop orders on %s", pos.symbol, exc_info=True)
            return None
        own = {pos.sl_id} | {t.id for t in pos.tps}
        return [s for s in stops if s.kind == "STOP_LOSS" and s.side == pos.exit_side and s.id not in own]

    def _covered(self, pos: Position, outside: list[RestingStop]) -> bool:
        return sum(s.qty for s in outside) >= pos.qty - self.book.by_symbol[pos.symbol].half_lot

    # -- periodic reconciliation ------------------------------------------------
    async def _poll(self) -> None:
        await self.ex.tick()
        if not self.positions:
            return
        if self._has_waiting():
            await self._check_triggers()  # also runs every zone_check_seconds from the app
        actual = await self.ex.positions()
        for pos in list(self.positions.values()):
            if pos.waiting or pos.symbol in self._closing:
                continue  # no order on QFEX yet / a /close is working it and books the result itself
            info = self.book.by_symbol[pos.symbol]
            held = abs(actual.get(pos.symbol, 0.0))

            if held < pos.qty - info.half_lot:  # the exchange reduced it: a TP or SL triggered
                await self._apply_exchange_size(pos, held)
                continue

            # Protective orders cancelled by something other than the bot get placed again.
            if pos.sl_id and await self.ex.order_status(pos.sl_id) in DEAD_STATUSES:
                await self._report(f"⚠️ {pos.symbol} stop loss was cancelled outside the bot; placing it again")
                pos.sl_id = None
            for tp in pos.tps:
                if tp.id and await self.ex.order_status(tp.id) in DEAD_STATUSES:
                    tp.id = await self.ex.place_stop(pos.symbol, pos.exit_side, "TAKE_PROFIT", tp.qty, tp.price)
            if pos.sl_price is not None and not pos.sl_id:
                await self._sync_orders(pos)  # (re)place a missing stop
        self._save()

    # -- commands from the control bot -------------------------------------------
    async def close_command(self, symbol: str | None, pct: float, now: bool, opened_at: int | None = None) -> None:
        """/close: `pct` % of one position (symbol) or of every position (None).

        Patient (now=False): rest at the best price for patient_close_seconds, then take the rest.
        Now: capped taker orders, finished at market.
        """
        targets = [symbol] if symbol else list(self.positions)
        if not targets:
            return await self._report("ℹ️ The bot has no open positions.")

        async def one(sym: str) -> None:
            try:
                await self._manual_close(sym, pct, now, opened_at)
            except Exception:  # noqa: BLE001
                log.exception("/close %s failed", sym)
                await self._report(f"⚠️ /close {sym} failed; see the log and check qfex.com")

        await asyncio.gather(*(one(s) for s in targets))

    async def _manual_close(self, symbol: str, pct: float, now: bool, opened_at: int | None) -> None:
        secs = self.cfg.execution.patient_close_seconds
        async with self._lock:
            pos = self.positions.get(symbol)
            if not pos or (opened_at and int(pos.opened_at) != opened_at):
                return await self._report(f"ℹ️ No bot position in {symbol} to close (already closed?)")
            job = self._closing.get(symbol)
            if job:
                if now and not job.hurry:
                    job.hurry = True
                    return await self._report(f"⏩ Finishing the {symbol} close at market now")
                return await self._report(f"ℹ️ Already closing {symbol}")
            if pos.waiting:
                await self._cleanup(pos)
                return await self._report(f"❌ Dropped the waiting {symbol} entry (/close)")
            if not await self._refresh_from_exchange(pos, "before /close"):
                return
            info = self.book.by_symbol[symbol]
            qty = self._close_qty(pos, pos.qty * pct / 100)
            if qty <= 0:
                return await self._report(f"ℹ️ {pct:g}% of {symbol} is below the minimum order size")
            if now or secs <= 0:
                res = await self.exec.take(info, pos.exit_side, qty, reduce_only=True, finish_at_market=True,
                                           ref_price=pos.entry_price)
                self.fills.write(symbol, res, "/close now")
                return await self._book_exit(pos, res, "/close now")
            job = self._closing[symbol] = _CloseJob()
            await self._report(f"⏳ Closing {qty:g} {symbol} at the best price for up to {secs:g}s, then at market. "
                               f"Tap Close now to hurry.", [[("Close now", close_data(pos, int(pct), True))]])
        res: ExecResult | None = None
        try:
            res = await self.exec.patient(info, pos.exit_side, qty, True, seconds=secs, hurry=lambda: job.hurry)
        finally:
            async with self._lock:
                self._closing.pop(symbol, None)
                try:
                    if res is not None:
                        self.fills.write(symbol, res, "/close")
                        if self.positions.get(symbol) is pos:
                            await self._book_exit(pos, res, "/close" + (" (hurried)" if job.hurry else ""))
                finally:
                    job.done.set()

    async def summary(self) -> tuple[str, Buttons]:
        """/pos: the bot's positions with live PnL, and Close buttons per position."""
        if not self.positions:
            return self.tag + "No open bot positions.", []
        self._prices_at = 0
        lines = [f"{self.tag}Equity ${await self.ex.equity():,.2f}"]
        rows: Buttons = []
        for pos in self.positions.values():
            name = self.book.by_symbol[pos.symbol].base or pos.symbol
            if pos.waiting:
                left = (pos.pending_expires - time.time()) / 60 if pos.pending_expires else 0
                lines.append(f"🕒 {pos.symbol} {pos.side.upper()} {pos.pending_qty:g} waiting for {pos.pending_price:g} "
                             f"({left:.0f} min left) · SL {pos.sl_price or '-'}")
                rows.append([(f"Drop {name}", close_data(pos, 100, True))])
                continue
            px = await self._price(pos.symbol) or pos.entry_price
            pnl = (px - pos.entry_price) * pos.qty * (1 if pos.is_long else -1)
            busy = " · ⏳ closing" if pos.symbol in self._closing else ""
            lines.append(f"{'🟢' if pos.is_long else '🔴'} {pos.symbol} {pos.side.upper()} {pos.qty:g} @ {pos.entry_price:g} "
                         f"· now {px:g} · PnL ${pnl:+,.2f} · SL {'placed outside the bot' if pos.sl_outside else pos.sl_price or '-'} · TP {[t.price for t in pos.tps] or '-'}{busy}")
            rows.append([(f"{name} 50%", close_data(pos, 50, False)), (f"{name} all", close_data(pos, 100, False)),
                         (f"{name} now", close_data(pos, 100, True))])
        return "\n".join(lines), rows
