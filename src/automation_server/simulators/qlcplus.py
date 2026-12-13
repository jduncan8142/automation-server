"""One simulated QLC+: its OSC input and its web API, linked (architecture §5.5).

``automation-server simulate qlcplus --seed FILE`` runs both protocol simulators in one process and
wires them together the way a real QLC+ is wired, so a test instance can exercise a site pack's
lighting path end to end — ``qlcplus.osc`` commands confirmed through ``qlcplus.ws`` read-back,
"Not confirmed", desk-side changes and the Grand Master re-assert — without the lighting PC:

- **Functions** are the ``function:<name>`` (and ``function#<id>``) addresses the seed binds on its
  ``qlcplus.ws`` devices; named functions get ids in order of appearance.
- **Solo Frames.** The ``qlcplus.osc`` paths of each scene group's options form one Solo Frame of
  Toggle buttons (:class:`~automation_server.simulators.qlcplus_osc.QlcOscSimulator`), each attached
  to the function its option binds on the ``qlcplus.ws`` device.
- **Buttons drive functions.** A press (an OSC pulse) starts the button's function and stops the one
  of the button it released; a press of the active button stops it (a Toggle button). The web API
  pushes ``FUNCTION|id|Running/Stopped`` for each, as QLC+ does.
- **Functions drive buttons.** A function started or stopped through the web API
  (``setFunctionStatus``) or by :meth:`QlcWsSimulator.external_set_function` (someone at the desk)
  turns its button on or off, so the next pulse toggles from the state QLC+ would really be in.
- **Grand Master.** The ``qlcplus.osc`` paths of the seed's ``level`` controls (the VC Grand Master's
  input binding; ``gm_paths`` overrides) set the web API's Grand Master, which QLC+ 4.x pushes as
  ``GM_VALUE`` only to clients that fetched the VC page.

Without a seed it serves :data:`DEMO_SHOW`. Like the other simulators it is a development tool: keep
it on loopback (it warns otherwise).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from automation_server.core.model import ControlKind, SiteConfig
from automation_server.drivers.qlcplus.hashing import qlc_ui_channel
from automation_server.simulators.qlcplus_osc import QlcOscSimulator, _is_loopback
from automation_server.simulators.qlcplus_ws import DEMO_FUNCTIONS, DEMO_TYPES, QlcWsSimulator

__all__ = ["DEMO_SHOW", "QlcPlusSimulator", "QlcShow", "serve", "show_from_seed"]

OSC_DRIVER: Final = "qlcplus.osc"
WS_DRIVER: Final = "qlcplus.ws"
_BY_NAME: Final = re.compile(r"^function:(?P<name>.+)$")
_BY_ID: Final = re.compile(r"^function#(?P<id>\d+)$")


@dataclass(frozen=True, slots=True)
class QlcShow:
    """What the linked simulator serves."""

    functions: Mapping[int, str]
    """Function id → name (the web API's catalogue)."""
    frames: tuple[tuple[str, ...], ...] = ()
    """Solo Frames, each a tuple of Toggle button OSC paths."""
    buttons: Mapping[str, int] = field(default_factory=dict)
    """OSC path → the function id its button starts."""
    gm_paths: frozenset[str] = frozenset()
    """OSC paths bound to the Virtual Console Grand Master."""
    username: str | None = "automation"
    """The web API user (``--web-auth``); checked only when a password is set."""
    types: Mapping[int, str] = field(default_factory=dict)
    """Function id → type (``Scene`` when absent)."""


DEMO_SHOW: Final = QlcShow(
    functions=DEMO_FUNCTIONS,
    types=DEMO_TYPES,
    frames=(("/look/full", "/look/half", "/look/game", "/look/off"),),
    buttons={"/look/full": 0, "/look/half": 1, "/look/game": 2, "/look/off": 3},
    gm_paths=frozenset({"/master"}),
)
"""The show without a seed: the web API's demo functions behind one Solo Frame, GM on ``/master``."""


def show_from_seed(site: SiteConfig, *, gm_paths: Iterable[str] | None = None) -> QlcShow:
    """The show a seed's ``qlcplus.osc`` / ``qlcplus.ws`` bindings describe (see the module docstring).

    Raises ``ValueError`` when the seed binds nothing on either QLC+ driver."""
    osc = {d.id for d in site.devices if d.driver == OSC_DRIVER}
    ws = {d.id for d in site.devices if d.driver == WS_DRIVER}
    if not osc and not ws:
        raise ValueError(f"the seed has no {OSC_DRIVER} or {WS_DRIVER} device")
    explicit = {
        int(m["id"])
        for control in site.controls
        for _, binding in control.iter_bindings()
        if binding.device in ws and (m := _BY_ID.match(binding.address))
    }
    functions: dict[int, str] = {fid: f"Function {fid}" for fid in sorted(explicit)}
    ids: dict[str, int] = {}

    def function_id(address: str) -> int | None:
        if m := _BY_ID.match(address):
            return int(m["id"])
        if m := _BY_NAME.match(address):
            name = m["name"]
            if name not in ids:
                fid = max([*functions, -1]) + 1
                ids[name] = fid
                functions[fid] = name
            return ids[name]
        return None

    frames: list[tuple[str, ...]] = []
    buttons: dict[str, int] = {}
    levels: set[str] = set()
    for control in site.controls:
        if control.kind is ControlKind.SCENE_GROUP:
            frame: list[str] = []
            for option in control.options:
                fids = [
                    fid
                    for b in option.bindings
                    if b.device in ws and (fid := function_id(b.address)) is not None
                ]
                for b in option.bindings:
                    if b.device in osc and b.sends and b.address not in frame:
                        frame.append(b.address)
                        if fids:
                            buttons[b.address] = fids[0]
            if frame:
                frames.append(tuple(frame))
            continue
        for _, b in control.iter_bindings():
            if b.device in ws:
                function_id(b.address)
            elif b.device in osc and b.sends and control.kind is ControlKind.LEVEL:
                levels.add(b.address)
    username = next(
        (str(d.config.get("username")) for d in site.devices if d.id in ws and d.config.get("username")),
        "automation",
    )
    return QlcShow(
        functions=functions,
        frames=tuple(frames),
        buttons=buttons,
        gm_paths=frozenset(levels if gm_paths is None else gm_paths),
        username=username,
    )


class QlcPlusSimulator:
    """A :class:`QlcOscSimulator` and a :class:`QlcWsSimulator` linked into one QLC+. ``*_port=0``
    picks ephemeral ports. ``options`` go to the web API simulator (``flavor``, …)."""

    def __init__(
        self,
        show: QlcShow = DEMO_SHOW,
        *,
        host: str = "127.0.0.1",
        osc_port: int = 0,
        ws_port: int = 0,
        password: str | None = None,
        record: bool = True,
        echo: bool = False,
        **options: Any,
    ) -> None:
        self.show = show
        self.osc = QlcOscSimulator(
            host=host,
            port=osc_port,
            solo_frames=show.frames,
            record=record,
            echo=echo,
            on_button=self._button_changed,
            on_level=self._level_changed,
        )
        self.ws = QlcWsSimulator(
            host=host,
            port=ws_port,
            functions=show.functions,
            types=show.types,
            username=show.username,
            password=password,
            record=record,
            **options,
        )
        self._path_of: dict[int, str] = {}
        for path, fid in show.buttons.items():
            self._path_of.setdefault(fid, path)
        self.ws.function_listeners.append(self._function_changed)
        self._tasks: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        await self.ws.start()
        await self.osc.start()

    async def stop(self) -> None:
        await self.osc.stop()
        tasks, self._tasks = list(self._tasks), set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.ws.stop()

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _button_changed(self, path: str, on: bool) -> None:
        """A press turned a button on or off: start or stop its function now (so quick presses can
        never interleave) and push the change in press order."""
        fid = self.show.buttons.get(path)
        if fid is not None and fid in self.ws.functions and self.ws.apply_function_state(fid, on):
            self._spawn(self.ws.push_function_state(fid))

    def _function_changed(self, fid: int, running: bool) -> None:
        """A function started or stopped: QLC+ shows its button's state from it (a no-op when a press
        of that button caused it: the button is already in that state)."""
        path = self._path_of.get(fid)
        if path is not None:
            self.osc.set_button(path, running)

    def _level_changed(self, path: str, value: int) -> None:
        if path in self.show.gm_paths:
            self._spawn(self.ws.set_grand_master(value))


async def serve(
    host: str = "127.0.0.1",
    *,
    osc_port: int = 7700,
    ws_port: int = 9999,
    show: QlcShow | None = None,
    password: str | None = None,
    **options: Any,
) -> None:
    """Run a :class:`QlcPlusSimulator` until cancelled (``automation-server simulate qlcplus``).

    Prints the show (functions, Solo Frames with the QLC+ input channel of each path, GM paths), then
    every OSC datagram and every function start/stop."""
    sim = QlcPlusSimulator(
        show or DEMO_SHOW, host=host, osc_port=osc_port, ws_port=ws_port, password=password,
        record=False, echo=True, **options,
    )  # fmt: skip
    names = sim.ws.functions

    def changed(fid: int, running: bool) -> None:
        print(f"function {fid} {names.get(fid, '?')!r}: {'Running' if running else 'Stopped'}", flush=True)

    sim.ws.function_listeners.append(changed)
    await sim.start()
    auth = "Basic auth" if password is not None else "no auth"
    print(
        f"QLC+ simulator: OSC input on udp://{sim.osc.host}:{sim.osc.port}, web API on {sim.ws.url} "
        f"({auth}); Ctrl+C to stop",
        flush=True,
    )
    if not _is_loopback(host):
        print(f"warning: listening on {host}, reachable from the network", flush=True)
    for fid, name in sorted(names.items()):
        print(f"  function {fid}: {name}", flush=True)
    for number, frame in enumerate(sim.show.frames, start=1):
        print(f"  Solo Frame {number}:", flush=True)
        for path in frame:
            fid = sim.show.buttons.get(path)
            target = f"function {fid} ({names.get(fid, '?')})" if fid is not None else "no function"
            print(f"    {path} (QLC+ input channel {qlc_ui_channel(path)}) -> {target}", flush=True)
    for path in sorted(sim.show.gm_paths):
        print(f"  Grand Master: {path} (QLC+ input channel {qlc_ui_channel(path)})", flush=True)
    try:
        await asyncio.Future()
    finally:
        await sim.stop()
