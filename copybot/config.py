"""Configuration: config.yaml for settings, .env for secrets."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

# Telegram user IDs in the QFEX Việt Nam group (from the chat export).
TRUNK_ID = 1442671131  # TrunK2510 - the caller
STOCK_BOT_ID = 9298923970  # "STOCK bot" - automated whale-tracking signals
VINH_ID = 6293889179  # Vinhdeptraihehe - admin who created the topic and forwards bot signals


@dataclass
class TelegramCfg:
    chat: str = "qfexvn"
    topic_id: int = 3319  # "Trunk's Call"
    session: str = "data/copybot"
    max_signal_age_seconds: int = 120  # ignore older messages (e.g. after a reconnect)
    notify_saved_messages: bool = True  # send what the bot did to your own Saved Messages
    api_id: int | None = None  # from .env
    api_hash: str | None = None


@dataclass
class QfexCfg:
    rest_url: str = "https://api.qfex.com"
    trade_ws_url: str = "wss://trade.qfex.com"
    account_id: str | None = None  # the copy bot's own subaccount UUID (required for live)
    allow_primary_account: bool = False  # live without a subaccount; would share the account with any other bot
    public_key: str | None = None  # from .env
    secret_key: str | None = None


@dataclass
class StockBotCfg:
    enabled: bool = True
    # Accept the bot's format from the bot itself and from admins who forward it.
    senders: list[int] = field(default_factory=lambda: [STOCK_BOT_ID, TRUNK_ID, VINH_ID])
    # Position value per strength tier, % of account equity. 0 = don't copy that tier.
    tier_size_pct: dict[str, float] = field(default_factory=lambda: {
        "manh": 400.0, "cao": 400.0, "tb": 200.0, "yeu": 100.0, "tham_do": 50.0,
    })
    size_pct: float = 100.0  # a tier label not listed above (one the bot starts using later)
    stop_loss_pct: float | None = 3.0  # protective stop; bot signals have none
    entry_delay_seconds: int = 0  # Trunk suggests waiting 5-10 min off-hours
    dedupe_minutes: int = 15


@dataclass
class ManualCfg:
    enabled: bool = True
    senders: list[int] = field(default_factory=lambda: [TRUNK_ID])
    size_pct: float = 300.0  # position value per call, % of account equity
    small_size_factor: float = 0.5  # when the caller says "vol nhỏ" / "nhẹ"
    merge_window_seconds: int = 180
    require_stop_loss: bool = True
    default_stop_loss_pct: float | None = None  # only used if require_stop_loss is false
    follow_management: bool = True
    tp1_close_fraction: float = 0.5
    limit_order_ttl_minutes: int = 240  # how long to wait for the price to reach a limit-zone call
    zone_check_seconds: int = 3  # how often to check the price while waiting for a zone
    entry_tolerance_pct: float = 0.3  # how far past the entry zone still counts as "at entry"
    context_ttl_hours: float = 24


@dataclass
class RiskCfg:
    leverage: float = 10  # exchange leverage setting: only decides the margin a position ties up
    max_open_positions: int = 5
    max_size_pct_per_trade: float = 400.0  # position value, % of equity
    max_total_size_pct: float = 1200.0  # all open positions together, % of equity
    max_loss_pct_per_trade: float | None = 12.0  # shrink a trade whose stop would lose more than this % of equity
    max_price_deviation_pct: float = 3.0  # QFEX this far from the signal's price either way: wrong symbol, skip
    max_chase_pct: float | None = 1.0  # market entries: skip once the price has already run this far past the signal
    move_sl_to_entry_after_tp1: bool = True


@dataclass
class ExecutionCfg:
    # Entries and exits take liquidity with limit orders priced this far past the best bid/ask, so
    # they never sweep into a thin book. Unfilled size is retried on a fresh book, within the first limit.
    max_slippage_bps: float = 10.0
    max_spread_bps: float | None = 50.0  # entries skip a book whose bid/ask spread is wider than this
    retries: int = 2
    retry_seconds: float = 1.0
    exit_market_fallback: bool = True  # exits finish with a plain market order rather than stay open
    fills_log: str = "data/fills.csv"  # one row per order: book at send time, fill price, slippage
    patient_close_seconds: float = 45.0  # /close without "now": rest at the best price this long, then take the rest
    requote_seconds: float = 3.0


@dataclass
class ControlCfg:
    """Your own Telegram bot (made with @BotFather): commands, and the bot's reports."""

    session: str = "data/controlbot"
    owner_id: int | None = None  # who may command it; default: the Telegram account the copy bot logs in as
    bot_token: str | None = None  # from .env (CONTROL_BOT_TOKEN)


