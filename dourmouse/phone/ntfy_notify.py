"""ntfy alerts for the paired iPhone: "needs you" items and approval requests, with Approve and Deny buttons.

Why: the iPhone web app only updates while it is open. A self-hosted ntfy server (on the Dell, reached over Tailscale)
lets Dourmouse push a short alert to the phone, and an approval can be answered from the notification itself.

What is sent, and how it is kept safe:

* The topic is a long random name made here (``setup``), kept in the user config file and never in git. Treat it as a
  password. The ntfy server must also require a login: this module sends a Bearer token (``DOURMOUSE_NTFY_TOKEN``) or a
  user and password, and refuses to publish with neither unless ``DOURMOUSE_NTFY_ALLOW_ANON=1``. The credentials are
  put in the config file by the owner; nothing here writes or prints them.
* Plain http is accepted only for a Tailscale address (100.64.0.0/10, ``*.ts.net``) or this machine, so a typo cannot
  send an alert across an open network.
* An approval alert says what the step is (the card's text, cut short, key-like strings replaced by ``[hidden]``).
  With ``DOURMOUSE_NTFY_HIDE_TEXT=1`` it says only that something needs approval, and then offers no Approve button,
  because an approval nobody can read must not be one tap away.
* The Approve and Deny buttons do not carry the phone's device token. The Mac keeps only a hash of it, and the token
  would sit in the notification stored on the ntfy server. Each button instead carries a one-use answer signed by this
  Mac with a key derived from that phone's own stored hash (HMAC-SHA256), for one approval, one decision, five minutes.
  ``POST /api/phone/ntfy/answer`` (``os_api/phone_ntfy.py``) accepts it only when the phone is still paired and not
  revoked, the approval was offered with buttons, the signature matches and it has not been used. Anything else is
  refused and counts toward a one minute lockout.
* Trading: a step that looks like a trade or an order is never offered an Approve button. Deny and Open are all it gets.
* ``DOURMOUSE_NTFY_APPROVE=low`` offers Approve only for low risk steps; ``off`` offers no Approve button at all.
* No ntfy.sh upstream relay is configured or used here. That is a server setting the owner has not agreed to.

Nothing here ever raises into the caller: a failed publish is logged without any secret and dropped.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

ENV_URL = "DOURMOUSE_NTFY_URL"
ENV_TOPIC = "DOURMOUSE_NTFY_TOPIC"
ENV_TOKEN = "DOURMOUSE_NTFY_TOKEN"
ENV_USER = "DOURMOUSE_NTFY_USER"
ENV_PASSWORD = "DOURMOUSE_NTFY_PASSWORD"
ENV_PHONE_URL = "DOURMOUSE_PHONE_URL"
ENV_HIDE_TEXT = "DOURMOUSE_NTFY_HIDE_TEXT"
ENV_APPROVE = "DOURMOUSE_NTFY_APPROVE"
ENV_ALLOW_ANON = "DOURMOUSE_NTFY_ALLOW_ANON"

ANSWER_PATH = "/api/phone/ntfy/answer"
OFFER_SECONDS = 300
MAX_FAILURES = 5
LOCKOUT_SECONDS = 60
PROMPT_MAX = 160
PUBLISH_TIMEOUT = 5.0

_TOPIC = re.compile(r"^[A-Za-z0-9_-]{24,64}$")
_TRADING = re.compile(
    r"trad(e|es|ing|er)\b|\border(s|ed)?\b|broker|t212|trading212|\bbuy\b|\bsell\b|\bstocks?\b|"
    r"\bforex\b|\bcrypto|invest|\bportfolio\b|place_order|submit_order",
    re.IGNORECASE,
)
_DECISIONS = ("approve", "deny")


class NtfyRefused(Exception):
    """An answer that was not accepted. The message is safe to show the phone."""


@dataclass(frozen=True)
class NtfyConfig:
    url: str
    topic: str
    token: str = ""
    user: str = ""
    password: str = ""
    phone_url: str = ""
    hide_text: bool = False
    approve: str = "all"  # all | low | off
    allow_anon: bool = False

    @property
    def has_login(self) -> bool:
        return bool(self.token or (self.user and self.password))


# ---- configuration ----------------------------------------------------------------------------------------------

def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def host_allowed_for_http(host: str) -> bool:
    """Tailscale addresses (100.64.0.0/10, ``*.ts.net``) and this machine."""
    h = (host or "").strip().lower().strip("[]")
    if h in ("localhost", "::1") or h == "ts.net" or h.endswith(".ts.net"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return ip.is_loopback or (ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"))


def url_problem(url: str) -> str:
    """Why ``url`` cannot be used for ntfy or the phone link, or '' when it can."""
    parts = urlsplit(url or "")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "it is not an http or https address"
    if parts.scheme == "http" and not host_allowed_for_http(parts.hostname):
        return "plain http is only allowed for a Tailscale address; use https"
    return ""


def load_config() -> NtfyConfig | None:
    """The settings, or None when ntfy is not set up (the normal state) or the settings cannot be used safely."""
    url = os.environ.get(ENV_URL, "").strip().rstrip("/")
    topic = os.environ.get(ENV_TOPIC, "").strip()
    if not url or not topic:
        return None
    phone_url = os.environ.get(ENV_PHONE_URL, "").strip().rstrip("/")
    approve = os.environ.get(ENV_APPROVE, "all").strip().lower()
    cfg = NtfyConfig(
        url=url, topic=topic, token=os.environ.get(ENV_TOKEN, "").strip(), user=os.environ.get(ENV_USER, "").strip(),
        password=os.environ.get(ENV_PASSWORD, ""), phone_url=phone_url if phone_url and not url_problem(phone_url) else "",
        hide_text=_truthy(ENV_HIDE_TEXT), approve=approve if approve in ("all", "low", "off") else "all",
        allow_anon=_truthy(ENV_ALLOW_ANON),
    )
    return cfg if not problems(cfg) else None


def problems(cfg: NtfyConfig) -> list[str]:
    out = []
    if (why := url_problem(cfg.url)):
        out.append(f"{ENV_URL}: {why}")
    if not _TOPIC.match(cfg.topic):
        out.append(f"{ENV_TOPIC} must be 24 to 64 letters, digits, - or _ (make one with: python -m dourmouse.phone.ntfy_notify setup)")
    if not cfg.has_login and not cfg.allow_anon:
        out.append(f"set {ENV_TOKEN} (or {ENV_USER} and {ENV_PASSWORD}); alerts are not sent to a server without a login")
    return out


def new_topic() -> str:
    """A fresh unguessable topic name (192 bits)."""
    return "dm-" + secrets.token_urlsafe(24)


# ---- publishing -------------------------------------------------------------------------------------------------

def _auth_header(cfg: NtfyConfig) -> dict[str, str]:
    if cfg.token:
        return {"Authorization": f"Bearer {cfg.token}"}
    if cfg.user and cfg.password:
        raw = base64.b64encode(f"{cfg.user}:{cfg.password}".encode()).decode()
        return {"Authorization": f"Basic {raw}"}
    return {}


def _http_post(url: str, data: bytes, headers: dict[str, str], timeout: float) -> int:
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")  # noqa: S310 - url checked by url_problem
    with urllib.request.urlopen(request, timeout=timeout) as resp:  # noqa: S310
        return int(resp.status)


last_error = ""


def publish(payload: dict[str, Any], cfg: NtfyConfig | None = None) -> bool:
    """POST one message (ntfy's JSON form, to the server root). Never raises; True when the server accepted it."""
    global last_error
    cfg = cfg or load_config()
    if cfg is None:
        return False
    body = json.dumps({"topic": cfg.topic, **payload}).encode()
    headers = {"Content-Type": "application/json", **_auth_header(cfg)}
    try:
        status = _http_post(cfg.url + "/", body, headers, PUBLISH_TIMEOUT)
    except urllib.error.HTTPError as exc:
        last_error = f"ntfy answered {exc.code}"
        log.warning("ntfy publish refused: HTTP %s", exc.code)
        return False
    except (OSError, ValueError) as exc:
        last_error = f"ntfy could not be reached ({type(exc).__name__})"
        log.warning("ntfy publish failed: %s", type(exc).__name__)
        return False
    last_error = ""
    return 200 <= status < 300


def _background(fn, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True, name="ntfy-publish").start()


# ---- alerts -----------------------------------------------------------------------------------------------------

def attention_added(native_text: dict[str, str], dedupe: str = "") -> None:
    """A "needs you" item reached the feed. ``native_text`` is what the feed already allows on a lock screen (a fixed
    sentence for private sources), so no new text rules are needed here. Never raises."""
    try:
        cfg = load_config()
        if cfg is None:
            return
        payload: dict[str, Any] = {
            "title": "Dourmouse", "message": (native_text.get("title") or "Something needs you")
            + (f"\n{native_text['body']}" if native_text.get("body") else ""),
            "priority": 4, "tags": ["bell"],
        }
        if cfg.phone_url:
            payload["click"] = cfg.phone_url + "/iphone"
        _background(publish, payload, cfg)
    except Exception as exc:  # noqa: BLE001 - an alert must never break the feed
        log.warning("ntfy alert not sent: %s", type(exc).__name__)


def looks_like_trading(*texts: str) -> bool:
    return any(_TRADING.search(t or "") for t in texts)


def _clean(text: str) -> str:
    try:
        from dourmouse.attention import safe_text

        return safe_text(text, PROMPT_MAX)
    except Exception:  # noqa: BLE001
        return re.sub(r"\s+", " ", str(text or "")).strip()[:PROMPT_MAX]


def approval_requested(confirm_id: str, prompt: str, tool: str, tab_id: str) -> None:
    """A phone's chat is waiting on an approval. Only a paired iPhone's own tab (``iphone-<id>``) is announced.
    Never raises."""
    try:
        cfg = load_config()
        if cfg is None:
            return
        from dourmouse.phone import pairing, transcript

        device = transcript.device_of_tab(tab_id)
        if not device or not any(d["id"] == device for d in pairing.list_devices()):
            return
        payload = build_approval_payload(cfg, device, tab_id, confirm_id, prompt, tool)
        _background(publish, payload, cfg)
    except Exception as exc:  # noqa: BLE001
        log.warning("ntfy approval alert not sent: %s", type(exc).__name__)


def build_approval_payload(cfg: NtfyConfig, device: str, tab_id: str, confirm_id: str, prompt: str, tool: str,
                           now: float | None = None) -> dict[str, Any]:
    """The ntfy message for one approval, and the server-side record that lets its buttons be answered."""
    now = time.time() if now is None else now
    exp = int(now) + OFFER_SECONDS
    trading = looks_like_trading(tool, prompt)
    low = _risk_is_low(tool)
    can_approve = (not trading and not cfg.hide_text and cfg.approve != "off" and (cfg.approve == "all" or low)
                   and bool(cfg.phone_url))
    can_deny = bool(cfg.phone_url)
    click = cfg.phone_url + "/iphone" if cfg.phone_url else ""
    if cfg.hide_text:
        message = "A step needs your approval. Open Dourmouse to read it."
    else:
        message = _clean(prompt) or "A step needs your approval."
    if trading:
        message += "\nTrading steps can only be approved inside Dourmouse."
    actions: list[dict[str, Any]] = []
    if can_approve:
        actions.append(_button("Approve", cfg, device, confirm_id, "approve", exp))
    if can_deny:
        actions.append(_button("Deny", cfg, device, confirm_id, "deny", exp))
    if click:
        actions.append({"action": "view", "label": "Open", "url": click})
    _remember_offer(device, confirm_id, tab_id, exp, approve=can_approve, deny=can_deny)
    payload: dict[str, Any] = {"title": "Dourmouse needs approval", "message": message, "priority": 5,
                               "tags": ["lock"], "actions": actions}
    if click:
        payload["click"] = click
    return payload


def _risk_is_low(tool: str) -> bool:
    try:
        from dourmouse.ask_panel import approval_risk

        return approval_risk(tool) == "low"
    except Exception:  # noqa: BLE001 - unknown means not low
        return False


def _button(label: str, cfg: NtfyConfig, device: str, confirm_id: str, decision: str, exp: int) -> dict[str, Any]:
    body = {"device": device, "id": confirm_id, "decision": decision, "exp": exp,
            "sig": sign(device, confirm_id, decision, exp)}
    return {"action": "http", "label": label, "url": cfg.phone_url + ANSWER_PATH, "method": "POST",
            "headers": {"Content-Type": "application/json"}, "body": json.dumps(body, separators=(",", ":")),
            "clear": True}


# ---- one-use signed answers -------------------------------------------------------------------------------------

_lock = threading.RLock()
_offers: dict[tuple[str, str], dict[str, Any]] = {}
_failures: list[float] = []
_locked_until = 0.0


def _device_key(device_id: str) -> bytes | None:
    """The signing key: derived from the stored hash of this live phone's token. None if unpaired or revoked."""
    from dourmouse.phone import pairing

    for d in pairing._load():
        if d.get("id") == device_id and not d.get("revoked") and d.get("token_hash"):
            return hashlib.sha256(b"dourmouse-ntfy-answer-v1|" + str(d["token_hash"]).encode()).digest()
    return None


def sign(device_id: str, confirm_id: str, decision: str, exp: int) -> str:
    key = _device_key(device_id)
    if key is None:
        raise NtfyRefused("this phone is not paired")
    msg = f"{device_id}|{confirm_id}|{decision}|{int(exp)}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _remember_offer(device: str, confirm_id: str, tab_id: str, exp: int, *, approve: bool, deny: bool) -> None:
    with _lock:
        now = time.time()
        for key in [k for k, v in _offers.items() if v["exp"] < now]:
            _offers.pop(key, None)
        _offers[(device, confirm_id)] = {"exp": exp, "tab": tab_id, "approve": approve, "deny": deny, "used": False}


def approval_settled(confirm_id: str) -> None:
    """The card was answered somewhere (the phone page, the Mac, a timeout): its buttons stop working."""
    with _lock:
        for key in [k for k in _offers if k[1] == confirm_id]:
            _offers.pop(key, None)


def verify_answer(device_id: str, confirm_id: str, decision: str, exp: Any, sig: str, now: float | None = None) -> dict[str, Any]:
    """Check one button press. Returns the offer (it holds the chat tab) or raises NtfyRefused. Does not use it up."""
    global _locked_until
    now = time.time() if now is None else now
    with _lock:
        if time.monotonic() < _locked_until:
            raise NtfyRefused("too many refused answers, wait a minute")
        problem = _check(device_id, confirm_id, decision, exp, sig, now)
        if problem:
            _failures.append(time.monotonic())
            del _failures[:-MAX_FAILURES]
            if len(_failures) >= MAX_FAILURES and time.monotonic() - _failures[0] < LOCKOUT_SECONDS:
                _locked_until = time.monotonic() + LOCKOUT_SECONDS
                _failures.clear()
            _audit("ntfy_answer_refused", reason=problem)
            raise NtfyRefused("that answer was not accepted")
        _failures.clear()
        return dict(_offers[(device_id, confirm_id)])


def _check(device_id: str, confirm_id: str, decision: str, exp: Any, sig: str, now: float) -> str:
    if decision not in _DECISIONS or not all(isinstance(x, str) and 0 < len(x) <= 128 for x in (device_id, confirm_id, sig)):
        return "malformed"
    try:
        exp_i = int(exp)
    except (TypeError, ValueError):
        return "malformed"
    if exp_i < now:
        return "expired"
    offer = _offers.get((device_id, confirm_id))
    if offer is None or offer["used"] or offer["exp"] != exp_i:
        return "no such offer"
    if not offer["approve" if decision == "approve" else "deny"]:
        return "decision not offered"
    try:
        expected = sign(device_id, confirm_id, decision, exp_i)
    except NtfyRefused:
        return "phone not paired"
    if not hmac.compare_digest(expected, sig):
        return "bad signature"
    return ""


def mark_used(device_id: str, confirm_id: str) -> None:
    with _lock:
        offer = _offers.get((device_id, confirm_id))
        if offer is not None:
            offer["used"] = True


def _audit(event: str, **fields: Any) -> None:
    try:
        from dourmouse.phone import pairing

        pairing.audit(event, **fields)
    except Exception:  # noqa: BLE001
        pass


def _reset_for_tests() -> None:
    global _locked_until, last_error
    with _lock:
        _offers.clear()
        _failures.clear()
        _locked_until = 0.0
    last_error = ""


# ---- command line: python -m dourmouse.phone.ntfy_notify setup | status | test -------------------------------------

def _main(argv: list[str]) -> int:
    import argparse

    from dourmouse.config import update_user_config, user_env_path

    parser = argparse.ArgumentParser(prog="python -m dourmouse.phone.ntfy_notify")
    sub = parser.add_subparsers(dest="cmd", required=True)
    setup = sub.add_parser("setup", help="make the topic and save the server address (never a password)")
    setup.add_argument("--url", help="the ntfy server, e.g. http://100.73.24.117:8095")
    setup.add_argument("--phone-url", help="the https name of this Mac for the phone, e.g. https://mac.tailnet.ts.net")
    setup.add_argument("--new-topic", action="store_true", help="replace the existing topic")
    sub.add_parser("status", help="what is set, with secrets hidden")
    sub.add_parser("test", help="send one plain test alert")
    args = parser.parse_args(argv)

    if args.cmd == "setup":
        updates: dict[str, str] = {}
        topic = os.environ.get(ENV_TOPIC, "").strip()
        if args.new_topic or not _TOPIC.match(topic):
            topic = new_topic()
            updates[ENV_TOPIC] = topic
        for flag, env in ((args.url, ENV_URL), (args.phone_url, ENV_PHONE_URL)):
            if flag:
                if (why := url_problem(flag)):
                    print(f"{env}: {why}")
                    return 2
                updates[env] = flag.rstrip("/")
        if updates:
            path = update_user_config(updates)
            print(f"Saved to {path} (readable by you only).")
        print(f"Topic: {topic}")
        print("Subscribe to this topic in the ntfy app on the iPhone. Treat it like a password: do not paste it anywhere.")
        print(f"Still to do by hand, in that same file: {ENV_TOKEN}=<an ntfy access token>  (or {ENV_USER} and {ENV_PASSWORD}).")
        return 0
    cfg_all = NtfyConfig(url=os.environ.get(ENV_URL, "").strip().rstrip("/"), topic=os.environ.get(ENV_TOPIC, "").strip(),
                         token=os.environ.get(ENV_TOKEN, "").strip(), user=os.environ.get(ENV_USER, "").strip(),
                         password=os.environ.get(ENV_PASSWORD, ""), allow_anon=_truthy(ENV_ALLOW_ANON))
    if args.cmd == "status":
        print(f"config file: {user_env_path()}")
        print(f"server: {cfg_all.url or 'not set'}")
        print(f"topic: {'set (' + str(len(cfg_all.topic)) + ' characters)' if cfg_all.topic else 'not set'}")
        print(f"login: {'token' if cfg_all.token else 'user and password' if cfg_all.user and cfg_all.password else 'not set'}")
        print(f"phone link: {os.environ.get(ENV_PHONE_URL, '').strip() or 'not set (buttons need it)'}")
        issues = problems(cfg_all) if cfg_all.url and cfg_all.topic else [f"set {ENV_URL} and {ENV_TOPIC}"]
        for line in issues:
            print(f"problem: {line}")
        return 1 if issues else 0
    if args.cmd == "test":
        cfg = load_config()
        if cfg is None:
            print("ntfy is not set up; run: python -m dourmouse.phone.ntfy_notify status")
            return 1
        ok = publish({"title": "Dourmouse", "message": "Test alert. Nothing needs you.", "tags": ["white_check_mark"]}, cfg)
        print("sent" if ok else f"not sent: {last_error or 'unknown'}")
        return 0 if ok else 1
    return 2


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))
