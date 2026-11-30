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

The "↗ HIP-3 · Tăng short XYZ100 ..." whale alerts have no "|" header and are
not signals; they do not match.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from ..textutil import NUM, normalize, parse_number

_HEADER = re.compile(
    rf"(?P<tier>[^|\n]*)\|\s*(?P<action>MỞ|ĐÓNG|TĂNG|GIẢM)\s+(?P<side>LONG|SHORT)\s+"
    rf"(?P<ticker>[A-Z0-9.]+)\s*@\s*(?P<price>{NUM})"
)
_SIZE_OPEN = re.compile(rf"(?:Vào|Size)\s+(?P<pct>{NUM})\s*%")
_SIZE_CHANGE = re.compile(rf"(?P<a>{NUM})\s*%\s*→\s*(?P<b>{NUM})\s*%")
_TIERS = ("tham do", "manh", "yeu", "cao")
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


def parse(text: str) -> BotSignal | None:
    text = unicodedata.normalize("NFC", text)
    m = _HEADER.search(text)
    if not m:
        return None
    price = parse_number(m["price"])
    if price is None:
        return None
    tier_text = normalize(m["tier"])
    tier = next((t.replace(" ", "_") for t in _TIERS if t in tier_text), None)
    sig = BotSignal(
        action=_ACTIONS[m["action"]],
        side=m["side"].lower(),
        ticker=m["ticker"].upper(),
        price=price,
        tier=tier,
    )
    rest = text[m.end():]
    if sig.action == "open":
        s = _SIZE_OPEN.search(rest)
        if s:
            sig.size_pct = parse_number(s["pct"])
    elif sig.action in ("increase", "decrease"):
        s = _SIZE_CHANGE.search(rest)
        if s:
            sig.from_pct, sig.to_pct = parse_number(s["a"]), parse_number(s["b"])
    return sig
