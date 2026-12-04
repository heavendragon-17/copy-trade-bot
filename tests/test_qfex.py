"""QFEX client request/response matching, against a fake websocket (no network)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json

import pytest

from copybot.config import QfexCfg
from copybot.exchange import qfex
from copybot.exchange.qfex import QfexExchange



class FakeWS:
    def __init__(self, ex: QfexExchange, responder):
        self.ex = ex
        self.responder = responder
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.sent.append(msg)
        loop = asyncio.get_running_loop()
        for i, resp in enumerate(self.responder(msg)):
            loop.call_later(0.001 * (i + 1), self.ex._dispatch, resp)


def make(responder, trades: list[dict] | None = None) -> tuple[QfexExchange, FakeWS]:
    ex = QfexExchange(QfexCfg(public_key="pk", secret_key="sk"), public=None)
    ws = FakeWS(ex, responder)
    ex._ws = ws
    ex._ready.set()
    ex.rest_calls = []

    async def rest(method, path, body=None):  # QFEX's trade list, asked about orders that were not fully filled
        ex.rest_calls.append(path)
        return {"data": trades or []}

    ex._rest = rest
    return ex, ws


async def test_partial_ioc_the_websocket_missed_is_read_from_the_trade_list():
    """Seen live on NET: 0.266 of 3.887 filled, the websocket said nothing had, and the retry sold it again."""
    def responder(msg):
        p = msg["params"]
        return [{"order_response": {"order_id": "o9", "client_order_id": p["client_order_id"], "status": "CANCELLED",
                                    "quantity": p["quantity"], "quantity_remaining": p["quantity"]}}]

    trades = [{"order_id": "o9", "quantity": 0.266, "price": 374.15}, {"order_id": "someone-else", "quantity": 5, "price": 1}]
    ex, _ = make(responder, trades)
    fill = await ex.limit_ioc("NET-USD", "SELL", 3.887, 373.78, reduce_only=False)
    assert (fill.qty, fill.avg_price, fill.order_id) == (pytest.approx(0.266), pytest.approx(374.15), "o9")
    assert "exchange_order_id=o9" in ex.rest_calls[0]
    # The fill message turning up afterwards is the same fill, not a second one.
    ex._dispatch({"fill_response": {"trade_id": "t9", "order_id": "o9", "price": 374.15, "quantity": 0.266}})
    assert await ex.order_fill("o9") == (pytest.approx(0.266), pytest.approx(374.15))
    await ex.http.aclose()


async def test_resting_stops_lists_stops_from_any_source():
    def responder(msg):
        assert msg["type"] == "get_user_orders" and msg["params"]["symbol"] == "NET-USD"
        row = lambda **kw: {"status": "ACK", "quantity": 5.979, "quantity_remaining": 5.979, **kw}  # noqa: E731
        return [{"all_orders_response": {"twaps": [], "orders": [
            row(symbol="NET-USD", side="BUY", type="STOP_LOSS", price=366.92, order_id="s1", client_order_id="UI-01a2"),
            row(symbol="NET-USD", side="BUY", type="TAKE_PROFIT", price=351.0, order_id="t1", client_order_id="UI-01a3"),
            row(symbol="NET-USD", side="SELL", type="LIMIT", price=380.0, order_id="l1"),
            row(symbol="AAPL-USD", side="SELL", type="STOP_LOSS", price=340.0, order_id="s2"),
        ]}}]

    ex, _ = make(responder)
    stops = await ex.resting_stops("NET-USD")
    assert [(s.id, s.kind, s.side, s.qty, s.trigger) for s in stops] == [
        ("s1", "STOP_LOSS", "BUY", 5.979, 366.92), ("t1", "TAKE_PROFIT", "BUY", 5.979, 351.0)]
    await ex.http.aclose()


async def test_full_fill_does_not_ask_the_trade_list():
    def responder(msg):
        p = msg["params"]
        base = {"order_id": "o1", "client_order_id": p["client_order_id"]}
        return [{"fill_response": {"trade_id": "t1", "order_id": "o1", "price": 100.0, "quantity": 1.0}},
                {"order_response": {**base, "status": "FILLED", "quantity": 1.0, "quantity_remaining": 0}}]

    ex, _ = make(responder)
    fill = await ex.limit_ioc("AAPL-USD", "BUY", 1.0, 100.1, reduce_only=False)
    assert fill.qty == pytest.approx(1.0) and not ex.rest_calls
    await ex.http.aclose()


def test_signature_matches_documented_scheme(monkeypatch):
    monkeypatch.setattr(qfex.secrets, "token_hex", lambda n: "abc123")
    monkeypatch.setattr(qfex.time, "time", lambda: 1760545414)
    nonce, ts, sig = qfex.sign("secret")
    assert (nonce, ts) == ("abc123", 1760545414)
    assert sig == hmac.new(b"secret", b"abc123:1760545414", hashlib.sha256).hexdigest()


async def test_market_order_collects_fills():
    def responder(msg):
        p = msg["params"]
        base = {"order_id": "o1", "client_order_id": p["client_order_id"], "symbol": p["symbol"], "quantity": p["quantity"]}
        return [
            {"order_response": {**base, "status": "ACK", "quantity_remaining": p["quantity"]}},
            {"fill_response": {"trade_id": "t1", "order_id": "o1", "price": 100.0, "quantity": 0.6}},
            {"fill_response": {"trade_id": "t2", "order_id": "o1", "price": 101.0, "quantity": 0.4}},
            {"fill_response": {"trade_id": "t2", "order_id": "o1", "price": 101.0, "quantity": 0.4}},  # duplicate
            {"order_response": {**base, "status": "FILLED", "quantity_remaining": 0}},
        ]

    ex, ws = make(responder)
    fill = await ex.market("AAPL-USD", "BUY", 1.0, reduce_only=False, ref_price=100.0)
    sent = ws.sent[0]
    assert sent["type"] == "add_order"
    p = sent["params"]
    assert (p["order_type"], p["order_time_in_force"], p["price"], p["reduce_only"]) == ("MARKET", "IOC", 0, False)
    assert fill.qty == pytest.approx(1.0)
    assert fill.avg_price == pytest.approx(100.4)
    assert fill.status == "FILLED"
    await ex.http.aclose()


async def test_market_partial_from_quantity_remaining():
    def responder(msg):
        p = msg["params"]
        return [{"order_response": {"order_id": "o2", "client_order_id": p["client_order_id"], "status": "IOC_CANCELLED",
                                    "quantity": 2.0, "quantity_remaining": 1.5}}]

    ex, _ = make(responder)
    fill = await ex.market("AAPL-USD", "SELL", 2.0, reduce_only=True, ref_price=99.0)
    assert fill.qty == pytest.approx(0.5) and fill.status == "IOC_CANCELLED"
    assert fill.avg_price == 99.0  # no fill messages: falls back to the pre-trade price
    await ex.http.aclose()


async def test_capped_ioc_resting_limit_and_cancel():
    def responder(msg):
        t, p = msg["type"], msg["params"]
        if t == "add_order" and p["order_time_in_force"] == "IOC":
            return [{"order_response": {"order_id": "o3", "client_order_id": p["client_order_id"], "status": "IOC_CANCELLED",
                                        "quantity": p["quantity"], "quantity_remaining": 1.0}},
                    {"fill_response": {"trade_id": "t3", "order_id": "o3", "price": 100.05, "quantity": 1.0}}]
        if t == "add_order":
            return [{"order_response": {"order_id": "o4", "client_order_id": p["client_order_id"], "status": "ACK"}},
                    {"fill_response": {"trade_id": "t4", "order_id": "o4", "price": 100.09, "quantity": 0.5}}]
        if t == "cancel_order":
            return [{"order_response": {"order_id": p["order_id"], "status": "CANCELLED"}}]
        return []

    ex, ws = make(responder)
    fill = await ex.limit_ioc("SOXL-USD", "BUY", 2.0, 100.1, reduce_only=False)
    p = ws.sent[0]["params"]
    assert (p["order_type"], p["order_time_in_force"], p["price"]) == ("LIMIT", "IOC", 100.1)
    assert (fill.qty, fill.avg_price) == (pytest.approx(1.0), pytest.approx(100.05))
    oid = await ex.place_limit("SOXL-USD", "SELL", 3.0, 100.09, reduce_only=True)
    p = ws.sent[1]["params"]
    assert oid == "o4" and (p["order_type"], p["order_time_in_force"], p["reduce_only"]) == ("LIMIT", "GTC", True)
    await asyncio.sleep(0.01)
    assert await ex.order_fill("o4") == (pytest.approx(0.5), pytest.approx(100.09))
    assert await ex.cancel("SOXL-USD", "o4") is True
    assert ws.sent[2] == {"type": "cancel_order", "params": {"order_id": "o4", "symbol": "SOXL-USD", "cancel_order_id_type": "order_id"}}
    await ex.http.aclose()


async def test_stop_place_modify_cancel():
    def responder(msg):
        t, p = msg["type"], msg["params"]
        if t == "add_order":
            return [{"order_response": {"order_id": "s1", "client_order_id": p["client_order_id"], "symbol": p["symbol"],
                                        "type": p["order_type"], "status": "ACK"}}]
        if t == "modify_stop_order":
            return [{"order_response": {"order_id": "s2", "symbol": p["symbol"], "type": p["order_type"], "status": "MODIFIED"}}]
        if t == "cancel_stop_order":
            return [{"order_response": {"order_id": p["stop_order_id"], "status": "CANCELLED"}}]
        return []

    ex, ws = make(responder)
    sid = await ex.place_stop("NVDA-USD", "SELL", "STOP_LOSS", 1.0, 140.0)
    assert sid == "s1"
    assert ws.sent[0]["params"]["price"] == 140.0 and ws.sent[0]["params"]["order_type"] == "STOP_LOSS"
    new = await ex.modify_stop("s1", "NVDA-USD", "SELL", "STOP_LOSS", 1.0, 145.0)
    assert new == "s2"
    assert await ex.cancel_stop("s2") is True
    await ex.http.aclose()


async def test_error_response_fails_only_the_matching_request():
    def responder(msg):
        p = msg["params"]
        return [{"err": {"error_code": "InvalidOrder", "message": "bad price",
                         "incoming_message": {"type": "add_order", "params": {"client_order_id": p["client_order_id"]}}}}]

    ex, _ = make(responder)
    assert await ex.place_stop("NVDA-USD", "SELL", "STOP_LOSS", 1.0, 140.0) is None
    fill = await ex.market("NVDA-USD", "BUY", 1.0, reduce_only=False, ref_price=150.0)
    assert fill.qty == 0 and fill.status.startswith("ERROR")
    await ex.http.aclose()
