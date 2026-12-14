from __future__ import annotations

from copybot.models import ClosePosition, ManagePosition, OpenPosition, ResizePosition, Skipped
from copybot.parsing import stock_bot
from copybot.router import Router
from copybot.symbols import SymbolBook
from copybot.textutil import normalize, parse_number

from .conftest import REFDATA


def router(cfg):
    book = SymbolBook(REFDATA, cfg.symbols)
    return Router(cfg, book.known_tickers())


# -- helpers -------------------------------------------------------------------
def test_parse_number_formats():
    assert parse_number("7,234.0") == 7234.0
    assert parse_number("135,000$") == 135000
    assert parse_number("50,5") == 50.5
    assert parse_number("620+") == 620
    assert normalize("STL dưới 89") == "stl duoi 89"


# -- STOCK bot -------------------------------------------------------------------
def test_bot_open_old_format():
    s = stock_bot.parse("🟢 MẠNH | MỞ LONG SOXL @ 60.92\nVào 2.5% vốn · ví 0x9d9c…b3a8 mua $135k")
    assert (s.action, s.side, s.ticker, s.price, s.size_pct, s.tier) == ("open", "long", "SOXL", 60.92, 2.5, "manh")


def test_bot_open_new_format_and_thousands():
    s = stock_bot.parse("🟠 THĂM DÒ ⭐ · 🏔️ SWING DÀI (~4d) | MỞ SHORT SP500 @ 7,234.0\nSize 0.5% (1/4) · 2 ví $108k")
    assert (s.action, s.side, s.ticker, s.price, s.size_pct, s.tier) == ("open", "short", "SP500", 7234.0, 0.5, "tham_do")


def test_bot_close_and_increase():
    c = stock_bot.parse("⚪ THOÁT | ĐÓNG LONG SOXL @ 65.06\nLãi +2.37% (vào 63.55 lúc 13/11 15:42)")
    assert (c.action, c.side, c.ticker, c.price) == ("close", "long", "SOXL", 65.06)
    i = stock_bot.parse("🔴 YẾU 🐋 | TĂNG SHORT NVDA @ 165.01\n1.7% → 5.0% vốn · 7 ví cùng phe")
    assert (i.action, i.from_pct, i.to_pct) == ("increase", 1.7, 5.0)


def test_tiers_including_tb_and_unknown():
    tier = lambda text: stock_bot.parse(text).tier
    assert tier("🟡 TB 🐋 ⭐ · 🏔️ SWING DÀI (~4d) | MỞ LONG MRNA @ 242.39\nSize 0.5% (1/4)") == "tb"
    assert tier("🟡 TRUNG BÌNH | MỞ LONG MRNA @ 242.39\nSize 0.5%") == "tb"
    assert tier("🟠 THĂM DÒ ⭐ · ⚡ INTRADAY (~20h) | MỞ SHORT ANT @ 102.35\nSize 0.8% (1/4)") == "tham_do"
    assert tier("🟢 CAO 🐋 ⭐ · 🌊 SWING (~1.4d) | MỞ LONG ANT @ 83.51\nSize 2.3%") == "cao"
    assert tier("🟣 SIÊU · ⚡ INTRADAY (~20h) | MỞ LONG NVDA @ 164.0\nSize 1%") == "sieu"


HOOD_DEC = """🟢 MỞ LONG HOOD @ 68.82
Độ tin cậy: CAO · Kiểu: ⚡ Trong ngày (~20 giờ)

• Gợi ý đi vốn: 2.0% tài khoản
• Phe LONG: 2 ví đang giữ $27k

• Ví chính: 0xa43c…866b (https://hyperdash.com/address/0xa43c4585e065535964267ae5548e20af9c1d866b) (vốn $17k · 30 ngày +25%)
• Giá hiện tại: ⚠️ đã chạy xa +5.7% so với giá ví (TB 65.10)
🤖 Tin gửi tự động"""

ANT_DEC = """🟠 MỞ SHORT ANT @ 114.92
Độ tin cậy: THĂM DÒ ⭐ · Kiểu: 🌊 Swing (~1 ngày)

• Gợi ý đi vốn: 0.6% tài khoản (đi nhỏ 1/4)
• Phe SHORT: 4 ví đang giữ $270k
• Phe LONG (ngược chiều): 2 ví đang giữ $168k

• Ví chính: 0x323f…b88d (https://hyperdash.com/address/0x323f5af42fad4f877e84488b39443f42b964b88d) (vốn $91k · 30 ngày +46%)
• Giá hiện tại: chênh nhẹ +1.1% so với giá ví (TB 116.15)
🤖 Tin gửi tự động"""


