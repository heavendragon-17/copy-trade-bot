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
        self.books: dict = {}  # symbol -> Book; without one, the paper exchange fills at the last price

    async def last_prices(self):
        return dict(self.prices)

    async def orderbook(self, symbol):
        return self.books.get(symbol)


class Rig:
    def __init__(self, cfg, prices, balance=10_000):
        self.public = FakePublic(prices)
        self.ex = PaperExchange(self.public, balance)
        self.book = SymbolBook(REFDATA, cfg.symbols)
        self.router = Router(cfg, self.book.known_tickers())
        self.reports: list[str] = []
        self.buttons: list = []

        async def notify(text, buttons=None):
            self.reports.append(text)
            self.buttons.append(buttons)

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
    # strong (MẠNH) signal -> 400% of 10,000 equity = 40,000 / 61 = 655.737
    assert pos.qty == pytest.approx(655.737)
    assert pos.leverage == 10 and pos.margin == pytest.approx(4000, abs=1)
    assert pos.sl_price == pytest.approx(59.17)  # 3% protective stop: a 12% loss, right at the cap
    assert pos.sl_id in rig.ex.stops
    assert rig.ex.pos["SOXL-USD"]["qty"] == pytest.approx(655.737)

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
    # 300% of 10,000 = 30,000 / 90 = 333.33 (lot 0.01)
    assert pos.qty == pytest.approx(333.33) and pos.sl_price == 89
    assert [(t.price, t.qty) for t in pos.tps] == [(94, pytest.approx(166.66))]

    rig.price("MSTR-USD", 92.5)
    await rig.send(clock.msg("quanh vùng này tới 92+ ae cân nhắc TP nhẹ hoặc STL BE nha ae !", after=1500))
    assert pos.sl_price == 90.0
    assert rig.ex.stops[pos.sl_id]["trigger"] == 90.0

    rig.price("MSTR-USD", 94.2)  # TP1 order triggers on the exchange
    await rig.poll()
    assert pos.qty == pytest.approx(166.67)
    assert rig.ex.stops[pos.sl_id]["qty"] == pytest.approx(166.67)  # stop resized to what's left

    await rig.send(clock.msg("Mình fully out nha!", after=600))
    assert "MSTR-USD" not in rig.trader.positions and not rig.ex.stops


async def test_stop_moved_to_entry_is_on_the_tick(cfg, clock):
    """Seen live on NET: the entry was an average fill (372.2617185...), QFEX rejected that as a stop
    price, and the old stop had already been cancelled, so the position had none."""
    rig = Rig(cfg, {"SOXL-USD": 61.0})
    await rig.send(clock.bot("🟢 MẠNH | MỞ SHORT SOXL @ 60.92\nVào 2.5% vốn"))
    pos = rig.trader.positions["SOXL-USD"]
    pos.entry_price = 60.9617185490095
    rig.ex.pos["SOXL-USD"]["qty"] *= 0.8  # part of it closed on the exchange
    rig.price("SOXL-USD", 59.0)  # the short is in profit
    await rig.poll()
    assert pos.sl_price == 60.96 and rig.ex.stops[pos.sl_id]["trigger"] == 60.96
    assert rig.ex.stops[pos.sl_id]["qty"] == pytest.approx(pos.qty)


async def test_stands_down_for_a_stop_placed_outside_the_bot(cfg, clock):
    """Seen live on NET: a stop loss set in the QFEX UI covered the whole position, QFEX cancelled
    every stop the bot sent, and the bot tried again (and warned) every 20 seconds."""
    rig = Rig(cfg, {"SOXL-USD": 61.0})
    await rig.send(clock.bot("🟢 MẠNH | MỞ SHORT SOXL @ 60.92\nVào 2.5% vốn"))
    pos = rig.trader.positions["SOXL-USD"]
    del rig.ex.stops[pos.sl_id]  # the bot's stop is gone, and the UI's covers everything
    pos.sl_id = None
    rig.ex.stops["ui-stop"] = {"symbol": "SOXL-USD", "side": "BUY", "kind": "STOP_LOSS", "qty": pos.qty, "trigger": 62.0}
    seen = len(rig.reports)
    for _ in range(3):
        await rig.poll()
    [said] = rig.reports[seen:]  # once, not on every poll
    assert "placed outside the bot already covers" in said and f"{pos.qty:g} @ 62" in said
    assert pos.sl_outside and pos.sl_id is None and list(rig.ex.stops) == ["ui-stop"]
    assert "SL placed outside the bot" in (await rig.trader.summary())[0]

    del rig.ex.stops["ui-stop"]  # cancelled in the UI: the bot's own stop comes back
    await rig.poll()
    assert not pos.sl_outside and rig.ex.stops[pos.sl_id]["trigger"] == pos.sl_price
    assert "is gone" in rig.reports[-1]


