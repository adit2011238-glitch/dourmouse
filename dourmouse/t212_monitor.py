"""Trading 212 MONITOR (read-only): portfolio view and cheap alerts. It can never trade.

Safety by construction (the owner's standing rule is no trading):

- The only HTTP method this module can send is GET (``_get``), and only to the paths in ``_READ_PATHS``. Order,
  pie-write and export paths are not in the list, and ``_get`` refuses them again by name. There is no function
  here that builds a POST or DELETE.
- The key should be created in the Trading 212 app with READ scopes only (account, portfolio, history:dividends,
  history:orders, history:transactions). Never tick orders:execute or pies:write. The module cannot check
  scopes, so the setup text says so; the code-level guard above holds even if the key is broader.
- The key and secret are saved by the owner with ``scripts/t212_save_key.py`` (a hidden prompt in Terminal)
  into a private (0600) file under ``data/``, or set as T212_MONITOR_API_KEY / T212_MONITOR_API_SECRET. They are
  never printed, logged, put in a tool reply or in an error text.
- Alerts are plain number checks (no model call): a day move per holding, a day move for the whole account, a new
  dividend, and one daily summary. State lives in ``<workspace>/t212_monitor/state.json``.

Official API (beta): https://docs.trading212.com , HTTP Basic auth, key as user and secret as password.
"""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

_BASES = {"live": "https://live.trading212.com", "demo": "https://demo.trading212.com"}
_API = "/api/v0"
_TIMEOUT = 15
_PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Only these GET paths may ever be called. Everything else is refused before a socket opens.
_READ_PATHS = (
    "/equity/account/summary",
    "/equity/positions",
    "/equity/history/dividends",
)
_FORBIDDEN_WORDS = ("order", "pies", "export")  # belt and braces on top of the allowlist

# Seconds the API wants between calls to one endpoint (per the docs): summary 1/5s, positions 1/1s, dividends 20/min.
_MIN_GAP = {"/equity/account/summary": 5.1, "/equity/positions": 1.1, "/equity/history/dividends": 3.1}

DEFAULTS: dict[str, Any] = {
    "position_move_pct": 5.0,      # a holding is up or down this much since the day's first look
    "portfolio_move_pct": 3.0,     # the whole account is up or down this much since the day's first look
    "daily_summary": True,
    "summary_after": "21:30",      # local clock, 24h; sent once a day on the first check after this time
    "dividends": True,
}

_LOCK = threading.Lock()
_last_call: dict[str, float] = {}


class T212MonitorNotConfigured(RuntimeError):
    pass


# ---- credentials ------------------------------------------------------------------------------------------------

def _data_dir() -> Path:
    override = os.environ.get("DOURMOUSE_T212_DIR", "").strip()
    return Path(override) if override else _PROJECT_ROOT / "data"


def credentials_path() -> Path:
    return _data_dir() / "t212_monitor_credentials.json"


def save_credentials(key: str, secret: str, env: str = "live") -> Path:
    """Used only by scripts/t212_save_key.py. Writes a 0600 file; returns its path."""
    key, secret, env = key.strip(), secret.strip(), env.strip().lower()
    if not key or not secret:
        raise ValueError("both the key and the secret are needed")
    if env not in _BASES:
        raise ValueError("env must be live or demo")
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".t212.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"key": key, "secret": secret, "env": env}, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return path


def _credentials() -> tuple[str, str, str]:
    key = os.environ.get("T212_MONITOR_API_KEY", "").strip()
    secret = os.environ.get("T212_MONITOR_API_SECRET", "").strip()
    env = os.environ.get("T212_MONITOR_ENV", "").strip().lower()
    if not (key and secret):
        try:
            data = json.loads(credentials_path().read_text(encoding="utf-8"))
            key, secret = str(data.get("key", "")).strip(), str(data.get("secret", "")).strip()
            env = env or str(data.get("env", "")).strip().lower()
        except (OSError, ValueError):
            key = secret = ""
    if not (key and secret):
        raise T212MonitorNotConfigured(
            "no Trading 212 key saved yet. In the Trading 212 app make an API key with READ permissions only "
            "(account, portfolio, history), then run: python scripts/t212_save_key.py"
        )
    return key, secret, (env if env in _BASES else "live")


def configured() -> bool:
    try:
        _credentials()
        return True
    except T212MonitorNotConfigured:
        return False


# ---- the read-only client ---------------------------------------------------------------------------------------

def _check_path(path: str) -> str:
    bare = path.split("?", 1)[0]
    if bare not in _READ_PATHS or any(w in bare.lower() for w in _FORBIDDEN_WORDS):
        raise RuntimeError(f"refused: {bare} is not a read-only monitor path")
    return bare


