"""Parser for a human caller's messages (TrunK2510 in "Trunk's Call").

Calls are informal Vietnamese and are often split over several messages:

    Long MU entry 606          <- side + symbol + entry
    Stl 601                    <- stop loss, seconds later
    Tp 1: 612 / Tp 2: 620+     <- take profits

    LONG MSTR / entry now - 90 / STL dưới 89 / Tp quanh vùng 94
    canh limit short 150-151 NVDA stop 153 / TP1: 147 / TP2: 143
    Short soxs 68 vol nhot / Nhỏ / Stop 70
    long scalp nbis stop 2%

Follow-ups manage the open trade, usually without naming the symbol:

    stl be / STL BE                -> move stop loss to entry
    Tp 1 nha ae / Tp1 r / Hit tp 1 -> take partial profit now
    mình tp 1/3 / tp 50% r / té 66% -> partial profit, explicit fraction
    Full tp / Mình fully out / out đi / Stop nbis -> close everything
    Tp 2 90 nha / Tp đầu quanh 66   -> place a take-profit order at that price
    Stl 62.6 ae                    -> set / move stop loss

A new call is only emitted once it has a stop loss (configurable), because a
side + symbol alone ("e Trunk đang canh limit buy NVDA") is often just a heads-up.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from ..models import Action, ChatMessage, ClosePosition, ManagePosition, OpenPosition, Skipped
from ..textutil import NUM, normalize, parse_number

SOURCE = "manual"

# Tickers that are also ordinary words in this chat ("stl BE" = breakeven,
# "entry now", "bú"...). They only count when written as $TICKER.
AMBIGUOUS_TICKERS = {
    "A", "AI", "ALL", "AN", "B", "BA", "BB", "BE", "BOT", "BUG", "CAT", "CO", "COST", "DO", "GO",
    "GS", "HOOD", "ICE", "IT", "LA", "MA", "MX", "NET", "NOW", "NU", "OK", "ON", "PL", "PM",
    "PRE", "RUN", "TE", "TO",
}
_NOT_TICKERS = {"LONG", "SHORT", "BUY", "SELL", "TP", "SL", "STL", "ENTRY", "STOP", "LIMIT", "SCALP"}

_TOKEN = re.compile(r"(?<![\w$])(\$?)([A-Za-z][A-Za-z0-9.]{0,9})(?!\w)")
_SIDE = re.compile(r"\b(long|short|buy|sell)\b")
_SIDE_MAP = {"long": "long", "buy": "long", "short": "short", "sell": "short"}

# (?:\b|(?=\d)): the keyword may be typed right against its number ("Entry422", "Stl427").
_ENTRY = re.compile(rf"\bentry(?:\b|(?=\d))[^\d\n]{{0,15}}?(?P<a>now|{NUM})(?:\s*[-–~]\s*(?P<b>now|{NUM}))?")
_AFTER_SIDE = re.compile(
    rf"\b(?:long|short|buy|sell)\b(?:\s+(?:scalp|limit|lai|nhe))*(?:\s+\$?[a-z][a-z0-9.]*)?"
    rf"\s+(?P<a>{NUM})(?:\s*[-–~]\s*(?P<b>{NUM}|now))?"
)
_FILLER = r"(?:(?:duoi|tren|o|tai|quanh|vung|khoang|dau|dan|nhe)\s+)*"
_STOP = re.compile(
    rf"\b(?:stl|sl|stoploss|stop\s*loss|stop)(?:\b|(?=\d))\s*[:\-]?\s*{_FILLER}(?P<v>be\b|{NUM}\s*%?)"
)
_TP = re.compile(rf"\btp\s*(?P<idx>\d)?\b\s*[:\-]?\s*{_FILLER}(?P<v>{NUM})\s*(?P<pct>%)?")
_SMALL = re.compile(r"\b(?:vol\s*(?:nho|nhot|nhe)|nho|nhot|bet nhe|size nho)\b")
_LIMIT = re.compile(r"\blimit\b")

_PREPARE = re.compile(r"\b(?:cbi|chuan bi|canh|sap|chua)\b")
_TRADE_TALK = re.compile(r"\b(?:tp\d?|stl|sl|stop|chot|te|entry|long|short|buy|sell|cbi|chuan bi|canh)\b")
_BE = re.compile(r"\b(?:stl|sl|stop|keo|doi|ve|giu)\s+(?:o\s+)?be\b")
_BE_UPPER = re.compile(r"\bBE\b")
_FULL = re.compile(
    r"\bfull\s*tp\b|\bfully?\s*out\b|\bout\s+(?:di|het)\b|\b(?:dong|chot|thoat)\s+het\b|\bfull\s*close\b"
)
_STOP_SYMBOL = re.compile(r"\bstop\s+\$?([a-z][a-z0-9.]*)")
_TP_WORD = re.compile(r"\b(?:tp|chot|te)\b")
_TAKEN = re.compile(r"\b(?:r|roi|hit|xong)\b")
_TP1_BARE = re.compile(r"\btp\s*1\b(?!\s*[:\-]?\s*\d)")
_FRACTION = re.compile(
    r"\b(?:tp|chot|te|dong)\b[^\n]{0,25}?(?:(?P<a>\d)\s*/\s*(?P<b>\d)|(?P<nua>\bnua\b)|(?P<pct>\d{1,3})\s*%)"
)


def find_tickers(text: str, known: set[str]) -> list[str]:
    out: list[str] = []
    for dollar, word in _TOKEN.findall(text):
        sym = word.rstrip(".").upper()
        if sym in _NOT_TICKERS or sym not in known:
            continue
        if sym in AMBIGUOUS_TICKERS and not dollar:
            continue
        if sym not in out:
            out.append(sym)
    return out


def _fraction(t: str) -> float | None:
    m = _FRACTION.search(t)
    if not m:
        return None
    if m["a"]:
        a, b = int(m["a"]), int(m["b"])
        return a / b if 0 < a < b else None
    if m["nua"]:
        return 0.5
    pct = int(m["pct"])
    return pct / 100 if 0 < pct <= 100 else None


def _stop(t: str) -> tuple[float | None, float | None, bool]:
    """-> (price, pct, is_breakeven)"""
    m = _STOP.search(t)
    if not m:
        return None, None, False
    v = m["v"].strip()
    if v == "be":
        return None, None, True
    if v.endswith("%"):
        return None, parse_number(v[:-1]), False
    return parse_number(v), None, False


def _tps(t: str) -> list[tuple[int | None, float]]:
    out = []
    for m in _TP.finditer(t):
        if m["pct"]:
            continue
        if m["idx"] is None and re.fullmatch(r"[1-5]", m["v"]):
            continue  # "Tp 1 nha ae" / "Cbi tp 2": a TP number, not a price
        v = parse_number(m["v"])
        if v is not None:
            out.append((int(m["idx"]) if m["idx"] else None, v))
    return out


@dataclass
class _Call:
    ticker: str
    side: str
    started: datetime
    last: datetime
    msg_id: int
    entry_type: str = "market"
    entry_low: float | None = None
    entry_high: float | None = None
    ref_price: float | None = None
    stop_loss: float | None = None
    stop_loss_pct: float | None = None
    take_profits: list[float] = field(default_factory=list)
    small: bool = False
    emitted: bool = False

    def merge_fields(self, t: str, limit_hint: bool) -> None:
        price, pct, _be = _stop(t)
        if price is not None:
            self.stop_loss = price
        if pct is not None:
            self.stop_loss_pct = pct
        for _idx, v in _tps(t):
            if v not in self.take_profits:
                self.take_profits.append(v)
        if _SMALL.search(t):
            self.small = True
        if self.entry_low is None:
            m = _ENTRY.search(t) or _AFTER_SIDE.search(t)
            if m:
                parts = [m["a"], m["b"]]
                nums = [parse_number(p) for p in parts if p and p != "now"]
                nums = [n for n in nums if n is not None]
                if nums:
                    self.entry_low, self.entry_high = min(nums), max(nums)
                    self.ref_price = nums[0]
                self.entry_type = "market" if "now" in parts or not nums else "limit"
        if limit_hint and self.entry_low is not None:
            self.entry_type = "limit"

    def to_action(self) -> OpenPosition:
        return OpenPosition(
            source=SOURCE, ticker=self.ticker, side=self.side, msg_id=self.msg_id,
            ref_price=self.ref_price, entry_type=self.entry_type,
            entry_low=self.entry_low, entry_high=self.entry_high,
            stop_loss=self.stop_loss, stop_loss_pct=self.stop_loss_pct,
            take_profits=sorted(self.take_profits, reverse=self.side == "short"),
            small=self.small,
        )


class ManualParser:
    def __init__(self, known_tickers: set[str], merge_window_seconds: float = 180,
                 require_stop_loss: bool = True, follow_management: bool = True):
        self.known = known_tickers
        self.window = merge_window_seconds
        self.require_sl = require_stop_loss
        self.follow_management = follow_management
        self.active: _Call | None = None

    # -- public -------------------------------------------------------------
    def process(self, msg: ChatMessage) -> list[Action]:
        actions = self.tick(msg.date)
        if msg.forwarded_from and msg.forwarded_from != msg.sender_name:
            return actions  # someone else's content, not the caller's own call
        text = msg.text or ""
        t = normalize(text)
        if not t.strip():
            return actions
        tickers = find_tickers(text, self.known)
        side = _SIDE.search(t)

        if side and tickers and not _FULL.search(t):
            if self.active and not self.active.emitted:
                actions.append(Skipped(self.active.msg_id, f"{self.active.ticker} call replaced before it had a stop loss"))
            call = _Call(ticker=tickers[0], side=_SIDE_MAP[side[1]], started=msg.date, last=msg.date, msg_id=msg.id)
            call.merge_fields(t, bool(_LIMIT.search(t)))
            self.active = call
            actions += self._maybe_emit(call)
            return actions

        call = self.active
        if call and (msg.date - call.last).total_seconds() <= self.window and self._is_call_detail(t, tickers, call):
            call.last = msg.date
            if not call.emitted:
                call.merge_fields(t, bool(_LIMIT.search(t)))
                actions += self._maybe_emit(call)
            else:
                actions += self._follow_up_levels(call, t, msg.id)
            return actions

        if self.follow_management:
            actions += self._management(msg, t, tickers)
        return actions

    def mentioned(self, msg: ChatMessage) -> str | None:
        """The symbol a trade-talk message names ("cbi tp 1 tsla"), even when it asks for nothing.

        The router makes it the current topic, so the next "tp ở 416" is read as being about it.
        """
        if msg.forwarded_from and msg.forwarded_from != msg.sender_name:
            return None
        t = normalize(msg.text or "")
        if not _TRADE_TALK.search(t):
            return None
        tickers = find_tickers(msg.text or "", self.known)
        return tickers[0] if tickers else None

    def tick(self, now: datetime) -> list[Action]:
        call = self.active
        if not call or call.emitted:
            return []
        if (now - call.started).total_seconds() <= self.window:
            return []
        self.active = None
        if self.require_sl:
            return [Skipped(call.msg_id, f"{call.side} {call.ticker} call never got a stop loss; not traded")]
        call.emitted = True
        return [call.to_action()]

    # -- internals ----------------------------------------------------------
    def _maybe_emit(self, call: _Call) -> list[Action]:
        if call.emitted:
            return []
        if call.stop_loss is None and call.stop_loss_pct is None:
            return []
        call.emitted = True
        return [call.to_action()]

    @staticmethod
    def _is_call_detail(t: str, tickers: list[str], call: _Call) -> bool:
        if tickers and call.ticker not in tickers:
            return False
        if _FULL.search(t) or _BE.search(t) or _fraction(t) or _TAKEN.search(t):
            return False  # "tp 50% r", "stl be": managing the trade, not adding levels
        price, pct, _ = _stop(t)
        entry = call.entry_low is None and not call.emitted and bool(_ENTRY.search(t))  # "Entry 422" on its own line
        return price is not None or pct is not None or bool(_tps(t)) or bool(_SMALL.search(t)) or entry

    @staticmethod
    def _follow_up_levels(call: _Call, t: str, msg_id: int) -> list[Action]:
        out: list[Action] = []
        price, _pct, _ = _stop(t)
        if price is not None:
            out.append(ManagePosition(SOURCE, call.ticker, msg_id, stop_loss=price, note="stop loss follow-up"))
        for idx, v in _tps(t):
            out.append(ManagePosition(SOURCE, call.ticker, msg_id, take_profit=v, tp_index=idx, note="take-profit follow-up"))
        return out

    def _management(self, msg: ChatMessage, t: str, tickers: list[str]) -> list[Action]:
        ticker = tickers[0] if tickers else None
        prepare = bool(_PREPARE.search(t))

        stop_sym = _STOP_SYMBOL.search(t)
        if stop_sym and stop_sym[1].upper() in tickers and not prepare:
            return [ClosePosition(SOURCE, stop_sym[1].upper(), msg.id, note="caller stopped out")]
        if _FULL.search(t) and not prepare:
            return [ClosePosition(SOURCE, ticker, msg.id, note="caller closed fully")]

        m = ManagePosition(SOURCE, ticker, msg.id)
        m.move_sl_to_entry = bool(_BE.search(t) or _BE_UPPER.search(msg.text))
        price, _pct, _ = _stop(t)
        m.stop_loss = price
        tps = _tps(t)
        if tps:
            m.tp_index, m.take_profit = tps[0]
        frac = _fraction(t)
        if not prepare and _TP_WORD.search(t) and (frac or _TAKEN.search(t) or _TP1_BARE.search(t)):
            m.partial = True
            m.close_fraction = frac
        if not (m.move_sl_to_entry or m.stop_loss is not None or m.take_profit is not None or m.partial):
            return []
        m.note = msg.text.strip().replace("\n", " / ")[:80]
        return [m]