async def test_keeps_retrying_when_an_outside_stop_covers_only_part(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 61.0})
    await rig.send(clock.bot("🟢 MẠNH | MỞ SHORT SOXL @ 60.92\nVào 2.5% vốn"))
    pos = rig.trader.positions["SOXL-USD"]
    del rig.ex.stops[pos.sl_id]
    pos.sl_id = None
    rig.ex.stops["ui-stop"] = {"symbol": "SOXL-USD", "side": "BUY", "kind": "STOP_LOSS", "qty": pos.qty / 2, "trigger": 62.0}
    await rig.poll()
    assert not pos.sl_outside and "Could not place the stop loss" in rig.reports[-1]  # half the position has no stop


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


async def test_zone_call_waits_then_enters_at_market(cfg, clock):
    rig = Rig(cfg, {"NVDA-USD": 148.5})
    await rig.send(clock.msg("canh limit short 150-151 NVDA stop  153\n\nTP1: 147\nTP2:  143"))
    pos = rig.trader.positions["NVDA-USD"]
    assert pos.waiting and pos.pending_price == 150.0
    assert not rig.ex.pos and not rig.ex.stops  # nothing sent to QFEX while waiting
    assert any("WAITING" in r for r in rig.reports)

    rig.price("NVDA-USD", 149.0)
    await rig.trader.check_triggers()
    assert pos.waiting  # not in the zone yet

    rig.price("NVDA-USD", 150.2)
    await rig.trader.check_triggers()
    assert not pos.waiting and pos.qty > 0 and pos.entry_price == 150.2  # market fill
    assert rig.ex.pos["NVDA-USD"]["qty"] == pytest.approx(-pos.qty)
    assert pos.sl_id and [t.price for t in pos.tps] == [147, 143]
    assert any("zone 150 reached" in r for r in rig.reports)

    rig.price("NVDA-USD", 153.5)  # stop loss
    await rig.poll()
    assert "NVDA-USD" not in rig.trader.positions
    await rig.poll()
    assert not rig.ex.stops  # leftover take-profits cancelled


async def test_zone_call_expires(cfg, clock):
    cfg.manual.limit_order_ttl_minutes = 0
    rig = Rig(cfg, {"NVDA-USD": 148.5})
    await rig.send(clock.msg("canh limit short 150-151 NVDA stop  153"))
    await rig.trader.check_triggers()
    assert not rig.trader.positions and not rig.ex.pos
    assert any("never reached" in r for r in rig.reports)


async def test_close_drops_a_waiting_zone_call(cfg, clock):
    rig = Rig(cfg, {"NVDA-USD": 148.5})
    await rig.send(clock.msg("canh limit short 150-151 NVDA stop  153"))
    await rig.send(clock.msg("Stop nvda ae ạ", after=600))
    assert not rig.trader.positions and not rig.ex.pos
    assert any("Dropped the waiting" in r for r in rig.reports)


async def test_increase_signal_adds_size(cfg, clock):
    rig = Rig(cfg, {"NVDA-USD": 165.0})
    await rig.send(clock.bot("🔴 YẾU | MỞ SHORT NVDA @ 164.24\nVào 1.7% vốn (1/4 cỡ)"))
    first = rig.trader.positions["NVDA-USD"].qty
    await rig.send(clock.bot("🔴 YẾU 🐋 | TĂNG SHORT NVDA @ 165.01\n1.7% → 5.0% vốn"))
    pos = rig.trader.positions["NVDA-USD"]
    assert pos.qty > first
    assert pos.qty * 165.0 <= 10_000 * cfg.risk.max_size_pct_per_trade / 100 + 1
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
    assert rig.trader.positions["ANTHROPIC-USD"].sl_price == pytest.approx(96.9)  # untouched 3% stop


async def test_follow_up_about_a_symbol_the_bot_does_not_hold(cfg, clock):
    """Live on 3 Dec: "tp ở 416" was about TSLA (a call the bot had missed) but landed on AAPL."""
    rig = Rig(cfg, {"AAPL-USD": 351.4, "TSLA-USD": 418.2})
    await rig.send(clock.bot("🟠 THĂM DÒ 🐋 ⭐ · 🌊 SWING (~2.8d) | MỞ LONG AAPL @ 351.34\nSize 0.7% (1/4)"))
    await rig.send(clock.msg("cbi tp 1 tsla nha ae"))
    await rig.send(clock.msg("có thể tp ở 416 trc cx đc ạ"))
    pos = rig.trader.positions["AAPL-USD"]
    assert not pos.tps and not pos.tp_prices
    assert all(s["kind"] == "STOP_LOSS" for s in rig.ex.stops.values())