def test_bot_open_dec_2026_format():
    """No "|" in the header; the tier is on its own "Độ tin cậy:" line."""
    h = stock_bot.parse(HOOD_DEC)
    assert (h.action, h.side, h.ticker, h.price, h.size_pct, h.tier) == ("open", "long", "HOOD", 68.82, 2.0, "cao")
    a = stock_bot.parse(ANT_DEC)
    assert (a.action, a.side, a.ticker, a.price, a.size_pct, a.tier) == ("open", "short", "ANT", 114.92, 0.6, "tham_do")
    c = stock_bot.parse("⚪ ĐÓNG LONG HOOD @ 70.10\nLãi +1.86%")
    assert (c.action, c.side, c.ticker, c.price, c.tier) == ("close", "long", "HOOD", 70.10, None)


NET_DEC = "🟢 MỞ SHORT NET @ $373.59 · CAO\nVốn: 3.0% | 2 ví ($62k) | 🌊 ~1.8 ngày\n🤖 Tin gửi tự động"


def test_bot_open_tier_after_the_price(cfg, clock):
    """Seen live on 4 Dec: the tier ends the header line. It was read as no tier and sized at the default."""
    s = stock_bot.parse(NET_DEC)
    assert (s.action, s.side, s.ticker, s.price, s.size_pct, s.tier) == ("open", "short", "NET", 373.59, 3.0, "cao")
    tier = lambda text: stock_bot.parse(text).tier
    assert tier("🟠 MỞ SHORT ANT @ $114.92 · THĂM DÒ ⭐\nVốn: 0.6%") == "tham_do"
    assert tier("🟣 MỞ LONG NVDA @ $164.0 · SIÊU\nVốn: 1%") == "sieu"
    [o] = router(cfg).process(clock.bot(NET_DEC))
    assert isinstance(o, OpenPosition) and (o.ticker, o.side, o.tier) == ("NET", "short", "cao")


def test_bot_tier_found_anywhere_in_capitals():
    """The label keeps moving, so a tier word in capitals counts wherever it is written."""
    tier = lambda text: stock_bot.parse(text).tier
    head = "🟢 MỞ LONG NVDA @ $164.0\n"
    assert tier(head + "Vốn: 3.0% | 2 ví ($62k)\n⭐ Tín hiệu: MẠNH\n🤖 Tin gửi tự động") == "manh"
    assert tier(head + "Vốn: 0.6% | 🌊 ~1 ngày | THĂM DÒ ⭐") == "tham_do"
    assert tier("📊 Xếp hạng: YẾU\n" + head + "Vốn: 0.5%") == "yeu"
    # In a sentence they are ordinary words ("price is high", "buyers are weak").
    assert tier(head + "Vốn: 3.0%\n• Giá đang cao hơn giá ví, lực mua yếu, phe short mạnh") is None
    # "TB" is "average" in the details, a tier only where the tier is written.
    assert tier(head + "Vốn: 3.0%\n• Giá hiện tại: chênh nhẹ +1.1% so với giá ví (TB 65.10) | Vào TB: $64") is None
    assert tier("🟡 MỞ LONG NVDA @ $164.0 · TB\nVốn: 1%\n• giá ví (TB 65.10)") == "tb"
    assert tier(head + "Độ tin cậy: Trung bình · Kiểu: 🌊 Swing\n• giá ví (TB 65.10)") == "tb"
    # The ticker itself is not a tier.
    assert tier("🟢 MỞ LONG CAO @ $12.0\nVốn: 1%") is None


def test_bot_two_different_tiers_is_no_tier(cfg, clock):
    tier = lambda text: stock_bot.parse(text).tier
    head = "🟢 MỞ LONG NVDA @ $164.0"
    # The header and the "Độ tin cậy:" line disagree.
    assert tier(head + " · CAO\nĐộ tin cậy: YẾU · Kiểu: 🌊 Swing") == "cao+yeu"
    assert "cao+yeu" not in cfg.stock_bot.tier_size_pct
    # Neither names a tier, and the rest of the message has two.
    assert tier(head + "\nVốn: 3.0%\n⭐ Tín hiệu: MẠNH\n• Nâng hạng từ YẾU") == "manh+yeu"
    assert tier(head + " · CAO\nĐộ tin cậy: CAO\n• Xếp hạng CAO") == "cao"


