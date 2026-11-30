"""QFEX instrument data: map signal tickers to QFEX symbols, round sizes and prices."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal


@dataclass(frozen=True)
class SymbolInfo:
    symbol: str  # e.g. "NVDA-USD"
    base: str
    tick: Decimal
    lot: Decimal
    min_qty: Decimal
    max_qty: Decimal
    max_leverage: float
    status: str

    def floor_qty(self, q: float) -> float:
        d = (Decimal(str(q)) / self.lot).to_integral_value(rounding=ROUND_DOWN) * self.lot
        return float(min(d, self.max_qty))

    def round_price(self, p: float) -> float:
        return float((Decimal(str(p)) / self.tick).to_integral_value(rounding=ROUND_HALF_UP) * self.tick)

    @property
    def half_lot(self) -> float:
        return float(self.lot) / 2


class SymbolBook:
    def __init__(self, refdata: list[dict], overrides: dict[str, str | None] | None = None):
        self.overrides = {k.upper(): v for k, v in (overrides or {}).items()}
        self.by_symbol: dict[str, SymbolInfo] = {}
        for r in refdata:
            info = SymbolInfo(
                symbol=r["symbol"], base=str(r.get("base_asset", "")).upper(),
                tick=Decimal(str(r["tick_size"])), lot=Decimal(str(r["lot_size"])),
                min_qty=Decimal(str(r["min_quantity"])), max_qty=Decimal(str(r["max_quantity"])),
                max_leverage=float(r.get("default_max_leverage") or 1), status=str(r.get("status", "ACTIVE")),
            )
            self.by_symbol[info.symbol] = info

    def known_tickers(self) -> set[str]:
        return {i.base for i in self.by_symbol.values()} | {k for k, v in self.overrides.items() if v}

    def resolve(self, ticker: str) -> SymbolInfo | None:
        t = ticker.upper()
        if t in self.overrides:
            target = self.overrides[t]
            return self.by_symbol.get(target) if target else None
        return self.by_symbol.get(t if "-" in t else f"{t}-USD")
