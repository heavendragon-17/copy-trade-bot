"""Trader end-to-end against the paper exchange with controlled prices."""
from __future__ import annotations

import pytest

from copybot.exchange.paper import PaperExchange
from copybot.router import Router
from copybot.state import StateStore
from copybot.symbols import SymbolBook
from copybot.trader import Trader

from .conftest import REFDATA



class FakePublic:
    def __init__(self, prices):
        self.prices = dict(prices)

    async def last_prices(self):
        return dict(self.prices)


class Rig:
    def __init__(self, cfg, prices, balance=10_000):
        self.public = FakePublic(prices)
        self.ex = PaperExchange(self.public, balance)
        self.book = SymbolBook(REFDATA, cfg.symbols)
        self.router = Router(cfg, self.book.known_tickers())
        self.reports: list[str] = []

        async def notify(text):
            self.reports.append(text)

        self.trader = Trader(cfg, self.ex, self.book, StateStore(None), notify)

    def price(self, sym, px):
        self.public.prices[sym] = px
        self.ex._prices_at = 0
        self.trader._prices_at = 0

    async def send(self, msg):
        await self.trader.handle(self.router.process(msg))

    async def poll(self):
        self.ex._prices_at = 0
        self.trader._prices_at = 0
        await self.trader.poll()


