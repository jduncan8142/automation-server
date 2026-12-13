"""Reserved slot for a ``show.conductor`` driver (architecture §5.6). Not registered; no code.

The kind is reserved for a show controller that fronts the same consoles and lighting.
A driver becomes possible once such a controller offers a LAN control API this server can drive:

- list its looks and the mix addresses it allows;
- fire a look by name and set a level or mute on an allowlisted address;
- stream state changes (looks, levels, mutes), so panels show confirmed state;
- authenticate with a scoped, revocable token.

The swap is then a **binding edit only**: control ids, panels and templates stay the same, e.g.
``{ device = "conductor", address = "look:Full" }``. A seed whose QLC+ OSC paths follow the
``/show/look/<slug>`` convention (data, not code) lets such a controller fire the same Virtual
Console buttons.

A future ``interlock`` setting may name a device whose "show running" state makes panels read-only.
"""
