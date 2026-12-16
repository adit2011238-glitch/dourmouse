"""Read a page in the phone's Chrome through Chrome's DevTools socket, with no browser library and no model call.

Chrome hides web content from Android's control tree, so a screenshot used to be described by a model (slow, and it
loses text). The DevTools socket gives the page text itself in about a second. It is reached with
``adb forward tcp:0 localabstract:chrome_devtools_remote``, which picks a free port on this Mac and is removed again
afterwards. Only the tab the caller names is read, and only its text, never its cookies, storage or network.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import socket
import struct
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

from dourmouse.app_driver.errors import AppDriverError
from dourmouse.phone_driver import adb

SOCKET_NAME = "chrome_devtools_remote"
MAX_TEXT = 60_000


@contextlib.contextmanager
def forwarded(serial: str, runner: Any = None) -> Iterator[int]:
    """A free Mac port that reaches Chrome's DevTools socket on the phone, removed on exit."""
    kw = {} if runner is None else {"runner": runner}
    out = adb.run(["forward", "tcp:0", f"localabstract:{SOCKET_NAME}"], serial=serial, **kw).strip().splitlines()
    try:
        port = int(out[-1])
    except (ValueError, IndexError) as exc:
        raise AppDriverError("failed", "adb did not give a DevTools port") from exc
    try:
        yield port
    finally:
        with contextlib.suppress(AppDriverError):
            adb.run(["forward", "--remove", f"tcp:{port}"], serial=serial, **kw)


def tabs(port: int, timeout: float = 5.0) -> list[dict[str, Any]]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=timeout) as resp:  # noqa: S310
            data = json.load(resp)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        raise AppDriverError("failed", f"Chrome's DevTools did not answer: {exc}") from exc
    return [t for t in data if t.get("type") == "page"]


def close_tab(port: int, tab_id: str) -> None:
    if not tab_id.isalnum():
        raise AppDriverError("invalid", "unusable tab id")
    with contextlib.suppress(OSError, urllib.error.URLError):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/close/{tab_id}", timeout=5).read()  # noqa: S310


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise AppDriverError("failed", "the DevTools connection closed")
        buf += chunk
    return buf


def _send(sock: socket.socket, text: str) -> None:
    payload = text.encode()
    mask = os.urandom(4)
    n = len(payload)
    head = b"\x81" + (bytes([0x80 | n]) if n < 126 else b"\xfe" + struct.pack(">H", n) if n < 65536 else b"\xff" + struct.pack(">Q", n))
    sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def _recv(sock: socket.socket, limit: int = 4_000_000) -> str:
    data = b""
    while True:
        b1, b2 = _recv_exact(sock, 2)
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", _recv_exact(sock, 2))[0]
        elif n == 127:
            n = struct.unpack(">Q", _recv_exact(sock, 8))[0]
        if n > limit:
            raise AppDriverError("failed", "the page answer was too large")
        body = _recv_exact(sock, n)
        opcode = b1 & 0x0F
        if opcode in (8,):
            raise AppDriverError("failed", "the DevTools connection was closed")
        if opcode in (9, 10):
            continue
        data += body
        if b1 & 0x80:
            return data.decode("utf-8", "replace")


