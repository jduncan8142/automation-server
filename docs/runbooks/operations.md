# Operations

Day-to-day running of an installed server: where things are, updates, backups, logs and
troubleshooting by symptom. Install first: [install-server.md](install-server.md).

## Where things are

| What | Where |
|---|---|
| Code, virtualenv, Python | `/opt/automation-server` (`.venv/`, `python/`), root-owned, read-only to the service |
| Data directory | `/var/lib/automation-server` (0700, user `automation`) |
| Instance config, brand | `config.toml`, `brand/` in the data directory (restart after editing) |
| Database | `app.db` (+ `-wal`, `-shm`) — users, devices, controls, panels, settings, audit log |
| Backups | `backups/app-<utc>-nightly.db` (one a day) and `app-<utc>-v<N>.db` (before each migration). The **14 newest of either kind** are kept, so a pre-migration backup is pruned about two weeks after the update: copy it off the box during the update |
| Secrets | `secrets/` (0700, files 0600): `session_key`, `pin_pepper`, device secrets; `setup_token` on first run only |
| Unit | `/etc/systemd/system/automation-server.service` |
| Admin CLI | `/usr/local/bin/automation-server` (runs as `automation` on the data directory) |

DB settings (panel auth mode, timeouts, PIN length…) change live from the admin console; only
`config.toml` and `secrets/` need a restart.

## Service control

```bash
sudo systemctl status automation-server
sudo systemctl restart automation-server     # panels show "Reconnecting" for a few seconds
journalctl -u automation-server -f           # follow the log
journalctl -u automation-server --since "1 hour ago" -p warning
```

The service always restarts after a crash (every 2 s, forever). Panels reconnect on their own.

## Updating

1. Read the release notes / commit log for migrations or config changes.
2. Take an off-box backup (below).
3. Update the code and dependencies:

   ```bash
   cd ~/automation-server && git pull                # the checkout install.sh was run from
   sudo deploy/install.sh                           # stops the service, copies the code, uv sync --locked,
                                                    # migrates, starts the service again
   # or, for a --git install:  sudo /opt/automation-server/deploy/install.sh --git <url> --ref <tag>
   # or, for a one-line install: run the same curl ... | sudo bash line again (install-server.md#one-line-install)
   ```

   No options are needed: `--prefix`, `--data-dir` and `--user` from the first install are remembered,
   and a run with different ones is refused. The service is **stopped for the whole update** (a minute
   or two, longer when packages must be downloaded), so the old process never runs on new packages or a
   migrated database; panels show "Reconnecting" and recover by themselves. If the update fails or is
   interrupted after the stop (an error, Ctrl-C, a dropped SSH session, `kill`), the installer starts
   the service again and says so; it may then run a half-updated version until you run the installer
   again. At the end the installer waits for `/healthz`: a server that does not answer within 60 s fails
   the run (non-zero exit, with `systemctl status` and the last connection error).

   Over SSH, run the update inside `tmux` so a dropped connection does not cut it short:
   `sudo apt install tmux`, `tmux new -s update`, run the commands above, and after a disconnect
   `tmux attach -t update`.

   The database is backed up automatically before any schema migration
   (`backups/app-<utc>-v<N>.db`). A server older than its database refuses to start (no silent
   downgrade): restore that backup to roll back.
4. Check: `curl -s http://127.0.0.1:8000/healthz` shows the new build (`<version>+<8 hex>`; the hex
   part is a digest of the installed files, so it changes with every update even when the version does
   not); open panels reload themselves when the build changes; `automation-server check` says ok.

Open kiosk pages also reload once a night at 03:00 server time (`[server] panel_reload_hour`, `0-23`;
leave it out to keep 03:00), which keeps a kiosk that is never rebooted from creeping in memory or
losing its pairing cookie. A page that is in use on the advanced page right then is retried every five
minutes. `[server] build_id` pins the build id instead of the digest; leave it unset in production.
5. If the update migrated the database, copy the new `backups/app-*-v*.db` off the box: the copy on the
   box is pruned with the nightly backups after about two weeks.