def test_bot_tier_on_the_header_wins_over_capitals_elsewhere():
    """Reported on 14 Dec: "· CAO" in the header, then a consensus line that says MẠNH."""
    s = stock_bot.parse("🔴 MỞ SHORT MSTR @ $62.43 · CAO\nVốn: 2.0% | 1 ví ($375k, 1 🐋) | 🏔️ giữ ~9 ngày\n"
                        "🔥 ĐỒNG THUẬN CỰC MẠNH\n🤖 Tin gửi tự động")
    assert (s.action, s.side, s.ticker, s.price, s.tier, s.size_pct) == ("open", "short", "MSTR", 62.43, "cao", 2.0)
    tier = lambda text: stock_bot.parse(text).tier
    head = "🟢 MỞ LONG NVDA @ $164.0"
    assert tier(head + " · YẾU\nVốn: 0.5%\n🔥 ĐỒNG THUẬN CỰC MẠNH") == "yeu"
    assert tier(head + " · CAO\nVốn: 3.0%\n• Nâng hạng từ YẾU") == "cao"
    assert tier(head + "\nĐộ tin cậy: TB · Kiểu: 🌊 Swing\n📈 XU HƯỚNG MẠNH") == "tb"
    # The consensus rating is never the tier, wherever it is written.
    assert tier(head + " · CAO · ĐỒNG THUẬN YẾU\nVốn: 3.0%") == "cao"
    assert tier(head + "\nVốn: 3.0%\n⭐ Tín hiệu: CAO\n🔥 ĐỒNG THUẬN CỰC MẠNH") == "cao"
    assert tier(head + "\nVốn: 3.0%\n🔥 ĐỒNG THUẬN CỰC MẠNH") is None


def test_bot_exit_dec_2026_format():
    """Exits seen live on 3 Dec: "·" instead of "|", and a "$" before the price."""
    a = stock_bot.parse("⚪ THOÁT · ĐÓNG LONG AAPL @ 348.38\n\n• Kết quả: Lỗ -0.84% (vào 351.34 lúc 03/12 00:30)\n"
                        "• Nguyên nhân: danh sách ví mới không giữ mã này\n🤖 Tin gửi tự động")
    assert (a.action, a.side, a.ticker, a.price) == ("close", "long", "AAPL", 348.38)
    b = stock_bot.parse("⚪ THOÁT · ĐÓNG SHORT ANT @ $113.67\nKết quả: Lãi +1.09% | Vào TB: $114.92 (03/12 18:49)\n🤖 Tin gửi tự động")
    assert (b.action, b.side, b.ticker, b.price) == ("close", "short", "ANT", 113.67)


def test_bot_dec_2026_format_is_traded(cfg, clock):
    r = router(cfg)
    [h] = r.process(clock.bot(HOOD_DEC))
    assert isinstance(h, OpenPosition) and (h.ticker, h.side, h.tier, h.ref_price) == ("HOOD", "long", "cao", 68.82)
    [a] = r.process(clock.bot(ANT_DEC))
    assert isinstance(a, OpenPosition) and (a.ticker, a.side, a.tier) == ("ANT", "short", "tham_do")


def test_whale_alert_is_not_a_signal():
    assert stock_bot.parse("↗ HIP-3 · Tăng short XYZ100 12.0% → 16.9% vốn @ 27,566\n0xe653…e6d2 bán $129k") is None
    # Even in capitals: the "12.0% → 16.9% vốn" between ticker and "@" is not a signal header.
    assert stock_bot.parse("↗ HIP-3 · TĂNG SHORT XYZ100 12.0% → 16.9% vốn @ 27,566") is None


def test_bot_duplicates_and_tiers(cfg, clock):
    cfg.stock_bot.tier_size_pct["yeu"] = 0
    r = router(cfg)
    text = "🟢 MẠNH | MỞ LONG SOXL @ 60.92\nVào 2.5% vốn"
    assert isinstance(r.process(clock.bot(text))[0], OpenPosition)
    assert isinstance(r.process(clock.msg(text, fwd="Stock bot"))[0], Skipped)  # admin re-post
    weak = r.process(clock.bot("🔴 YẾU | MỞ SHORT NVDA @ 164.24\nVào 0.5% vốn (1/4 cỡ)"))
    assert isinstance(weak[0], Skipped) and "tier" in weak[0].reason


