"""Phone app driving: the model operates Android apps on the paired spare phone over ADB.

Same rules as Mac app driving (``dourmouse/app_driver``), on purpose:

* ``adb``: the only code that touches the phone. Injectable, so tests never need a device.
* ``policy``: a hard deny list of packages and the owner-only allow list (default: nothing allowed).
* ``driver``: snapshot, re-check, tap, type, swipe, keys, open an app.
* ``tools``: ToolSpecs for the model. Reads are free for an allowed app; every act asks the owner first.

The kill switch, typed-text secret check and audit are the Mac driver's own (``app_driver.safety``), so one stop
button ends all driving, on the Mac and on the phone.
"""
