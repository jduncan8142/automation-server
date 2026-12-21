# Shelly smart plugs and relays

Simple on/off of seasonal decor (tree lights, window candles, signs) or any load behind a Shelly
relay, from a panel or the admin console. The `shelly.rpc` driver talks to the plug directly over the
local network (Gen2+ RPC over WebSocket, `ws://<plug>/rpc`); no Shelly cloud account is needed.

**Hardware.** Any Shelly with the Gen2+ RPC API: Plus, Pro, Gen3 and Gen4 devices. Recommended plug:
**Shelly Plug US Gen4** (15 A / 1800 W, UL listed). Older Gen1 devices (Shelly Plug US Gen1, Shelly 1
Gen1) use a different API and are not supported. Put decor lights on plugs rather than buying smart
bulbs: the plug stays put while strings and trees change through the year.

## 1. Prepare each plug

1. Power it up, join it to Wi-Fi with the Shelly app or its own access point (`http://192.168.33.1`).
   Use the network/VLAN the automation server can reach (TCP 80 from the server to the plug).
2. Give it a **DHCP reservation** (fixed IP). The driver connects by `host`; a changing IP takes it
   offline.
3. In the plug's web UI (`http://<plug-ip>`):
   - **Settings → Firmware**: update to the latest stable release.
   - **Settings → Authentication** (recommended): set a password. The user is always `admin`.
   - Optional: **Settings → Cloud** off if nobody needs the Shelly app remotely.
   - Optional: name the output (**Output → Settings → Name**, e.g. "Lobby tree"); `discover` uses it.
   - Check **Power on default** (what the plug does after a power cut): usually "Restore last state".
4. Note the IP. The relay id is `0` on a single-outlet plug.

## 2. Add the device

**Password.** Put it in a file under the data directory, never in the seed or the DB (type it, then
Enter and Ctrl+D):

```sh
sudo -u automation sh -c 'umask 077; cat > /var/lib/automation-server/secrets/shelly_tree'
```

**Seed** (or add the same in *Admin → Devices* and *Admin → Controls*):

```toml
[devices.tree_plug]
name = "Lobby tree plug"
driver = "shelly.rpc"
group = "Decor"                 # header status chip
host = "192.0.2.40"             # EDIT ME: the plug's reserved IP
secret = "file:shelly_tree"     # omit if the plug has no password

[[controls]]
id = "lobby.tree"
kind = "scene_group"
label = "Lobby tree"

[[controls.options]]
key = "on"
label = "On"
icon = "lightbulb"
bindings = [{ device = "tree_plug", address = "switch:0:on" }]

[[controls.options]]
key = "off"
label = "Off"
icon = "power"
bindings = [{ device = "tree_plug", address = "switch:0:off" }]
```

Several plugs that should switch together (all the trees): add one binding per plug to each option,
e.g. `bindings = [{ device = "tree_plug", address = "switch:0:on" }, { device = "window_plug",
address = "switch:0:on" }]`. The first binding is the state shown.

**Panel.** Place the control on a panel's `advanced` section (behind the PIN), or on `main` if
everyone should be able to switch it:

```toml
advanced = [
  { control = "lobby.tree" },
]
```

## 3. Check

- *Admin → Devices*: the plug is **online**.
- Tap *On* / *Off*; the plug clicks and the tile confirms.
- Press the plug's own button: the panel follows within a second (the plug pushes changes).
- Unplug it: the device goes **offline** and the control is unavailable; plug it back in and it
  reconnects by itself.

No plug at hand? `automation-server simulate shelly --port 8080` runs a simulated plug on
`127.0.0.1:8080` (`--switches N`, `--password-file FILE`); point a test instance's device at
`host = "127.0.0.1"`, `port = 8080`.

## Addresses

| Address | Kind | Meaning |
|---|---|---|
| `switch:<id>:on` | recall | Turns relay `<id>` on; reports active while it is on |
| `switch:<id>:off` | recall | Turns relay `<id>` off; reports active while it is off |

The driver only ever sends `Shelly.GetStatus`, `Shelly.GetConfig`, `Shelly.GetDeviceInfo`,
`Switch.GetStatus` and `Switch.Set`; never reboot, firmware, config or script calls.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Offline, "connection refused" / timeout | Wrong IP, plug on another VLAN, or a firewall blocks TCP 80 from the server |
| Error "device needs a password: set the secret" | The plug has a password: add `secret = "file:<name>"` |
| Error "bad credentials" | The secret file's password does not match the plug's |
| Control shows the wrong state after a power cut | Set the plug's *Power on default*; the server shows what the plug reports |
