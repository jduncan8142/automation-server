# Install the server

How to put automation-server on a Linux box (Ubuntu 24.04 LTS, Debian 12/13 or Raspberry Pi OS
Bookworm/Trixie, **64-bit**: arm64 or x86_64) as a systemd service. About 15 minutes with a temporary internet uplink. Background: architecture §14.1.

## What you need

| Item | Notes |
|---|---|
| Host | A small always-on box on the device VLAN: a Raspberry Pi 5 (4 GB+) or a fanless x86 mini-PC, with a **64-bit** OS (32-bit Pi OS has no wheels for `argon2-cffi-bindings` and needs a compiler). Not the lighting PC: a lighting-PC reboot must not take the panels down. |
| Network | A DHCP reservation (or static IP) for the server; optionally a name such as `control.local` (avahi). Kiosks and admin laptops must reach TCP 8000. The server must reach the X32 (UDP 10023) and QLC+ (UDP 7700, TCP 9999). Keep kiosks off the device VLAN: [Network layout](#network-layout). |
| Internet, once | `uv sync` downloads Python packages from **PyPI** and, on Bookworm and Ubuntu 24.04 (whose Pythons are 3.11 and 3.12), a Python 3.13 build from **GitHub** (python-build-standalone release assets, kept under `/opt/automation-server/python`); an uplink that only allows PyPI is not enough there. Trixie uses its own `python3.13`. Install and update over a temporary uplink; see [Offline installs](#offline-installs) otherwise. |
| Code | Nothing on the box with the [one-line install](#one-line-install); otherwise a checkout of this repository (`git clone https://github.com/jduncan8142/automation-server.git`), or its git URL. The repository is public, so neither needs credentials; a **private fork** needs a read-only **token** (one-line install) or **deploy key** (`--git`). |
| Instance pack | `examples/demo` (simulated devices), `examples/sample-site` (a worked example to copy), or a site's own pack with `config.toml`, `seed.toml`, `brand/`. Real sites keep their packs in their own private repositories: clone it next to the checkout and pass its path (`--pack /path/to/pack`). See [white-label.md](white-label.md). |

## One-line install

On a fresh VM (Ubuntu 24.04 LTS; Debian and Raspberry Pi OS work the same way), one command downloads
the code from GitHub and runs `deploy/install.sh` from it. Nothing needs to be cloned or installed first.
The repository is **public**, so no credentials are needed:

```bash
curl -fsSL https://raw.githubusercontent.com/jduncan8142/automation-server/main/deploy/bootstrap.sh | sudo bash
```

Options after `bash -s --` go to `deploy/install.sh` (a site's pack, `--no-start`, …):

```bash
curl -fsSL https://raw.githubusercontent.com/jduncan8142/automation-server/main/deploy/bootstrap.sh | sudo bash -s -- --pack /path/to/site-pack
```

A site's own pack usually lives in its own private repository: clone it first (with whatever access
that repository needs) and pass its directory, e.g. `--pack site-pack` from the directory that holds it.

A **private fork** needs a token for both downloads and its name in `--repo`: create a fine-grained
personal access token with access to **only that repository** and the permission **Contents:
Read-only**, with a short expiry (it is needed only while the command runs). Then, in bash (the prompt
does not echo, so the token stays out of your shell history and off every command line):

```bash
read -rsp 'GitHub token: ' GITHUB_TOKEN && echo && export GITHUB_TOKEN && curl -fsSL -H @<(printf 'Authorization: Bearer %s\n' "$GITHUB_TOKEN") -H 'Accept: application/vnd.github.raw+json' 'https://api.github.com/repos/<owner>/<name>/contents/deploy/bootstrap.sh?ref=main' | sudo --preserve-env=GITHUB_TOKEN bash -s -- --repo <owner>/<name> --pack /path/to/site-pack; unset GITHUB_TOKEN
```

- The token reaches the outer `curl` through `-H @<(printf ...)`: `printf` is a bash builtin and curl reads
  the header from a pipe, so the token is not in any process's arguments (`ps`). `curl -H "Authorization:
  Bearer $GITHUB_TOKEN"` would show it to every user of the box while the download runs.
- `sudo --preserve-env=GITHUB_TOKEN` passes just that variable through sudo's environment reset (sudo
  1.8.21 or later; a sudoers rule for `ALL` commands, as on Ubuntu, allows it). `sudo GITHUB_TOKEN=...`
  would put it on sudo's command line instead. Working as root, leave `sudo --preserve-env=GITHUB_TOKEN`
  out.
- `deploy/bootstrap.sh` sends the token only to `api.github.com`, through a mode-0600 header file in its
  temporary directory, takes it out of the environment before `install.sh` runs, and never prints or
  stores it. curl does not forward it on the redirect to `codeload.github.com`, whose link carries its own
  short-lived access. `GH_TOKEN` works as well as `GITHUB_TOKEN`.
- Revoke the token when you are done; create a new one for the next update.

What `bootstrap.sh` does: it must run as root (`sudo bash`; it refuses otherwise), installs `curl`,
`ca-certificates` and `tar` with apt if one is missing, downloads the repository tarball for the ref into
a `mktemp -d` directory, checks that it holds `pyproject.toml`, `uv.lock` and `deploy/install.sh`, runs
`bash deploy/install.sh` with every remaining option, and removes the temporary directory however the run
ends. `install.sh` copies the code to `/opt/automation-server`, so nothing of the download is kept; an
HTTP 404 means a wrong `--repo`/`--ref`, or a private fork without (or with the wrong) token.

| Option | Meaning |
|---|---|
| `--ref <branch\|tag\|commit>` | what to install (default `main`; or `AS_REF=...`). `install.sh --ref` belongs to `--git` installs and cannot be given through the bootstrap |
| `--repo <owner>/<name>` | the GitHub repository (default `jduncan8142/automation-server`; or `AS_REPO=...`). A white-label fork passes its own, or changes the default in its copy of `deploy/bootstrap.sh` |
| anything else | passed to `deploy/install.sh` unchanged, e.g. `--pack /path/to/site-pack`, `--no-start`, `--prefix` |

A relative `--pack` is looked up in the directory you run the command from first, then in the downloaded
code, so a pack that is not in the repository can be used from the current directory.

**Updates**: run the same command again (with `--ref <tag>` to pin a release). `install.sh` is
idempotent and remembers `--prefix`, `--data-dir` and `--user`; the data directory is kept. Run it inside
`tmux` over SSH, as for any update ([operations.md](operations.md)).

## Install

To install from a checkout (or `--git`) instead:

```bash
sudo apt install git
git clone https://github.com/jduncan8142/automation-server.git ~/automation-server   # or copy a checkout over
cd ~/automation-server
sudo deploy/install.sh --pack /path/to/site-pack   # --pack examples/demo for a trial with simulated devices
```

A relative `--pack` is looked up in the current directory first, then in the checkout, so a new
`examples/<site>` can create the data directory before it is committed. Only **tracked** files reach
`/opt/automation-server` (step 3), so an uncommitted pack is not there afterwards: commit it and run the
installer again if you want `/opt/automation-server/examples/<site>/` on the box. `deploy/install.sh` is
idempotent: run it again at any time. Step by step it:

1. installs missing apt packages (`curl`, `ca-certificates`; `python3-venv` only if it has to bootstrap uv);
2. creates the system user `automation` (no login shell, no home under `/home`);
3. copies the tracked files of the checkout to `/opt/automation-server` (root-owned, read-only to the
   service); a copy without `.git` contributes only `src/`, `deploy/`, `docs/`, `examples/`, `scripts/`
   and the project files, never `secrets/`, `backups/` or `*.db`, and a checkout that would copy a
   `secrets/` directory is refused. With `--git <url> [--ref <tag>]` it clones or updates that
   directory from git instead;
4. stops the service if it is running (so the old process never runs on new packages or a migrated
   database; panels show "Reconnecting" until step 6), then builds `/opt/automation-server/.venv` with
   `UV_PYTHON_INSTALL_DIR=/opt/automation-server/python uv sync --locked --no-dev --no-editable`.
   The interpreter lives under `/opt`, because the unit runs with `ProtectHome=yes` and a venv whose
   `bin/python` points into `/root` or `/home` would not start. uv comes from `PATH`, or a pinned copy is
   bootstrapped into `/opt/automation-server/.tools` from PyPI;
5. creates the data directory `/var/lib/automation-server` (mode 0700, owned by `automation`) from the
   pack **once**: `automation-server init --from <pack>` copies `config.toml`, `seed.toml` and `brand/`,
   writes `secrets/` and imports the seed. An existing data directory is never overwritten; later runs
   only ensure secrets and DB migrations. Then it runs `automation-server check`;
6. installs `/etc/systemd/system/automation-server.service`, enables it, (re)starts it and waits up to
   60 s for `GET /healthz` on the address it listens on. No answer fails the run (non-zero exit, with
   `systemctl status` and the last connection error); an HTTP 400 means that address is missing from
   `allowed_hosts` (a warning: the service runs). If anything fails or the run is interrupted after the
   stop (an error, Ctrl-C, a dropped SSH session), the installer starts the service again and says so;
7. installs `/usr/local/bin/automation-server`, a wrapper that runs the CLI **as the service user on the
   service's data directory**, so files it creates stay readable by the service.

It never asks for, stores or prints a password, PIN or token.

Options: `--prefix`, `--data-dir`, `--user` (non-default paths; a drop-in sets `AUTOMATION_DATA_DIR`),
`--uv PATH`, `--no-start` (a service that was running before an update is started again anyway),
`--no-apt`. `sudo deploy/install.sh --help` lists them.

- `--prefix` and `--data-dir` name **dedicated** directories, not parents: the code goes *into*
  `--prefix` (default `/opt/automation-server`). The installer refuses system directories (`/opt`,
  `/usr/local`, `/var/lib`, …), anything under `/home` or `/root` (the unit runs with `ProtectHome=yes`,
  so the service cannot see them; this also rules out installing into your own checkout), paths with
  `.`/`..`, and any existing directory that is not empty and not already an automation-server code
  directory (`pyproject.toml` named `automation-server`) or data directory (`config.toml`).
- `--prefix`, `--data-dir` and `--user` are **remembered** (in `/usr/local/bin/automation-server`), so
  `sudo deploy/install.sh` updates the same installation. A run with different values is refused; to
  move an installation, uninstall it first (the data directory can be kept and passed again).

With `--git`, the public repository needs no credentials
(`sudo deploy/install.sh --git https://github.com/jduncan8142/automation-server.git --ref <tag>`). A
private fork needs an SSH URL and a read-only **deploy key**; git runs as root, for example
`sudo GIT_SSH_COMMAND='ssh -i /root/.ssh/automation_deploy_key' deploy/install.sh --git git@github.com:<org>/<repo>.git --ref <tag>`.
HTTPS URLs with `user:token@` are refused: the token would be printed and kept in
`/opt/automation-server/.git/config`.

## First configuration

Commands below use `sudo`; working as root on a Debian without sudo, drop `sudo` and write
`runuser -u automation --` for `sudo -u automation`.

1. **Bind address and host names.** Edit `/var/lib/automation-server/config.toml`:

   ```toml
   [server]
   host = "0.0.0.0"                     # listen on every interface (the demo pack says 127.0.0.1)
   port = 8000
   allowed_hosts = ["localhost", "127.0.0.1", "192.168.50.2", "control.local"]   # every name/IP in use
   ```

   `allowed_hosts` is the DNS-rebinding defence: a request whose `Host` is not listed gets HTTP 400.
   Keep `127.0.0.1` in it: the installer's health probe uses it when `host` is `0.0.0.0` (with a
   specific `host`, it probes that address), and so do local checks.
2. **Admin networks (recommended on plain HTTP).** `security.admin_cidrs = ["192.168.10.0/24"]` refuses
   `/login`, `/setup`, `/admin`, `/api` and `/ws/admin` (403) from other networks, so admin passwords do
   not cross a shared Wi-Fi in clear text. Kiosk pages are not affected. Keep `127.0.0.1/32` in the list
   if you reach the admin console through an SSH tunnel. `automation-server check` (and so the
   installer) warns while the list is empty on plain HTTP with a non-loopback `host`.
   **Pairing networks (recommended).** `security.pair_cidrs = ["192.168.30.0/24"]` accepts pairing
   codes only from the kiosks' network, so nobody elsewhere can cancel the codes you issue by typing
   wrong ones at `/pair`.
3. Restart: `sudo systemctl restart automation-server`.
4. **First admin** (prompts twice; at least 15 characters; no composition rules, but common,
   repetitive or keyboard-sequence passwords and ones built from the user or product name are refused):

   ```bash
   automation-server user create alice --role admin
   ```

   The wrapper runs as root (through `runuser`) or through `sudo`, so it also works on a Debian
   installed without sudo. The alternative first-run path is the token-protected `/setup` page: the token is in
   `/var/lib/automation-server/secrets/setup_token` and the URL is in the journal. It disappears as soon
   as a user exists.
5. **Advanced-page PIN:** `automation-server pin set` (6 digits by default).
6. Sign in at `http://<server>:8000/admin`. Check Devices (health) and the dashboard's integrity card.
7. **Device secrets**, such as the QLC+ web password referenced as `file:qlc_web_password` in a seed:

   ```bash
   sudo -u automation sh -c 'umask 077; cat > /var/lib/automation-server/secrets/qlc_web_password'
   # type the password, press Enter, then Ctrl-D
   sudo systemctl restart automation-server
   ```

8. **Time.** Install chrony from [`deploy/chrony/chrony.conf.example`](../../deploy/chrony/chrony.conf.example)
   so the server and kiosks agree on the time without internet.
9. Pair the kiosks: [kiosk-setup.md](kiosk-setup.md).

## Network layout

The X32 has no authentication and QLC+ takes OSC from anyone who can reach it, so the network is the
control that keeps a wall kiosk from talking to them directly (details in
[kiosk-setup.md](kiosk-setup.md#network-isolation)):

| Network | Members | May reach |
|---|---|---|
| Device VLAN (e.g. 192.168.50.0/24) | the server, the X32, the QLC+ PC | reached only from the server and the engineers' workstations |
| Kiosk VLAN (e.g. 192.168.51.0/24) | wall kiosks | the server's TCP 8000 and UDP 123 only |
| Admin network (e.g. 192.168.10.0/24) | admin laptops, engineers | the server's TCP 8000 and SSH; engineers also the devices |

Enforce it with ACLs on the switch or router between the VLANs, or give the server one interface per
VLAN and no routing between them. Kiosk wall ports get port security (802.1X or MAC binding).

## Firewall (recommended)

On the server, with nftables or ufw, allow only what is needed:

| Direction | Port | From / to |
|---|---|---|
| in | TCP 8000 | the kiosk VLAN and admin subnets |
| in | UDP 123 | the kiosk VLAN (if this box serves NTP) |
| in | TCP 22 | admin subnets only, keys only |
| in | UDP 9000+ | the QLC+ host only, if OSC feedback is enabled (`feedback_port`) |
| out | UDP 10023, UDP 7700, TCP 9999 | the X32 and the QLC+ host |

systemd can enforce the same allowlist for this service alone (it then also covers outgoing traffic).
Put it in a drop-in, never in the unit file, which `install.sh` rewrites:

```bash
sudo systemctl edit automation-server
```

```ini
[Service]
IPAddressDeny=any
IPAddressAllow=localhost 192.168.50.0/24 192.168.51.0/24 192.168.10.0/24
```

Check every device and kiosk afterwards (hardware acceptance S2): anything outside the list is
silently dropped.

## Serving on port 80

Set `port = 80` in `config.toml`, then put **both** lines in a drop-in (`sudo systemctl edit
automation-server`; never edit the unit file itself, `install.sh` rewrites it) and restart:

```ini
[Service]
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
```

Do not run the service as root.

## Offline installs

The AV LAN usually has no internet. Options, best first:

1. Temporary uplink (a laptop sharing its connection, a spare switch port on the main LAN) for the
   install and each update.
2. Install on a box with internet, then move it. The venv and `/opt/automation-server/python` are
   self-contained for the same CPU architecture and OS release.
3. A wheelhouse built elsewhere (`uv export --locked --no-dev`, then `pip download --only-binary=:all:
   --platform manylinux_2_28_aarch64 ...`). Every runtime dependency has aarch64 wheels for Python 3.13,
   so no compiler is needed. This procedure is **UNVERIFIED**.

## Verify

```bash
systemctl status automation-server            # active (running)
journalctl -u automation-server -n 50         # "automation-server <version> started (data dir ...)"
curl -s http://127.0.0.1:8000/healthz         # {"ok":true,"build":"..."}
automation-server check                       # check: ok
```

Then work through [hardware-acceptance.md](hardware-acceptance.md) before go-live. Day-to-day tasks
(updates, backups, logs, troubleshooting) are in [operations.md](operations.md).

## Uninstall

```bash
sudo systemctl disable --now automation-server
sudo rm /etc/systemd/system/automation-server.service /usr/local/bin/automation-server
sudo rm -rf /etc/systemd/system/automation-server.service.d /var/cache/automation-server
sudo systemctl daemon-reload
sudo rm -rf /opt/automation-server
# The data directory holds the database, backups and secrets. Take a full backup first
# (operations.md#full-backup), then:
# sudo rm -rf /var/lib/automation-server && sudo userdel automation
```
