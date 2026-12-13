"""Private helpers for the access and system admin pages.

``users``, ``security``, ``audit``, ``settings``, ``brand`` and ``system`` (one module each under
``web/pages/admin``) share these:

- :mod:`.common` — the admin shell wrapper (sidebar counts, the form dialog host, ``admin-system.js``),
  htmx response helpers and time/duration formatting; it re-exports the shared admin guard, audit
  helper and ``plural`` from ``admin._common``.
- :mod:`.ui` — small markup pieces the six pages share (dialog forms, stat tiles, key/value lists,
  callouts, popover row menus); ``confirm`` is the shared ``admin._common.confirm_attrs``.
- :mod:`.elevations` — the live PIN elevations as page rows, and "end one" by an opaque handle
  (through ``ElevationStore.snapshot()`` / ``end_hash()``).
- :mod:`.site_settings` — validation and saving of the DB site settings (Settings and Security both
  edit them): bounds from ``db.repo.SETTING_BOUNDS``, then ``AuthServices.apply_settings`` and
  ``ControlService.reload``.
- :mod:`.seed_diff` — the added / changed / removed preview of a seed import.

Nothing here is imported outside these pages. What every admin page shares (guard, htmx detection,
confirm dialog, audit, ``plural``) lives in ``admin._common`` and ``admin._shell`` (Wave 4).
"""
