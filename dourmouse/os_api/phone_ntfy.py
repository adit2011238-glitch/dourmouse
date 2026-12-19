"""Answer an approval from an ntfy notification button (see ``dourmouse/phone/ntfy_notify.py``).

``POST /api/phone/ntfy/answer {device, id, decision, exp, sig}``. The notification's button cannot send the phone's
device token (the Mac does not keep it), so this route is reached without a login, like ``/api/phone/pair/finish``,
and the signature in the body is the credential: it is valid for one approval and one decision, only while that
phone is still paired, and only once. ``webui`` lets this one path through before the login check.
"""

from __future__ import annotations

from typing import Any

from dourmouse.phone import ntfy_notify, pairing, transcript

from . import ApiError, Request, route


@route("POST", ntfy_notify.ANSWER_PATH)
def ntfy_answer(req: Request) -> tuple[int, dict[str, Any]]:
    body = req.body
    device = str(body.get("device") or "")
    confirm_id = str(body.get("id") or "")
    decision = str(body.get("decision") or "")
    try:
        offer = ntfy_notify.verify_answer(device, confirm_id, decision, body.get("exp"), str(body.get("sig") or ""))
    except ntfy_notify.NtfyRefused as exc:
        raise ApiError(403, str(exc)) from exc
    resolver = getattr(req.server, "confirm_resolvers_by_tab", {}).get(offer["tab"])
    if resolver is None:
        raise ApiError(409, "that approval is no longer waiting")
    approved = decision == "approve"
    if not resolver(confirm_id, approved):
        raise ApiError(409, "that approval was already answered")
    ntfy_notify.mark_used(device, confirm_id)
    transcript.add(device, "answer", "Approved" if approved else "Denied", via="ntfy", approval=confirm_id[:64])
    pairing.audit("ntfy_answer", device=device, decision=decision)
    return 200, {"ok": True, "approved": approved}
