"""Private helpers of the configuration pages (Admin → Panels, Controls, Devices).

- :mod:`.common` — permissions (view = ``status.view``, edit = ``config.edit``, pairing and revoking
  kiosks = ``security.manage``) checked with the shared admin guard (``admin._common``), the page shell
  wrapper (``config_page``: the shared admin chrome plus ``admin-config.js``), DB-in-a-thread,
  "commit" (``ControlService.reload()`` + audit), form parsing and small shared components (issue
  lists, notices, read-only banner, breakable code cells).
- :mod:`.layout_editor` — the panel layout editor (main/advanced placement lists, caps in dB or %).
- :mod:`.pairing` — the "Pair a kiosk" dialog and the kiosk token table.
- :mod:`.control_form` — the control editor (options, bindings, address helpers, validation).
- :mod:`.device_form` — the device form generated from a driver's ``config_model``.
- :mod:`.discovery` — cached device discovery for the address helpers.

Everything here is server-rendered and htmx-driven (POST + partial swaps); ``static/js/admin-config.js``
only adds small progressive enhancements (pairing countdown and pair-on-load, icon picker preview,
unsaved-changes marker, holding and replaying edits made while an edit operation is in flight, copy
buttons, slug suggestion).
"""
