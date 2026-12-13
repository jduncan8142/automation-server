"""Private helpers of the admin Dashboard (``admin.dashboard``), one module per card.

``admin.dashboard`` keeps the routes, the page and its banners; these build what it shows:

- :mod:`.common` — the one worker-thread DB read (:class:`~.common.DbView`), the audit tail, local
  clock text and level → mute pairs, shared by several cards.
- :mod:`.devices` — the device health cards (recent-health bar, *Simulate* row for ``sim`` devices).
- :mod:`.integrity` — the Integrity card (validation report, broken controls, lockouts, PIN failures).
- :mod:`.live` — the Live controls card (scene pickers with Re-send, sliders, mute buttons).
- :mod:`.panels` — the Connected panels card.
- :mod:`.activity` — the Recent activity card and its one-line audit summaries.

Nothing here is imported outside ``admin.dashboard`` (and its tests).
"""
