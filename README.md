# QFEX copy-trade bot

Copies trade calls from the **"Trunk's Call"** topic of the *QFEX Việt Nam 🇻🇳 | Chat*
Telegram group ([t.me/qfexvn/3319](https://t.me/qfexvn/3319)) onto your
[QFEX](https://qfex.com) account.

It starts in **dry-run** mode: it uses real QFEX prices but simulates fills and sends no
orders. Switch to live only after you have watched it for a while.

## What it copies

The topic has two kinds of signals, and the bot handles both.

**1. STOCK bot (automated whale-tracker signals).** They're machine-written, so parsing them is reliable.

| Message | Bot action |
|---|---|
| `🟢 MẠNH \| MỞ LONG SOXL @ 60.92` · `Vào 2.5% vốn` | A strong signal: opens a long worth 400% of the account, with a 3% protective stop (`stop_loss_pct`). |
| `🟡 TB \| MỞ LONG MRNA @ 242.39` / `🔴 YẾU …` / `🟠 THĂM DÒ …` | Smaller tiers: 200%, 100% and 50% of the account (`tier_size_pct`). |
| `🔴 YẾU 🐋 \| TĂNG SHORT NVDA @ 165.01` · `1.7% → 5.0% vốn` | Grows the position by the same ratio, up to `max_size_pct_per_trade`. |
| `⚪ THOÁT \| ĐÓNG LONG SOXL @ 65.06` | Closes the position. |

Since December 2026 the STOCK bot writes the tier on its own line instead of before a `|`: `🟢 MỞ LONG HOOD @ 68.82` · `Độ tin cậy: CAO · Kiểu: ⚡ Trong ngày`. A day later it moved to the end of the header: `🟢 MỞ SHORT NET @ $373.59 · CAO`. All three formats are read the same way.

Because the label keeps moving, the tier is not tied to those places: when neither the header nor the `Độ tin cậy:` line names one, a tier word in capitals (`MẠNH`, `CAO`, `YẾU`, `THĂM DÒ`) counts wherever the message has it. Lower-case "cao", "mạnh", "yếu" in a sentence do not, and `TB` / `TRUNG BÌNH` only count on the header or `Độ tin cậy:` line, since the details use TB for "average price" (`Vào TB: $114.92`). If the message names no known tier, or two different ones, the trade gets `stock_bot.size_pct` and the fill report says so.

A tier on the header or `Độ tin cậy:` line wins over capitals elsewhere, and the consensus rating is never the tier: `🔴 MỞ SHORT MSTR @ $62.43 · CAO` followed by `🔥 ĐỒNG THUẬN CỰC MẠNH` is a `CAO` signal (400%), not a `CAO` + `MẠNH` conflict.

Reposts by Trunk or Vinh are ignored as duplicates. The `↗ HIP-3 · Tăng short…` whale alerts are not signals and are ignored.

**2. TrunK2510's own calls.** These are informal and often split across messages. The bot combines messages that arrive within 3 minutes of each other, and only trades a call once it has a stop loss:

```
Long MU entry 606          ┐
Stl 601                    ├─ one call: long MU, limit 606, SL 601, TP1 612, TP2 620
Tp 1: 612 / Tp 2: 620+     ┘
canh limit short 150-151 NVDA stop 153 / TP1: 147 / TP2: 143
LONG MSTR / entry now - 90 / STL dưới 89 / Tp quanh vùng 94
```

It also follows his trade-management messages. Most of them don't name a symbol, so they apply to the most recently discussed one. A message with a price, like `Stl 62.6`, goes to whichever open position that price fits.

| Message | Bot action |
|---|---|
| `stl be`, `STL BE`, `kéo be` | Move the stop loss to the entry price, if the trade is in profit. |
| `Tp 1 nha ae`, `Tp1 r`, `Hit tp 1` | Close 50% of the position (`tp1_close_fraction`). |
| `mình tp 1/3`, `tp 50% r`, `té 66% r` | Close until that fraction of the position is closed in total. This counts cumulatively, so repeating the message doesn't close more. |
| `Full tp`, `Mình fully out`, `out đi`, `Stop nbis` | Close everything. |
| `Tp 2 90 nha`, `Tp đầu quanh 66`, `Stl 62.6` | Place or move a take-profit or stop-loss order. |
| `cbi tp`, `canh…`, `chưa…` | Ignored. These mean "getting ready", "watching" or "not yet". |

Only these Telegram user IDs are trusted: STOCK bot `9298923970` and TrunK2510 `1442671131`. Admin Vinhdeptraihehe `6293889179` is also trusted, but only for forwarded STOCK bot signals. Messages from everyone else in the group are ignored.

### Position size

Sizes are a **% of the subaccount's equity, as position value** (not margin). The default is
300%: a $1,000 account opens a $3,000 position, so a 1% move is $30. Leverage (`risk.leverage`,
default 10x, capped per market) only decides how much margin that position ties up: 400% at 10x
uses 40% of the account as margin.

| Signal | Size |
|---|---|
| Trunk's call | `manual.size_pct` (300%), halved when he says "vol nhỏ" / "nhẹ" |
| STOCK bot 🟢 MẠNH / 🟢 CAO | `stock_bot.tier_size_pct` 400% |
| STOCK bot 🟡 TB · 🔴 YẾU · 🟠 THĂM DÒ | 200% · 100% · 50% (`0` = don't copy that tier). A tier label the bot starts using later gets `stock_bot.size_pct` (100%). |

A trade is then shrunk if needed, never grown:
- `max_size_pct_per_trade` (400%) per position, and `max_total_size_pct` (1200%) for all open positions together. At 10x leverage, margin runs out at about 900% first.
- `max_loss_pct_per_trade` (12%): if hitting the stop would lose more than 12% of the account, the size is cut until it wouldn't. A strong bot trade (400% with the 3% stop) loses exactly 12% if stopped out; a Trunk call at 300% is cut only if its stop is wider than 4%.
- Available margin in the subaccount.

### Safety checks before every entry

- The QFEX price must be within `max_price_deviation_pct` (3%) of the signal's price. This catches stale signals and symbols that don't match. For example, calls quote SNDK at ~840 while QFEX's SNDK-USD trades at ~87, so those calls are skipped.
- No chasing: a market entry is skipped if the price has already moved more than `max_chase_pct` (1%) past the signal's price in the trade's direction. A move the other way (a cheaper entry) is fine.
- Stop loss and take profit are real orders on QFEX, so they still work if the bot is offline.
- QFEX lets stops cover a position only once. If a stop loss set in the QFEX UI already covers a bot position, QFEX cancels the bot's on arrival; the bot then says so once, leaves that stop in charge, and places its own again if it goes away.
- At most `max_open_positions` (5) at once.
- If a stop or take-profit order is cancelled by something other than the bot (by hand, or a cancel-on-disconnect), the bot places it again.
- Limit-zone calls (`canh limit short 150-151 NVDA`) send nothing to QFEX at first. The bot checks the price every `zone_check_seconds` (3 s) and enters once it reaches the zone. A waiting call is dropped after `limit_order_ttl_minutes`, on a close message, or if the price has already passed the stop when the zone is reached.

### How orders are sent

Entries and exits take liquidity right away, but never at any price. Just before sending, the bot reads the QFEX order book and sends a limit order that fills immediately at up to `max_slippage_bps` (10 bp = 0.10%) past the best bid/ask, and cancels whatever the book can't fill there. What's left is retried on a fresh book (`retries`, 1 s apart), but never at a worse price than that first limit: the cap is for the whole order, not for each try, so a hole in a thin book is not chased.
- Before a retry the bot counts what the earlier tries really filled, from QFEX's own trade list when the order came back short, so a fill reported late is not sent a second time.
- An entry that only partly fills keeps what it got and says so in the report.
- Exits that still have something left after the retries finish with a plain market order (`exit_market_fallback`), so a position is never left open.
- Entries skip a book whose bid/ask spread is wider than `max_spread_bps` (50 bp).
- QFEX's stop-loss and take-profit orders still execute at market when triggered.

Every order is written to `data/fills.csv`: the bid/ask when it was sent, the fill price, slippage against the mid and against the signal's price, and how long after the signal it went out. Reports show the slippage too (`slip +2.1 bp vs mid`). Dry runs fill against the real QFEX order book, so they show realistic slippage.

## Control bot: reports and commands

Give the copy bot its own Telegram bot and it sends every report there, with buttons, and takes commands:

| Command | What it does |
|---|---|
| `/pos` | The bot's positions with live PnL, and Close buttons for each. |
| `/close NVDA` | Close at the best price: a limit order on your side of the book (no spread paid), moved if someone posts a better price, for up to `patient_close_seconds` (45 s). Whatever is left is then closed like a normal exit. |
| `/close NVDA 50%` | Close half. |
| `/close NVDA now` | Close right away, like a normal exit. |
| `/close all` / `/close all now` | Every position. Asks you to confirm first. |

Every OPEN report has **Close 50%**, **Close all** (both wait for the best price) and **Close now** buttons. A STOCK bot or caller exit for a symbol that is being closed this way makes it finish at market right away.

Setup: message [@BotFather](https://t.me/BotFather), send `/newbot`, and put the token it gives you in `.env` as `CONTROL_BOT_TOKEN`. Then open your new bot in Telegram and press **Start**. The bot only obeys the Telegram account the copy bot logs in as (or `control.owner_id`) and ignores everyone else. Until you press Start, reports go to Saved Messages.
- Messages older than 2 minutes are ignored, for example after a reconnect.
- Ticker mapping: `XYZ100` → `US100-USD`, `SP500` → `US500-USD`, `ANT` → `ANTHROPIC-USD`. `SKHX` has no USD market on QFEX and is skipped.

## Setup (Windows, PowerShell)

```powershell
python -m venv .venv
```
```powershell
.\.venv\Scripts\pip install -r requirements.txt
```
```powershell
Copy-Item config.example.yaml config.yaml; Copy-Item .env.example .env
```

Then fill in `.env`:

- **Telegram:** create an API app for your own account at <https://my.telegram.org> → *API development tools*, and put the values in `TG_API_ID` / `TG_API_HASH`. The bot reads the group as you, so your account must be a member of the group.
- **QFEX** (live mode only): go to qfex.com → profile → *Developer Settings* → generate API keys with **Execute orders, View orders, View positions, View balance** only. **Never give the key withdrawal permissions.**
- **Control bot** (optional): `CONTROL_BOT_TOKEN`, see [Control bot](#control-bot-reports-and-commands).

Check the connections. This logs in to Telegram the first time, which asks for your phone number and login code, and it places no orders:

```powershell
.\.venv\Scripts\python -m copybot check
```

## Run

```powershell
.\.venv\Scripts\python -m copybot run
```

Every action is logged to the console and to `logs/copybot.log`. It is also sent to your control bot, or without one to your Telegram **Saved Messages** (`notify_saved_messages`). Dry-run positions are kept in `data/`, and every order's slippage in `data/fills.csv`.

See what the bot would have done with a chat export (Telegram Desktop → group → ⋮ → Export chat history → JSON):

```powershell
.\.venv\Scripts\python -m copybot replay "$env:USERPROFILE\Downloads\Telegram Desktop\ChatExport_2026-11-30\result.json"
```

Run the tests:

```powershell
.\.venv\Scripts\python -m pytest
```

## Going live

1. Run in dry-run for several days and read the reports.
2. Create a QFEX **subaccount** for the copy bot, transfer funds to it, and create an API key whose account access is **only that subaccount**. Put its UUID in `qfex.account_id`. Live mode refuses to start without it, so the copy bot can never trade on, or net against, another bot's account.
3. Set `mode: live` in `config.yaml`. Consider smaller `tier_size_pct` / `manual.size_pct` values for the first days.
4. Don't trade by hand in that subaccount. The bot reconciles its positions against the account and would misread your trades. At startup it warns if the account holds positions it didn't open.

## Running on the EC2 host next to the MM bot

The bot is set up to run beside the market-making bot without disturbing it:

- **Separate QFEX subaccount and API key**, so positions, margin and orders never mix.
- **Pinned to CPU 0 at low priority** (`Nice=10`, `CPUWeight=20`, `IOWeight=20`) with a 400 MB memory cap. The MM's live bot keeps CPU 1 to itself.
- **Its own directory, venv and systemd service** (`~/copy_trade_bot`, `copybot.service`). Its command line matches none of the MM scripts' `pgrep`/`pkill` patterns, and it never signals other processes.
- It never sets cancel-on-disconnect, and it never cancels orders it didn't place.

Two QFEX interactions remain because both bots belong to the same QFEX user:
- **Rate limits are per user** (12,000 weight per 60 s, shared by all keys and connections). The copy bot sends a handful of messages per trade and polls REST every 20 s only while it holds positions, so its share is negligible.
- **Shared order book.** In the symbols both bots trade, a copy-bot entry can fill against one of the MM's resting quotes. QFEX's self-trade prevention ("the passive order will be canceled") covers orders from the same trader; you've said it doesn't apply across subaccounts.

Install or update (on the host, in `~/copy_trade_bot`):

```bash
bash deploy/install.sh
```

Then, once:
1. Fill in `~/copy_trade_bot/.env` and `config.yaml` (`qfex.account_id`).
2. Log in to Telegram: `cd ~/copy_trade_bot && .venv/bin/python -m copybot check`. This asks for your phone number and login code, and saves the session in `data/`.
3. `sudo systemctl start copybot`. It also starts on boot. Logs: `journalctl -u copybot -f` or `~/copy_trade_bot/logs/copybot.log`.

Stop it with `sudo systemctl stop copybot`. Positions keep their stop-loss and take-profit orders on QFEX while it's stopped.

## Known limits — read before going live

- **The live QFEX order path has not been run against the real exchange.** It follows QFEX's documentation and the signing code in their official CLI, and it is covered by tests against a fake WebSocket. Some details are not documented, though: the exact format of stop-order responses, and whether `position` in `/user/positions` is signed. Test first on QFEX's test exchange (set `trade_ws_url: wss://trade.qfex.io`; its REST host isn't documented) or with tiny sizes, and watch the first few trades on qfex.com.
- Trunk's calls are free-form chat. The parser was built from all 224 messages in the topic up to 30 Nov 2026, but he may phrase things in new ways. A call without a stop loss is not traded. Calls with no direction word (e.g. "bet nhẹ cú hồi cho nvda ở đây") are not recognised.
- STOCK bot prices come from Hyperliquid HIP-3 markets, so QFEX prices differ slightly. That's why the deviation check exists.
- Copy trading carries real risk of loss. Past results in the channel don't predict future ones.
