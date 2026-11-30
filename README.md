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
| `🟢 MẠNH \| MỞ LONG SOXL @ 60.92` · `Vào 2.5% vốn` | Opens a long with margin = 2.5% of your available balance (× `size_multiplier`) and a protective stop (`stop_loss_pct`). |
| `🔴 YẾU 🐋 \| TĂNG SHORT NVDA @ 165.01` · `1.7% → 5.0% vốn` | Adds to the position. |
| `⚪ THOÁT \| ĐÓNG LONG SOXL @ 65.06` | Closes the position. |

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

### Safety checks before every entry

- The QFEX price must be within `max_price_deviation_pct` (3%) of the signal's price. This catches stale signals and symbols that don't match. For example, calls quote SNDK at ~840 while QFEX's SNDK-USD trades at ~87, so those calls are skipped.
- Stop loss and take profit are real orders on QFEX, so they still work if the bot is offline.
- Further limits: `max_open_positions`, `max_margin_pct_per_trade`, `max_total_margin_pct`, and leverage capped at each market's maximum.
- Entries and exits are limit-IOC orders priced `slippage_pct` through the market, never unbounded market orders.
- Unmatched limit entries are cancelled after `limit_order_ttl_minutes`.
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

Check the connections. This logs in to Telegram the first time, which asks for your phone number and login code, and it places no orders:

```powershell
.\.venv\Scripts\python -m copybot check
```

## Run

```powershell
.\.venv\Scripts\python -m copybot run
```

Every action is logged to the console and to `logs/copybot.log`. It is also sent to your Telegram **Saved Messages** (`notify_saved_messages`). Dry-run positions are kept in `data/`.

See what the bot would have done with a chat export (Telegram Desktop → group → ⋮ → Export chat history → JSON):

```powershell
.\.venv\Scripts\python -m copybot replay "$env:USERPROFILE\Downloads\Telegram Desktop\ChatExport_2026-11-30\result.json"
```

Run the tests:

```powershell
.\.venv\Scripts\python -m pytest
```

## Going live

1. Run in dry-run for several days and read the Saved Messages reports.
2. Set `mode: live` in `config.yaml` and start with small sizes (e.g. `size_multiplier: 0.25`, `manual.size_pct: 0.5`).
3. Don't trade the same symbols by hand on the same QFEX account (or subaccount). The bot reconciles its positions against the account and would misread your manual trades. Using a dedicated subaccount (`qfex.account_id`) avoids this.

## Known limits — read before going live

- **The live QFEX order path has not been run against the real exchange.** It follows QFEX's documentation and the signing code in their official CLI, and it is covered by tests against a fake WebSocket. Some details are not documented, though: the exact format of stop-order responses, and whether `position` in `/user/positions` is signed. Test first on QFEX's test exchange (set `trade_ws_url: wss://trade.qfex.io`; its REST host isn't documented) or with tiny sizes, and watch the first few trades on qfex.com.
- Trunk's calls are free-form chat. The parser was built from all 224 messages in the topic up to 30 Nov 2026, but he may phrase things in new ways. A call without a stop loss is not traded. Calls with no direction word (e.g. "bet nhẹ cú hồi cho nvda ở đây") are not recognised.
- STOCK bot prices come from Hyperliquid HIP-3 markets, so QFEX prices differ slightly. That's why the deviation check exists.
- Copy trading carries real risk of loss. Past results in the channel don't predict future ones.
