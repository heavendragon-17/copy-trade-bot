"""Wire Telegram, the router, the trader and the exchange together."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from .config import Config
from .exchange.base import QfexPublic
from .exchange.paper import PaperExchange
from .models import ChatMessage
from .router import Router
from .state import StateStore
from .symbols import SymbolBook
from .trader import Trader

log = logging.getLogger(__name__)


def topic_of(message) -> int | None:
    """Forum topic id of a Telethon message (None = the General topic)."""
    rt = getattr(message, "reply_to", None)
    if rt is None or not getattr(rt, "forum_topic", False):
        return None
    return getattr(rt, "reply_to_top_id", None) or getattr(rt, "reply_to_msg_id", None)


def _display_name(entity) -> str:
    if entity is None:
        return ""
    if getattr(entity, "title", None):
        return entity.title
    parts = [getattr(entity, "first_name", None), getattr(entity, "last_name", None)]
    return " ".join(p for p in parts if p) or getattr(entity, "username", "") or ""


async def to_chat_message(message) -> ChatMessage:
    sender = await message.get_sender()
    name = _display_name(sender)
    fwd = None
    if message.fwd_from:
        fwd_user = getattr(message.fwd_from.from_id, "user_id", None)
        fwd = name if fwd_user and fwd_user == message.sender_id else (message.fwd_from.from_name or f"id:{fwd_user}")
    rt = getattr(message, "reply_to", None)
    return ChatMessage(
        id=message.id, date=message.date, sender_id=message.sender_id, sender_name=name,
        text=message.message or "", reply_to=getattr(rt, "reply_to_msg_id", None), forwarded_from=fwd,
    )


def make_client(cfg: Config):
    from telethon import TelegramClient

    if not (cfg.telegram.api_id and cfg.telegram.api_hash):
        raise SystemExit("Set TG_API_ID and TG_API_HASH in .env (create them at https://my.telegram.org > API development tools).")
    from pathlib import Path
    Path(cfg.telegram.session).parent.mkdir(parents=True, exist_ok=True)
    return TelegramClient(cfg.telegram.session, cfg.telegram.api_id, cfg.telegram.api_hash)


async def make_exchange(cfg: Config, public: QfexPublic):
    if cfg.live:
        from .exchange.qfex import QfexExchange
        ex = QfexExchange(cfg.qfex, public)
    else:
        ex = PaperExchange(public, cfg.paper_balance, state_file=cfg.state_file.replace(".json", ".paper.json"))
    await ex.start()
    return ex


async def run(cfg: Config) -> None:
    from telethon import events

    client = make_client(cfg)
    await client.start()  # first run asks for your phone number and login code
    chat = await client.get_entity(cfg.telegram.chat)
    public = QfexPublic(cfg.qfex.rest_url)
    book = SymbolBook(await public.refdata(), cfg.symbols)
    ex = await make_exchange(cfg, public)
    router = Router(cfg, book.known_tickers())

    async def saved_messages(text: str, buttons=None) -> None:
        await client.send_message("me", text, link_preview=False)

    control = None
    if cfg.control.bot_token:
        from .control import ControlBot

        owner = cfg.control.owner_id or (await client.get_me()).id
        control = ControlBot(cfg, owner, fallback=saved_messages if cfg.telegram.notify_saved_messages else None)
        log.info("Control bot @%s started; it obeys Telegram user %s", await control.start(), owner)
        notify = control.notify
    else:
        notify = saved_messages if cfg.telegram.notify_saved_messages else None
    trader = Trader(cfg, ex, book, StateStore(cfg.state_file), notify)
    if control:
        control.trader = trader

    if cfg.live:
        foreign = sorted(set(await ex.positions()) - set(trader.positions))
        if foreign:
            warning = (f"⚠️ QFEX account {cfg.qfex.account_id or 'primary'} holds positions the copy bot did not open: "
                       f"{', '.join(foreign)}. Is qfex.account_id the copy bot's own subaccount? It will not touch them.")
            log.warning(warning)
            if notify:
                await notify(warning, None)

    mode = "LIVE TRADING" if cfg.live else "DRY RUN (no real orders)"
    log.info("Listening to %s topic %s · %s · tracking %d open bot position(s)",
             cfg.telegram.chat, cfg.telegram.topic_id, mode, len(trader.positions))
    if notify:
        await notify(f"🤖 Copy bot started · {mode} · watching {cfg.telegram.chat} topic {cfg.telegram.topic_id}"
                     + (" · /pos and /close work here" if control else ""), None)

    @client.on(events.NewMessage(chats=chat))
    async def on_message(event) -> None:
        m = event.message
        if topic_of(m) != cfg.telegram.topic_id:
            return
        msg = await to_chat_message(m)
        age = (datetime.now(timezone.utc) - msg.date).total_seconds()
        if age > cfg.telegram.max_signal_age_seconds:
            log.info("Ignoring #%s: %.0fs old", msg.id, age)
            return
        log.info("#%s %s: %s", msg.id, msg.sender_name, msg.text.replace("\n", " / ")[:200])
        await trader.handle(router.process(msg))

    async def housekeeping() -> None:
        last_refdata = asyncio.get_running_loop().time()
        while True:
            await asyncio.sleep(cfg.poll_seconds)
            await trader.handle(router.tick(datetime.now(timezone.utc)))
            await trader.poll()
            if asyncio.get_running_loop().time() - last_refdata > 3600:
                try:
                    trader.book = SymbolBook(await public.refdata(), cfg.symbols)
                    last_refdata = asyncio.get_running_loop().time()
                except Exception:  # noqa: BLE001
                    log.warning("Refdata refresh failed", exc_info=True)

    async def watch_zones() -> None:
        # Limit-zone calls are entered at market once the price gets there. This only
        # queries QFEX while such a call is waiting.
        while True:
            await asyncio.sleep(cfg.manual.zone_check_seconds)
            await trader.check_triggers()

    tasks = [asyncio.create_task(housekeeping()), asyncio.create_task(watch_zones())]
    try:
        await client.run_until_disconnected()
    finally:
        for task in tasks:
            task.cancel()
        if control:
            await control.stop()
        await ex.close()
        await public.close()
