"""Parser for the automated "STOCK bot" signals posted in Trunk's Call.

Formats seen in the group (first line, then a details line):

    🟢 MẠNH | MỞ LONG SOXL @ 60.92
    Vào 2.5% vốn · ví 0x9d9c…b3a8 mua $135k

    🔴 YẾU | MỞ SHORT NVDA @ 164.24
    Vào 0.5% vốn (1/4 cỡ) · ...

    🟢 CAO 🐋 ⭐ · 🌊 SWING (~1.4d) | MỞ LONG ANT @ 83.51
    Size 2.3% · 2 ví $751k (1 🐋) · ...

    🔴 YẾU 🐋 | TĂNG SHORT NVDA @ 165.01
    1.7% → 5.0% vốn · ...

    ⚪ THOÁT | ĐÓNG LONG SOXL @ 65.06
    Lãi +2.37% (vào 63.55 lúc 13/11 15:42) · ...

Since December 2026 the header has no "|" and the tier has its own line; exits use "·"
and sometimes a "$" before the price:

    🟢 MỞ LONG HOOD @ 68.82
    Độ tin cậy: CAO · Kiểu: ⚡ Trong ngày (~20 giờ)
    • Gợi ý đi vốn: 2.0% tài khoản

    ⚪ THOÁT · ĐÓNG SHORT ANT @ $113.67
    Kết quả: Lãi +1.09% | Vào TB: $114.92 (03/12 18:49)

A day later the tier moved to the end of the header line and the size line changed again:

    🟢 MỞ SHORT NET @ $373.59 · CAO
    Vốn: 3.0% | 2 ví ($62k) | 🌊 ~1.8 ngày

By 14 December a consensus line follows, rating something else with a tier word:

    🔴 MỞ SHORT MSTR @ $62.43 · CAO
    Vốn: 2.0% | 1 ví ($375k, 1 🐋) | 🏔️ giữ ~9 ngày
    🔥 ĐỒNG THUẬN CỰC MẠNH

The "↗ HIP-3 · Tăng short XYZ100 ..." whale alerts are not signals and do not
match: the action and side are not in capitals and no "@ price" follows the ticker.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from ..textutil import NUM, normalize, parse_number

# "<tier> | MỞ LONG X @ 1.0", "⚪ THOÁT · ĐÓNG LONG X @ $1.0", or "🟢 MỞ LONG X @ 1.0" with only
# emoji before it on its line. The label before the action may itself contain "·"
# ("🟢 CAO ⭐ · 🌊 SWING (~1.4d) | MỞ ..."): the lazy match ends at the separator right before the action.
_HEADER = re.compile(
    rf"(?:(?P<tier>[^|\n]*?)[|·]|^[^\w\n|]*)\s*(?P<action>MỞ|ĐÓNG|TĂNG|GIẢM)\s+(?P<side>LONG|SHORT)\s+"
    rf"(?P<ticker>[A-Z0-9.]+)\s*@\s*\$?(?P<price>{NUM})",
    re.M,
)
_TIER_LINE = re.compile(r"do tin cay\s*:\s*(?P<tier>[^·\n]*)")  # normalized "Độ tin cậy: CAO · ..."
_SPACES = re.compile(r"[ \t ]+")
_SIZE_OPEN = re.compile(rf"(?:Vào\s+|Size\s+|vốn\s*:\s*)(?P<pct>{NUM})\s*%", re.I)  # "đi vốn: 2.0%", "Vốn: 3.0%"
_SIZE_CHANGE = re.compile(rf"(?P<a>{NUM})\s*%\s*→\s*(?P<b>{NUM})\s*%")
# Strength labels, normalized: MẠNH, CAO, TB (trung bình), YẾU, THĂM DÒ. The bot keeps moving the
# label, so it is looked for in two ways:
#  - on the header line and the "Độ tin cậy:" line, in any case. "TB" also means "average" there
#    and below ("Vào TB: $114.92", "(TB 65.10)"), so it does not count when a price follows it.
#  - if neither line names one, anywhere else in the message, but only in capitals and never
#    TB / TRUNG BÌNH: in a sentence "cao", "mạnh", "yếu" are ordinary words, and a wrong CAO would
#    quadruple a position.
# The tier written on those two lines wins over capitals elsewhere: the other lines rate other
# things with the same words ("🔥 ĐỒNG THUẬN CỰC MẠNH" under a "· CAO" header).
_TIER = re.compile(r"\b(tham do|manh|cao|yeu|(?:trung binh|tb)(?!\s*:?\s*\$?\d))\b")
_TIER_CAPS = re.compile(r"\b(THAM DO|MANH|CAO|YEU)\b")
# "ĐỒNG THUẬN CỰC MẠNH" / "Đồng thuận: yếu": how strongly the wallets agree, never the tier.
_CONSENSUS = re.compile(r"dong thuan[^·|\n]*", re.I)
_TIER_SLUG = {"tham do": "tham_do", "trung binh": "tb"}
_ACTIONS = {"MỞ": "open", "ĐÓNG": "close", "TĂNG": "increase", "GIẢM": "decrease"}


@dataclass
class BotSignal:
    action: str  # open | close | increase | decrease
    side: str  # long | short
    ticker: str
    price: float
    tier: str | None
    size_pct: float | None = None  # open
    from_pct: float | None = None  # increase / decrease
    to_pct: float | None = None

    def dedupe_key(self) -> tuple:
        return (self.action, self.side, self.ticker, round(self.price, 6))


def _fold(text: str) -> str:
    """Strip Vietnamese diacritics like normalize(), but keep the case."""
    t = unicodedata.normalize("NFD", text.replace("đ", "d").replace("Đ", "D"))
    return _SPACES.sub(" ", "".join(ch for ch in t if unicodedata.category(ch) != "Mn"))


def _tier(before: str, after: str) -> str | None:
    """The strength tier named in a message, given the text before the action and after the price.

    The header line and the "Độ tin cậy:" line are read first; capitals elsewhere only count when
    those name no tier. One known tier -> its slug. Two different ones in the same reading ->
    "cao+yeu", which is in no size table, so the trade gets the default size and the report shows
    what was read. None known -> the first word(s) of the label where a tier is normally written,
    so a new label shows in reports too.
    """
    before, after = _CONSENSUS.sub("", _fold(before)), _CONSENSUS.sub("", _fold(after))
    line = _TIER_LINE.search(normalize(after))
    places = [normalize(before.rpartition("\n")[2]), normalize(after.partition("\n")[0]), line["tier"] if line else ""]
    found = [k[1] for place in places for k in _TIER.finditer(place)]
    if not found:
        found = [k[1].lower() for k in _TIER_CAPS.finditer(before + "\n" + after)]
    if found:
        return "+".join(dict.fromkeys(_TIER_SLUG.get(t, t) for t in found))
    words = (re.search(r"[a-z]+(?: [a-z]+)?", part) for place in places for part in place.split("·"))
    word = next((w for w in words if w), None)
    return word[0].replace(" ", "_") if word else None


def parse(text: str) -> BotSignal | None:
    text = unicodedata.normalize("NFC", text)
    m = _HEADER.search(text)
    if not m:
        return None
    price = parse_number(m["price"])
    if price is None:
        return None
    rest = text[m.end():]
    sig = BotSignal(
        action=_ACTIONS[m["action"]],
        side=m["side"].lower(),
        ticker=m["ticker"].upper(),
        price=price,
        tier=_tier(text[:m.start("action")], rest),
    )
    if sig.action == "open":
        s = _SIZE_OPEN.search(rest)
        if s:
            sig.size_pct = parse_number(s["pct"])
    elif sig.action in ("increase", "decrease"):
        s = _SIZE_CHANGE.search(rest)
        if s:
            sig.from_pct, sig.to_pct = parse_number(s["a"]), parse_number(s["b"])
    return sig
