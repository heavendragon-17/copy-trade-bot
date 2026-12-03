"""Decide which parser a topic message goes to, and fill in implied symbols."""
from __future__ import annotations

from datetime import datetime, timedelta

from .config import Config
from .models import (Action, ChatMessage, ClosePosition, ManagePosition, OpenPosition, ResizePosition,
                     Skipped)
from .parsing import stock_bot
from .parsing.manual import ManualParser


class Router:
    def __init__(self, cfg: Config, known_tickers: set[str]):
        self.cfg = cfg
        self.bot_senders = set(cfg.stock_bot.senders)
        self.manual_senders = set(cfg.manual.senders)
        self.manual = ManualParser(
            known_tickers | set(cfg.symbols),
            merge_window_seconds=cfg.manual.merge_window_seconds,
            require_stop_loss=cfg.manual.require_stop_loss,
            follow_management=cfg.manual.follow_management,
        )
        self._recent_bot: dict[tuple, datetime] = {}
        self._context: list[tuple[str, datetime]] = []  # symbols discussed, most recent first

    def process(self, msg: ChatMessage) -> list[Action]:
        if self.cfg.stock_bot.enabled and msg.sender_id in self.bot_senders:
            sig = stock_bot.parse(msg.text or "")
            if sig:
                return self._resolve(self._bot_actions(sig, msg), msg.date)
        if self.cfg.manual.enabled and msg.sender_id in self.manual_senders:
            actions = self.manual.process(msg)
            named = self.manual.mentioned(msg)
            if named and not any(getattr(a, "ticker", None) for a in actions):
                self._push_context(named, msg.date)  # "cbi tp 1 tsla": no action, but TSLA is now the topic
            return self._resolve(actions, msg.date)
        return self._resolve(self.manual.tick(msg.date), msg.date)

    def _push_context(self, ticker: str, when: datetime) -> None:
        self._context = [(ticker, when)] + [c for c in self._context if c[0] != ticker][:9]

    def tick(self, now: datetime) -> list[Action]:
        return self._resolve(self.manual.tick(now), now)

    # -- STOCK bot -----------------------------------------------------------
    def _bot_actions(self, sig: stock_bot.BotSignal, msg: ChatMessage) -> list[Action]:
        cutoff = msg.date - timedelta(minutes=self.cfg.stock_bot.dedupe_minutes)
        self._recent_bot = {k: t for k, t in self._recent_bot.items() if t >= cutoff}
        key = sig.dedupe_key()
        if key in self._recent_bot:
            return [Skipped(msg.id, f"duplicate of a {sig.action} {sig.side} {sig.ticker} signal already seen")]
        self._recent_bot[key] = msg.date

        src = "stock_bot"
        if sig.action == "open":
            if not self.cfg.stock_bot.tier_size_pct.get(sig.tier or "", self.cfg.stock_bot.size_pct):
                return [Skipped(msg.id, f"STOCK bot tier '{sig.tier}' is set to 0 (not copied)")]
            return [OpenPosition(src, sig.ticker, sig.side, msg.id, ref_price=sig.price,
                                 size_pct=sig.size_pct, tier=sig.tier)]
        if sig.action == "close":
            return [ClosePosition(src, sig.ticker, msg.id, side=sig.side, ref_price=sig.price, note="STOCK bot exit")]
        if sig.from_pct is None or sig.to_pct is None:
            return [Skipped(msg.id, f"{sig.action} {sig.ticker} signal without a from→to size")]
        return [ResizePosition(src, sig.ticker, sig.side, sig.from_pct, sig.to_pct, msg.id, ref_price=sig.price)]

    # -- symbol context ------------------------------------------------------
    def _resolve(self, actions: list[Action], now: datetime) -> list[Action]:
        out: list[Action] = []
        ttl = timedelta(hours=self.cfg.manual.context_ttl_hours)
        for a in actions:
            if isinstance(a, Skipped):
                out.append(a)
                continue
            if a.at is None:
                a.at = now
            if a.ticker:
                # A bot exit closes that symbol, so it is not what the caller's
                # next "stl be" / "tp 1" refers to.
                if not (isinstance(a, ClosePosition) and a.source == "stock_bot"):
                    self._push_context(a.ticker, now)
            elif isinstance(a, (ManagePosition, ClosePosition)):
                recent = [t for t, ts in self._context if now - ts <= ttl]
                if not recent:
                    out.append(Skipped(a.msg_id, "follow-up message but no recent symbol to apply it to"))
                    continue
                # The most recent symbol, unless the trader finds a price level that only fits another one.
                a.ticker, a.candidates = recent[0], recent
            out.append(a)
        return out


__all__ = ["Router", "OpenPosition", "ClosePosition", "ResizePosition", "ManagePosition", "Skipped"]
