# Runbooks

Step-by-step procedures for installing and running automation-server. The design rationale is in
[`../architecture.md`](../architecture.md) and the decision records in [`../adr/`](../adr/README.md).

| Runbook | When |
|---|---|
| [install-server.md](install-server.md) | Putting the server on a Linux box / Raspberry Pi with systemd; network layout and firewall |
| [kiosk-setup.md](kiosk-setup.md) | Turning a Raspberry Pi with a touch display into a wall panel; the recommended 10″ in-wall PoE build and parts list; pairing; network, browser and physical hardening |
| [qlcplus-setup.md](qlcplus-setup.md) | Preparing the QLC+ show file, OSC input, web access and firewall |
| [x32-setup.md](x32-setup.md) | Preparing a Behringer X32 / Midas M32 and choosing addresses |
| [shelly-setup.md](shelly-setup.md) | Shelly smart plugs / relays for simple on/off (decor lights) |
| [hardware-acceptance.md](hardware-acceptance.md) | The on-site checklist to fill in before go-live |
| [operations.md](operations.md) | Updates, backups, users, logs, troubleshooting by symptom |
| [white-label.md](white-label.md) | Onboarding another organisation: brand, logos, seed |

Deployment files referenced here live in [`../../deploy/`](../../deploy/):
`systemd/automation-server.service`, `install.sh`, `bin/automation-server`, `kiosk/` (launcher, labwc
autostart, config example, installer) and `chrony/chrony.conf.example`.