@dataclass
class Config:
    mode: str = "dry_run"  # dry_run | live
    paper_balance: float = 1000.0
    poll_seconds: int = 20
    state_file: str = "data/state.json"
    log_file: str = "logs/copybot.log"
    telegram: TelegramCfg = field(default_factory=TelegramCfg)
    qfex: QfexCfg = field(default_factory=QfexCfg)
    stock_bot: StockBotCfg = field(default_factory=StockBotCfg)
    manual: ManualCfg = field(default_factory=ManualCfg)
    risk: RiskCfg = field(default_factory=RiskCfg)
    execution: ExecutionCfg = field(default_factory=ExecutionCfg)
    control: ControlCfg = field(default_factory=ControlCfg)
    # Signal ticker -> QFEX symbol, for names that differ. Others map to TICKER-USD.
    symbols: dict[str, str | None] = field(default_factory=lambda: {
        "XYZ100": "US100-USD", "SP500": "US500-USD", "ANT": "ANTHROPIC-USD",
    })

    @property
    def live(self) -> bool:
        return self.mode == "live"


def _build(cls: type, data: dict[str, Any] | None, path: str) -> Any:
    data = data or {}
    known = {f.name: f for f in fields(cls)}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"Unknown config key(s) under '{path or 'root'}': {', '.join(sorted(unknown))}")
    kwargs = {}
    for name, value in data.items():
        default = known[name].default_factory() if callable(known[name].default_factory) else known[name].default  # type: ignore[misc]
        if is_dataclass(default) and isinstance(value, dict):
            kwargs[name] = _build(type(default), value, f"{path}.{name}".strip("."))
        elif name == "symbols" and isinstance(value, dict):
            kwargs[name] = {**default, **{str(k).upper(): v for k, v in value.items()}}
        elif isinstance(default, dict) and isinstance(value, dict):
            kwargs[name] = {**default, **{str(k).lower(): v for k, v in value.items()}}
        else:
            kwargs[name] = value
    return cls(**kwargs)


def load(path: str | Path = "config.yaml", env_file: str | Path = ".env") -> Config:
    load_dotenv(env_file)
    p = Path(path)
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else {}
    cfg: Config = _build(Config, raw, "")
    if cfg.mode not in ("dry_run", "live"):
        raise ValueError("mode must be 'dry_run' or 'live'")
    if cfg.live and not cfg.qfex.account_id and not cfg.qfex.allow_primary_account:
        raise ValueError("Live mode needs qfex.account_id: the UUID of the copy bot's own QFEX subaccount, so its "
                         "positions never net with another bot's. (Set qfex.allow_primary_account: true to override.)")
    cfg.telegram.api_id = int(os.environ["TG_API_ID"]) if os.environ.get("TG_API_ID") else None
    cfg.telegram.api_hash = os.environ.get("TG_API_HASH") or None
    cfg.qfex.public_key = os.environ.get("QFEX_PUBLIC_KEY") or None
    cfg.qfex.secret_key = os.environ.get("QFEX_SECRET_KEY") or None
    cfg.control.bot_token = os.environ.get("CONTROL_BOT_TOKEN") or None
    return cfg
