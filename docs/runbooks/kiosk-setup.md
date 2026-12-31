# Set up a wall-panel kiosk

A kiosk is a Raspberry Pi (or similar SBC) with a touch display that boots straight into Chromium,
full-screen, showing one panel. Background: architecture §9.6 (pairing) and §14.3 (kiosk).

The kiosk hangs in a public room. Treat it as untrusted: a visitor may plug a keyboard into it, unplug
its network cable, or find a way out of the browser. This runbook keeps the damage to one panel's
controls, within the panel's caps.

## Hardware, OS and network

- Raspberry Pi 4/5 with a touch display, landscape, **at least 1024×600**; 1280×720/800 is the layout's
  design target. Portrait works. Every Raspberry Pi Touch Display 2 (5", 7" 720×1280, 10.1" 1200×1920) is
  **portrait-native**: mounted landscape it needs `--rotate` (see [Rotating the display](#rotating-the-display)).
- Raspberry Pi OS **with desktop**, 64-bit (Bookworm or Trixie; both run Wayland with the **labwc**
  compositor).
- Wired Ethernet on the **kiosk VLAN** with a DHCP reservation, never on the VLAN of the console and the
  lighting PC (see [Network isolation](#network-isolation)). Wi-Fi works but drops more often (the panel
  shows "Reconnecting" and recovers by itself).
- Recommended build: a 10″ display flush in the wall on one PoE cable, below.

## Recommended build: 10″ in-wall flush mount

A Raspberry Pi 5 behind a Raspberry Pi Touch Display 2 (10.1″), recessed into a stud wall so that only
the glass sits on the wall surface. One PoE+ cable carries power and network; no port, cable or button
is reachable from the room. The mount is Cameron Gray's printable
[Raspberry Pi Touch Display 2 10″ In-Wall Flush Mount](https://www.printables.com/model/1840163-raspberry-pi-touch-display-2-10-in-wall-flush-moun)
(build video: [YouTube](https://www.youtube.com/watch?v=TD5dBr9jVA0)). It is licensed CC BY-NC-SA 4.0:
print it, or have it printed, for your own installation; do not sell prints.

### Parts (per panel)

Everything except the printed parts comes from one store, [PiShop.us](https://www.pishop.us/) (a US
Raspberry Pi reseller that also stocks the Waveshare HAT, which Adafruit, SparkFun, CanaKit, DigiKey and
Mouser do not). Prices and stock as checked on 2026-12-13:

| Part | Notes | Buy | Alternative |
|---|---|---|---|
| Raspberry Pi 5, 4 GB | 2 GB runs one Chromium tab; 4 GB leaves headroom | [PiShop](https://www.pishop.us/product/raspberry-pi-5-4gb/) $110 (out of stock on 2026-12-13; [8 GB](https://www.pishop.us/product/raspberry-pi-5-8gb/) $175 in stock) | [CanaKit](https://www.canakit.com/raspberry-pi-5-4gb.html) $110 |
| Raspberry Pi Touch Display 2, **10.1″** (SC2005) | 1200 × 1920 IPS, 10-point touch, Pi 5 only (4-lane DSI). Comes with the 22-way to 22-way FFC, the GPIO power lead and 8 M2.5 screws. Not the 7″ or 5″ | [PiShop](https://www.pishop.us/product/raspberry-pi-touch-display-2-10-1inch-portrait/) $97 | [Adafruit](https://www.adafruit.com/product/6514) $99 |
| Waveshare PoE HAT (G) for Raspberry Pi 5 (27670) | 802.3af/at, 5 V 5 A; the HAT used in the build video; works with the Active Cooler | [PiShop](https://www.pishop.us/product/poe-hat-g-compatible-with-raspberry-pi-5-cm5-5v-5a-output-802-3af-at/) $20.95 | [Waveshare](https://www.waveshare.com/poe-hat-g.htm?sku=27670) $15.99 + shipping |
| Raspberry Pi Active Cooler (SC1148) | The box is closed: keep active cooling | [PiShop](https://www.pishop.us/product/raspberry-pi-active-cooler/) $12.95 | [CanaKit](https://www.canakit.com/raspberry-pi-5-active-cooler.html) $11.95 |
| Raspberry Pi microSD card, A2 | The official 64 GB card (the 32 GB is out of stock at PiShop) or another high-endurance A2 card | [PiShop](https://www.pishop.us/product/raspberry-pi-sd-card-64gb/) 64 GB $30.95 | [CanaKit](https://www.canakit.com/raspberry-pi-micro-sd-card.html) 32 GB $28.95 |
| Printed box + 8 pegs | PETG or ASA | [Print the mount](#print-the-mount) | |
| PoE+ switch port, Cat6, 2 wood screws for the stud side holes, 2–4 for the tab slots | On the kiosk VLAN ([Network isolation](#network-isolation)) | | |

About $270 per panel for the electronics at these prices, plus about $25 for the printed parts. If the Pi
5 4 GB is out of stock at PiShop, buy it at CanaKit and everything else at PiShop.

### Print the mount

Download the three STLs from Printables: **box** ×1, **peg** ×8 (4 needed, 4 spare to tune the fit) and
**template** ×1 (the wall cut-out; print it, or cut a 148.4 × 236.2 mm card).

- FDM, **PETG or ASA**, black. Not PLA: the box sits in a closed wall cavity with a Pi 5, a PoE converter
  and the display's backlight, and PLA softens at about 55–60 °C.
- Box: 4+ perimeters, 20–30 % infill (about 155 g of PETG). Pegs: 100 % infill.
- The display hangs on a **friction fit**: each peg's 7.1 mm bore slides over a 6.97 mm post. FDM usually
  prints holes slightly small, which this design expects; resin or MJF/SLS nylon (±0.3 mm) may come out
  too tight or too loose. Sand the bore or reprint a peg until the display pushes in firmly and still
  comes out with a suction cup. **Test the fit on the bench before the box goes into the wall:** if it is
  too tight you may not get the display out again.
- No printer: an instant-quote service such as [X3D Studios](https://x3dstudios.com/print) or
  [Print&Ship](https://www.printandship.us/) (US), or [Craftcloud](https://craftcloud3d.com/) (compares
  many shops), prints the box and pegs in PETG/ASA for roughly $20–30 plus shipping. Ask for FDM.

### How it fits

Measured from the STLs and the October 2026 Touch Display 2 10″ product brief
([PDF](https://pip-assets.raspberrypi.com/categories/1083-raspberry-pi-touch-display-2/documents/RP-010276-MM-3-10_%20Touch%20Display%202%20product%20brief.pdf)):

| Item | Size |
|---|---|
| Display glass (1.1 mm thick) | 248.1 × 166.9 mm (the July 2026 brief says 247.3 × 161.8: measure your unit) |
| Display rear metal plate | 231.2 × 143.4 mm, 7.05 mm behind the glass front |
| Wall cut-out (template) | 236.2 × 148.4 mm: the plate plus 2.5 mm per side. The glass overlaps the wall by only ~6 mm left and right, so cut accurately |
| Box | 180 × 140 × 50 mm body, 230 mm across the front tabs, 2 mm walls; inside 176 × 136 × 48 mm |
| Posts / display corner holes | 4 × Ø7 mm posts, ~40 mm tall, on 160 × 121.8 mm: the display's rear M2.5 corner-hole pattern |
| Pegs | Ø10 × 45 mm, 2 mm end wall with a 2.5 mm hole for an M2.5 screw into the display's corner hole |
| Cable entry | One Ø20 mm hole in a long side of the box, off-centre (a crimped RJ45 plug passes) |
| Fixing | 2 × Ø7 mm holes in each short side (screws into the side of a stud); 2 tabs per side at the front, 25 × 30 mm with 4 × 15 mm slots |

Depth, with ½″ drywall and the box front flush with the stud face: the glass rests on the wall, the
pegs engage the posts by about 33 mm (about 30 mm with ⅝″ drywall), and about 46 mm is left between the
underside of the Pi's board and the back of the box. A Pi 5 with the Active Cooler and the PoE HAT (G)
stacks about 26 mm, so there is roughly 20 mm to spare. The box front may sit anywhere from 6 mm to
about 40 mm behind the wall surface. Any 2×4 or 3⅝″ steel-stud wall is deep enough.

### Install

1. **Bench first.** Fit the Active Cooler to the Pi 5, then the PoE HAT (G) on its standoffs and
   extension header. Plug the display's power lead onto the header pins that come through the HAT: red to
   **pin 2 (5 V)**, black to **pin 6 (GND)** (connecting it wrongly can damage the display). Connect the
   22-way to 22-way FFC, screw the Pi to the display's four standoffs (M2.5, supplied), and screw a peg
   onto each of the four corner holes (M2.5; check the supplied screws are long enough for the 2 mm peg
   end wall). Do steps 1–3 of this runbook and the display settings below on the bench, on PoE.
2. **Choose the spot.** Next to a stud, at a comfortable touch height, clear of wiring, pipes and fire
   blocking, and not in a fire-rated wall. The box goes beside the stud; the cut-out overhangs the stud
   by about 28 mm, so one pair of front tabs lands on the bare stud face. Mount the box with its cable
   hole down (cable from below) or up (cable from the ceiling).
3. **Cut** around the template; check the cut against the display's plate before going further.
4. **Pull the Cat6** into the cavity and through the box's Ø20 mm hole; terminate it, leaving enough
   slack to plug into the Pi with the display held in front of the wall. Use a slim or right-angle plug:
   there is only about 45 mm between the end of the Pi and the side of the box.
5. **Fix the box**: front flush with the stud face, screws through the two side holes into the stud and
   through the tab slots into the stud face.
6. **Hang the display**: plug in the Ethernet, line the pegs up with the posts and push until the glass
   sits on the wall. To take it out, use a suction cup (a glass lifter).

### Power, heat and display settings

- **Power**: an **802.3at (PoE+) switch port**. The display is rated 5.1 W (about 1 A from the Pi's 5 V
  pins); the whole panel peaks around 12–15 W and the HAT delivers up to 25 W. A plain 802.3af port
  (about 13 W) will brown out. The Pi cannot negotiate a 5 A supply through the HAT, so tell it:
  `sudo rpi-eeprom-config --edit`, add `PSU_MAX_CURRENT=5000`, save and reboot. Without it the Pi assumes
  3 A, warns at boot and limits USB to 600 mA.
- **Isolation**: the PoE HAT (G) is non-isolated. Waveshare's PoE HAT (H) and (J) are isolated
  alternatives with the same output, but their fit in this box is **UNVERIFIED**.
- **Heat**: the box is closed apart from the cable and screw holes. Keep the Active Cooler fitted, use
  `--blank-after`, and do the in-wall soak test in [hardware acceptance](hardware-acceptance.md) (K13). If
  the Pi throttles, add vent slots to the back of the box (remixes are allowed by the licence).
- **Rotation**: the Touch Display 2 is portrait-native (1200 × 1920). Run the installer with
  `--rotate 90` (or `270`; pick the direction that suits where the Pi's Ethernet port ended up): it
  rotates the output and makes touch follow it ([Rotating the display](#rotating-the-display)). On a Pi 5
  check the output name first (`DSI-1` or `DSI-2`, `--output`). Do not also rotate in Control Centre.
  Check it with hardware acceptance K15.
- **Scale**: at 1920 × 1200, add `--force-device-scale-factor=1.5` to `CHROMIUM_FLAGS` in
  `/etc/panel-kiosk.conf` to get the layout's 1280 × 800 design target.

### Supported browsers

| Kiosk browser | Status |
|---|---|
| Chromium 123+ (the Pi kiosk ships 155) | Full support. This is the target. |
| iPad Safari, **iPadOS 16.2+** | Full support. Check the version in Settings › General › About. |
| iPad Safari, iPadOS 15.4 – 16.1 | Works. Colours come from the `light-dark()` fallback; a few tints built with `color-mix()` (soft accent backgrounds, focus glow, status tints) are missing. Update to 16.2+ where the device allows it (iPad Air 2 and mini 4 stop at iPadOS 15). |
| iPad Safari below 15.4 (e.g. iPadOS 12) | **Not supported.** The panel scripts don't run. `/pair` shows a plain code field after a few seconds so the device can still pair, but the panel page won't work. |

Every iOS browser uses the system WebKit, so installing Chrome on an iPad changes nothing. On an iPad,
use Guided Access (Settings › Accessibility) to lock it to Safari, and add the panel to the Home Screen.

## Ready-made image (Raspberry Pi 5 + Touch Display 2)

[`deploy/kiosk/image/build-image.sh`](../../deploy/kiosk/image/build-image.sh) builds a card image that
does steps 1 and 2 below and most of step 4 for you: Raspberry Pi OS **Lite** (Trixie) with labwc and
Chromium, no desktop, no display manager and no login prompt on the screen. Build it on a Linux PC:

```bash
sudo deploy/kiosk/image/build-image.sh --ssh-key ~/.ssh/id_ed25519.pub --server http://192.168.50.2:8000 \
    --hostname wall-panel-1 --timezone America/Chicago --out wall-panel.img.xz
```

Flash `wall-panel.img.xz` with Raspberry Pi Imager ("Use custom", **no** OS customisation: the image
ignores it) or `dd`. The first boot fills the card and needs no internet.

**Settings** are in `panel.txt` on the card's `bootfs` partition, which any PC can open: server address,
host name, time zone, rotation, scale, blanking, NTP server and panel slug. They are applied at **every** boot
by `panel-setup`, so change them there and not with `install-kiosk.sh`, whose changes the next boot undoes.
Over SSH: `sudo nano /boot/firmware/panel.txt && sudo panel-setup && sudo systemctl restart panel-session`.
A file `authorized_keys` next to it replaces the admin user's SSH keys at the next boot.

Differences from the manual steps:

| Item | In the image |
|---|---|
| Session | `panel-session.service` runs labwc on tty1 as `kiosk` (no sudo, no login shell). labwc reads only the kiosk user's `autostart` and the root-owned `/etc/panel-kiosk-rc.xml`, so there is no taskbar and none of labwc's key bindings or menus, and touch is mapped to the rotated display |
| Display output | `panel-setup` finds `DSI-1` or `DSI-2` itself and passes it to `--rotate`; default `ROTATE=90`, `SCALE=1.5` for the 10.1" display |
| Before the panel opens | A status screen names the problem (no network, server not answering, mistake in `panel.txt`) and shows the panel's host name and IP address |
| Power | `usb_max_current_enable=1` in `config.txt`, as Waveshare recommends for the PoE HAT (G). `PSU_MAX_CURRENT` lives in the Pi's EEPROM, not on the card: set it once per Pi as [below](#power-heat-and-display-settings) to silence the 5 A warning |
| SSH | Keys only, for the admin user only (`--admin`, default `admin`, sudo without a password) |

Then continue with [step 3](#3-pair-the-kiosk). **UNVERIFIED** on real hardware: display detection, rotation and
touch on the Touch Display 2, blanking and PoE power; run hardware acceptance K1–K15.

## 1. Prepare the OS and the kiosk user

In Raspberry Pi Imager set the hostname (e.g. `panel-main-1`), an **admin user** for SSH (e.g. `admin`),
SSH with **public-key authentication only**, and the locale/time zone. Raspberry Pi OS gives that first
user `sudo` without a password (`/etc/sudoers.d/010_pi-nopasswd`). It must never be the account that runs
Chromium: anyone who escapes the browser would be root on the box.

After first boot, over SSH as the admin user:

```bash
sudo apt update && sudo apt full-upgrade -y

# A dedicated desktop user for Chromium: no password, no sudo, no adm.
sudo adduser --disabled-password --gecos "" kiosk
id kiosk                        # groups: kiosk only (plus users/video/render/input/audio if your OS adds them)

# Desktop autologin as that user. raspi-config sets autologin for the user that ran it (SUDO_USER);
# this form of the command is UNVERIFIED on Trixie: check after the reboot below.
sudo env SUDO_USER=kiosk raspi-config nonint do_boot_behaviour B4

# Optional but recommended: make sudo ask for the admin user's password.
sudo passwd admin               # set one first if you do not know it
sudo -k; sudo true              # must prompt for it
sudo rm /etc/sudoers.d/010_pi-nopasswd
```

After the next reboot, `loginctl list-sessions` must show the graphical session for `kiosk`, not the
admin user.

## 2. Install the launcher

Copy `deploy/kiosk/` from this repository to the Pi (e.g. `scp -r deploy/kiosk admin@panel-main-1:`), then:

```bash
sudo ./kiosk/install-kiosk.sh --server http://192.168.50.2:8000 --user kiosk --ntp 192.168.50.2 --blank-after 1800
```

| Option | Meaning |
|---|---|
| `--server URL` | The control server: scheme, host and port only. Use an IP literal or a name listed in the server's `allowed_hosts`. Required on the first run, kept on later runs. |
| `--user NAME` | The dedicated desktop user from step 1 (default: whoever ran `sudo`, which is the admin: pass `--user`). |
| `--ntp HOST` | Point chrony at the server (an isolated LAN has no NTP; a Pi has no RTC). |
| `--blank-after SECS` | Turn the backlight off after SECS idle with `swayidle` + `wlopm`. Keep it far above the panel's own dimming (`panel.dim_after_s`, 2 min). Kept on later runs; `--blank-after 0` turns it off. |
| `--rotate DEG` | Rotate the display by `0`, `90`, `180` or `270` degrees with `wlr-randr`, and make touch follow (see [Rotating the display](#rotating-the-display)). Kept on later runs; `--rotate 0` removes it. |
| `--output NAME` | The output `--rotate` turns. Default `DSI-1`. Kept with the rotation on later runs. |
| `--panel SLUG` | Only for a panel in `open` auth mode on a server with several panels. Kept on later runs; `--panel ''` removes it. |
| `--allow-admin-user` | Accept a kiosk user that can become root. The installer refuses one otherwise (member of `sudo`/`wheel`/`admin`, or any sudoers rule). Not recommended. |

The script is idempotent. It installs `chromium` and `curl`, puts the launcher at
`/usr/local/bin/panel-kiosk`, writes `/etc/panel-kiosk.conf` (from
[`kiosk.conf.example`](../../deploy/kiosk/kiosk.conf.example); later runs only change `SERVER` and `PANEL`
and keep your other lines), writes the managed Chromium policy (§4), adds a managed block to
`~/.config/labwc/autostart` (from [`labwc-autostart`](../../deploy/kiosk/labwc-autostart)) and creates the
persistent Chromium profile `~/.local/share/panel-kiosk` (or `PROFILE_DIR`). With `--rotate` it also
installs `wlr-randr` and writes a udev rule for the touchscreen ([Rotating the display](#rotating-the-display)). Everything in the kiosk
user's home directory is done **as that user**, so a link planted there cannot redirect a root write.

What the launcher does on every boot ([`panel-kiosk.sh`](../../deploy/kiosk/panel-kiosk.sh)):

1. reads `SERVER` from `/etc/panel-kiosk.conf` (parsed, never executed; a trailing `  # comment` after a
   value is ignored);
2. waits until `$SERVER/healthz` answers, so Chromium never shows a network-error page;
3. opens **`$SERVER/kiosk`**, which sends a paired device to its panel and an unpaired one to `/pair`;
4. relaunches Chromium whenever it exits, waiting for the server again first.

Chromium flags (architecture §14.3): `--kiosk --noerrdialogs --disable-infobars --no-first-run
--start-maximized --hide-crash-restore-bubble --disable-pinch
--disable-features=OverscrollHistoryNavigation --password-store=basic
--check-for-update-interval=31536000 --user-data-dir=<profile>`. Never `--incognito`: the pairing
cookie must survive reboots. `--disable-session-crashed-bubble` no longer exists in Chromium.
Extra flags (for example `--force-device-scale-factor=1.25`) go in `CHROMIUM_FLAGS` in the config file.
Several flags and the "Restore pages?" fallback are **UNVERIFIED** on the Pi's Chromium build: check
them during [hardware acceptance](hardware-acceptance.md).

**UNVERIFIED:** a user-level `~/.config/labwc/autostart` is expected to *replace* the system autostart, so
the taskbar and file manager do not start for the kiosk user. If the Pi OS session merges the two
instead, both run. Check after the first reboot: no taskbar is visible, and `ps -o args -C labwc` shows
how labwc was started (a `--merge-config`/`-m` flag means user and system files are merged).

### Rotating the display

Touch Display 2 panels report a portrait mode, so a panel mounted landscape needs rotating:

```bash
sudo ./kiosk/install-kiosk.sh --user kiosk --rotate 90            # or 270 if the picture is upside down
sudo reboot
```

| Panel | Native mode | `--rotate` | Landscape mode | `CHROMIUM_FLAGS` | Page lays out at |
|---|---|---|---|---|---|
| Touch Display 2, 5" | 720×1280 | `90` or `270` | 1280×720 | (none) | 1280×720 CSS px |
| Touch Display 2, 7" | 720×1280 | `90` or `270` | 1280×720 | (none) | 1280×720 CSS px |
| Touch Display 2, 10.1" | 1200×1920 | `90` or `270` | 1920×1200 | `--force-device-scale-factor=1.5` | 1280×800 CSS px |

For the **10.1" panel**, also set the scale in `/etc/panel-kiosk.conf` (the installer keeps this line on
later runs), then reboot:

```ini
CHROMIUM_FLAGS=--force-device-scale-factor=1.5
```

Without it the page lays out at 1920×1200 CSS px and every control is about two-thirds of its design size.

What `--rotate` does:

- installs `wlr-randr` and enables `wlr-randr --output DSI-1 --transform 90` in the managed autostart
  block. It runs every time the kiosk user's labwc session starts, before the launcher opens Chromium,
  so the rotation persists across reboots without touching `config.txt` or `cmdline.txt`;
- writes `/etc/udev/rules.d/90-panel-kiosk-touch.rules`, which tags every touchscreen with
  `WL_OUTPUT=DSI-1`. labwc maps a touchscreen with that tag to that output, and wlroots then applies the
  output's transform to touch coordinates. Without the mapping, touch keeps the panel's portrait axes and
  lands in the wrong place. udev applies the rule when the device appears: **reboot** after changing
  `--rotate` or `--output`.

`--rotate 0` removes both. Which of `90`/`270` is upright depends on which way round the panel is mounted;
try `90` first.

**Output name.** `DSI-1` is the default. On a Pi 5 the panel may appear as `DSI-2`, depending on the
connector; an HDMI touch monitor is `HDMI-A-1`. List the outputs from an SSH session while the kiosk is
logged in (the socket may be `wayland-1`: `ls /run/user/$(id -u kiosk)/`):

```bash
sudo -u kiosk XDG_RUNTIME_DIR=/run/user/$(id -u kiosk) WAYLAND_DISPLAY=wayland-0 wlr-randr
```

then re-run the installer with `--output <name>`. Use only one way to rotate: no `rotate=` in
`cmdline.txt`'s `video=` option, no `rotation=` parameter on the display overlay in `config.txt`, and do not
save a layout with Pi OS's Screen Configuration tool as the kiosk user. The installer warns if the
kiosk user's autostart runs `wlr-randr` or `kanshi` outside the managed block.

**UNVERIFIED** (check during [hardware acceptance](hardware-acceptance.md), K15):

- The transform set from the autostart holds for the whole session. Pi OS keeps the Screen Configuration
  layout in kanshi, started from the system autostart; with a user autostart that replaces the system one
  (above), kanshi does not run for the kiosk user. If the session merges the two and the kiosk user has a
  `~/.config/kanshi/config`, kanshi may apply its own transform after ours.
- **Known not to work with labwc 0.20.2** (Raspberry Pi OS Trixie, December 2026; found in an emulator):
  the udev tag alone does not rotate touch, and taps land in the wrong place. Use the `rc.xml` `<touch>`
  mapping described at the end of this item. The [ready-made image](#ready-made-image-raspberry-pi-5--touch-display-2)
  already does.
- Touch follows the rotation through the udev `WL_OUTPUT` tag. This needs the Pi OS labwc to honour the
  tag (wlroots reads it through libinput) and the panel's touch controller to be tagged as a touchscreen:
  `udevadm info /dev/input/eventN` (find N with `sudo libinput list-devices`, package `libinput-tools`)
  must show `ID_INPUT_TOUCHSCREEN=1` and `WL_OUTPUT=DSI-1`. If the tags are there and touch is still off,
  map the touchscreen in labwc itself: in `~/.config/labwc/rc.xml` (see the caveats in
  [Kiosk account and keyboard](#kiosk-account-and-keyboard)), add
  `<touch deviceName="<name from libinput list-devices>" mapToOutput="DSI-1" />` inside `<labwc_config>`.
- `wlr-randr` keeps working if the output is turned off and on by `--blank-after` (`wlopm`), so the picture
  comes back rotated.

## 3. Pair the kiosk

Reboot. The panel shows the pairing keypad.

1. On an admin laptop: Admin → Panels → *(the panel)* → **Pair a kiosk**. A 6-digit code appears,
   valid for 10 minutes and usable once. (On the server: `automation-server panel pair-code <slug>`.)
2. Type the code on the panel's keypad, or on a USB keyboard plugged into the Pi (digits, Backspace,
   Enter; nothing needs focus). It switches to the panel page and stays paired: the credential is the
   `as_panel` cookie in the Chromium profile (HttpOnly, SameSite=Strict, 400 days, renewed on every
   page load).
3. Ten wrong attempts from anywhere burn every outstanding code; issue a new one.

Never put a code or token in the URL or in `/etc/panel-kiosk.conf`. To retire or replace a kiosk, revoke
its token in Admin → Panels: its sockets close at once and it returns to `/pair`.

### Alternatives to pairing

- **allowlist**: the panel lists the kiosk's IP/CIDR (DHCP reservation). Use it when the kiosk's
  filesystem is read-only. Weaker: anyone who can take that IP gets the panel.
- **open**: no credential for the main page (the advanced page still needs the PIN). Demos and bench
  tests only; the dashboard shows a warning.

## 4. Hardening

### Network isolation

The X32 has **no authentication** and QLC+ accepts OSC from anyone who can reach it. If a kiosk shares
their VLAN, a laptop plugged into the kiosk's wall jack (or a shell on the kiosk) can mute the mains or
push levels past every panel cap, bypassing the PIN and the audit log. So:

| Network | Members | May reach |
|---|---|---|
| **Kiosk VLAN** (e.g. 192.168.51.0/24) | wall kiosks | the server only: TCP 8000 (panel) and UDP 123 (NTP), plus DHCP (and DNS if `SERVER` is a name); nothing else, not even each other if the switch can isolate ports |
| **Device VLAN** (e.g. 192.168.50.0/24) | the X32, the QLC+ PC, the server | reached only by the server and the engineers' workstations |
| **Admin network** | admin laptops, engineers' workstations | the server (TCP 8000, SSH) and, for engineers, the devices |

Put the ACLs on the switch or router between the VLANs (or give the server one interface per VLAN and
no routing between them). On the kiosk wall ports, add port security (802.1X, or at least MAC binding
to the kiosk) and keep the cable inside the enclosure. [hardware-acceptance.md](hardware-acceptance.md)
checks from a kiosk port that the console and QLC+ are unreachable.

### Browser lockdown (managed policy)

`--kiosk` hides the browser UI, but keyboard shortcuts and a touch long-press still reach DevTools,
other sites, downloads and print dialogs. From DevTools a visitor could read the panel's HttpOnly
cookie and use the panel from a phone for 400 days. `install-kiosk.sh` therefore writes a **managed
Chromium policy** to `/etc/chromium/policies/managed/panel-kiosk.json` (root-owned, 0644; also under
`/etc/chromium-browser/` when that browser name is present, since which directory the Pi's build reads
is **UNVERIFIED**):

- `DeveloperToolsAvailability: 2` (no DevTools, no view-source);
- `URLBlocklist: ["*"]` with `URLAllowlist` = the `SERVER` origin, its `ws://` form and `about:blank`;
- `DownloadRestrictions: 3`, `PrintingEnabled: false`, `AllowFileSelectionDialogs: false`;
- no incognito, guest or extra profiles, no sign-in, sync, password manager, autofill, translate or
  spellcheck; notifications, geolocation, camera, microphone and screen capture denied.

Re-run the installer after changing the server address, or the kiosk shows "blocked" for the new one.
Pair the kiosk with the policy in place; it does not get in the way of `/pair` or the panel.

### Kiosk account and keyboard

- The kiosk user has no sudo (step 1); the installer refuses one that has.
- **Enclosure** that covers the USB ports and the power button; a fixed, short power cable. The
  [in-wall flush mount](#recommended-build-10-in-wall-flush-mount) puts all of it inside the wall.
- **SSH**: keys only (`PasswordAuthentication no` in `/etc/ssh/sshd_config`), from admin subnets only.
- **No keyboard shortcuts** for the kiosk user. Without a user `~/.config/labwc/rc.xml` labwc loads its
  default key bindings (terminal, window switching, close window). A user `rc.xml` whose `<keyboard>`
  section contains only a harmless binding is expected to stop that, for example:

  ```xml
  <?xml version="1.0"?>
  <labwc_config>
    <keyboard>
      <!-- no <default/>: only this binding exists; it does nothing useful -->
      <keybind key="XF86Sleep"><action name="None"/></keybind>
    </keyboard>
  </labwc_config>
  ```

  **UNVERIFIED**, like the autostart above: this relies on a user `rc.xml` replacing the system one (it
  then also replaces any touch-screen mapping Pi OS put there; copy those sections across). If the
  session merges configs, the system bindings survive. Test it with a keyboard under the session Pi OS
  really starts (hardware acceptance K9): Ctrl+Alt+T, Alt+F4, Alt+Tab and Super must do nothing.
- The launcher relaunches Chromium if someone manages to close it.

What a compromise of one kiosk still exposes, with all of the above in place: that panel's pairing
cookie (revoke the token in Admin → Panels) and whatever the kiosk VLAN can reach, which is only the
server's panel port and NTP. Without the network isolation it is everything on the AV network.

## 5. Overlay File System caveat

The Raspberry Pi kiosk tutorial suggests the **Overlay File System** (raspi-config → Performance) to
protect the SD card. With it on, every write is lost at reboot, **including the Chromium profile and so
the pairing**: the panel comes back to `/pair` after every power cut. Choose one:

- leave Overlay FS **off** (recommended; use a good SD card or an SSD), or
- set `PROFILE_DIR` in `/etc/panel-kiosk.conf` to a writable partition, or
- use **allowlist** mode for that panel.

`install-kiosk.sh` warns when the root filesystem is an overlay.

## 6. Check

- After a reboot the panel appears without any touch, in the panel's theme (dark by default), in the
  `kiosk` user's session.
- Unplug the server's network for a minute: the panel shows the offline banner, then recovers.
- Long-press on the panel and press F12 / Ctrl+Shift+I on a plugged-in keyboard: no DevTools, no menu.
- `journalctl --user -t panel-kiosk` or `journalctl -t panel-kiosk` on the kiosk shows launcher messages.
- The header clock matches the server (chrony: `chronyc sources`).
- With `--rotate`: the panel is upright after a reboot and a tap lands under the finger, in all four
  corners (hardware acceptance K15).

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Black screen after boot | The launcher is waiting for `/healthz` or refused its config: check the server, the cable and `SERVER` in `/etc/panel-kiosk.conf` (`journalctl -t panel-kiosk`). |
| "This site is blocked" / `ERR_BLOCKED_BY_ADMINISTRATOR` | The server address changed: run `install-kiosk.sh --server <new URL>` again (it rewrites the policy). |
| "Invalid host header" / HTTP 400 | The name or IP in `SERVER` is not in the server's `allowed_hosts`. |
| Back at `/pair` after every reboot | Overlay FS is on, or the profile directory is not writable (§5). |
| Back at `/pair` once | The token was revoked, or the kiosk was off for more than 400 days. Pair again. |
| "Restore pages?" bubble | Should not appear with `--kiosk`; if it does, report the Chromium version (**UNVERIFIED** item). |
| Pinch zoom or swipe-back works | Check the flags in `ps -ef | grep chromium`. |
| Screen blanks at 10 minutes regardless of `--blank-after` | raspi-config's Screen Blanking added its own `swayidle` line outside the managed block (the installer warns): turn Screen Blanking off in raspi-config. |
| Screen never blanks / never wakes | `--blank-after` needs `swayidle` and `wlopm`; whether the waking touch reaches the page is **UNVERIFIED** (the panel's own dim overlay swallows the first tap anyway). |
| Panel shows in portrait | No `--rotate`, or the wrong output: check the `wlr-randr` line in `~/.config/labwc/autostart` and the output names `wlr-randr` lists (§2, [Rotating the display](#rotating-the-display)). |
| Picture upside down | Use the other rotation: `--rotate 270` instead of `90` (or the reverse), then reboot. |
| Picture rotated, but taps land in the wrong place | Not rebooted since `--rotate`, or the touch mapping did not take: check the udev tags and fall back to the `rc.xml` `<touch>` mapping (**UNVERIFIED** item in [Rotating the display](#rotating-the-display)). |
| Controls too small on the 10.1" panel | `CHROMIUM_FLAGS=--force-device-scale-factor=1.5` missing from `/etc/panel-kiosk.conf`. |
| Installer refuses the user | It can become root (step 1). Use the dedicated `kiosk` user. |
