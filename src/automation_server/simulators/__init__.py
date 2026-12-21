"""Protocol-level device simulators. They exercise the *real* drivers in tests (ephemeral ports via
``port=0``) and run standalone with
``automation-server simulate {x32,qlcplus,qlcplus-ws,qlcplus-osc,shelly}``.

Each protocol module exposes a simulator class with ``async start() -> (host, port)`` /
``async stop()`` and an ``async serve(host, port, **options)`` coroutine that runs until cancelled
(used by the CLI). ``qlcplus`` links the OSC input and the web API simulators into one QLC+ built
from a site seed (:mod:`automation_server.simulators.qlcplus`).
"""

from __future__ import annotations

from typing import Final

__all__ = ["SIMULATORS"]

SIMULATORS: Final[dict[str, str]] = {
    "x32": "automation_server.simulators.x32:serve",
    "qlcplus": "automation_server.simulators.qlcplus:serve",
    "qlcplus-ws": "automation_server.simulators.qlcplus_ws:serve",
    "qlcplus-osc": "automation_server.simulators.qlcplus_osc:serve",
    "shelly": "automation_server.simulators.shelly:serve",
}
"""CLI name → ``module:coroutine`` (imported lazily)."""
