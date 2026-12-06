"""Mobile Dourmouse: a paired phone as a voice remote and a pair of eyes.

* ``pairing``: one-time codes, one token per phone, revoke, audit log.
* ``access``: the short list of server routes a paired phone may call. Everything
  else stays closed to it, even though the phone is on the owner's network.
* ``eyes``: a photo from the phone plus a question, answered by the Claude CLI.

Served by ``dourmouse/os_api/phone.py`` and ``ui/phone.html``. Command line:
``python -m dourmouse.phone pair|list|revoke``.
"""
