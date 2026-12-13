# Set up a wall-panel kiosk

A kiosk is a Raspberry Pi (or similar SBC) with a touch display that boots straight into Chromium,
full-screen, showing one panel. Background: architecture §9.6 (pairing) and §14.3 (kiosk).

The kiosk hangs in a public room. Treat it as untrusted: a visitor may plug a keyboard into it, unplug
its network cable, or find a way out of the browser. This runbook keeps the damage to one panel's
controls, within the panel's caps.

## Hardware, OS and network

- Raspberry Pi 4/5 with a touch display, landscape, **at least 1024×600**; 1280×720/800 is the layout's
  design target. Portrait works.
- Raspberry Pi OS **with desktop**, 64-bit (Bookworm or Trixie; both run Wayland with the **labwc**
  compositor).
- Wired Ethernet on the **kiosk VLAN** with a DHCP reservation, never on the VLAN of the console and the
  lighting PC (see [Network isolation](#network-isolation)). Wi-Fi works but drops more often (the panel
  shows "Reconnecting" and recovers by itself).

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
| `--panel SLUG` | Only for a panel in `open` auth mode on a server with several panels. Kept on later runs; `--panel ''` removes it. |
| `--allow-admin-user` | Accept a kiosk user that can become root. The installer refuses one otherwise (member of `sudo`/`wheel`/`admin`, or any sudoers rule). Not recommended. |

The script is idempotent. It installs `chromium` and `curl`, puts the launcher at
`/usr/local/bin/panel-kiosk`, writes `/etc/panel-kiosk.conf` (from
[`kiosk.conf.example`](../../deploy/kiosk/kiosk.conf.example); later runs only change `SERVER` and `PANEL`
and keep your other lines), writes the managed Chromium policy (§4), adds a managed block to
`~/.config/labwc/autostart` (from [`labwc-autostart`](../../deploy/kiosk/labwc-autostart)) and creates the
persistent Chromium profile `~/.local/share/panel-kiosk` (or `PROFILE_DIR`). Everything in the kiosk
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
- **Enclosure** that covers the USB ports and the power button; a fixed, short power cable.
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
| Installer refuses the user | It can become root (step 1). Use the dedicated `kiosk` user. |