async def test_stop_far_from_price_is_rejected(cfg, clock):
    rig = Rig(cfg, {"ANTHROPIC-USD": 99.9})
    await rig.send(clock.bot("🟢 CAO 🐋 ⭐ · 🌊 SWING (~1.4d) | MỞ LONG ANT @ 99.90\nSize 2.3%"))
    await rig.send(clock.msg("Stl 38.5 ae"))
    assert rig.trader.positions["ANTHROPIC-USD"].sl_price == pytest.approx(96.9)
    assert any("wrong side" in r for r in rig.reports)


# -- sizing ----------------------------------------------------------------------
@pytest.mark.parametrize("header, size_pct", [
    ("🟢 MẠNH | MỞ LONG NVDA @ 164.0\nVào 2.5% vốn", 400),
    ("🟢 CAO 🐋 ⭐ · 🌊 SWING (~1.4d) | MỞ LONG NVDA @ 164.0\nSize 2.3% · 2 ví", 400),
    ("🟡 TB 🐋 ⭐ · 🏔️ SWING DÀI (~4d) | MỞ LONG NVDA @ 164.0\nSize 0.5% (1/4) · 2 ví", 200),
    ("🔴 YẾU | MỞ SHORT NVDA @ 164.0\nVào 0.9% vốn (1/4 cỡ)", 100),
    ("🟠 THĂM DÒ ⭐ · ⚡ INTRADAY (~20h) | MỞ SHORT NVDA @ 164.0\nSize 0.8% (1/4)", 50),
    ("🟣 SIÊU · ⚡ INTRADAY (~20h) | MỞ LONG NVDA @ 164.0\nSize 1%", 100),  # unknown tier -> size_pct
    ("🟢 MỞ LONG NVDA @ $164.0 · CAO\nVốn: 3.0% | 2 ví ($62k) | 🌊 ~1.8 ngày", 400),  # tier after the price
    ("🟢 MỞ LONG NVDA @ $164.0\nVốn: 3.0% | 2 ví ($62k)\n⭐ Tín hiệu: MẠNH", 400),  # tier on a later line
    ("🟢 MỞ LONG NVDA @ $164.0 · CAO\nĐộ tin cậy: YẾU · Kiểu: 🌊 Swing\nVốn: 3.0%", 100),  # two tiers -> size_pct
    ("🟢 MỞ LONG NVDA @ $164.0 · CAO\nVốn: 2.0% | 1 ví ($375k, 1 🐋)\n🔥 ĐỒNG THUẬN CỰC MẠNH", 400),  # consensus line
])
async def test_size_per_tier(cfg, clock, header, size_pct):
    rig = Rig(cfg, {"NVDA-USD": 164.0})
    await rig.send(clock.bot(header))
    pos = rig.trader.positions["NVDA-USD"]
    assert pos.qty * 164.0 == pytest.approx(10_000 * size_pct / 100, rel=0.01)


async def test_tier_set_to_zero_is_not_copied(cfg, clock):
    cfg.stock_bot.tier_size_pct["tham_do"] = 0
    rig = Rig(cfg, {"NVDA-USD": 164.0})
    await rig.send(clock.bot("🟠 THĂM DÒ ⭐ · ⚡ INTRADAY (~20h) | MỞ SHORT NVDA @ 164.0\nSize 0.8% (1/4)"))
    assert not rig.trader.positions and not rig.ex.pos


async def test_small_call_size(cfg, clock):
    rig = Rig(cfg, {"SOXS-USD": 68.0})
    await rig.send(clock.msg("Short soxs 68 vol nhot"))
    await rig.send(clock.msg("Stop 70"))
    pos = rig.trader.positions["SOXS-USD"]
    # "vol nhỏ" halves 300% -> 150% = 15,000; a 2.9% stop loses 4.4% < 12%, so no cut
    assert pos.qty * 68.0 == pytest.approx(15_000, rel=0.01)


async def test_wide_stop_shrinks_position_to_max_loss(cfg, clock):
    rig = Rig(cfg, {"NBIS-USD": 100.0})
    await rig.send(clock.msg("long scalp nbis stop 8%"))
    pos = rig.trader.positions["NBIS-USD"]
    # 300% x 8% stop = 24% loss > 12% cap -> 12% / 8% = 150% of equity
    assert pos.qty * 100.0 == pytest.approx(15_000, rel=0.01)
    assert any("loses at most 12%" in r for r in rig.reports)


