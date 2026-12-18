"""Trading 212 monitor: read-only by construction, credentials never leak, alerts are plain thresholds."""

from __future__ import annotations

import json
import stat
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from dourmouse import t212_monitor as m

ACCOUNT = {"currency": "GBP", "totalValue": 10000.0, "cash": {"availableToTrade": 500.0, "inPies": 0, "reservedForOrders": 0},
           "investments": {"currentValue": 9500.0, "totalCost": 9000.0, "unrealizedProfitLoss": 500.0, "realizedProfitLoss": 20.0}}


def _pos(t, price, qty=10, cost=900.0):
    return {"instrument": {"ticker": t, "name": t + " Inc", "currency": "USD", "isin": "x"}, "quantity": qty,
            "currentPrice": price, "averagePricePaid": 90.0,
            "walletImpact": {"currency": "GBP", "totalCost": cost, "currentValue": price * qty, "unrealizedProfitLoss": price * qty - cost}}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("DOURMOUSE_T212_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DOURMOUSE_WORKSPACE", str(tmp_path / "ws"))
    for k in ("T212_MONITOR_API_KEY", "T212_MONITOR_API_SECRET", "T212_MONITOR_ENV"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(m, "_throttle", lambda bare: None)


class _Resp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._raw


def _fake_api(monkeypatch, positions, seen):
    def urlopen(req, timeout=0):
        seen.append((req.get_method(), req.full_url, req.get_header("Authorization")))
        if req.full_url.endswith("/equity/account/summary"):
            return _Resp(ACCOUNT)
        if req.full_url.endswith("/equity/positions"):
            return _Resp(positions)
        return _Resp({"items": [], "nextPagePath": None})
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


def test_not_configured_until_a_key_is_saved():
    assert m.configured() is False
    with pytest.raises(m.T212MonitorNotConfigured):
        m.read_portfolio()


def test_saved_credentials_are_private_and_never_in_status(monkeypatch):
    path = m.save_credentials("KEY123", "SECRET456", "live")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    seen = []
    _fake_api(monkeypatch, [_pos("AAPL", 100)], seen)
    out = json.dumps(m.status())
    assert "KEY123" not in out and "SECRET456" not in out


@pytest.mark.parametrize("path", ["/equity/orders", "/equity/orders/limit", "/equity/orders/123", "/equity/pies",
                                  "/equity/history/exports", "/equity/metadata/instruments", "/anything/else"])
def test_only_allowlisted_read_paths_can_be_called(monkeypatch, path):
    m.save_credentials("k", "s")
    called = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: called.append(1))
    with pytest.raises(RuntimeError, match="refused"):
        m._get(path)
    assert not called


def test_every_request_is_a_get_with_basic_auth(monkeypatch):
    m.save_credentials("k", "s")
    seen = []
    _fake_api(monkeypatch, [_pos("AAPL", 100)], seen)
    p = m.read_portfolio()
    m.read_dividends()
    assert {s[0] for s in seen} == {"GET"}
    assert all(s[2].startswith("Basic ") for s in seen)
    assert p["total_value"] == 10000.0 and p["positions"][0]["ticker"] == "AAPL" and p["positions"][0]["weight_pct"] == 10.0


def test_module_has_no_order_or_write_function():
    names = [n.lower() for n in dir(m)]
    assert not any(w in n for n in names for w in ("place", "cancel", "execute", "post", "delete", "transfer"))
    src = Path(m.__file__).read_text()
    assert "method=\"POST\"" not in src and "method=\"DELETE\"" not in src
    assert not any("order" in t.name or "buy" in t.name or "sell" in t.name for t in m.build_t212_monitor_tool_specs())


def test_http_errors_do_not_leak_the_key(monkeypatch):
    m.save_credentials("KEY123", "SECRET456")

    def boom(req, timeout=0):
        import urllib.error
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(RuntimeError) as e:
        m.read_portfolio()
    assert "KEY123" not in str(e.value) and "SECRET456" not in str(e.value) and "401" in str(e.value)


