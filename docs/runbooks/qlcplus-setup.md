# Prepare QLC+ for the panels

The server drives QLC+ two ways, and a site can use either or both (architecture §5.4):

- **`qlcplus.osc`** sends OSC to QLC+'s OSC input plugin: a short 1.0 → 0.0 pulse per lighting look,
  and a float 0..1 for the Grand Master. It is one-way: QLC+ never acknowledges.
- **`qlcplus.ws`** talks to QLC+'s web API (`ws://<host>:9999/qlcplusWS`): it reads which functions are
  running (so panels show *confirmed* state, also for changes made at the desk), reports health and
  lists functions for the admin UI.

The recommended set-up, and the one the sample site's seed uses (`examples/sample-site/seed.toml`), is
**OSC for commands, WebSocket for read-back**. The OSC paths follow the `/show/look/<slug>`
convention, so a show controller can later fire the same buttons with no show-file
change.

Check every **UNVERIFIED** item below on the real show file during
[hardware acceptance](hardware-acceptance.md).

## 1. Version and launch

- Run **QLC+ 4.14.4** (4.13 has known web-API differences). On QLC+ 5, use long options only: the
  two-letter short forms (`-wa`, `-wp`) do not parse there.
- Start it in **Operate mode** with the show loaded and the web server protected:

  ```bash
  qlcplus -o /srv/qlc/<show>.qxw -p --web-auth --web-auth-file /srv/qlc/web_passwd   # QLC+ 4.14
  qlcplus5 --web-auth --web-auth-file /srv/qlc/web_passwd /srv/qlc/<show>.qxw         # QLC+ 5
  ```

  `-p` (operate) matters: **Virtual Console widgets ignore OSC and web input in Design mode.** Add `-k`
  (kiosk) to lock the QLC+ UI to the Virtual Console. Run it from the desktop session's autostart (or a
  systemd user unit) so it comes back after a reboot.

## 2. Functions (what each look is)

Create one function (usually a Scene) per lighting look on the panels. Name them `<Room> <Look>`, for
example `Main Full`, `Main Half`, `Main Presentation`, `Main Off`:

- names are **unique** and contain no `|` (the web API uses `|` as a separator; duplicates and `|`
  become binding errors in the admin UI);
- the "off" look is a real **all-zero scene**, so its running state can be read back;
- put **fade-in/fade-out times on the functions**, not on buttons: then a look recalled from a panel or
  from the desk fades the same way;
- leave the Grand Master mode at Reduce/Intensity unless you have a reason.

The seed's `function:<name>` feedback bindings must match these names exactly
(e.g. `{ device = "qlc_ws", address = "function:Main Full", role = "feedback" }`).

## 3. Virtual Console: Toggle buttons in one Solo Frame

1. Add a **Solo Frame** to the Virtual Console. It makes its buttons mutually exclusive.
2. Inside it, add one **Button** per look, action **Toggle**, function = that look's scene.
3. Bind each button's **External Input** to the look's OSC path, for example `/show/look/main-full`
   (slug: lower-case, every run of other characters becomes `-`). Either use *Auto Detect* while the
   server sends the path (press that look on a panel or on the admin dashboard), or type the input
   channel: the path's CRC-16/X-25 hash **+ 1** (QLC+'s UI is 1-based). The admin console shows it next
   to each OSC binding, and `automation-server simulate qlcplus-osc` prints it for every path it receives.
4. Why Toggle and not Flash: the server sends a 1.0 → 0.0 pulse (`pulse_hold_s`, 50 ms). A Toggle button
   acts on the press and ignores the release; a Flash button would turn the look off again at once.
5. Consequence: **pressing an active Toggle button turns its look off.** The server therefore never
   re-sends the look that is already active (two people tapping "Full" send one pulse). If the panel's
   idea of the active look is wrong (someone changed it at the desk and there is no read-back), use
   **Re-send** on the advanced page or the admin dashboard.
6. Panels that show only some looks (a placement's `options`, the "looks shown" boxes in the layout
   editor) still need **every** look's button in the same Solo Frame, hidden ones included: over OSC the
   Solo Frame is what turns the old look off. Keep all of a room's looks in one scene group control.
7. Set the scene group's **settle time** (`settle_s`, Admin → Controls → the lights → Behaviour; default
   3 s) to about the longest fade-out between your looks. While the old look fades out the panels show
   the new one without a warning; only a look still running after that reads "Previous look still
   running" (Q9, Q13 in [hardware-acceptance.md](hardware-acceptance.md) measure it on site).

**UNVERIFIED:** the pulse on a Toggle button inside a Solo Frame on your `.qxw`, and slider "values
catching" ignoring input. Test both.

## 4. Grand Master (brightness)

Bind the **Grand Master slider's External Input** to the brightness control's OSC path from the seed
(any path you choose, e.g. `/<room>/master`). The server sends a float 0..1; QLC+ maps it to 0..255.

QLC+ resets the Grand Master to full when it loads the project. The seed's `reassert_on = ["qlc_ws"]` on
the brightness control re-sends the last value whenever the web API comes back online, and the server
remembers that value across its own restarts. If the web API is not used, nothing triggers the
re-assert: use Re-send. **UNVERIFIED:** GM input binding over OSC on your show file.

