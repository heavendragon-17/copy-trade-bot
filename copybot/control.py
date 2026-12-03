"""Your own Telegram bot (made with @BotFather): the copy bot's reports, and commands to it.

Only the owner (by default the Telegram account the copy bot logs in as) is obeyed;
anyone else who finds the bot is ignored.

    /pos               the bot's positions with live PnL, and Close buttons
    /close NVDA        close at the best price for up to patient_close_seconds, then at market
    /close NVDA 50%    close half
    /close NVDA now    close right away (capped taker orders, then market)
    /close all [now]   every position (asks first)
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable

from .config import Config

if TYPE_CHECKING:
    from .trader import Buttons, Trader

log = logging.getLogger(__name__)

COMMANDS = [
    ("pos", "Open positions, with Close buttons"),
    ("close", "Close a position: /close NVDA [50%] [now]"),
    ("help", "What the bot understands"),
]


def help_text(patient_seconds: float) -> str:
    return (
        "/pos – the bot's positions, with Close buttons\n"
        f"/close NVDA – close at the best price for up to {patient_seconds:g}s, then at market\n"
        "/close NVDA 50% – close half\n"
        "/close NVDA now – close right away (capped, then at market)\n"
        "/close all – every position (asks first); /close all now – at market\n\n"
        "Trade reports arrive here. Close 50% / Close all wait for a good price; Close now does not."
    )


@dataclass
class Command:
    kind: str  # help | pos | close
    target: str | None = None  # ticker as typed, or "ALL"
    pct: float = 100.0
    now: bool = False


_PCT = re.compile(r"^(\d{1,3}(?:\.\d+)?)%?$")


def parse_command(text: str) -> Command | str:
    """A Command, or a reply explaining what is wrong."""
    words = text.strip().split()
    if not words or not words[0].startswith("/"):
        return "Commands start with /. Try /help."
    name = words[0][1:].split("@")[0].lower()
    if name in ("start", "help"):
        return Command("help")
    if name in ("pos", "positions"):
        return Command("pos")
    if name != "close":
        return f"Unknown command /{name}. Try /help."
    if len(words) < 2:
        return "Which position? /close NVDA, /close NVDA 50%, /close NVDA now, /close all"
    cmd = Command("close", target=words[1].lstrip("$").upper())
    for w in words[2:]:
        m = _PCT.match(w)
        if w.lower() == "now":
            cmd.now = True
        elif m and 0 < float(m[1]) <= 100:
            cmd.pct = float(m[1])
        else:
            return f"Didn't understand '{w}'. Use a percentage (50%) and/or now."
    return cmd


def parse_button(data: str) -> tuple | None:
    """("close", symbol, pct, now, opened_at) | ("close_all", now) | ("cancel",) | ("pos",)"""
    parts = data.split("|")
    if parts[0] == "c" and len(parts) == 5:
        try:
            return ("close", parts[1], float(parts[2]), parts[3] == "n", int(parts[4]))
        except ValueError:
            return None
    if parts[0] == "ca" and len(parts) == 2:
        return ("close_all", parts[1] == "n")
    if data == "x":
        return ("cancel",)
    if data == "pos":
        return ("pos",)
    return None


class ControlBot:
    def __init__(self, cfg: Config, owner_id: int, fallback: Callable[[str], Awaitable[object]] | None = None):
        from telethon import TelegramClient

        self.cfg = cfg
        self.owner_id = owner_id
        self.fallback = fallback  # Saved Messages, until the bot can reach you
        self.client = TelegramClient(cfg.control.session, cfg.telegram.api_id, cfg.telegram.api_hash)
        self.trader: Trader | None = None
        self.username = ""
        self._told_to_start = False
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> str:
        from telethon import events, functions, types

        await self.client.start(bot_token=self.cfg.control.bot_token)
        me = await self.client.get_me()
        self.username = me.username or str(me.id)
        try:
            await self.client(functions.bots.SetBotCommandsRequest(
                scope=types.BotCommandScopeDefault(), lang_code="",
                commands=[types.BotCommand(command=c, description=d) for c, d in COMMANDS]))
        except Exception:  # noqa: BLE001 - only the "/" menu; commands work without it
            log.warning("Could not set the control bot's command menu", exc_info=True)
        self.client.add_event_handler(self._on_message, events.NewMessage(incoming=True))
        self.client.add_event_handler(self._on_button, events.CallbackQuery())
        return self.username

    async def stop(self) -> None:
        await self.client.disconnect()

    # -- reports -----------------------------------------------------------------
    @staticmethod
    def _markup(buttons: Buttons | None):
        from telethon import Button

        if not buttons:
            return None
        return [[Button.inline(label, data=data.encode()) for label, data in row] for row in buttons]

    async def notify(self, text: str, buttons: Buttons | None = None) -> None:
        try:
            await self.client.send_message(self.owner_id, text, buttons=self._markup(buttons), link_preview=False)
            return
        except Exception:  # noqa: BLE001 - typically: you have not pressed Start in the bot's chat yet
            log.warning("Control bot could not message its owner; using Saved Messages", exc_info=True)
        if self.fallback:
            if not self._told_to_start:
                self._told_to_start = True
                text = (f"⚠️ Your control bot @{self.username} can't message you yet: open it in Telegram and press "
                        f"Start. Until then reports come here.\n\n{text}")
            await self.fallback(text)

    # -- commands ----------------------------------------------------------------
    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _on_message(self, event) -> None:
        if not event.is_private:
            return
        if event.sender_id != self.owner_id:
            log.warning("Control bot: ignoring a message from user %s (not the owner)", event.sender_id)
            return
        if self.trader is None:
            return await event.respond("Still starting up; try again in a moment.")
        cmd = parse_command(event.raw_text or "")
        if isinstance(cmd, str):
            return await event.respond(cmd)
        if cmd.kind == "help":
            return await event.respond(help_text(self.cfg.execution.patient_close_seconds))
        if cmd.kind == "pos":
            text, rows = await self.trader.summary()
            return await event.respond(text, buttons=self._markup(rows))
        # close
        if cmd.target == "ALL":
            n = len(self.trader.positions)
            if not n:
                return await event.respond("The bot has no open positions.")
            how = "now, at market" if cmd.now else f"at the best price (up to {self.cfg.execution.patient_close_seconds:g}s), then at market"
            return await event.respond(f"Close all {n} bot position(s) {how}?", buttons=self._markup(
                [[("Yes, close all", f"ca|{'n' if cmd.now else 'p'}"), ("Cancel", "x")]]))
        info = self.trader.book.resolve(cmd.target)
        if not info:
            return await event.respond(f"No QFEX market for {cmd.target}.")
        if info.symbol not in self.trader.positions:
            return await event.respond(f"The bot has no {info.symbol} position. /pos lists them.")
        self._spawn(self.trader.close_command(info.symbol, cmd.pct, cmd.now))

    async def _on_button(self, event) -> None:
        if event.sender_id != self.owner_id:
            return await event.answer("Not your bot.")
        if self.trader is None:
            return await event.answer("Still starting up; try again in a moment.")
        b = parse_button(event.data.decode(errors="replace"))
        if b is None:
            return await event.answer("Unknown button.")
        if b[0] == "close":
            _, symbol, pct, now, opened_at = b
            await event.answer(f"Closing {pct:g}% of {symbol}{' now' if now else ''}…")
            self._spawn(self.trader.close_command(symbol, pct, now, opened_at))
        elif b[0] == "close_all":
            await event.answer("Closing every position…")
            await event.edit("Closing every bot position…", buttons=None)
            self._spawn(self.trader.close_command(None, 100, b[1]))
        elif b[0] == "cancel":
            await event.answer("Cancelled")
            await event.edit("Cancelled.", buttons=None)
        elif b[0] == "pos":
            text, rows = await self.trader.summary()
            await event.answer()
            await event.respond(text, buttons=self._markup(rows))