def _snap(prices, total=10000.0):
    return {"currency": "GBP", "total_value": total, "cash_available": 500.0, "unrealized_pnl": 100.0,
            "positions": [{"ticker": t, "name": t, "price": p, "quantity": 1, "value": p, "instrument_currency": "USD"} for t, p in prices.items()]}


def test_position_and_account_moves_alert_once_per_band():
    st, cfg = {}, dict(m.DEFAULTS, daily_summary=False)
    t = datetime(2026, 12, 16, 10, 0)
    assert m.evaluate(_snap({"AAPL": 100}), [], st, t, cfg) == []  # first look sets the baseline
    a = m.evaluate(_snap({"AAPL": 106}, total=10400), [], st, t, cfg)
    assert [x["title"] for x in a] == ["AAPL up 6.0% today", "Account up 4.0% today"]
    assert m.evaluate(_snap({"AAPL": 107}, total=10450), [], st, t, cfg) == []  # same band, no repeat
    b = m.evaluate(_snap({"AAPL": 111}), [], st, t, cfg)
    assert b and "11.0%" in b[0]["title"]  # next band


def test_small_moves_are_quiet_and_new_day_resets():
    st, cfg = {}, dict(m.DEFAULTS, daily_summary=False)
    m.evaluate(_snap({"AAPL": 100}), [], st, datetime(2026, 12, 16, 10), cfg)
    assert m.evaluate(_snap({"AAPL": 102}, total=10100), [], st, datetime(2026, 12, 16, 11), cfg) == []
    m.evaluate(_snap({"AAPL": 150}, total=15000), [], st, datetime(2026, 12, 17, 10), cfg)
    assert st["baseline"]["day"] == "2026-12-17"


def test_dividends_seed_silently_then_alert_on_new():
    st, cfg = {}, dict(m.DEFAULTS, daily_summary=False)
    old = {"reference": "r1", "ticker": "AAPL", "amount": 1.5, "currency": "GBP", "paid_on": "2026-11-01", "quantity": 3}
    t = datetime(2026, 12, 16, 10)
    assert m.evaluate(_snap({"AAPL": 100}), [old], st, t, cfg) == []
    new = dict(old, reference="r2", amount=2.0, paid_on="2026-12-16")
    a = m.evaluate(_snap({"AAPL": 100}), [new, old], st, t, cfg)
    assert len(a) == 1 and a[0]["title"] == "Dividend: £2.00 from AAPL"
    assert m.evaluate(_snap({"AAPL": 100}), [new, old], st, t, cfg) == []


def test_daily_summary_once_after_the_set_time():
    st, cfg = {}, dict(m.DEFAULTS)
    assert m.evaluate(_snap({"AAPL": 100}), [], st, datetime(2026, 12, 16, 20, 0), cfg) == []
    a = m.evaluate(_snap({"AAPL": 101}), [], st, datetime(2026, 12, 16, 21, 45), cfg)
    assert [x["title"] for x in a] == ["Trading 212 daily summary"]
    assert m.evaluate(_snap({"AAPL": 101}), [], st, datetime(2026, 12, 16, 22, 5), cfg) == []


def test_run_check_posts_to_the_feed_and_saves_state(monkeypatch):
    m.save_credentials("k", "s")
    seen, posted = [], []
    _fake_api(monkeypatch, [_pos("AAPL", 100)], seen)
    res = m.run_check(datetime(2026, 12, 16, 22, 0), notify_fn=lambda kind, title, **kw: posted.append((kind, title, kw)))
    assert res["positions"] == 1 and [p[1] for p in posted] == ["Trading 212 daily summary"]
    assert posted[0][2]["source"] == "t212" and {s[0] for s in seen} == {"GET"}


def test_settings_are_validated():
    assert m.set_settings(position_move_pct=8)["position_move_pct"] == 8.0
    with pytest.raises(ValueError):
        m.set_settings(summary_after="9pm")
    with pytest.raises(ValueError):
        m.set_settings(buy_now=True)
