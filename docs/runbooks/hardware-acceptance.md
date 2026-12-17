# Hardware acceptance (fill in before go-live)

Every claim that research could not settle without the real equipment (architecture §17) is a line
here. Copy this file per site (e.g. `hardware-acceptance-<site>-<date>.md`), work through it on site,
and fill in **Result** (pass / fail / n/a) and **Notes** (what you saw, values chosen). Go-live needs
every line answered; a "fail" needs a decision recorded in Notes.

| Site | Date | Server version (`/healthz` build) | Tested by |
|---|---|---|---|
| | | | |

Equipment: X32/M32 model and firmware: ________ · QLC+ version and OS: ________ ·
Server host: ________ · Kiosk model / display / Pi OS release / Chromium version: ________

## Server host

| # | Check | How | Result | Notes |
|---|---|---|---|---|
| S1 | The service starts under `ProtectHome=yes` with an interpreter outside the home directories | `systemctl status automation-server`; `readlink -f /opt/automation-server/.venv/bin/python` is under `/opt` (uv-managed, Bookworm) or `/usr` (system Python 3.13, Trixie), never `/root` or `/home` | | |
| S2 | The extra sandboxing in the unit blocks nothing (system-call filter, `ProtectProc`, memory/task limits, any `IPAddressAllow` drop-in) | Exercise every page, device, discovery and the backup download; `journalctl -u automation-server` shows no permission errors, no `EPERM`, no OOM kill; the Memory line of `systemctl status automation-server` (and its peak, where shown) stays well under the 512M cap | | |
| S3 | The unit restarts on its own after 10 deliberate crashes in a row | `for i in $(seq 10); do sudo systemctl kill -s KILL automation-server; sleep 3; done; systemctl is-active automation-server` → `active` | | |
| S4 | A bad `config.toml` keeps retrying and recovers once fixed | Break the TOML, restart, watch `journalctl -f` retry every 2 s; fix it; the service comes up without intervention | | |
| S5 | chrony keeps server and kiosks in step with no internet | `chronyc tracking` on the server; `chronyc sources` on a kiosk shows the server selected (`^*`); unplug the uplink for an hour | | |
| S6 | Power cut: server and kiosks come back by themselves | Pull power on both; time until the panel is usable: ____ s | | |
| S7 | Nightly backup appears and can be restored | `ls /var/lib/automation-server/backups/`; restore drill per [operations.md](operations.md) | | |

## X32 / M32

| # | Check | How | Result | Notes |
|---|---|---|---|---|
| X1 | Replies come from UDP 10023, so the connected socket works | Admin → Devices shows the console online with `connected_socket = true` | | |
| X2 | Never send `,i` to a fader (behaviour unknown) | Code review only: the driver always sends `,f`. Confirm no other tool does it during tests | | |
| X3 | Safe delay between a SET and its confirming GET | Drag a panel fader quickly 20×; count "Not confirmed" toasts; chosen `confirm_delay_s`: ____ | | |
| X4 | Sustained message rate is tolerated | Two people drag faders on two panels for 60 s; the desk follows smoothly, no lag or lost final values | | |
| X5 | Scene/snippet recall pushes changes | Recall a scene from the desk and (if seeded) from the panel; panels follow | | |
| X6 | X32-Edit / Mixing Station consume `/xremote` slots; what a fifth client sees | Connect apps one by one; note when the server shows "degraded · no live updates" | | |
| X7 | Are SETs from a second local socket echoed to our `/xremote` socket? | Send a SET from another tool on the server host; does the panel update without a GET? (if yes, a future version could use the echo) | | |
| X8 | DCA / matrix assignments match the seed labels | Move each panel strip; the right group moves on the desk | | |
| X9 | Mute polarity | Panel mute lights the desk's mute; panel unmute clears it | | |

## QLC+