def call_many(port: int, tab_id: str, commands: list[tuple[str, dict[str, Any]]], timeout: float = 8.0) -> list[Any]:
    """DevTools commands one after another on ONE connection (a touch needs its start and end on the same one).
    Returns each command's ``result`` object."""
    if not tab_id.isalnum():
        raise AppDriverError("invalid", "unusable tab id")
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    except OSError as exc:
        raise AppDriverError("failed", f"could not reach Chrome's DevTools: {exc}") from exc
    results: list[Any] = []
    with sock:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET /devtools/page/{tab_id} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += _recv_exact(sock, 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise AppDriverError("failed", "Chrome refused the DevTools connection")
        for n, (method, params) in enumerate(commands, start=1):
            _send(sock, json.dumps({"id": n, "method": method, "params": params or {}}))
            for _ in range(50):
                msg = json.loads(_recv(sock))
                if msg.get("id") == n:
                    if "error" in msg:
                        raise AppDriverError("failed", f"Chrome refused {method}: {str(msg['error'].get('message', ''))[:120]}")
                    results.append(msg.get("result", {}))
                    break
            else:
                raise AppDriverError("failed", "no answer from the page")
    return results


def call(port: int, tab_id: str, method: str, params: dict[str, Any] | None = None, timeout: float = 8.0) -> Any:
    """One DevTools command on one tab; returns its ``result`` object."""
    return call_many(port, tab_id, [(method, params or {})], timeout)[0]


def evaluate(port: int, tab_id: str, expression: str, timeout: float = 8.0) -> Any:
    """Run one expression in the tab and return its value."""
    result = call(port, tab_id, "Runtime.evaluate", {"expression": expression, "returnByValue": True}, timeout)
    if "exceptionDetails" in result:
        raise AppDriverError("failed", "the page could not be read")
    return result.get("result", {}).get("value")


def active_tab(port: int) -> dict[str, Any] | None:
    """The tab the owner (or Dourmouse) sees: the first page whose document is visible."""
    pages = tabs(port)
    for tab in pages[:8]:
        try:
            if evaluate(port, tab["id"], "document.visibilityState", timeout=3.0) == "visible":
                return tab
        except AppDriverError:
            continue
    return pages[0] if pages else None


def insert_text(port: int, tab_id: str, text: str) -> None:
    """Type into the focused element of the tab (any characters, no shell quoting)."""
    call(port, tab_id, "Input.insertText", {"text": text})


#: Collect what a person can act on in the page: links, buttons, fields, anything with a click handler role.
#: The elements are kept in ``window.__dm`` so a later tap uses the same node the model was shown.
PAGE_ELEMENTS_JS = r"""(function(){
 var q='a[href],button,input,textarea,select,summary,[role=button],[role=link],[role=tab],[role=menuitem],[role=checkbox],[role=option],[onclick],[contenteditable=true]';
 var out=[],keep=[];
 var nodes=Array.prototype.slice.call(document.querySelectorAll(q));
 var seen=new Set(nodes),extra=0;
 document.querySelectorAll('div,span,li,td,p,img,svg,label,h2,h3').forEach(function(el){
  if(seen.has(el)||extra>1500) return;
  var cs=getComputedStyle(el); if(cs.cursor!=='pointer') return;
  var par=el.parentElement; if(par&&getComputedStyle(par).cursor==='pointer') return;
  if(el.closest('a[href],button,summary,input,select,textarea')) return;
  nodes.push(el);extra++;
 });
 nodes.forEach(function(el){
  var r=el.getBoundingClientRect(); var cs=getComputedStyle(el);
  if(r.width<4||r.height<4||cs.visibility==='hidden'||cs.display==='none'||cs.opacity==='0') return;
  var label=(el.innerText||el.value||el.getAttribute('aria-label')||el.title||el.placeholder||el.alt||'').replace(/\s+/g,' ').trim();
  if(!label&&el.querySelector('img[alt]')) label=el.querySelector('img[alt]').alt;
  var type=el.tagName.toLowerCase()+(el.type&&el.tagName==='INPUT'?':'+el.type:'');
  if(el.type==='password') label='';
  keep.push(el);
  out.push({i:keep.length-1,t:type,l:label.slice(0,100),h:(el.href||'').slice(0,200),
   x:Math.round(r.x),y:Math.round(r.y),w:Math.round(r.width),hh:Math.round(r.height),
   v:(r.bottom>0&&r.top<innerHeight&&r.right>0&&r.left<innerWidth)?1:0,p:el.type==='password'?1:0});
 });
 window.__dm=keep;
 return JSON.stringify({url:location.href,title:document.title,dpr:devicePixelRatio,iw:innerWidth,ih:innerHeight,
   sy:Math.round(scrollY),sh:document.documentElement.scrollHeight,els:out.slice(0,__LIMIT__)});
})()"""


def page_snapshot(port: int, tab_id: str, limit: int = 300) -> dict[str, Any]:
    """Every actionable element of the page, in page order, up to ``limit`` (a find-by-words uses a high limit)."""
    raw = evaluate(port, tab_id, PAGE_ELEMENTS_JS.replace("__LIMIT__", str(max(10, min(int(limit), 3000)))), timeout=12.0)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise AppDriverError("failed", "the page elements could not be read") from exc
    return data


def locate(port: int, tab_id: str, index: int, label: str | None = None) -> dict[str, Any]:
    """Scroll element ``index`` of the last page snapshot into view and return its centre in CSS pixels.
    If ``label`` is given and the page changed so that element now says something else, it is refused."""
    expr = ("(function(){var el=window.__dm&&window.__dm[%d];if(!el||!el.isConnected)return JSON.stringify({gone:1});"
            "el.scrollIntoView({block:'center',inline:'center'});var r=el.getBoundingClientRect();"
            "var cx=r.x+r.width/2,cy=r.y+r.height/2,top=document.elementFromPoint(cx,cy),hit=!!top&&(el===top||el.contains(top)||top.contains(el)||(!!el.parentElement&&el.parentElement.contains(top)&&top.tagName!=='HTML'&&top.tagName!=='BODY'));"
            "var l=(el.innerText||el.value||el.getAttribute('aria-label')||el.title||el.placeholder||el.alt||'').replace(/\\s+/g,' ').trim().slice(0,100);"
            "return JSON.stringify({x:cx,y:cy,hit:hit,l:l,dpr:devicePixelRatio,ih:innerHeight,iw:innerWidth,"
            "vx:visualViewport.offsetLeft,vy:visualViewport.offsetTop,vs:visualViewport.scale})})()") % int(index)
    data = json.loads(evaluate(port, tab_id, expr) or "{}")
    if data.get("gone"):
        raise AppDriverError("stale", "that page element is gone: take a new phone_driver_web snapshot.")
    if data.get("hit") is False:
        raise AppDriverError("failed", "that page element is hidden or covered by something else (a collapsed section or a pop-up): "
                                       "choose another link, or close what is on top, then take a new snapshot.")
    if label is not None and label and data.get("l", "")[:40] != label[:40]:
        raise AppDriverError("tree_changed", "the page changed: that element now says something else; take a new snapshot.")
    return data


def tap_css(port: int, tab_id: str, x: float, y: float) -> None:
    """A real touch (trusted, so sites treat it as a finger) at a point of the page in CSS pixels. It does not depend on
    where Chrome's toolbar is, which moves while a page scrolls."""
    point = [{"x": float(x), "y": float(y), "id": 1}]
    call_many(port, tab_id, [("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": point}),
                             ("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})])


def focus_element(port: int, tab_id: str, index: int) -> None:
    evaluate(port, tab_id, "(function(){var el=window.__dm&&window.__dm[%d];if(el){el.scrollIntoView({block:'center'});el.focus();"
             "if(el.select&&el.tagName!=='BUTTON')try{el.select()}catch(e){}}})()" % int(index))


def page_text(port: int, tab_id: str) -> str:
    text = evaluate(port, tab_id, "document.body ? document.body.innerText : ''")
    return text[:MAX_TEXT] if isinstance(text, str) else ""


_CHROME_NOISE = {"ai mode", "all", "images", "videos", "news", "forums", "shopping", "short videos", "books", "web", "maps",
                 "flights", "finance", "search tools", "feedback", "search results", "more", "sign in", "settings", "tools"}


def clean_results(text: str, limit: int = 80) -> list[str]:
    """Google page text without its menu chips ("All", "Images"), source counts ("+2") and blank or repeated lines."""
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.lower() in _CHROME_NOISE or re.fullmatch(r"\+\d+", line) or line in lines:
            continue
        lines.append(line[:200])
    return lines[:limit]