def _throttle(bare: str) -> None:
    gap = _MIN_GAP.get(bare, 1.1)
    with _LOCK:
        wait = _last_call.get(bare, 0.0) + gap - time.monotonic()
        if wait > 0:
            time.sleep(min(wait, 10.0))
        _last_call[bare] = time.monotonic()


def _get(path: str, query: dict[str, Any] | None = None) -> Any:
    """The one HTTP call in this module: GET, an allowlisted path, Basic auth. Errors never contain the key."""
    bare = _check_path(path)
    key, secret, env = _credentials()
    url = _BASES[env] + _API + bare
    if query:
        url += "?" + "&".join(f"{k}={v}" for k, v in query.items() if re.fullmatch(r"[A-Za-z0-9_.:\-]+", str(v)))
    token = base64.b64encode(f"{key}:{secret}".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {token}", "Accept": "application/json"},  # noqa: S310 - https base is a fixed constant
                                 method="GET")
    _throttle(bare)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:  # noqa: S310 - fixed https address
            raw = resp.read().decode()
    except urllib.error.HTTPError as exc:
        hint = {401: "the key or secret was not accepted", 403: "the key lacks the read permission for this data",
                429: "too many requests; it will retry on the next check"}.get(exc.code, exc.reason)
        raise RuntimeError(f"Trading 212 answered {exc.code} for {bare}: {hint}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Trading 212 unreachable ({bare}): {getattr(exc, 'reason', exc)}") from None
    try:
        return json.loads(raw) if raw.strip() else None
    except ValueError:
        raise RuntimeError(f"Trading 212 sent something that is not JSON ({bare})") from None


# ---- data reads -------------------------------------------------------------------------------------------------

def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def read_portfolio() -> dict[str, Any]:
    """Account summary and open positions, trimmed to what a person wants to see."""
    acct = _get("/equity/account/summary") or {}
    raw_pos = _get("/equity/positions") or []
    cash, inv = acct.get("cash") or {}, acct.get("investments") or {}
    positions = []
    for p in raw_pos if isinstance(raw_pos, list) else []:
        ins, w = p.get("instrument") or {}, p.get("walletImpact") or {}
        cost, value = _num(w.get("totalCost")), _num(w.get("currentValue"))
        pnl = _num(w.get("unrealizedProfitLoss"))
        positions.append({
            "ticker": ins.get("ticker", "?"), "name": ins.get("name", ""), "quantity": _num(p.get("quantity")),
            "price": _num(p.get("currentPrice")), "avg_price": _num(p.get("averagePricePaid")),
            "instrument_currency": ins.get("currency", ""), "value": value, "cost": cost, "pnl": pnl,
            "pnl_pct": round(pnl / cost * 100, 2) if cost else 0.0,
        })
    positions.sort(key=lambda r: r["value"], reverse=True)
    total = _num(acct.get("totalValue"))
    for r in positions:
        r["weight_pct"] = round(r["value"] / total * 100, 1) if total else 0.0
    return {
        "currency": acct.get("currency", ""), "total_value": total, "cash_available": _num(cash.get("availableToTrade")),
        "cash_in_pies": _num(cash.get("inPies")), "cash_reserved": _num(cash.get("reservedForOrders")),
        "invested_value": _num(inv.get("currentValue")), "invested_cost": _num(inv.get("totalCost")),
        "unrealized_pnl": _num(inv.get("unrealizedProfitLoss")), "realized_pnl": _num(inv.get("realizedProfitLoss")),
        "positions": positions, "as_of": datetime.now().isoformat(timespec="seconds"),
    }


def read_dividends(limit: int = 50) -> list[dict[str, Any]]:
    """The newest dividend payments (first page only: one cheap call)."""
    data = _get("/equity/history/dividends", {"limit": max(1, min(int(limit), 50))}) or {}
    out = []
    for it in data.get("items") or []:
        out.append({"reference": str(it.get("reference", "")), "ticker": (it.get("instrument") or {}).get("ticker") or it.get("ticker", "?"),
                    "amount": _num(it.get("amount")), "currency": it.get("currency", ""),
                    "paid_on": str(it.get("paidOn", ""))[:10], "quantity": _num(it.get("quantity"))})
    return out


# ---- alert state and rules (no model calls) -----------------------------------------------------------------------

def _state_path() -> Path:
    try:
        from dourmouse.config import workspace_dir
        base = workspace_dir()
    except Exception:  # noqa: BLE001
        base = _PROJECT_ROOT / "workspace"
    return Path(base) / "t212_monitor" / "state.json"


def _load_state() -> dict[str, Any]:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, path)


def get_settings() -> dict[str, Any]:
    return {**DEFAULTS, **(_load_state().get("settings") or {})}