def test_bot_close_and_resize_actions(cfg, clock):
    r = router(cfg)
    [c] = r.process(clock.bot("⚪ THOÁT | ĐÓNG SHORT NVDA @ 128.40\nLãi +14.46%"))
    assert isinstance(c, ClosePosition) and c.side == "short" and c.ticker == "NVDA"
    [z] = r.process(clock.bot("🔴 YẾU 🐋 | TĂNG SHORT NVDA @ 165.01\n1.7% → 5.0% vốn"))
    assert isinstance(z, ResizePosition) and (z.from_pct, z.to_pct) == (1.7, 5.0)


# -- manual calls ----------------------------------------------------------------
def test_call_split_over_messages(cfg, clock):
    r = router(cfg)
    assert r.process(clock.msg("Long MU entry 606")) == []
    [o] = r.process(clock.msg("Stl 601"))
    assert isinstance(o, OpenPosition)
    assert (o.ticker, o.side, o.entry_type, o.entry_low, o.stop_loss) == ("MU", "long", "limit", 606, 601)
    tps = r.process(clock.msg("Tp 1: 612\nTp 2: 620+"))
    assert [(t.tp_index, t.take_profit) for t in tps] == [(1, 612), (2, 620)]


def test_call_in_one_message(cfg, clock):
    r = router(cfg)
    [o] = r.process(clock.msg("LONG MSTR \nentry now - 90\nSTL dưới 89\nTp quanh vùng 94"))
    assert (o.ticker, o.side, o.entry_type, o.ref_price, o.stop_loss, o.take_profits) == ("MSTR", "long", "market", 90, 89, [94])


def test_stop_and_entry_typed_against_the_number(cfg, clock):
    r = router(cfg)
    [o] = r.process(clock.msg("short TSLA\nEntry 422\nStl427\nTP1: 415"))
    assert (o.ticker, o.side, o.entry_type, o.entry_low, o.stop_loss, o.take_profits) == ("TSLA", "short", "limit", 422, 427, [415])
    [p] = r.process(clock.msg("long MU entry606 sl601", after=600))
    assert (p.ticker, p.entry_low, p.stop_loss) == ("MU", 606, 601)


def test_call_with_entry_on_its_own_message(cfg, clock):
    r = router(cfg)
    assert r.process(clock.msg("short TSLA")) == []
    assert r.process(clock.msg("Entry 422")) == []
    [o] = r.process(clock.msg("Stl427"))
    assert (o.ticker, o.side, o.entry_type, o.entry_low, o.stop_loss) == ("TSLA", "short", "limit", 422, 427)
    [tp] = r.process(clock.msg("TP1: 415"))
    assert isinstance(tp, ManagePosition) and (tp.ticker, tp.tp_index, tp.take_profit) == ("TSLA", 1, 415)


def test_limit_zone_short_with_two_tps(cfg, clock):
    r = router(cfg)
    [o] = r.process(clock.msg("canh limit short 150-151 NVDA stop  153\n\nTP1: 147\nTP2:  143"))
    assert (o.side, o.entry_type, o.entry_low, o.entry_high, o.stop_loss, o.take_profits) == ("short", "limit", 150, 151, 153, [147, 143])


def test_entry_now_range_and_percent_stop(cfg, clock):
    r = router(cfg)
    [o] = r.process(clock.msg("Short sndk entry sndk now - 840\n\nStl 852"))
    assert (o.ticker, o.entry_type, o.ref_price, o.stop_loss) == ("SNDK", "market", 840, 852)
    [p] = r.process(clock.msg("long scalp nbis stop 2%", after=600))
    assert (p.ticker, p.entry_type, p.stop_loss, p.stop_loss_pct) == ("NBIS", "market", None, 2.0)


def test_small_size_follow_up(cfg, clock):
    r = router(cfg)
    assert r.process(clock.msg("Short soxs 68 vol nhot")) == []
    assert r.process(clock.msg("Nhỏ")) == []
    [o] = r.process(clock.msg("Stop 70"))
    assert (o.ticker, o.side, o.entry_low, o.stop_loss, o.small) == ("SOXS", "short", 68, 70, True)


def test_call_without_stop_expires(cfg, clock):
    r = router(cfg)
    assert r.process(clock.msg("e TRunk đang canh limit buy NVDA")) == []
    [s] = r.tick(clock.t + __import__("datetime").timedelta(seconds=cfg.manual.merge_window_seconds + 1))
    assert isinstance(s, Skipped) and "stop loss" in s.reason


