"""Backend routes for the OS shell's screens (finding #143).

The mockup shows features that no endpoint backed: pausing a goal, starting a
new one, archiving a message, creating a project, and so on. Each screen's
backend now lives in its own module in this package and registers its routes
with ``@route``, so several people can add endpoints at once without editing
``webui.py`` (one hot file of eight thousand lines). ``webui`` has one hook per
method that asks :func:`find` for a handler after the auth gate and the request
guard, so every route here is already behind both.

A handler takes a :class:`Request` and returns ``(status, payload)``. It may
raise :class:`ApiError` for an expected refusal. Anything else becomes an
honest 500 with the exception's message, never a fabricated success.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any


class ApiError(Exception):
    """An expected refusal: the message goes back to the caller verbatim."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Request:
    server: Any
    query: Mapping[str, list[str]] = field(default_factory=dict)
    body: dict[str, Any] = field(default_factory=dict)
    user: str | None = None
    host: str = ""  # the Host header, so a route can know which address the caller used

    def arg(self, name: str, default: str = "") -> str:
        values = self.query.get(name) or []
        return values[0] if values else default

    def need(self, name: str) -> str:
        value = self.arg(name).strip()
        if not value:
            raise ApiError(400, f"{name} is required")
        return value


Handler = Callable[[Request], tuple[int, dict[str, Any]]]

_ROUTES: dict[tuple[str, str], Handler] = {}
_FAILED: dict[str, str] = {}
_loaded = False
_load_lock = threading.RLock()
_loading = False


def route(method: str, path: str) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        _ROUTES[(method.upper(), path)] = fn
        return fn

    return register


def _load() -> None:
    """Import every backend module once. One module that fails to import is
    recorded and reported (``failed()``, ``GET /api/os/ping``) and skipped: it
    must not take down the other screens' routes or every request behind them."""
    global _loaded, _loading
    if _loaded:
        return
    # One thread loads while any other waits (P3-45: a request that saw
    # ``_loaded`` set early looked the route up in a half-filled table and got
    # a 404). The lock is reentrant and ``_loading`` stops a backend module
    # that calls ``find`` while it is being imported from recursing.
    with _load_lock:
        if _loaded or _loading:
            return
        _loading = True
        try:
            for info in sorted(pkgutil.iter_modules(__path__), key=lambda i: i.name):
                try:
                    importlib.import_module(f"{__name__}.{info.name}")
                except Exception as exc:  # noqa: BLE001 -- recorded and surfaced below, never hidden
                    _FAILED[info.name] = f"{type(exc).__name__}: {exc}"
                    logging.getLogger(__name__).error("os_api module %s failed to import: %s", info.name, exc)
        finally:
            _loading = False
        _loaded = True


def failed() -> dict[str, str]:
    """Backend modules that could not be imported, with the reason."""
    _load()
    return dict(_FAILED)


def find(method: str, path: str) -> Handler | None:
    _load()
    return _ROUTES.get((method.upper(), path))


def routes() -> list[tuple[str, str]]:
    _load()
    return sorted(_ROUTES)