async def test_bot_signal_opens_sized_position_with_protective_stop(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 61.0})
    await rig.send(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 60.92\nVào 2.5% vốn"))
    pos = rig.trader.positions["SOXL-USD"]
    # margin 2.5% of 10,000 = 250, x3 leverage = 750 notional / 61 = 12.295
    assert pos.qty == pytest.approx(12.295)
    assert pos.sl_price == pytest.approx(54.9)  # 10% protective stop
    assert pos.sl_id in rig.ex.stops
    assert rig.ex.pos["SOXL-USD"]["qty"] == pytest.approx(12.295)

    await rig.send(clock.bot("⚪ THOÁT | ĐÓNG LONG SOXL @ 65.06\nLãi +2.37%"))
    assert "SOXL-USD" not in rig.trader.positions
    assert "SOXL-USD" not in rig.ex.pos
    assert not rig.ex.stops  # protective stop cancelled


async def test_price_deviation_blocks_mismapped_symbol(cfg, clock):
    rig = Rig(cfg, {"SNDK-USD": 87.4})  # QFEX SNDK vs the 840 the call quotes
    await rig.send(clock.msg("Short sndk entry sndk now - 840\n\nStl 852"))
    assert not rig.trader.positions
    assert any("from the signal's" in r for r in rig.reports)


async def test_unmapped_ticker_is_skipped(cfg, clock):
    rig = Rig(cfg, {})
    await rig.send(clock.bot("🟢 MẠNH 🐋 | MỞ LONG SKHX @ 753.24\nVào 2.4% vốn"))
    assert not rig.trader.positions
    assert any("no QFEX market" in r for r in rig.reports)


async def test_manual_call_tp_partial_and_breakeven(cfg, clock):
    rig = Rig(cfg, {"MSTR-USD": 90.0})
    await rig.send(clock.msg("LONG MSTR \nentry now - 90\nSTL dưới 89\nTp quanh vùng 94"))
    pos = rig.trader.positions["MSTR-USD"]
    # 2% of 10,000 = 200 margin x3 = 600 / 90 = 6.66 (lot 0.01)
    assert pos.qty == pytest.approx(6.66) and pos.sl_price == 89
    assert [(t.price, t.qty) for t in pos.tps] == [(94, pytest.approx(3.33))]

    rig.price("MSTR-USD", 92.5)
    await rig.send(clock.msg("quanh vùng này tới 92+ ae cân nhắc TP nhẹ hoặc STL BE nha ae !", after=1500))
    assert pos.sl_price == 90.0
    assert rig.ex.stops[pos.sl_id]["trigger"] == 90.0

    rig.price("MSTR-USD", 94.2)  # TP1 order triggers on the exchange
    await rig.poll()
    assert pos.qty == pytest.approx(3.33)
    assert rig.ex.stops[pos.sl_id]["qty"] == pytest.approx(3.33)  # stop resized to what's left

    await rig.send(clock.msg("Mình fully out nha!", after=600))
    assert "MSTR-USD" not in rig.trader.positions and not rig.ex.stops


async def test_cumulative_partials_do_not_double_close(cfg, clock):
    rig = Rig(cfg, {"AMD-USD": 580.0})
    await rig.send(clock.bot("🟢 MẠNH ⭐ | MỞ SHORT AMD @ 584.95\nVào 2.1% vốn"))
    pos = rig.trader.positions["AMD-USD"]
    start = pos.qty
    rig.price("AMD-USD", 570.0)
    await rig.send(clock.msg("kèo này 1R mình tp nửa r nha\n1r= 1%"))
    assert pos.qty == pytest.approx(start / 2, abs=0.002)
    await rig.send(clock.msg("ae nào tp rồi thì stl BE nha!", after=700))  # "tp rồi" again: already 50% closed
    assert pos.qty == pytest.approx(start / 2, abs=0.002)
    assert pos.sl_price == pos.entry_price


async def test_limit_entry_fills_later_then_stop_hits(cfg, clock):
    rig = Rig(cfg, {"NVDA-USD": 148.5})
    await rig.send(clock.msg("canh limit short 150-151 NVDA stop  153\n\nTP1: 147\nTP2:  143"))
    pos = rig.trader.positions["NVDA-USD"]
    assert pos.pending_id and pos.qty == 0 and pos.pending_price == 150.0

    rig.price("NVDA-USD", 150.2)
    await rig.poll()
    assert pos.pending_id is None and pos.qty > 0
    assert pos.sl_id and [t.price for t in pos.tps] == [147, 143]

    rig.price("NVDA-USD", 153.5)  # stop loss
    await rig.poll()
    assert "NVDA-USD" not in rig.trader.positions
    await rig.poll()
    assert not rig.ex.stops  # leftover take-profits cancelled


async def test_limit_entry_expires(cfg, clock):
    cfg.manual.limit_order_ttl_minutes = 0
    rig = Rig(cfg, {"NVDA-USD": 148.5})
    await rig.send(clock.msg("canh limit short 150-151 NVDA stop  153"))
    await rig.poll()
    assert not rig.trader.positions and not rig.ex.limits


async def test_increase_signal_adds_size(cfg, clock):
    rig = Rig(cfg, {"NVDA-USD": 165.0})
    await rig.send(clock.bot("🔴 YẾU | MỞ SHORT NVDA @ 164.24\nVào 1.7% vốn (1/4 cỡ)"))
    first = rig.trader.positions["NVDA-USD"].qty
    await rig.send(clock.bot("🔴 YẾU 🐋 | TĂNG SHORT NVDA @ 165.01\n1.7% → 5.0% vốn"))
    pos = rig.trader.positions["NVDA-USD"]
    assert pos.qty > first
    assert pos.margin <= 10_000 * cfg.risk.max_margin_pct_per_trade / 100 + 1
    assert rig.ex.stops[pos.sl_id]["qty"] == pytest.approx(pos.qty)


async def test_risk_limits(cfg, clock):
    cfg.risk.max_open_positions = 1
    rig = Rig(cfg, {"SOXL-USD": 61.0, "AMD-USD": 580.0})
    await rig.send(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 60.92\nVào 2.5% vốn"))
    await rig.send(clock.bot("🟢 MẠNH ⭐ | MỞ SHORT AMD @ 584.95\nVào 2.1% vốn"))
    assert list(rig.trader.positions) == ["SOXL-USD"]
    assert any("max_open_positions" in r for r in rig.reports)


async def test_stop_follow_up_goes_to_the_position_it_fits(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 39.7, "ANTHROPIC-USD": 99.9})
    await rig.send(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 39.70\nVào 2.5% vốn"))
    await rig.send(clock.bot("🟢 CAO 🐋 ⭐ · 🌊 SWING (~1.4d) | MỞ LONG ANT @ 99.90\nSize 2.3%"))
    await rig.send(clock.msg("Stl 38.5 ae"))  # ANT is the latest symbol, but 38.5 only fits SOXL
    assert rig.trader.positions["SOXL-USD"].sl_price == 38.5
    assert rig.trader.positions["ANTHROPIC-USD"].sl_price == pytest.approx(89.91)  # untouched 10% stop


async def test_stop_far_from_price_is_rejected(cfg, clock):
    rig = Rig(cfg, {"ANTHROPIC-USD": 99.9})
    await rig.send(clock.bot("🟢 CAO 🐋 ⭐ · 🌊 SWING (~1.4d) | MỞ LONG ANT @ 99.90\nSize 2.3%"))
    await rig.send(clock.msg("Stl 38.5 ae"))
    assert rig.trader.positions["ANTHROPIC-USD"].sl_price == pytest.approx(89.91)
    assert any("wrong side" in r for r in rig.reports)
