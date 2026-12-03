"""python -m copybot {run,replay,check}"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import config as config_mod


def setup_logging(log_file: str, verbose: bool) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # Vietnamese text on Windows consoles
        except (AttributeError, ValueError):
            pass
    Path(log_file).parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    file = RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    file.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(console)
    root.addHandler(file)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def cmd_replay(cfg: config_mod.Config, export: str, offline_refdata: str | None) -> None:
    """Show what the bot would have done for every message in an exported topic."""
    import json

    from .exchange.base import QfexPublic
    from .export import topic_messages
    from .models import OpenPosition, Skipped
    from .router import Router
    from .symbols import SymbolBook

    if offline_refdata:
        ref = json.loads(Path(offline_refdata).read_text(encoding="utf-8"))
        ref = ref["data"] if isinstance(ref, dict) else ref
    else:
        public = QfexPublic(cfg.qfex.rest_url)
        ref = await public.refdata()
        await public.close()
    book = SymbolBook(ref, cfg.symbols)
    router = Router(cfg, book.known_tickers())
    counts: dict[str, int] = {}
    for msg in topic_messages(export, cfg.telegram.topic_id):
        for a in router.process(msg):
            kind = type(a).__name__
            counts[kind] = counts.get(kind, 0) + 1
            fields = {k: v for k, v in vars(a).items() if v not in (None, False, [], "") and k not in ("msg_id", "note", "source")}
            extra = ""
            if isinstance(a, OpenPosition):
                info = book.resolve(a.ticker)
                extra = f" -> {info.symbol}" if info else " -> NO QFEX MARKET (skipped)"
            who = msg.sender_name[:12]
            line = f"#{msg.id} {msg.date:%Y-%m-%d %H:%M}Z {who:12} {kind:15}{extra} {fields}"
            if not isinstance(a, Skipped):
                line += f"\n      text: {msg.text.strip().replace(chr(10), ' / ')[:110]}"
            print(line)
    print("\nSummary:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))


async def cmd_check(cfg: config_mod.Config) -> None:
    """Verify Telegram login, the topic, QFEX market data and (if keys are set) QFEX auth. Places no orders."""
    from .app import make_client, to_chat_message
    from .exchange.base import QfexPublic

    public = QfexPublic(cfg.qfex.rest_url)
    ref = await public.refdata()
    prices = await public.last_prices()
    print(f"QFEX public API OK: {len(ref)} instruments, {len(prices)} prices")

    if cfg.qfex.public_key and cfg.qfex.secret_key:
        from .exchange.qfex import QfexExchange
        ex = QfexExchange(cfg.qfex, public)
        acct = await ex.account()
        bal = acct.get("balance", {})
        held = [p["symbol"] for p in acct.get("positions", []) if float(p.get("position") or 0)]
        print(f"QFEX REST auth OK on account {cfg.qfex.account_id or 'PRIMARY (no qfex.account_id set)'}: "
              f"equity {await ex.equity():,.2f}, available {bal.get('available_balance')}, open positions: {held or 'none'}")
        await ex.start()
        print("QFEX trade websocket auth OK")
        await ex.close()
    else:
        print("QFEX keys not set (.env) - fine for dry run, required for live")

    client = make_client(cfg)
    await client.start()
    me = await client.get_me()
    print(f"Telegram login OK as {me.first_name}")
    chat = await client.get_entity(cfg.telegram.chat)
    print(f"Chat: {getattr(chat, 'title', chat)}")
    print(f"Last messages in topic {cfg.telegram.topic_id}:")
    async for m in client.iter_messages(chat, reply_to=cfg.telegram.topic_id, limit=5):
        msg = await to_chat_message(m)
        print(f"  #{msg.id} [{msg.sender_id} {msg.sender_name}] {msg.text[:80]!r}")

    if cfg.control.bot_token:
        from .control import ControlBot
        owner = cfg.control.owner_id or me.id
        bot = ControlBot(cfg, owner)
        name = await bot.start()
        print(f"Control bot OK: @{name}, obeys Telegram user {owner}. Open it in Telegram and press Start.")
        await bot.stop()
    else:
        print("Control bot not set up (CONTROL_BOT_TOKEN in .env) - reports go to Saved Messages")
    await client.disconnect()
    await public.close()


def main() -> None:
    p = argparse.ArgumentParser(prog="copybot", description="Copy trades from a Telegram topic to QFEX.")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--env", default=".env")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="listen to the topic and copy trades (dry run unless mode: live)")
    r = sub.add_parser("replay", help="show what the bot would do for an exported chat (result.json)")
    r.add_argument("export")
    r.add_argument("--refdata", help="use a saved QFEX /refdata JSON instead of fetching it")
    sub.add_parser("check", help="check Telegram and QFEX connectivity without trading")
    args = p.parse_args()

    cfg = config_mod.load(args.config, args.env)
    if args.cmd == "replay":
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8")
            except (AttributeError, ValueError):
                pass
        asyncio.run(cmd_replay(cfg, args.export, args.refdata))
        return
    setup_logging(cfg.log_file, args.verbose)
    if args.cmd == "check":
        asyncio.run(cmd_check(cfg))
    elif args.cmd == "run":
        from .app import run
        try:
            asyncio.run(run(cfg))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
