"""QLC+ drivers: ``qlcplus.osc`` (OSC input plugin, commands) and ``qlcplus.ws`` (web/WebSocket API,
read-back, discovery, health). Binding roles let one control command over OSC and read state over WS
(architecture §5.4).

- :mod:`.ws` — the ``qlcplus.ws`` driver; :mod:`.protocol` — its pure wire format (requests, frames,
  name resolution);
- :mod:`.osc` — the ``qlcplus.osc`` driver; :mod:`.hashing` — OSC path → QLC+ input channel.
"""
