"""Capped taker orders, the patient /close, the chase limit and the fills log (paper exchange)."""
from __future__ import annotations

import asyncio
import csv
import time

import pytest

from copybot.exchange.base import Book, Fill
from copybot.execution import Executor
from copybot.symbols import SymbolBook

from .conftest import REFDATA
from .test_trader import Rig

STRONG_SOXL = "🟢 MẠNH | MỞ LONG SOXL @ 100\nVào 2.5% vốn"


def test_book_from_json_sorts_and_drops_empty_levels():
    b = Book.from_json({"bids": [["99.9", "1"], ["100", "0"], ["99.95", "2"]], "asks": [["100.2", "3"], ["100.1", "1"]]})
    assert b.bids == [(99.95, 2.0), (99.9, 1.0)] and b.asks == [(100.1, 1.0), (100.2, 3.0)]
    assert b.mid == pytest.approx(100.025) and b.touch("BUY") == 100.1 and b.touch("SELL") == 99.95


async def test_entry_never_sweeps_past_the_cap(cfg, clock):
    cfg.execution.retries = 1
    rig = Rig(cfg, {"SOXL-USD": 100.0})
    # 1 + 1 units within 10 bp of the 100.00 ask, then a wall at 101 that a market order would have hit
    rig.public.books["SOXL-USD"] = Book(bids=[(99.98, 1000)], asks=[(100.0, 1), (100.05, 1), (101.0, 1000)])
    await rig.send(clock.bot(STRONG_SOXL))
    pos = rig.trader.positions["SOXL-USD"]
    assert pos.qty == pytest.approx(4)  # 2 per round: the first try and one retry on a fresh book
    assert pos.entry_price == pytest.approx(100.025)
    assert "filled 4 of" in rig.reports[-1] and "slip +3.5 bp vs mid" in rig.reports[-1]


class ScriptedEx:
    """An exchange that plays back given books and IOC results, to test the executor on its own."""

    def __init__(self, books, fills, late=None):
        self.books, self.fills, self.late = list(books), list(fills), dict(late or {})
        self.sent: list[tuple[float, float]] = []

    async def orderbook(self, symbol):
        return self.books.pop(0) if len(self.books) > 1 else self.books[0]

    async def limit_ioc(self, symbol, side, qty, price, reduce_only):
        self.sent.append((qty, price))
        return self.fills.pop(0) if self.fills else Fill(0, 0, "IOC_CANCELLED")

    async def order_fill(self, order_id):
        return self.late.get(order_id, (0.0, 0.0))


def _soxl():
    return SymbolBook(REFDATA, {}).by_symbol["SOXL-USD"]


async def test_cap_holds_across_retries(cfg):
    """Seen live on NET: 0.266 at the best bid, then a 50 bp hole. Each retry re-measured the 10 bp cap
    from the new, lower bid and sold the rest there."""
    thin = Book(bids=[(100.0, 1), (99.5, 1000)], asks=[(100.02, 1000)])
    after = Book(bids=[(99.5, 1000)], asks=[(99.52, 1000)])
    ex = ScriptedEx([thin, after], [Fill(1, 100.0, "IOC_PARTIALLY_FILLED", "a")])
    res = await Executor(ex, cfg.execution).take(_soxl(), "SELL", 10, False, finish_at_market=False)
    assert res.qty == 1 and res.avg_price == 100.0
    assert [px for _, px in ex.sent] == [99.9, 99.9, 99.9]  # 10 bp under the first bid, every time
    assert [q for q, _ in ex.sent] == [10, 9, 9]


async def test_retry_uses_a_better_price_when_the_book_moves_our_way(cfg):
    ex = ScriptedEx([Book(bids=[(100.0, 1)], asks=[(100.02, 1)]), Book(bids=[(100.5, 1000)], asks=[(100.52, 1000)])],
                    [Fill(1, 100.0, "IOC_PARTIALLY_FILLED", "a"), Fill(9, 100.5, "FILLED", "b")])
    res = await Executor(ex, cfg.execution).take(_soxl(), "SELL", 10, False, finish_at_market=False)
    assert res.qty == 10 and [px for _, px in ex.sent] == [99.9, 100.4]  # still no more than 10 bp under the bid it hits


async def test_fill_reported_late_is_not_sent_again(cfg):
    book = Book(bids=[(100.0, 1000)], asks=[(100.02, 1000)])
    ex = ScriptedEx([book], [Fill(0, 0, "CANCELLED", "a"), Fill(3.621, 99.95, "FILLED", "b")], late={"a": (0.266, 100.0)})
    res = await Executor(ex, cfg.execution).take(_soxl(), "SELL", 3.887, False, finish_at_market=False)
    assert [q for q, _ in ex.sent] == [3.887, pytest.approx(3.621)]  # the retry is only for what is really left
    assert res.qty == pytest.approx(3.887)
    assert res.avg_price == pytest.approx((0.266 * 100.0 + 3.621 * 99.95) / 3.887)


async def test_entry_skips_a_very_wide_spread(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 100.0})
    rig.public.books["SOXL-USD"] = Book(bids=[(99.0, 1000)], asks=[(105.0, 1000)])  # mid 102, ~590 bp wide
    await rig.send(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 101.6\nVào 2.5% vốn"))
    assert not rig.trader.positions and not rig.ex.pos
    assert "spread 588 bp is wider than max_spread_bps 50" in rig.reports[-1]


async def test_exit_finishes_at_market_when_the_book_is_thin(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 100.0})
    await rig.send(clock.bot(STRONG_SOXL))
    qty = rig.trader.positions["SOXL-USD"].qty
    rig.public.books["SOXL-USD"] = Book(bids=[(100.0, 10), (99.0, 10_000)], asks=[(100.02, 10_000)])
    await rig.send(clock.bot("⚪ THOÁT | ĐÓNG LONG SOXL @ 100\nLãi +0%"))
    assert "SOXL-USD" not in rig.trader.positions and "SOXL-USD" not in rig.ex.pos
    last = rig.reports[-1]
    assert last.startswith("[DRY RUN] 🏁 CLOSED SOXL-USD") and f"{qty - 30:g} at market" in last  # 10 per capped round x3


