"""Pages the trace collector never records: logged-in private pages (banking, mail, Google account, brokers...).

``denied(url_or_host)`` is checked for every browser step before anything is written. A denied page writes NOTHING:
no host, no element, no action. The check is on the host (suffix or keyword) and on the path (login, account,
checkout...), and it also denies this machine's own addresses (localhost, private ranges, tailnet, .local).

Owner additions: one pattern per line in ``<user_config_dir>/finetune/deny_extra.txt`` (a host suffix such as
``mybank.example`` or a keyword). Built in rules cannot be switched off from there.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from urllib.parse import urlparse

#: A host that equals one of these or ends with ".<one>" is denied.
HOST_SUFFIXES = frozenset("""
mail.google.com gmail.com accounts.google.com myaccount.google.com passwords.google.com pay.google.com takeout.google.com
drive.google.com docs.google.com calendar.google.com photos.google.com contacts.google.com classroom.google.com
outlook.live.com outlook.office.com outlook.office365.com office.com live.com microsoftonline.com login.microsoft.com
mail.yahoo.com login.yahoo.com proton.me protonmail.com icloud.com appleid.apple.com
web.whatsapp.com web.telegram.org messenger.com discord.com slack.com
trading212.com interactivebrokers.com robinhood.com coinbase.com binance.com kraken.com etoro.com
degiro.com degiro.co.uk freetrade.io hl.co.uk vanguard.co.uk fidelity.co.uk schwab.com
paypal.com stripe.com wise.com revolut.com monzo.com starlingbank.com klarna.com venmo.com cash.app
chase.com hsbc.com hsbc.co.uk barclays.co.uk lloyds.com natwest.com santander.co.uk nationwide.co.uk
americanexpress.com amex.com capitalone.com bankofamerica.com wellsfargo.com citi.com
1password.com bitwarden.com lastpass.com dashlane.com okta.com auth0.com
nhs.uk gov.uk hmrc.gov.uk irs.gov
amazon.com amazon.co.uk ebay.com ebay.co.uk
facebook.com instagram.com linkedin.com x.com twitter.com
github.com gitlab.com console.aws.amazon.com
""".split())

#: A host that contains one of these words is denied (banks, logins, payments).
HOST_WORDS = ("bank", "banking", "login", "signin", "sign-in", "auth.", "sso.", "accounts.", "secure.", "payment",
              "pay.", "checkout", "wallet", "broker", "trading", "invest", "mortgage", "insurance", "webmail",
              "patient", "health")

#: A path that contains one of these is denied on any host (the page is behind a sign-in or moves money).
PATH_WORDS = ("/login", "/signin", "/sign-in", "/log-in", "/logon", "/account", "/my-account", "/checkout", "/cart",
              "/basket", "/payment", "/billing", "/settings", "/profile", "/inbox", "/messages", "/oauth", "/auth",
              "/password", "/admin", "/dashboard", "/orders", "/wallet", "/transfer")

_PRIVATE_NAME = re.compile(r"(^|\.)(localhost|local|lan|internal|home\.arpa|ts\.net|test|invalid)$")


def _extra(path: Path | None = None) -> list[str]:
    try:
        if path is None:
            from dourmouse.config import user_config_dir

            path = user_config_dir() / "finetune" / "deny_extra.txt"
        return [x.strip().lower() for x in path.read_text(encoding="utf-8").splitlines() if x.strip() and not x.startswith("#")]
    except Exception:  # noqa: BLE001 - a missing or unreadable file means no extras, never a crash
        return []


def _split(url_or_host: str) -> tuple[str, str]:
    raw = str(url_or_host or "").strip().lower()
    u = urlparse(raw if "//" in raw else "//" + raw)
    host = (u.hostname or "").strip(".")
    return host, (u.path or "")


def denied(url_or_host: str | None, extra: list[str] | None = None) -> bool:
    """True when this page must not be recorded. An empty or unreadable address is denied (fail closed)."""
    host, path = _split(url_or_host or "")
    if not host:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return True if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip in ipaddress.ip_network("100.64.0.0/10")) else False
    except ValueError:
        pass
    if "." not in host or _PRIVATE_NAME.search(host):
        return True
    if any(host == s or host.endswith("." + s) for s in HOST_SUFFIXES):
        return True
    if any(w in host for w in HOST_WORDS):
        return True
    if any(w in path for w in PATH_WORDS):
        return True
    for pat in (extra if extra is not None else _extra()):
        if host == pat or host.endswith("." + pat) or pat in host:
            return True
    return False