def set_settings(**changes: Any) -> dict[str, Any]:
    state = _load_state()
    cur = {**DEFAULTS, **(state.get("settings") or {})}
    for k, v in changes.items():
        if k not in DEFAULTS:
            raise ValueError(f"unknown setting {k}")
        if isinstance(DEFAULTS[k], bool):
            cur[k] = bool(v)
        elif isinstance(DEFAULTS[k], float):
            cur[k] = max(0.5, min(float(v), 90.0))
        else:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(v)):
                raise ValueError("summary_after must look like 21:30")
            cur[k] = str(v)
    state["settings"] = cur
    _save_state(state)
    return cur


def _money(v: float, cur: str) -> str:
    sym = {"GBP": "£", "EUR": "€", "USD": "$"}.get(cur, "")
    return f"{'-' if v < 0 else ''}{sym}{abs(v):,.2f}" + ("" if sym else f" {cur}".rstrip())


def evaluate(snapshot: dict[str, Any], dividends: list[dict[str, Any]], state: dict[str, Any], now: datetime,
             settings: dict[str, Any]) -> list[dict[str, str]]:
    """Pure function: the alerts due now. Mutates ``state`` (baselines, seen dividends, flags). No I/O."""
    alerts: list[dict[str, str]] = []
    today = now.strftime("%Y-%m-%d")
    cur = snapshot.get("currency", "")
    base = state.get("baseline") or {}
    if base.get("day") != today:  # first look of a new day: remember where everyone stood
        base = {"day": today, "total": snapshot["total_value"],
                "prices": {p["ticker"]: p["price"] for p in snapshot["positions"]}}
        state["baseline"] = base
        state["fired"] = []
    fired = set(state.get("fired") or [])

    def once(key: str) -> bool:
        if key in fired:
            return False
        fired.add(key)
        return True

    pm, tm = float(settings["position_move_pct"]), float(settings["portfolio_move_pct"])
    for p in snapshot["positions"]:
        start = base["prices"].get(p["ticker"])
        if not start or not p["price"]:
            continue
        chg = (p["price"] / start - 1) * 100
        if abs(chg) >= pm:
            band = int(abs(chg) // pm)  # alert again only when it crosses the next band
            if once(f"pos:{p['ticker']}:{'up' if chg > 0 else 'down'}:{band}"):
                alerts.append({"kind": "heads_up", "key": f"t212:{today}:{p['ticker']}:{band}",
                               "title": f"{p['ticker']} {'up' if chg > 0 else 'down'} {abs(chg):.1f}% today",
                               "detail": f"{p['name'] or p['ticker']}: {p['price']:,.2f} {p['instrument_currency']}. "
                                         f"You hold {p['quantity']:g} ({_money(p['value'], cur)}). Nothing was changed."})
    if base["total"]:
        chg = (snapshot["total_value"] / base["total"] - 1) * 100
        if abs(chg) >= tm:
            band = int(abs(chg) // tm)
            if once(f"total:{'up' if chg > 0 else 'down'}:{band}"):
                alerts.append({"kind": "heads_up", "key": f"t212:{today}:total:{band}",
                               "title": f"Account {'up' if chg > 0 else 'down'} {abs(chg):.1f}% today",
                               "detail": f"Total {_money(snapshot['total_value'], cur)}, was {_money(base['total'], cur)} this morning."})
    if settings.get("dividends"):
        seen = state.get("dividends_seen")
        refs = [d["reference"] for d in dividends if d["reference"]]
        if seen is None:  # first run: learn the history silently
            state["dividends_seen"] = refs
        else:
            for d in dividends:
                if d["reference"] and d["reference"] not in seen:
                    alerts.append({"kind": "heads_up", "key": f"t212:div:{d['reference']}",
                                   "title": f"Dividend: {_money(d['amount'], d['currency'])} from {d['ticker']}",
                                   "detail": f"Paid {d['paid_on']} on {d['quantity']:g} shares."})
            state["dividends_seen"] = (list(seen) + [r for r in refs if r not in seen])[-500:]
    if settings.get("daily_summary") and state.get("summary_day") != today and now.strftime("%H:%M") >= settings["summary_after"]:
        state["summary_day"] = today
        alerts.append({"kind": "finished", "key": f"t212:{today}:summary", "title": "Trading 212 daily summary",
                       "detail": summary_text(snapshot, base)})
    state["fired"] = sorted(fired)
    return alerts


def summary_text(snapshot: dict[str, Any], base: dict[str, Any] | None = None) -> str:
    cur = snapshot.get("currency", "")
    parts = [f"Total {_money(snapshot['total_value'], cur)}"]
    if base and base.get("total"):
        d = snapshot["total_value"] - base["total"]
        parts[0] += f" ({'+' if d >= 0 else '-'}{_money(abs(d), cur)} today, {d / base['total'] * 100:+.1f}%)"
    parts.append(f"cash {_money(snapshot['cash_available'], cur)}")
    parts.append(f"open profit/loss {_money(snapshot['unrealized_pnl'], cur)}")
    pos = snapshot["positions"]
    if pos and base and base.get("prices"):
        moves = [(p["ticker"], (p["price"] / base["prices"][p["ticker"]] - 1) * 100) for p in pos
                 if base["prices"].get(p["ticker"]) and p["price"]]
        if moves:
            best, worst = max(moves, key=lambda m: m[1]), min(moves, key=lambda m: m[1])
            parts.append(f"best {best[0]} {best[1]:+.1f}%, worst {worst[0]} {worst[1]:+.1f}%")
    return "; ".join(parts) + "."


def run_check(now: datetime | None = None, *, notify_fn: Any = None) -> dict[str, Any]:
    """One monitoring pass: three reads, plain checks, alerts into the Home feed. Safe to schedule every 15 minutes."""
    now = now or datetime.now()
    snapshot = read_portfolio()
    settings = get_settings()
    try:
        divs = read_dividends() if settings.get("dividends") else []
    except RuntimeError:
        divs = []  # a key without the dividends permission still gets the rest
        settings = {**settings, "dividends": False}
    state = _load_state()
    alerts = evaluate(snapshot, divs, state, now, settings)
    _save_state(state)
    if notify_fn is None:
        from dourmouse.attention import notify as notify_fn  # noqa: PLC0415
    for a in alerts:
        notify_fn(a["kind"], a["title"], detail=a["detail"], screen="home", source="t212", dedupe_key=a["key"])
    return {"checked_at": now.isoformat(timespec="seconds"), "alerts": [a["title"] for a in alerts],
            "total_value": snapshot["total_value"], "positions": len(snapshot["positions"])}


def status() -> dict[str, Any]:
    if not configured():
        return {"configured": False, "how": "Make a read-only API key in the Trading 212 app, then run python scripts/t212_save_key.py"}
    try:
        p = read_portfolio()
        return {"configured": True, "environment": _credentials()[2], "ok": True, "positions": len(p["positions"]),
                "total_value": p["total_value"], "currency": p["currency"], "settings": get_settings()}
    except RuntimeError as exc:
        return {"configured": True, "ok": False, "error": str(exc)}


# ---- tools for the agent ----------------------------------------------------------------------------------------

def _wrap(fn):
    def tool(arguments: dict[str, Any]) -> str:
        try:
            return json.dumps(fn(**(arguments or {})), indent=1, default=str)
        except T212MonitorNotConfigured as exc:
            return f"NOT CONFIGURED: {exc}"
        except (ValueError, RuntimeError, TypeError) as exc:
            return f"ERROR: {exc}"
    return tool


def _tool_settings(**kw: Any) -> dict[str, Any]:
    return set_settings(**kw) if kw else get_settings()


def build_t212_monitor_tool_specs() -> list[Any]:
    """ToolSpecs for the ``t212_monitor`` skill. Every one is read-only; none can place, change or cancel an order."""
    from dourmouse.dispatch import Permission, ToolSpec

    def spec(name: str, desc: str, handler, props: dict[str, Any] | None = None) -> Any:
        return ToolSpec(name=name, description=desc, handler=handler, permission=Permission.REGULAR,
                        parameters={"type": "object", "properties": props or {}, "required": []})

    return [
        spec("t212_monitor_status", "Trading 212 monitor: is a read-only key saved, does it work, current alert settings.",
             _wrap(status)),
        spec("t212_monitor_portfolio", "READ-ONLY Trading 212 portfolio: total, cash, profit/loss and every holding "
             "with value, weight and gain/loss. Cannot trade.", _wrap(read_portfolio)),
        spec("t212_monitor_dividends", "READ-ONLY newest Trading 212 dividend payments.", _wrap(read_dividends),
             {"limit": {"type": "integer", "description": "How many (1-50, default 50)"}}),
        spec("t212_monitor_check", "Run one monitoring pass now: checks the account against the alert thresholds and "
             "posts any alerts to Home. No AI cost. Schedule it every 15 minutes.", _wrap(run_check)),
        spec("t212_monitor_settings", "Show or change alert thresholds: position_move_pct, portfolio_move_pct, "
             "daily_summary, summary_after (HH:MM), dividends.", _wrap(_tool_settings),
             {"position_move_pct": {"type": "number"}, "portfolio_move_pct": {"type": "number"},
              "daily_summary": {"type": "boolean"}, "summary_after": {"type": "string"}, "dividends": {"type": "boolean"}}),
    ]
