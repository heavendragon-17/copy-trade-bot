"""Live QFEX client.

REST (https://api.qfex.com) for account data and leverage; the Trade WebSocket
(wss://trade.qfex.com) for orders, which QFEX only accepts over WebSocket.

Auth (docs.qfex.com, and the official CLI's internal/auth/auth.go):
    signature = hex(HMAC-SHA256(secret, f"{nonce}:{unix_ts}"))
REST sends it in x-qfex-* headers; the WebSocket sends it in an "auth" message.

Server messages are keyed by type: {"order_response": {...}}, {"fill_response": {...}},
{"err": {...}}, ... There is no request id, so requests are matched to responses by
client_order_id / order_id.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from typing import Any, Callable

import httpx
import websockets

from ..config import QfexCfg
from .base import Fill, QfexPublic, RestingStop

log = logging.getLogger(__name__)

# Statuses after which an order is no longer working.
_LIVE_STATUSES = {"ACK", "PARTIALLY_FILLED", "NEW", "OPEN", "PENDING", "MODIFIED"}
_FILL_STATUSES = {"FILLED", "PARTIALLY_FILLED", "IOC_PARTIALLY_FILLED", "IOC_CANCELLED", "CANCELLED"}


class QfexError(RuntimeError):
    pass


def sign(secret: str) -> tuple[str, int, str]:
    nonce = secrets.token_hex(16)
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{nonce}:{ts}".encode(), hashlib.sha256).hexdigest()
    return nonce, ts, sig


class _Waiter:
    def __init__(self, payload: dict, match: Callable[[dict], bool], final: Callable[[dict], bool]):
        self.payload = payload
        self.match = match
        self.final = final
        self.last: dict | None = None
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()

    def offer(self, resp: dict) -> None:
        if self.future.done() or not self.match(resp):
            return
        self.last = resp
        if self.final(resp):
            self.future.set_result(resp)

    def offer_error(self, err: dict) -> None:
        if self.future.done():
            return
        incoming = (err.get("incoming_message") or {}).get("params") or {}
        ours = self.payload.get("params", {})
        ids = ("client_order_id", "order_id", "stop_order_id")
        echoed = any(k in incoming for k in ids)
        if not echoed or any(incoming.get(k) and incoming.get(k) == ours.get(k) for k in ids):
            self.future.set_exception(QfexError(f"{err.get('error_code')}: {err.get('message')}"))


class QfexExchange:
    def __init__(self, cfg: QfexCfg, public: QfexPublic):
        if not (cfg.public_key and cfg.secret_key):
            raise QfexError("QFEX_PUBLIC_KEY and QFEX_SECRET_KEY must be set in .env for live mode")
        self.cfg = cfg
        self.public = public
        self.http = httpx.AsyncClient(base_url=cfg.rest_url, timeout=15)
        self._ws: Any = None
        self._ready = asyncio.Event()
        self._closing = False
        self._task: asyncio.Task | None = None
        self._waiters: list[_Waiter] = []
        self._send_lock = asyncio.Lock()
        self.filled: dict[str, float] = {}  # order_id -> filled qty
        self._fill_cost: dict[str, float] = {}
        self._confirmed: dict[str, tuple[float, float]] = {}  # order_id -> (qty, cost) read from the trade list
        self._seen_trades: set[str] = set()
        self._coid_to_oid: dict[str, str] = {}
        self._status: dict[str, str] = {}  # order_id -> last status seen

    # -- lifecycle -------------------------------------------------------------
    async def start(self) -> None:
        self._task = asyncio.create_task(self._ws_loop(), name="qfex-ws")
        await asyncio.wait_for(self._ready.wait(), timeout=30)

    async def close(self) -> None:
        self._closing = True
        if self._ws is not None:
            await self._ws.close()
        if self._task:
            self._task.cancel()
        await self.http.aclose()

    # -- REST --------------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        nonce, ts, sig = sign(self.cfg.secret_key or "")
        h = {
            "x-qfex-public-key": self.cfg.public_key or "",
            "x-qfex-hmac-signature": sig,
            "x-qfex-nonce": nonce,
            "x-qfex-timestamp": str(ts),
        }
        if self.cfg.account_id:
            h["x-qfex-requested-account-id"] = self.cfg.account_id
        return h

    async def _rest(self, method: str, path: str, body: dict | None = None) -> Any:
        r = await self.http.request(method, path, json=body, headers=self._headers())
        if r.status_code >= 400:
            raise QfexError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else None

    async def account(self) -> dict:
        return await self._rest("GET", "/user/positions")

    async def balance(self) -> float:
        d = await self.account()
        return float(d["balance"]["available_balance"])

    async def equity(self) -> float:
        """Account value of the traded (sub)account."""
        try:
            d = await self._rest("GET", "/user/subaccounts/balance")
            for acc in d.get("accounts", []):
                mine = acc.get("account_id") == self.cfg.account_id if self.cfg.account_id else acc.get("is_master")
                if mine and acc.get("equity") is not None:
                    return float(acc["equity"])
        except QfexError as e:  # e.g. a key limited to one subaccount may not list balances
            log.debug("subaccounts/balance unavailable: %s", e)
        b = (await self.account())["balance"]
        return sum(float(b.get(k) or 0) for k in ("available_balance", "position_margin", "order_margin"))

    async def order_status(self, order_id: str) -> str | None:
        return self._status.get(order_id)

    async def positions(self) -> dict[str, float]:
        d = await self.account()
        return {p["symbol"]: float(p.get("position") or 0) for p in d.get("positions", []) if float(p.get("position") or 0)}

    async def set_leverage(self, symbol: str, leverage: float) -> None:
        await self._rest("POST", "/user/leverage", {"symbol": symbol, "leverage": float(leverage)})

    async def last_prices(self) -> dict[str, float]:
        return await self.public.last_prices()

    # -- WebSocket -------------------------------------------------------------
    async def _ws_loop(self) -> None:
        backoff = 1
        url = f"{self.cfg.trade_ws_url.rstrip('/')}?api_key={self.cfg.public_key}"
        while not self._closing:
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=20, max_size=2**22) as ws:
                    await self._authenticate(ws)
                    for channel in ("order_responses", "fills", "stop_orders"):
                        await ws.send(json.dumps({"type": "subscribe", "params": {"channels": [channel]}}))
                    self._ws = ws
                    self._ready.set()
                    backoff = 1
                    log.info("QFEX trade websocket connected")
                    async for raw in ws:
                        self._dispatch(json.loads(raw))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - reconnect on anything
                log.warning("QFEX websocket error: %s", e)
            finally:
                self._ws = None
                self._ready.clear()
                for w in self._waiters:
                    if not w.future.done():
                        w.future.set_exception(QfexError("websocket disconnected"))
            if not self._closing:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _authenticate(self, ws: Any) -> None:
        nonce, ts, sig = sign(self.cfg.secret_key or "")
        params: dict[str, Any] = {"hmac": {"public_key": self.cfg.public_key, "nonce": nonce, "unix_ts": ts, "signature": sig}}
        if self.cfg.account_id:
            params["account_id"] = self.cfg.account_id
        await ws.send(json.dumps({"type": "auth", "params": params}))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            if msg.get("type") == "auth" and msg.get("result") == "success" or msg.get("authenticated") is True:
                return
            if "err" in msg or msg.get("type") in ("Err", "error") or msg.get("authenticated") is False:
                raise QfexError(f"QFEX auth failed: {msg}")
        raise QfexError("QFEX auth timed out")

    def _dispatch(self, msg: dict) -> None:
        resp = msg.get("order_response") or msg.get("stop_order_response")
        if resp:
            if resp.get("client_order_id") and resp.get("order_id"):
                self._coid_to_oid[resp["client_order_id"]] = resp["order_id"]
            if resp.get("order_id") and resp.get("status"):
                self._status[resp["order_id"]] = resp["status"]
            for w in list(self._waiters):
                w.offer(resp)
            return
        fill = msg.get("fill_response")
        if fill:
            tid = fill.get("trade_id")
            if tid and tid in self._seen_trades:
                return
            if tid:
                self._seen_trades.add(tid)
            oid = fill.get("order_id") or self._coid_to_oid.get(fill.get("client_order_id", ""))
            if oid:
                q, px = float(fill.get("quantity") or 0), float(fill.get("price") or 0)
                self.filled[oid] = self.filled.get(oid, 0.0) + q
                self._fill_cost[oid] = self._fill_cost.get(oid, 0.0) + q * px
            return
        if "all_orders_response" in msg:  # the answer to get_user_orders
            for w in list(self._waiters):
                w.offer({"all_orders": msg["all_orders_response"] or {}})
            return
        if "err" in msg or msg.get("type") in ("Err", "error"):
            err = msg.get("err") or msg
            log.warning("QFEX error: %s", err)
            for w in list(self._waiters):
                w.offer_error(err)
            return
        log.debug("QFEX message: %s", msg)

    async def _request(self, payload: dict, match: Callable[[dict], bool], final: Callable[[dict], bool],
                       timeout: float = 10) -> dict | None:
        await asyncio.wait_for(self._ready.wait(), timeout=30)
        w = _Waiter(payload, match, final)
        self._waiters.append(w)
        try:
            async with self._send_lock:
                await self._ws.send(json.dumps(payload))
            return await asyncio.wait_for(w.future, timeout=timeout)
        except asyncio.TimeoutError:
            log.warning("No final QFEX response for %s within %ss (last: %s)", payload.get("type"), timeout, w.last)
            return w.last
        except QfexError as e:
            log.warning("QFEX rejected %s: %s", payload.get("type"), e)
            return {"status": f"ERROR {e}"}
        finally:
            self._waiters.remove(w)

    # -- orders ----------------------------------------------------------------
    async def market(self, symbol: str, side: str, qty: float, reduce_only: bool, ref_price: float) -> Fill:
        """Market order. QFEX requires IOC/FOK and price 0 for MARKET; IOC keeps a partial fill."""
        return await self._ioc(symbol, side, qty, "MARKET", 0, reduce_only, ref_price)

    async def limit_ioc(self, symbol: str, side: str, qty: float, price: float, reduce_only: bool) -> Fill:
        """Fills at `price` or better right away; whatever the book cannot fill there is cancelled."""
        return await self._ioc(symbol, side, qty, "LIMIT", price, reduce_only, price)

    async def _ioc(self, symbol: str, side: str, qty: float, order_type: str, price: float, reduce_only: bool,
                   ref_price: float) -> Fill:
        coid = str(uuid.uuid4())
        params = {"symbol": symbol, "side": side, "order_type": order_type, "order_time_in_force": "IOC",
                  "quantity": qty, "price": price, "reduce_only": reduce_only, "client_order_id": coid}
        resp = await self._request({"type": "add_order", "params": params},
                                   match=lambda r: r.get("client_order_id") == coid,
                                   final=lambda r: r.get("status") not in _LIVE_STATUSES)
        await asyncio.sleep(0.5)  # let trailing fill messages arrive
        oid = (resp or {}).get("order_id") or self._coid_to_oid.get(coid, "")
        filled = self.filled.get(oid, 0.0)
        status = (resp or {}).get("status", "NO_RESPONSE")
        if resp and status in _FILL_STATUSES:
            remaining = float(resp.get("quantity_remaining") or 0)
            filled = max(filled, float(resp.get("quantity") or qty) - remaining)
        if self.filled.get(oid):
            avg = self._fill_cost[oid] / self.filled[oid]
        else:  # no fill messages seen: fall back to the price QFEX echoed, else the pre-trade price
            avg = float((resp or {}).get("price") or 0) or ref_price
        if oid and filled < qty - 1e-9:
            # Anything short of a full fill makes the caller send the rest again, so it has to be right.
            # A partly filled IOC has come back from the websocket as "nothing filled" (NET, 4 Dec: 0.266
            # of 3.887 was missed and sold a second time), so ask QFEX's trade list about this order.
            log.info("%s IOC %s %s: websocket says %s of %s filled; final response %s", symbol, side, order_type, filled, qty, resp)
            q, cost = await self._trades_of(oid)
            if q > filled + 1e-9:
                log.warning("%s IOC %s: the websocket reported %s filled but QFEX's trade list has %s; using the trade list",
                            symbol, side, filled, q)
                self._confirmed[oid] = (q, cost)
                filled, avg = q, cost / q
        return Fill(filled, avg, status, oid)

    async def _trades_of(self, order_id: str) -> tuple[float, float]:
        """(quantity, cost) QFEX has on record for one order; (0, 0) if it cannot be read."""
        try:
            d = await self._rest("GET", f"/user/trade?exchange_order_id={order_id}&limit=100")
        except Exception:  # noqa: BLE001 - a check on top of the websocket, never a reason to fail the order
            log.warning("Could not read the trades of order %s", order_id, exc_info=True)
            return 0.0, 0.0
        rows = [t for t in (d or {}).get("data") or [] if t.get("order_id") == order_id]
        qty = sum(float(t.get("quantity") or 0) for t in rows)
        return qty, sum(float(t.get("quantity") or 0) * float(t.get("price") or 0) for t in rows)

    async def place_limit(self, symbol: str, side: str, qty: float, price: float, reduce_only: bool) -> str | None:
        coid = str(uuid.uuid4())
        params = {"symbol": symbol, "side": side, "order_type": "LIMIT", "order_time_in_force": "GTC",
                  "quantity": qty, "price": price, "reduce_only": reduce_only, "client_order_id": coid}
        resp = await self._request({"type": "add_order", "params": params},
                                   match=lambda r: r.get("client_order_id") == coid, final=lambda r: True)
        if resp and resp.get("order_id") and resp.get("status") in ("ACK", "NEW", "OPEN", "PARTIALLY_FILLED", "FILLED"):
            return resp["order_id"]
        log.warning("Limit order on %s not accepted: %s", symbol, resp)
        return None

    async def cancel(self, symbol: str, order_id: str) -> bool:
        resp = await self._request(
            {"type": "cancel_order", "params": {"order_id": order_id, "symbol": symbol, "cancel_order_id_type": "order_id"}},
            match=lambda r: r.get("order_id") == order_id, final=lambda r: True)
        return bool(resp and resp.get("status") == "CANCELLED")

    async def order_fill(self, order_id: str) -> tuple[float, float]:
        # Two running totals of the same order: fill messages, and the trade list when it was consulted.
        # The larger one is the fuller picture; taking it (not their sum) can never count a fill twice.
        q, cost = self.filled.get(order_id, 0.0), self._fill_cost.get(order_id, 0.0)
        cq, ccost = self._confirmed.get(order_id, (0.0, 0.0))
        if cq > q:
            q, cost = cq, ccost
        return q, (cost / q if q else 0.0)

    async def orderbook(self, symbol: str):
        return await self.public.orderbook(symbol)

    async def place_stop(self, symbol: str, side: str, kind: str, qty: float, trigger: float) -> str | None:
        coid = str(uuid.uuid4())
        params = {"symbol": symbol, "side": side, "order_type": kind, "order_time_in_force": "GTC",
                  "quantity": qty, "price": trigger, "client_order_id": coid}

        def match(r: dict) -> bool:
            if r.get("client_order_id"):
                return r["client_order_id"] == coid
            return r.get("symbol") == symbol and r.get("type") == kind

        resp = await self._request({"type": "add_order", "params": params}, match=match, final=lambda r: True)
        if resp and resp.get("status") == "ACK":
            return resp.get("order_id")
        log.warning("%s order on %s not accepted: %s", kind, symbol, resp)
        return None

    async def modify_stop(self, stop_id: str, symbol: str, side: str, kind: str, qty: float, trigger: float) -> str | None:
        params = {"stop_order_id": stop_id, "symbol": symbol, "side": side, "order_type": kind,
                  "quantity": qty, "price": trigger}
        resp = await self._request(
            {"type": "modify_stop_order", "params": params},
            match=lambda r: r.get("order_id") == stop_id or (r.get("symbol") == symbol and r.get("type") == kind and r.get("status") == "MODIFIED"),
            final=lambda r: True)
        if resp and resp.get("status") == "MODIFIED":
            return resp.get("order_id") or stop_id
        log.warning("Modify %s %s failed: %s", kind, symbol, resp)
        return None

    async def cancel_stop(self, stop_id: str) -> bool:
        resp = await self._request({"type": "cancel_stop_order", "params": {"stop_order_id": stop_id}},
                                   match=lambda r: r.get("order_id") == stop_id, final=lambda r: True)
        return bool(resp and resp.get("status") == "CANCELLED")

    async def resting_stops(self, symbol: str) -> list[RestingStop]:
        """Active stop-loss / take-profit orders on `symbol`, including ones placed from the QFEX UI."""
        resp = await self._request({"type": "get_user_orders", "params": {"limit": 100, "offset": 0, "symbol": symbol}},
                                   match=lambda r: "all_orders" in r, final=lambda r: True)
        if not resp or "all_orders" not in resp:
            raise QfexError(f"could not list the open orders on {symbol}: {resp}")
        out = []
        for o in (resp["all_orders"] or {}).get("orders") or []:
            if o.get("symbol") == symbol and o.get("type") in ("STOP_LOSS", "TAKE_PROFIT") and o.get("order_id"):
                out.append(RestingStop(o["order_id"], str(o.get("side")), o["type"],
                                       float(o.get("quantity_remaining") or o.get("quantity") or 0), float(o.get("price") or 0)))
        return out

    async def tick(self) -> None:
        return None
