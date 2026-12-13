# Security policy

## Reporting a vulnerability

Please report security problems **privately**, not in a public issue, pull request or discussion.

Use GitHub's private vulnerability reporting: open the repository's **Security** tab and choose
**Report a vulnerability**. The report is visible only to the maintainers, and the fix can be
discussed and prepared in a private advisory before anything is published.

If the **Report a vulnerability** button is missing (private reporting is switched off), open a public
issue that only asks the maintainers for a private way to send a security report, with no details of
the problem.

A useful report says:

- which version or commit you tested (`/healthz` shows the build), and how the server was installed
  (`deploy/install.sh`, the one-line installer, or a development checkout);
- what an attacker needs (network position: kiosk VLAN, admin network, any LAN client; a paired kiosk;
  a signed-in operator or admin; a known PIN) and what they gain;
- the steps to reproduce, with configuration excerpts if they matter (remove passwords, tokens and
  real addresses).

The report is acknowledged and followed up in the private advisory. Please allow a reasonable time for a
fix before disclosing the problem publicly; you can be credited in the published advisory if you wish.

## Supported versions

| Version | Supported |
|---|---|
| Latest release | yes |
| `main` | yes (fixes land here first) |
| Older releases | no: update to the latest release (`deploy/bootstrap.sh` or `deploy/install.sh` again) |

## Scope

In scope: the server and the files in this repository that ship to sites, in particular

- **Admin authentication and sessions**: sign-in, `/setup`, passwords, session cookies, CSRF/Origin
  checks, throttles and lockouts, `security.admin_cidrs`, user roles and permissions;
- **Kiosk and panel access**: pairing codes and kiosk cookies, `allowlist` mode, the advanced-page PIN
  and its elevation (bound to one panel and one browser), caps on what a panel may set;
- **The live protocol and API**: the panel and admin WebSockets, `/api/v1`;
- **Device drivers and simulators**: address allowlists (no dangerous X32 or QLC+ commands), handling of
  malformed or spoofed OSC and WebSocket traffic, secret handling for device passwords;
- **Deployment files**: the systemd unit's sandboxing, `deploy/install.sh`, `deploy/bootstrap.sh` (token
  handling) and the kiosk launcher and browser policy;
- the HTML pages: XSS, CSP bypasses, brand values reaching CSS or HTML unescaped.

Out of scope, or expected behaviour by design (architecture §9 and §16):

- traffic in clear text on the LAN when `server.https` is off: v1 assumes an isolated AV network, and
  `security.admin_cidrs` or a TLS reverse proxy is the documented mitigation;
- the equipment's own protocols: X32 OSC and QLC+ OSC have no authentication, so anyone who can reach the
  console or lighting PC can control it directly; isolate them on the AV network;
- a physically compromised kiosk or server, or an attacker with root on either;
- denial of service by flooding the LAN;
- vulnerabilities in third-party dependencies with no impact on this project (report those upstream; do
  tell us if this project is affected).