Updates need PyPI (and GitHub) access: use a temporary uplink on an offline AV LAN.

## Backups

A backup on the same SD card dies with the card. Copy one **off the box** at least weekly and before
every update.

Backups are **sensitive**: they hold every user's Argon2 password hash, the hashes of kiosk tokens and
sessions, and the audit log with client IPs; a full backup also holds `secrets/`. Keep the copies
encrypted (an encrypted disk or archive) and readable only by the people who administer the server.

| Method | Holds | Enough for |
|---|---|---|
| **Admin → System → Download backup** (admin only, audited) | a consistent copy of the database | rolling back on the same box ([restore drill](#restore-drill)) |
| **Full backup** over SSH ([below](#full-backup)) | the database, `config.toml`, `brand/` and `secrets/` | rebuilding on new hardware ([rebuild](#rebuild-on-new-hardware)) |
| `automation-server seed export > site-seed.toml` | devices, controls and panels as seed TOML (no users, secrets or audit log) | keeping the site configuration in git |

The database alone is not enough on new hardware: `secrets/pin_pepper` is needed to verify the stored
PINs, `config.toml` holds the `allowed_hosts`, `admin_cidrs` and brand edited on the box, and device
secrets such as `qlc_web_password` live only in `secrets/`. Take a **full backup** at least once after
go-live, after every change to `config.toml`, `brand/` or `secrets/`, and before every update.

### Full backup

On the server, as an admin (needs the `sqlite3` package: `sudo apt install sqlite3`):

```bash
sudo -u automation sqlite3 /var/lib/automation-server/app.db \
    ".backup /var/lib/automation-server/backups/manual.db"
(umask 077; sudo tar -C /var/lib/automation-server -czf - \
    config.toml brand secrets backups/manual.db > ~/automation-server-full.tgz)
```

`sudo tar` reads the 0700 data directory as root; the archive is written by your own shell, so it is
yours and mode 0600. Then, on your own machine, copy it off the box, delete the copy on the server and
encrypt it (gpg asks for a passphrase; keep it with the other admin credentials):

```bash
scp admin@server:automation-server-full.tgz . && ssh admin@server 'rm automation-server-full.tgz'
gpg --symmetric --cipher-algo AES256 automation-server-full.tgz && rm automation-server-full.tgz
```

Never copy a live `app.db` with plain `cp`: use SQLite's backup (as above), the admin console's
download, or a nightly file from `backups/`.

What each secret is for: without `pin_pepper` the stored PINs (the site PIN and every per-panel
override) can no longer be verified, so even the right PIN is refused as "Incorrect PIN"; set them again with
`automation-server pin set` and `automation-server pin set --panel <slug>`. Without `session_key`
everyone must sign in again (kiosk pairings survive: they are checked against the database, not signed
with that key). Device secrets such as `qlc_web_password` must be re-entered
([install-server.md](install-server.md#first-configuration), step 7).

### Restore drill

```bash
sudo systemctl stop automation-server
sudo install -o automation -g automation -m 0600 /path/to/backup.db /var/lib/automation-server/app.db
sudo rm -f /var/lib/automation-server/app.db-wal /var/lib/automation-server/app.db-shm
sudo systemctl start automation-server
automation-server check
```

(`install` copies as root, so the backup may sit anywhere root can read, such as an admin's home.)

A restore brings back the **whole state at backup time**, including security decisions made since then.
Before handing the system back:

1. **Kiosks:** Admin → Panels: revoke again every kiosk token that was revoked after the backup date
   (a retired or stolen kiosk would otherwise work again).
2. **Users:** Admin → Users (or `automation-server user disable` / `user passwd`): disable again the users
   disabled since then and re-apply password changes; delete users created by mistake.
3. **Sessions:** sign-in sessions from the backup are valid again until they expire. End them all by
   rotating the session key: `sudo rm /var/lib/automation-server/secrets/session_key`, then
   `sudo systemctl restart automation-server` (a new key is created; every admin signs in again; kiosk
   pairings are not affected). Never delete `pin_pepper`.
4. **PIN and settings:** if the PIN or security settings changed since the backup, set them again
   (`automation-server pin set`; Admin → Security, Settings).

### Rebuild on new hardware

For a dead SD card or a replacement box, from a [full backup](#full-backup). Use the same release of the
code as the backup or a newer one (a newer one migrates the database when it starts; an older one
refuses to).

1. Install the new box as in [install-server.md](install-server.md), with the same `--pack` (and the
   same `--prefix`, `--data-dir` and `--user` if the old box used non-default ones). This creates a
   fresh data directory with **new** secrets, which the next steps replace.
2. Decrypt the archive and copy it to the new server:

   ```bash
   gpg --decrypt automation-server-full.tgz.gpg | ssh admin@newserver 'umask 077; cat > automation-server-full.tgz'
   ```

3. On the new server, stop the service and restore the database, configuration, brand files and secrets
   (`D` is the data directory):

   ```bash
   D=/var/lib/automation-server
   sudo systemctl stop automation-server
   sudo tar -C "$D" --overwrite -xzf ~/automation-server-full.tgz config.toml brand secrets backups/manual.db
   sudo install -o automation -g automation -m 0600 "$D/backups/manual.db" "$D/app.db"
   sudo rm -f "$D/app.db-wal" "$D/app.db-shm" "$D/backups/manual.db" "$D/secrets/setup_token"
   sudo chown -R automation:automation "$D"
   sudo systemctl start automation-server
   rm ~/automation-server-full.tgz
   automation-server check
   ```

4. If the new box has a different IP address or host name, add it to `[server] allowed_hosts` in
   `$D/config.toml` and restart. Then sign in, open the advanced page with the PIN on one kiosk, and
   check Devices: the QLC+ web device must be online (its password came back with `secrets/`).
5. Kiosks keep their pairings (they live in the database). If the backup is older than the last
   security change, work through the restore drill's steps above.

**Database only** (no full backup): restore `app.db` with the [restore drill](#restore-drill) on the
freshly installed box. Admin logins and kiosk pairings work, but the PINs must be set again
(`automation-server pin set`, plus `pin set --panel <slug>` for each override), device secrets
re-entered, and the `config.toml` edits (`allowed_hosts`, `admin_cidrs`, brand) and brand files redone
by hand.

## Users, PIN, panels

```bash
automation-server user list
automation-server user create bob --role operator     # operator: dashboard and controls, no config
automation-server user passwd bob                     # ends bob's sessions
automation-server user unlock bob                     # after 100 consecutive failed logins
automation-server user disable bob
automation-server pin set                             # site-wide advanced-page PIN
automation-server panel pair-code main                # one-time code for a kiosk (10 min)
```

The same actions exist in the admin console (Users, Security, Panels), and both apply the same rules:
usernames are 1-64 of `a-z 0-9 . _ - @` (never ending in `@<IP address>`), passwords built from the
user, product or organisation name are refused, and so are guessable PINs such as `123456` or `000000`.
Every change made with these commands is written to the audit log like its web equivalent, with the
actor `cli:<your login>` (Admin → Audit, actor type "system").

`pin set` on a running server cannot end the elevations granted with the old PIN: panels unlocked
before the change stay unlocked until their elevation expires (at most 15 minutes) or the service
restarts. To rotate a PIN with immediate effect, use Admin → Security → PIN instead (it locks those
panels again at once). A lost kiosk or a kiosk that leaves the building: Admin → Panels → revoke its
token.

## Schedules

Admin → Schedules runs a look (any scene group option: lighting looks, smart plug On/Off) or a mute
at a set time, either **once** on a date or **weekly** on chosen days, optionally only between two
dates (e.g. tree lights Dec 1 – Jan 6). Admins add and edit them; operators see them and can "Run
now".

- **Time zone.** Times are wall-clock times in the server's time zone, shown at the top of the page
  and kept across daylight saving changes. A new VM is often on UTC; set the site's zone once and
  restart the service:

  ```bash
  timedatectl                                   # check "Time zone"
  sudo timedatectl set-timezone America/Chicago
  sudo systemctl restart automation-server
  ```

- **Late or missed.** A run noticed up to 5 minutes late still happens (a restart at 8:59 for a 9:00
  look); later than that it is shown as "Missed" and not run. A device that is offline at the time is
  retried every 20 seconds within those 5 minutes, then "Failed".
- **Never in the past.** Saving, editing or enabling a schedule only arms future times.
- **Audit.** Each run is a `schedule_run` row plus the usual `control_command` row with actor
  `schedule:<id>`; edits are `schedule_changed`. Schedules live in the database (backups include
  them), not in `seed.toml`: a seed import never removes them, and a schedule whose control or look
  is gone shows "Needs setup" and does nothing.

## Audit log

Admin → Audit lists logins, PIN attempts, elevations, pairing, configuration changes and control
commands (fader drags coalesced to one row). Rows older than `audit.retention_days` (180) are pruned
nightly.

## Troubleshooting by symptom

| Symptom | Check | Fix |
|---|---|---|
| Panel shows "Reconnecting" / offline banner | `systemctl status automation-server`; `curl http://<server>:8000/healthz` from another machine | Start or fix the service; check the cable/VLAN; check `allowed_hosts` |
| Panel stuck on `/pair` | Admin → Panels: is the kiosk's token there and not revoked? | Pair again; if it happens after every reboot see the Overlay FS note in [kiosk-setup.md](kiosk-setup.md) |
| HTTP 400 "Invalid host header" | The browser's host name/IP | Add it to `[server] allowed_hosts`, restart |
| HTTP 403 on `/login` or `/admin` | `security.admin_cidrs` | Use a machine on an admin network, or extend the list |
| "Panels can't be paired from this network" on `/pair` | `security.pair_cidrs` | Pair from the kiosk network, or extend the list |
| Pairing codes keep getting cancelled ("too many wrong codes") | Audit log for `pair_fail` / `pairing_codes_burned` and their addresses | Set `security.pair_cidrs` to the kiosk network, restart, issue a new code |
| Login answers "Too many attempts" (429) | Audit log for `login_fail` | Sign in from a browser that has signed in to that account before (it has its own limit), or wait for the backoff (max 15 min); `automation-server user unlock <name>` after a hard disable |
| Lights tiles show "Needs setup" | Admin dashboard → Integrity; `automation-server check` | Fix the binding (device, address, QLC+ function name) |
| Lights chip "no feedback", tiles say "assumed" | Admin → Devices: QLC+ web device health | Start QLC+ with `--web-auth`; check the `automation` account and `secrets/qlc_web_password` ([qlcplus-setup.md](qlcplus-setup.md)) |
| QLC+ web device "bad credentials" | Password file line, secret file | Rewrite both; restart the server |
| A look recalled from the panel turns the light **off** | Someone pressed the active look at the desk or the state was wrong | Use **Re-send** (advanced page or dashboard); prefer WS read-back so state is confirmed |
| Brightness jumps to full after QLC+ restarts | `reassert_on` on the brightness control; QLC+ web device online? | Re-send; keep the web device enabled so re-assert happens automatically |
| Sound chip offline | Admin → Devices: console health and detail; `ping <console-ip>` from the server | Network/VLAN; console IP in the device config |
| Sound "degraded · no live updates" | More than four `/xremote` clients on the console | Close X32-Edit/Mixing Station sessions you do not need ([x32-setup.md](x32-setup.md)) |
| "Not confirmed by the console" toasts | Lossy link or too short `confirm_delay_s` | Fix the network; raise `confirm_delay_s` |
| Panel clock wrong | `chronyc tracking` on server and kiosk | Install/fix chrony (`deploy/chrony/chrony.conf.example`) |
| Advanced page leaves after ~2 minutes | That is the idle timeout (`elevation.idle_s`) | Adjust in Admin → Security |
| Service flaps right after an edit | `journalctl -u automation-server -n 50` shows a config error | Fix `config.toml` (the unit keeps retrying and recovers by itself) |
| "database schema is vN, this server expects vM" | You rolled the code back across a migration | Restore the pre-migration backup (`app-<utc>-v<N>.db`, the off-box copy if it was pruned) with the restore drill, or update the code again |