@pytest.mark.parametrize("side,price,skipped", [("LONG", 101.5, True), ("LONG", 99.0, False),
                                                ("SHORT", 98.5, True), ("SHORT", 100.5, False)])
async def test_chase_limit(cfg, clock, side, price, skipped):
    rig = Rig(cfg, {"SOXL-USD": price})
    await rig.send(clock.bot(f"🟢 MẠNH | MỞ {side} SOXL @ 100\nVào 2.5% vốn"))
    assert ("SOXL-USD" not in rig.trader.positions) == skipped
    if skipped:
        assert "already ran 1.5% past the signal's 100" in rig.reports[-1]


async def test_fills_log(cfg, clock, tmp_path):
    cfg.execution.fills_log = str(tmp_path / "fills.csv")
    rig = Rig(cfg, {"SOXL-USD": 100.0})
    rig.public.books["SOXL-USD"] = Book(bids=[(99.98, 1000)], asks=[(100.02, 1000)])
    await rig.send(clock.bot(STRONG_SOXL))
    [row] = list(csv.DictReader((tmp_path / "fills.csv").open(encoding="utf-8")))
    assert (row["symbol"], row["side"], row["purpose"], row["signal_price"]) == ("SOXL-USD", "BUY", "open", "100.0")
    assert float(row["slip_bps_vs_mid"]) == pytest.approx(2.0) and float(row["slip_bps_vs_signal"]) == pytest.approx(2.0)
    assert row["mid"] == "100.0" and row["status"] == "FILLED"


async def _open_soxl(rig, clock):
    await rig.send(clock.bot(STRONG_SOXL))
    pos = rig.trader.positions["SOXL-USD"]
    rig.public.books["SOXL-USD"] = Book(bids=[(99.9, 10_000)], asks=[(100.1, 10_000)])
    return pos


async def test_patient_close_rests_at_the_best_price(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 100.0})
    qty = (await _open_soxl(rig, clock)).qty
    rig.price("SOXL-USD", 100.2)  # trades through our resting sell at 100.09 (one tick inside the 100.10 ask)
    await rig.trader.close_command("SOXL-USD", 100, now=False)
    assert "SOXL-USD" not in rig.trader.positions and not rig.ex.stops
    last = rig.reports[-1]
    assert f"CLOSED SOXL-USD {qty:g} @ 100.09" in last and f"slip -9.0 bp vs mid, {qty:g} at our resting price" in last


async def test_patient_close_takes_the_rest_when_time_runs_out(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 100.0})
    await _open_soxl(rig, clock)
    await rig.trader.close_command("SOXL-USD", 50, now=False)  # price never reaches 100.09
    pos = rig.trader.positions["SOXL-USD"]
    assert pos.closed_qty == pytest.approx(pos.orig_qty / 2, abs=0.001)
    assert "💰 PARTIAL SOXL-USD" in rig.reports[-1] and "@ 99.9 " in rig.reports[-1]
    assert rig.ex.stops[pos.sl_id]["qty"] == pytest.approx(pos.qty)  # stop shrunk to what is left


async def test_signal_during_a_patient_close_hurries_it(cfg, clock):
    cfg.execution.patient_close_seconds = 30
    rig = Rig(cfg, {"SOXL-USD": 100.0})
    await _open_soxl(rig, clock)
    started = time.monotonic()
    task = asyncio.create_task(rig.trader.close_command("SOXL-USD", 50, now=False))
    await asyncio.sleep(0.1)
    await rig.send(clock.bot("⚪ THOÁT | ĐÓNG LONG SOXL @ 100\nLãi +0%"))  # must not wait 30 s, nor double-close
    await task
    for _ in range(50):  # the signal is handled right after the close finishes
        if "SOXL-USD" not in rig.trader.positions:
            break
        await asyncio.sleep(0.05)
    assert time.monotonic() - started < 5
    assert "SOXL-USD" not in rig.trader.positions and "SOXL-USD" not in rig.ex.pos
    assert any("/close (hurried)" in r for r in rig.reports)


async def test_close_now_and_stale_button(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 100.0})
    pos = await _open_soxl(rig, clock)
    await rig.trader.close_command("SOXL-USD", 100, now=True, opened_at=int(pos.opened_at) - 5)  # an older position's button
    assert "SOXL-USD" in rig.trader.positions and "already closed?" in rig.reports[-1]
    await rig.trader.close_command("SOXL-USD", 100, now=True, opened_at=int(pos.opened_at))
    assert "SOXL-USD" not in rig.trader.positions and "/close now" in rig.reports[-1] and "@ 99.9 " in rig.reports[-1]


async def test_open_report_has_close_buttons_and_pos_summary(cfg, clock):
    rig = Rig(cfg, {"SOXL-USD": 100.0})
    pos = await _open_soxl(rig, clock)
    [row] = rig.buttons[-1]
    assert [label for label, _ in row] == ["Close 50%", "Close all", "Close now"]
    assert row[2][1] == f"c|SOXL-USD|100|n|{int(pos.opened_at)}"
    rig.price("SOXL-USD", 101.0)
    text, rows = await rig.trader.summary()
    assert "SOXL-USD LONG" in text and "PnL $+" in text and [label for label, _ in rows[0]] == ["SOXL 50%", "SOXL all", "SOXL now"]