async def test_total_exposure_cap(cfg, clock):
    cfg.risk.max_total_size_pct = 600
    rig = Rig(cfg, {"SOXL-USD": 61.0, "AMD-USD": 580.0})
    await rig.send(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 60.92\nVào 2.5% vốn"))
    await rig.send(clock.bot("🟢 MẠNH ⭐ | MỞ SHORT AMD @ 584.95\nVào 2.5% vốn"))
    amd = rig.trader.positions["AMD-USD"]
    assert amd.qty * 580.0 == pytest.approx(20_000, rel=0.01)  # 400% SOXL open: only 200% room left
    assert any("max_total_size_pct" in r for r in rig.reports)


async def test_stop_cancelled_outside_the_bot_is_placed_again(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 61.0})
    await rig.send(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 60.92\nVào 2.5% vốn"))
    pos = rig.trader.positions["SOXL-USD"]
    old = pos.sl_id
    del rig.ex.stops[old]  # e.g. cancelled by hand on qfex.com

    async def status(order_id):
        return "CANCELLED" if order_id == old else None

    rig.ex.order_status = status
    await rig.poll()
    assert pos.sl_id and pos.sl_id != old and rig.ex.stops[pos.sl_id]["trigger"] == pytest.approx(59.17)
    assert any("cancelled outside the bot" in r for r in rig.reports)


# -- signals arriving after QFEX already closed (part of) the position -------------
async def test_close_after_stop_already_hit_on_exchange(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 61.0})
    await rig.send(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 60.92\nVào 2.5% vốn"))
    rig.price("SOXL-USD", 59.0)
    await rig.ex.tick()  # QFEX triggers the stop; the bot has not polled yet
    assert "SOXL-USD" not in rig.ex.pos and "SOXL-USD" in rig.trader.positions
    await rig.send(clock.bot("⚪ THOÁT | ĐÓNG LONG SOXL @ 59.00\nLỗ -3%"))
    assert "SOXL-USD" not in rig.trader.positions
    assert any("already closed on QFEX" in r and "nothing left to close" in r for r in rig.reports)
    assert not any("Could not close" in r for r in rig.reports)
    assert not rig.ex.stops


async def test_close_after_tp1_filled_closes_the_rest(cfg, clock):
    rig = Rig(cfg, {"MSTR-USD": 90.0})
    await rig.send(clock.msg("LONG MSTR \nentry now - 90\nSTL dưới 89\nTp quanh vùng 94"))
    rig.price("MSTR-USD", 94.2)
    await rig.ex.tick()  # TP1 fills half on QFEX; the bot has not polled yet
    assert rig.ex.pos["MSTR-USD"]["qty"] == pytest.approx(166.67)
    await rig.send(clock.msg("Mình fully out nha!", after=600))
    assert "MSTR-USD" not in rig.ex.pos  # the remaining half was closed, not rejected as oversize
    assert "MSTR-USD" not in rig.trader.positions and not rig.ex.stops
    assert not any("Could not close" in r for r in rig.reports)


async def test_partial_after_tp1_fill_does_not_over_close(cfg, clock):
    rig = Rig(cfg, {"MSTR-USD": 90.0})
    await rig.send(clock.msg("LONG MSTR \nentry now - 90\nSTL dưới 89\nTp quanh vùng 94"))
    rig.price("MSTR-USD", 94.2)
    await rig.ex.tick()  # TP1 already took 50% on QFEX
    await rig.send(clock.msg("Ok e trunk tp 50% rồi stl be nha ae!", after=600))
    pos = rig.trader.positions["MSTR-USD"]
    assert pos.qty == pytest.approx(166.67)  # "tp 50%" is already done: nothing more closed
    assert rig.ex.pos["MSTR-USD"]["qty"] == pytest.approx(166.67)
    assert pos.sl_price == 90.0 and rig.ex.stops[pos.sl_id]["qty"] == pytest.approx(166.67)


def test_live_mode_requires_subaccount(tmp_path):
    from copybot import config as config_mod
    (tmp_path / "c.yaml").write_text("mode: live\n", encoding="utf-8")
    with pytest.raises(ValueError, match="account_id"):
        config_mod.load(tmp_path / "c.yaml", tmp_path / "none.env")
    (tmp_path / "c.yaml").write_text("mode: live\nqfex:\n  account_id: 11111111-1111-1111-1111-111111111111\n", encoding="utf-8")
    assert config_mod.load(tmp_path / "c.yaml", tmp_path / "none.env").live