def test_ambiguous_tickers_are_not_symbols(cfg, clock):
    r = router(cfg)  # BE and NOW are QFEX tickers in the test refdata
    r.process(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 60.92\nVào 2.5% vốn"))
    [m] = r.process(clock.msg("ae nào tp rồi thì stl BE nha!"))
    assert m.ticker == "SOXL" and m.move_sl_to_entry


# -- management ------------------------------------------------------------------
def test_management_messages(cfg, clock):
    r = router(cfg)
    r.process(clock.bot("🟢 MẠNH ⭐ | MỞ SHORT AMD @ 584.95\nVào 2.1% vốn"))
    [be] = r.process(clock.msg("Lệnh amd ae set stl be đi nhá, giá chạy đc 1 khúc nhot r"))
    assert be.ticker == "AMD" and be.move_sl_to_entry and not be.partial
    [third] = r.process(clock.msg("Mình Tp 1/3 lệnh amd nhá"))
    assert third.partial and abs(third.close_fraction - 1 / 3) < 1e-9 and third.take_profit is None
    [full] = r.process(clock.msg("Amd mình full tp 10% nha, nghit cuối tuần nha ae! G9"))
    assert isinstance(full, ClosePosition) and full.ticker == "AMD"


def test_tp_number_is_not_a_price(cfg, clock):
    r = router(cfg)
    r.process(clock.msg("Short sndk entry sndk now - 840\n\nStl 852"))
    [m] = r.process(clock.msg("Tp 1 nha ae", after=600))
    assert m.partial and m.take_profit is None and m.ticker == "SNDK"
    assert r.process(clock.msg("Cbi tp 2")) == []


def test_tp_price_and_stop_follow_ups(cfg, clock):
    r = router(cfg)
    r.process(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 63.55\nVào 2.5% vốn"))
    [sl] = r.process(clock.msg("Stl 62.6 ae"))
    assert sl.ticker == "SOXL" and sl.stop_loss == 62.6
    r.process(clock.bot("🔴 YẾU | MỞ LONG ANT @ 98.02\nVào 0.6% vốn (1/4 cỡ)"))
    [tp] = r.process(clock.msg("Tp 100$ nha ae"))
    assert tp.ticker == "ANT" and tp.take_profit == 100 and not tp.partial


def test_prepare_words_do_not_trade(cfg, clock):
    r = router(cfg)
    r.process(clock.bot("🟢 MẠNH | MỞ LONG SOXL @ 63.55\nVào 2.5% vốn"))
    assert r.process(clock.msg("Hiện Chưa có signal out nhưng\nAe cũng nên chủ động tp, và stl để bảo toàn vốn")) == []
    assert r.process(clock.msg("Soxl đẫm chưa ae")) == []
    [c] = r.process(clock.msg("Soxl ae nào còn lệnh thig out đi nha"))
    assert isinstance(c, ClosePosition) and c.ticker == "SOXL"


def test_bot_exit_does_not_steal_context(cfg, clock):
    r = router(cfg)
    r.process(clock.msg("Long MU entry 606"))
    r.process(clock.msg("Stl 601"))
    r.process(clock.bot("⚪ THOÁT | ĐÓNG LONG SKHX @ 762.10\nLãi +1.18%", after=3600))
    [m] = r.process(clock.msg("Em tp ở 164 50% r", after=3600))
    assert m.ticker == "MU" and m.partial and m.close_fraction == 0.5


def test_management_inside_merge_window_is_not_a_level(cfg, clock):
    r = router(cfg)
    r.process(clock.msg("Long MU entry 606"))
    r.process(clock.msg("Stl 601"))
    [m] = r.process(clock.msg("Em tp ở 164 50% r"))
    assert m.partial and m.close_fraction == 0.5


def test_stop_symbol_closes(cfg, clock):
    r = router(cfg)
    r.process(clock.msg("long scalp nbis stop 2%"))
    [c] = r.process(clock.msg("Stop nbis ae ạ", after=600))
    assert isinstance(c, ClosePosition) and c.ticker == "NBIS"


def test_followup_without_context_is_skipped(cfg, clock):
    r = router(cfg)
    [s] = r.process(clock.msg("stl be"))
    assert isinstance(s, Skipped)


def test_other_members_are_ignored(cfg, clock):
    r = router(cfg)
    assert r.process(clock.msg("$CRWV short\n\nsl 50,5", sender=6293889179, name="Vinh")) == []
    assert r.process(clock.msg("LONG MSTR entry now - 90 STL 89", sender=123, name="someone")) == []