## 5. OSC input plugin

In QLC+ → Inputs/Outputs, patch the **OSC** plugin as an **Input** on the universe you use, on the
network interface that faces the automation server.

- Input port: **7700 + (universe − 1)**, i.e. 7700 for universe 1. This is the device's `port`.
- Optional **feedback** to the server (`feedback_port`, e.g. 9000): set the feedback IP in the
  universe's *Inputs* section to the automation server and create a custom OSC input profile (`.qxi`)
  containing the paths, or feedback paths are forgotten at every QLC+ restart. Reliability is
  **UNVERIFIED**; the WebSocket read-back is the recommended state source.

## 6. Web access for the server (read-back)

1. Create the password file **with all five fields per line**:
   `username:passwordHash:level:sha256:salt`, where `passwordHash = hex(sha256(password + salt))`.
   A line without a level is treated as a **super-admin**, and if no level-100 user exists QLC+ silently
   disables authentication. Create:
   - one **admin** account (level 100) for people, and
   - one **`automation`** account at **level 20** (enough for function status, the Grand Master and
     channel reads; nothing administrative) for the server.

   One line per account, generated without the password touching the shell history:

   ```bash
   read -rsp 'Password: ' pw; echo; salt=$(openssl rand -hex 8)
   printf 'automation:%s:20:sha256:%s\n' "$(printf '%s%s' "$pw" "$salt" | sha256sum | cut -d' ' -f1)" "$salt" \
     >> /srv/qlc/web_passwd; unset pw
   ```

   (Use level `100` and another name for the admin line.) Keep the file readable only by the user that
   runs QLC+ (`chmod 600`). The hash-type field must be the string QLC+ recognises for SHA-256 (an
   unknown value falls back to SHA-1); `sha256` is assumed here and is **UNVERIFIED**: if the server's
   QLC+ device reports "bad credentials", check it against `webaccess/src/webaccessauth.cpp` of your
   QLC+ version.
2. Put the `automation` password on the automation server, never in the seed or the DB:

   ```bash
   sudo -u automation sh -c 'umask 077; cat > /var/lib/automation-server/secrets/qlc_web_password'
   ```

   and reference it from the device: `username = "automation"`, `secret = "file:qlc_web_password"`.
3. Restart the automation server; Admin → Devices should show the QLC+ web device **online**, and
   Admin → Devices → Discover lists the show's functions.

Symptoms: every request times out right after connecting → the account's level is too low (QLC+ drops
under-privileged requests silently). Health "bad credentials" → wrong password or username.

Without `--web-auth`, anyone on the LAN can send `QLC+SYS|REBOOT` or replace the show. Do not run the
web server unauthenticated.

## 7. Firewall on the lighting PC

| Port | Allow from |
|---|---|
| UDP 7700 (+ universe − 1) | the automation server |
| TCP 9999 | the automation server and the lighting admin's workstation only |

This is the second line of defence. The first is the network: the lighting PC sits on the device VLAN,
which the kiosks cannot reach ([install-server.md](install-server.md#network-layout); hardware
acceptance N2 checks it from a kiosk wall port).

## 8. OSC only, or WebSocket only

- **OSC only** (no web server on the lighting PC): set the web device `enabled = false`. Lighting state
  is then *assumed* (shown as such), a desk-side change leaves the panel wrong until someone presses a
  look or Re-send, and the lights chip shows "no feedback".
- **WebSocket only**: bind the options with `function:<name>` and role `both` on the `qlcplus.ws` device.
  No Virtual Console buttons are needed; the server starts the target function and stops its siblings.

## 9. Test without QLC+

```bash
# One simulated QLC+ for the site pack: OSC input (UDP 7700) and web API (ws://127.0.0.1:9999/qlcplusWS),
# linked like the real thing. It prints its functions, Solo Frame paths (with QLC+ input channels) and
# the Grand Master path, then every OSC datagram and every function start/stop.
automation-server simulate qlcplus --seed /opt/automation-server/examples/<site>/seed.toml \
    --password-file /var/lib/automation-server/secrets/qlc_web_password

automation-server simulate qlcplus-osc            # OSC input only: prints each path and its QLC+ channel
automation-server simulate qlcplus-ws --port 9999 # web API only: a demo show, or --seed FILE for the site's
```

Point a test instance's devices at `127.0.0.1` (`host` of the `qlcplus.osc` device, `url` of the
`qlcplus.ws` device) to exercise the real drivers. With `simulate qlcplus`:

- a look pulse toggles its Solo Frame button, starts the button's function and stops the released one,
  and the web API pushes both, so the panel goes *pending → confirmed*;
- stopping the simulator (Ctrl+C) takes the web API away: the lights chip shows "no feedback" and the
  shown look turns *assumed*;
- a level on a `qlcplus.osc` path (the seed's Grand Master binding; `--gm-path PATH` overrides) sets the
  web API's Grand Master.

The simulator never stores anything; the password file only needs to match the instance's secret.