| # | Check | How | Result | Notes |
|---|---|---|---|---|
| Q1 | `FUNCTION` pushes arrive for VC-button-started functions in the Solo Frame (read-back) | Press a look on the QLC+ Virtual Console; the panel's tile turns active, status confirmed | | |
| Q2 | OSC Toggle pulses work on the real `.qxw` | Each panel look switches the right button; pressing the active look on the panel does nothing (no toggle-off) | | |
| Q3 | Slider "values catching" does not swallow input | Brightness from the panel moves the Grand Master from any position | | |
| Q4 | GM input binding over OSC | Brightness 0 → 100 % on the panel; GM follows | | |
| Q5 | GM re-assert after a QLC+ project reload | Set brightness 40 %, reload the project in QLC+; GM returns to 40 % within seconds | | |
| Q6 | `setFunctionStatus` in Design mode (only if WS commands are used) | n/a for OSC commands | | |
| Q7 | Web API stability over a 48-hour soak | Leave running, then list every status change of the QLC+ devices: `journalctl -u automation-server --since "48 hours ago" \| grep -E 'device (qlc_ws\|qlc_osc):'` (or Admin → Audit, chip "Device health"). No unexplained `-> offline` / `-> error` lines | | |
| Q8 | The `automation` web account is level 20 and works | Admin → Devices shows QLC+ web online; Discover lists functions | | |
| Q9 | Hidden ↔ visible look changes leave nothing behind, with long fades | Give two looks long fade-outs. On the advanced page choose a look the main screen hides, then a visible look on the main screen; then the other way round. Watch the stage: no lasting overlap. The panel shows the new look pending (no warning) while the old one fades within the scene group's settle time (`settle_s`), "Previous look still running: …" only when it outlasts it, and confirmed once it has stopped; on the main screen a hidden look is never named ("another look") | | |
| Q10 | A look started at the desk is stopped by a panel look change | Start a look from the QLC+ function manager (not from the panel), then choose another look on the panel. Is the first look stopped? (Expected over the web API; over OSC only if both are buttons in the same Solo Frame) | | |
| Q11 | A chaser started at the desk, outside the scene group | Start a chaser from the desk that is not one of the looks, then change look on the panel. Note what happens to it (the server does not stop functions outside the group; record whether it keeps running) | | |
| Q12 | A Simple Desk override survives a look change | Set a channel in QLC+'s Simple Desk, then change look on the panel. Note whether the override is still there (the server does not reset it) | | |
| Q13 | When `FUNCTION\|…\|Stopped` is pushed | Stop a look with a long fade-out (from the panel, then from the desk). Note whether the Stopped push arrives at once or when the fade ends (Admin → Dashboard: "Previous look still running" lasts until it arrives) | | |
| Q14 | Looks that share functions | If a look is a Collection or Chaser that contains another look's scene, change between them on the panel: the new look must not lose that part (a stop cuts it out). Not checked by the server | | |

## Kiosk

| # | Check | How | Result | Notes |
|---|---|---|---|---|
| K1 | Chromium flags work; no "Restore pages?" after a power cut | Pull the kiosk's power mid-use; it boots straight to the panel | | |
| K2 | The touch that wakes a blanked screen reaches the page (or is harmlessly swallowed) | Let it blank (`--blank-after`), touch a fader area; nothing changes except waking | | |
| K3 | Touch Display backlight path (only for OS-level dimming) | `ls /sys/class/backlight` | | |
| K4 | `light-dark()` rendering, dark and light themes | Switch the panel theme on the advanced page; both read well | | |
| K5 | Slider feel; a tap on the track never jumps the volume | Tap far above the thumb: the level does not change; drag moves relative to the finger | | |
| K6 | Reconnect after a Wi-Fi/Ethernet drop and after a server restart | Pull the cable 30 s / `systemctl restart automation-server`; banner, then recovery without a touch | | |
| K7 | What `prefers-color-scheme` Chromium reports under labwc (affects `/pair` only) | Open `/pair` before pairing: dark or light? | | |
| K8 | Pinch-zoom and swipe-back are disabled | Try both gestures | | |
| K9 | Keyboard shortcuts disabled for the kiosk user (if `rc.xml` hardening was applied), under the session Pi OS really starts | `ps -o args -C labwc` (note any merge flag, which would keep the system bindings); no taskbar visible; plug in a keyboard: Ctrl+Alt+T, Alt+Tab, Alt+F4, Super, Super+Enter do nothing | | |
| K10 | Pairing survives reboots (persistent profile, Overlay FS off) | Reboot twice; panel comes back without `/pair` | | |
| K11 | The account running Chromium cannot become root | `loginctl list-sessions` shows the `kiosk` user; `id kiosk` lists no `sudo`/`adm`/`wheel`; `sudo -l -U kiosk` says it may not run sudo | | |
| K12 | The managed Chromium policy is in force | `cat /etc/chromium/policies/managed/panel-kiosk.json`; on the panel, a long-press opens no menu with "Inspect"; with a keyboard, F12, Ctrl+Shift+I, Ctrl+P, Ctrl+S, Ctrl+O and Ctrl+N do nothing useful; which policy directory the Pi's Chromium reads: ____ | | |
| K13 | In-wall build only: no throttling after a soak in the wall | Panel in the wall, backlight at full and not blanked, 1 h on the panel page: `vcgencmd measure_temp` (°C: ____) and `vcgencmd get_throttled` = `0x0`. If not, add vents or a fan before go-live | | |
| K14 | PoE+ power is enough | The switch reports an 802.3at (class 4) device; after a cold boot and K13, `vcgencmd get_throttled` shows no under-voltage bits (0x1 / 0x10000) and `rpi-eeprom-config` shows `PSU_MAX_CURRENT=5000` | | |
| K15 | Display rotation (`--rotate`) persists and touch coordinates match the rotated screen | Reboot twice, and once more after a power cut: the panel comes up upright and landscape every time, with no portrait flash once Chromium shows (`grep wlr-randr ~kiosk/.config/labwc/autostart` shows the managed line); if `--blank-after` is set, let it blank and wake it: still upright. Then tap each corner and the centre on controls that show a visible press (look tiles, header buttons) and drag a fader along its full length: the response is under the finger and moves with it. `udevadm info /dev/input/eventN` shows `ID_INPUT_TOUCHSCREEN=1` and the `WL_OUTPUT` the installer set. Output and rotation used: ____; `rc.xml` `<touch>` fallback needed: yes / no; 10.1": `CHROMIUM_FLAGS=--force-device-scale-factor=1.5` set, controls at design size | | |
| K16 | In-wall build only: the display stays put and comes out for service | A firm pull on the glass edge by hand does not move it; a suction cup takes it out without damage | | |

## Network isolation

| # | Check | How | Result | Notes |
|---|---|---|---|---|
| N1 | From a kiosk wall port, the console is unreachable | Laptop on the kiosk's jack (or a shell on a kiosk): `printf '/info\0\0\0,\0\0\0' \| nc -u -w2 <console-ip> 10023` gets no reply (the server gets one) | | |
| N2 | From a kiosk wall port, QLC+ is unreachable | Same laptop: `nc -zv -w2 <qlc-ip> 9999` fails; OSC to UDP 7700 changes nothing on the desk | | |
| N3 | From a kiosk wall port, only the server's panel port and NTP answer | `nc -zv -w2 <server-ip> 8000` works; `nc -zv -w2 <server-ip> 22` and other hosts fail | | |
| N4 | Port security on kiosk wall ports | A different laptop on a kiosk's jack gets no network (802.1X/MAC binding), or note the accepted risk | | |

## Web

| # | Check | How | Result | Notes |
|---|---|---|---|---|
| W1 | CSP `script-src 'self'` with real htmx on admin pages | Admin pages work; browser console shows no CSP violations | | |
| W2 | CSP `connect-src 'self'` allows the panel socket | Panel shows "Connected". To see the console, temporarily on the kiosk: move `/etc/chromium/policies/managed/panel-kiosk.json` to `/root/`, add `--remote-debugging-port=9222` to `CHROMIUM_FLAGS` (it listens on localhost only), restart the session, then `ssh -L 9222:localhost:9222 admin@<kiosk>` and open `chrome://inspect` on the laptop: no CSP errors. **Afterwards** remove the flag, put the policy back and restart; K12 must pass again | | |
| W3 | `style.setProperty('--x', ...)` works under `style-src 'self'` | Fader fills and hold-to-confirm ring animate | | |
| W4 | Admin restricted to admin networks (if `admin_cidrs` set) | `/admin` from a kiosk IP → 403; from the admin subnet → login | | |

## Sign-off

| Role | Name | Date | Signature |
|---|---|---|---|
| Integrator | | | |
| Site AV lead | | | |
