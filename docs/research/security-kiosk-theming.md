# Research: admin auth, PIN-gated kiosk, wall-panel kiosk, theming, white-labeling, AV touch UI

- **Date:** 2026-10-18
- **Scope:** the control automation server (Python 3.12+, uv, FastAPI + FastHTML, asyncio). It serves wall-panel kiosk pages, an admin UI with username/password login, and an "advanced" panel page behind a PIN.
- **Method:** Library facts come from the installed source in a scratch venv (`uv pip install`). The file paths and line numbers below refer to that venv's `site-packages`. Version numbers were checked against PyPI and npm JSON on 2026-10-18. Chromium flags were checked against Chromium `main` source on GitHub (fetched 2026-10-18). Raspberry Pi facts come from the `raspberrypi/documentation` repo (commit `ddea98e`, 2026-10-13), from `raspi-config` (`trixie` branch) and from the Raspberry Pi apt archive `Packages` index.
- **Prototype:** the auth, CSRF, PIN and theme snippets in this doc were run against FastHTML 0.14.13 / Starlette 1.9.0 with Starlette's `TestClient`. All results matched what is described here (see §7). The frontend JS snippets were syntax-checked with `node --check` (Node 22) but have not run in a browser.
- Anything I could not confirm is marked **UNVERIFIED**.

---

## 0. TL;DR recommendations

| Topic | Recommendation |
|---|---|
| Password hashing | **`pwdlib[argon2]`** (`PasswordHash.recommended()` uses Argon2id with the RFC 9106 low-memory profile). Verify inside `anyio.to_thread` with a `CapacityLimiter`. Use `verify_and_update()` so stored hashes get upgraded when parameters change. Do not use passlib (last release 2020) or plain bcrypt (72-byte limit). |
| Sessions | Keep Starlette's signed-cookie `SessionMiddleware`, but store **only a random `sid`** in it. The `sid` points to a **server-side `sessions` table** (SQLite). That gives rotation on login, real logout, idle and absolute timeouts, and "terminate sessions". Override FastHTML's defaults: 365-day cookie and `.sesskey` in the current directory. |
| Cookie flags | `HttpOnly` (Starlette always sets it). `SameSite=Lax` (or `Strict` for admin-only). `Secure` and the `__Host-` prefix **only when served over HTTPS**, controlled by config. `Max-Age` equals the absolute timeout (e.g. 12 h). |
| CSRF | Use an ASGI middleware that implements Filippo Valsorda's 2025 algorithm: allow if `Sec-Fetch-Site` is same-origin/none, otherwise compare `Origin` with `Host`. Add `TrustedHostMiddleware` against DNS rebinding, a WebSocket `Origin` check, and `SameSite`. On a plain-HTTP LAN `Sec-Fetch-Site` **is not sent**, so the Origin==Host fallback does the work. |
| Login throttling | Exponential backoff keyed **per username and per IP**, in memory. Use a generic error message and verify against a dummy hash for unknown users. Backoff alone never locks out permanently. Note that NIST 800-63B-4 caps consecutive failures at 100 **by disabling the authenticator**, so a backoff that never disables does not meet that cap. Either add a hard disable at ≤100 consecutive failures (re-enabled with `protosrv user reset-password`) or document the deviation (§1.4). |
| First-run | **No default account.** Primary: a CLI command `protosrv user create --role admin` that prompts with getpass. Optional: a `/setup` page that is only active while there are zero users and that requires a one-time token printed to the log (the Jenkins pattern). |
| Roles | `admin` (users, config, devices, branding, PIN) and `operator` (run the system, including advanced controls). Check **permissions** in routes, not role names. The panel PIN is a kiosk elevation, not a user account. |
| Panel identity | Pair each wall panel once: the admin issues a pairing code, the kiosk enters it, and the server sets a long-lived HttpOnly cookie that can be revoked. The kiosk therefore needs a **persistent Chromium profile** (no `--incognito`). |
| PIN | Store as Argon2id over HMAC-SHA256(pepper, PIN), with the pepper in `<data_dir>/secrets/`. Elevation state lives **on the server, per panel**: 2 min idle / 15 min absolute, and the server pushes "lock" over the WebSocket. Lockout per panel: 4 free tries, then 30 s doubling up to a 15 min cap, never permanent. |
| Kiosk | Raspberry Pi OS Bookworm/Trixie, labwc. Start `chromium` (the package is `chromium`; `chromium-browser` is a transitional package) from `~/.config/labwc/autostart` with `--kiosk --noerrdialogs --disable-infobars --no-first-run --disable-pinch --disable-features=OverscrollHistoryNavigation --user-data-dir=…`. Page CSS sets `touch-action`, `overscroll-behavior:none` and `user-select:none`, and JS blocks `contextmenu`. |
| Reconnect | A custom JSON `LiveSocket`: capped exponential backoff with jitter (max ~10 s), a heartbeat, a `data-conn` attribute that drives an offline banner, a full state snapshot on reconnect, and a page reload when the server's build ID changes. |
| Theming | CSS tokens with `light-dark()` plus `color-scheme`, and `<html data-theme>` **rendered by the server from a per-surface cookie** (`protosrv_theme_panel` or `protosrv_theme_app`). This avoids the flash with no inline script. Panels default to dark, everything else to system. |
| White-label | `config.toml` and brand assets live in the **instance data dir** (`$PROTOSRV_DATA_DIR`, defaulting to systemd `StateDirectory=` → `/var/lib/<app>`), never in the package. A `/brand/theme.css` route is generated from config. A CI test fails if org names appear in `src/`. |
| Frontend assets | **Vendor htmx 2.0.x locally** (`default_hdrs=False`). FastHTML's defaults load htmx and other scripts from jsDelivr, two of them pinned to `@main`. A venue LAN panel must work offline and should not run unpinned third-party JS. |

---

## 1. Admin login

### 1.1 Password hashing: pwdlib, argon2-cffi directly, or bcrypt

**Versions on PyPI as of 2026-10-18** (from `https://pypi.org/pypi/<pkg>/json`):

| Package | Latest | Released | Notes |
|---|---|---|---|
| `argon2-cffi` | 25.1.0 | 2025-06-03 | Defaults to the RFC 9106 low-memory profile since 21.2.0 (`argon2/_password_hasher.py:83`, `argon2/profiles.py:20-34,48-57`). |
| `pwdlib` | 0.3.1 | 2026-08-12 | Thin wrapper. Extra `pwdlib[argon2]` requires `argon2-cffi>=23.1.0`. Python >= 3.10. |
| `bcrypt` | 5.0.0 | 2025-09-25 | **Raises `ValueError` for passwords longer than 72 bytes** (tested: `ValueError: password cannot be longer than 72 bytes, truncate manually…`). |
| `passlib` | 1.7.4 | 2020-10-08 | Unmaintained. Avoid. |

**Facts from the installed source:**

- `argon2.profiles.RFC_9106_LOW_MEMORY` is Argon2id, `time_cost=3`, `memory_cost=65536` (64 MiB), `parallelism=4`, `hash_len=32`, `salt_len=16` (`argon2/profiles.py:48-57`). `get_default_parameters()` returns it (`profiles.py:20-34`).
- `pwdlib.PasswordHash.recommended()` returns `cls((Argon2Hasher(),))` (`pwdlib/_hash.py:35-49`). `Argon2Hasher` wraps `argon2.PasswordHasher` with argon2's defaults (`pwdlib/hashers/argon2.py:24-51`).
- `PasswordHash.verify_and_update(password, hash)` returns `(valid, new_hash_or_None)`. It rehashes when the hasher changed or `check_needs_rehash()` is true (`pwdlib/_hash.py:96-127`). Verified: a hash made with `m=19456,t=2,p=1` was upgraded to `m=65536,t=3,p=4`.
- FastAPI's official tutorial now uses `uv add "pwdlib[argon2]"`, `PasswordHash.recommended()` and a `DUMMY_HASH` for timing equalization (https://fastapi.tiangolo.com/tutorial/security/oauth2-jwt/).
- OWASP's minimum is Argon2id `m=19 MiB, t=2, p=1`, with equivalent alternatives listed. For bcrypt, OWASP gives a work factor of at least 10 and a 72-byte input limit (https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html).

**Measured** on a Ryzen 9 6900HX: default verify takes about 50–52 ms; OWASP-minimum verify takes about 17–22 ms (a re-run during verification gave 50.5 ms and 16.9 ms, mean of 10). An ARM SBC will be several times slower (not measured).

**Recommendation: `pwdlib[argon2]`.** It is the same algorithm as calling argon2-cffi directly, plus `verify_and_update()` and a clean way to add a second hasher later. Two parameter profiles:

- Server on a mini-PC or x86: `PasswordHash.recommended()`.
- Server on a Pi: `PasswordHash((Argon2Hasher(memory_cost=19456, time_cost=2, parallelism=1),))`, the OWASP minimum, 19 MiB per hash.

Both are valid, and `verify_and_update()` migrates stored hashes automatically if the profile changes.

Three operational points:

1. **Never hash on the event loop.** A 50–300 ms CPU stall would delay OSC and WebSocket traffic. Use `await anyio.to_thread.run_sync(...)`. FastHTML already runs *sync* handlers in a threadpool (`fasthtml/core.py` `_handle`), but async handlers must offload explicitly.
2. **Limit concurrency.** 64 MiB per hash × N concurrent logins can exhaust a Pi's RAM. Wrap verifies in `anyio.CapacityLimiter(2)`.
3. **Timing and enumeration.** When the username is unknown, verify against `DUMMY_HASH` anyway. Return a single generic message ("Invalid username or password") with the same status code. OWASP covers this in the generic-response and processing-time guidance (https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html).

**Password policy** follows NIST SP 800-63B-4 (page dated 2025-08-26; https://pages.nist.gov/800-63-4/sp800-63b.html) and OWASP ASVS 5.0 V6 (`OWASP/ASVS` `5.0/en/0x15-V6-Authentication.md`):

- Minimum 15 characters for single-factor passwords (NIST "SHALL"). ASVS 6.2.1 requires at least 8 and strongly recommends 15.
- Allow at least 64 characters (NIST SHOULD, ASVS 6.2.9).
- No composition rules (NIST SHALL NOT, ASVS 6.2.5).
- Check new passwords against a blocklist (NIST SHALL). Bundle a common-password list, because the server may be offline. ASVS 6.2.4 (L1) requires checking against at least the top 3000 passwords. ASVS 6.2.12 (L2) is the separate *breached*-password check, which needs an online or downloaded breach corpus.
- No forced periodic rotation (NIST SHALL NOT, ASVS 6.2.10).
- Verify the password exactly as received: no trimming or case folding (ASVS 6.2.8). The login handler below strips and lowercases only the username.

### 1.2 Sessions: what FastHTML/Starlette give you, and what to add

**Facts:**

- Starlette `SessionMiddleware` (`starlette/middleware/sessions.py`) works like this:
  - It signs `base64(json(session))` with `itsdangerous.TimestampSigner` (lines 30, 69-70). The payload is **signed, not encrypted**: anyone holding the cookie can read it.
  - It always sets `httponly` (line 34). `secure` is added only when `https_only=True` (lines 35-36). `samesite` defaults to `lax` (line 24) and `max_age` defaults to 14 days (line 22).
  - It also runs for `websocket` scopes (line 43), so a WebSocket handler can **read** the session. A WebSocket handler **cannot write** to the session, because no HTTP response carries a `Set-Cookie`.
  - Logout only sends an expired cookie (lines 79-88). **A copied cookie stays valid until `max_age`**, because there is no server-side state.
- `FastHTML.__init__` defaults (`fasthtml/core.py:683-706`): `session_cookie='session_'`, `max_age=365*24*3600`, `same_site='lax'`, `sess_https_only=False`, `key_fname='.sesskey'`.
- `get_key()` (`core.py:576-583`) writes a `uuid4()` string to `.sesskey` in the **current working directory** if no `secret_key` is passed.
- OWASP Session Management Cheat Sheet: regenerate the session ID after any privilege change; invalidate the session on the server at logout; idle timeouts of 15–30 min for low-risk apps; `SameSite=Strict` preferred, `Lax` acceptable; `__Host-` prefix (https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html).
- ASVS 5.0 V7 (`5.0/en/0x16-V7-Session-Management.md`):
  - 7.2.4: new session token on authentication.
  - 7.4.1: termination must disallow further use. For self-contained tokens this means a terminated-token list, *"disallowing tokens produced before a per-user date and time"*, or rotating the key.
  - 7.4.5: admins can terminate sessions.
  - 7.3.1/7.3.2: idle and absolute timeouts.

**Recommended design:**

```text
cookie "protosrv_session" (Starlette-signed)  ->  {"sid": "<43-char token_urlsafe(32)>"}
SQLite sessions(sid_sha256 PK, user_id, created_at, last_seen, expires_at, ip, user_agent)
```

- **Login:** `sess.clear()`, create a new `sid` (rotation, ASVS 7.2.4), store `sha256(sid)` so a leaked database contains no usable tokens, then set `sess["sid"]`.
- **Each request:** Beforeware loads the row and rejects it if `now - last_seen > IDLE` or `now > expires_at`. It updates `last_seen` at most once a minute. This keeps a sliding idle window **without rewriting the cookie**, which also works for WebSocket-driven pages.
- **Logout, password change, user disabled:** delete the row(s). Revocation is real (ASVS 7.4.1/7.4.2), and an admin page can list and kill sessions (7.4.5).
- **Timeouts:** idle 30 min and absolute 12 h for admin and operator (OWASP gives 15–30 min idle for low-risk apps). Set the cookie `max_age` to the absolute timeout instead of FastHTML's 365 days.
- **Secret key:** generate `secrets.token_urlsafe(32)` once into `<data_dir>/secrets/session_key` (mode 0600) and pass `secret_key=`. Do not rely on `.sesskey` in the current directory.
- **Cookie name and flags:** with HTTPS, use `__Host-protosrv_session` and `sess_https_only=True`. The prefix requires `Secure`, `Path=/` and no `Domain`. On plain HTTP, use `protosrv_session`, because browsers reject `Secure` cookies over HTTP and the prefix would break login. Make this one config switch (`server.https = true|false`).

A lighter alternative that ASVS 7.4.1 explicitly allows is a per-user `session_version` integer in the signed cookie, bumped on logout or password change. It is implemented in the prototype (§7) and passed the "replayed pre-logout cookie → redirect to /login" test. It cannot list sessions or kill a single session, so I recommend the `sid` table.

**FastAPI + FastHTML composition.** Put **one** middleware stack on the outermost app so `/api` (FastAPI) and the UI (FastHTML) share the session and the CSRF and host checks. Tested working (see §7):

```python
api = FastAPI()
ui = FastHTML(sess_cls=None, default_hdrs=False, canonical=False, before=[...])  # no inner SessionMiddleware
api.mount("/", ui)  # FastAPI routes (/api/...) are registered first and take precedence
# add_middleware: the last one added is the outermost
api.add_middleware(SessionMiddleware, secret_key=key, session_cookie=cookie_name,
                   max_age=12*3600, same_site="lax", https_only=cfg.https)
api.add_middleware(OriginCheckMiddleware)                              # §1.3
api.add_middleware(TrustedHostMiddleware, allowed_hosts=cfg.allowed_hosts)
```

FastHTML's `sess` parameter reads `conn.scope['session']` (`core.py:265,271`), so the outer middleware's session is visible to it. FastHTML **Beforeware runs only for FastHTML HTTP routes** (`core.py:752-768` `_endp`). WebSocket routes are built by `_ws_endp` (`core.py:345-365`) with no `before` hook, and FastAPI routes never see it. **Authenticate WebSockets inside the `conn` handler** and FastAPI routes with a dependency.

### 1.3 CSRF for htmx POSTs on a LAN app

**Key facts:**

- `Sec-Fetch-Site` is sent only to potentially trustworthy URLs, meaning HTTPS or localhost (MDN, https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Sec-Fetch-Site). Valsorda: *"not for HTTPS→HTTP or HTTP→HTTP requests"* (https://words.filippo.io/csrf/). **If the server is plain `http://10.x.x.x:8000`, browsers will not send it.**
- OWASP's CSRF cheat sheet now calls Sec-Fetch-Site the primary signal and makes an Origin fallback mandatory. It notes that custom request headers need no token but rely on CORS preflight. It says SameSite is defense in depth only, and that a missing Origin or `Origin: null` is not proof of same-origin (https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html).
- ASVS 5.0 3.5.1 accepts *"requiring extra HTTP header fields that are not CORS-safelisted"* as a CSRF control (`5.0/en/0x12-V3-Web-Frontend-Security.md:62`).
- Valsorda's algorithm, also used by Go 1.25 `http.CrossOriginProtection` (https://pkg.go.dev/net/http#CrossOriginProtection):
  1. Allow GET, HEAD and OPTIONS.
  2. Allow if Origin is on the trusted list.
  3. If `Sec-Fetch-Site` is present, allow `same-origin` and `none` and reject everything else.
  4. If neither header is present, allow (not a browser).
  5. Otherwise allow only if Origin's host:port equals `Host`.
- htmx 2 sends `HX-Request: true` on its requests (`htmx.org@2.0.7/dist/htmx.js:3693`). `selfRequestsOnly` defaults to `true` (line 241). The htmx docs suggest `hx-headers` with a token if you use tokens (https://htmx.org/docs/#csrf-prevention).
- **DNS rebinding:** a malicious page can rebind its own hostname to the server's LAN IP. The browser then sends `Origin: http://evil.example` together with `Host: evil.example`, so the Origin==Host check **passes**. `TrustedHostMiddleware` with an explicit allowed-hosts list is what stops this. It covers both http and websocket scopes (`starlette/middleware/trustedhost.py:13-43`). Chrome 142+ also has a "Local Network Access" permission prompt for public→private requests (Chrome for Developers blog, "Update (2025-09-29): The Local Network Access permission prompt is launching in Chrome 142", https://developer.chrome.com/blog/local-network-access), but phones on guest Wi-Fi may run other browsers. Do not rely on it.

**Recommendation:** use token-free header checks, which fit htmx and need no template plumbing:

```python
from urllib.parse import urlsplit
from starlette.responses import PlainTextResponse
SAFE = {"GET", "HEAD", "OPTIONS"}

class OriginCheckMiddleware:
    """Valsorda/Go-1.25 algorithm + Origin check on WebSocket handshakes (CSWSH)."""
    def __init__(self, app, trusted_origins=()):
        self.app, self.trusted = app, {o.rstrip("/") for o in trusted_origins}

    def _allowed(self, h: dict[str, str], is_ws: bool) -> bool:
        origin = h.get("origin")
        if origin and origin.rstrip("/") in self.trusted: return True
        sfs = h.get("sec-fetch-site")
        if sfs is not None and not is_ws: return sfs in ("same-origin", "none")
        if origin is None: return not is_ws        # non-browser HTTP client: no ambient cookies -> no CSRF
        return urlsplit(origin).netloc.lower() == h.get("host", "").lower()

    async def __call__(self, scope, receive, send):
        t = scope["type"]
        if t in ("http", "websocket"):
            h = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
            if (t == "websocket" or scope["method"] not in SAFE) and not self._allowed(h, t == "websocket"):
                if t == "websocket":
                    await send({"type": "websocket.close", "code": 1008}); return
                await PlainTextResponse("Cross-origin request blocked", 403)(scope, receive, send); return
        await self.app(scope, receive, send)
```

Tested results (§7): cross-site `Sec-Fetch-Site` → 403, foreign Origin → 403, same Origin → passes, foreign-Origin WebSocket → closed with 1008, same-origin WebSocket → works.

Two caveats from verification:

- **The 1008 code is only what Starlette's `TestClient` reports.** Under a real uvicorn server, sending `websocket.close` before `accept` rejects the handshake with **HTTP 403** (`uvicorn/protocols/websockets/websockets_sansio_impl.py:462-470`, uvicorn 0.54.0). The browser never receives a close frame, so its `close` event reports **1006**. The client cannot tell "rejected" apart from "server down", so log rejections on the server.
- **Missing `Origin`.** The middleware follows Valsorda/Go and *allows* a non-safe HTTP request that has neither `Sec-Fetch-Site` nor `Origin` (Go `net/http/csrf.go:150-155`, go1.25 branch). The OWASP CSRF cheat sheet is stricter: *"Missing headers and `Origin: null` are not evidence of a same-origin request"*, and it says to reject unless another defense succeeds (`cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.md:468`). Modern browsers always send `Origin` on cross-origin POSTs, so the gap only matters for pre-2020 browsers or extensions that strip `Origin`. `Origin: null` is already rejected here, because `urlsplit("null").netloc` is `""`. For strict OWASP alignment, also require `HX-Request` on cookie-authenticated mutations that arrive with no `Origin`.

Plus:

- `TrustedHostMiddleware(allowed_hosts=[configured hostname(s), server IP(s), "localhost"])`, from config.
- `SameSite=Lax` (or `Strict`) on the session cookie as defense in depth.
- **Never change state on GET.** That means no `hx-get` on "recall scene" buttons; use `hx-post`.
- Optionally require `HX-Request` (or `X-Requested-With`) on `/api/*` JSON mutations as a second, preflight-backed signal (ASVS 3.5.1). Do not require it on the login form, so login keeps working without JS.
- Never enable permissive CORS. FastHTML only adds `cors_allow` (`allow_origins=['*']`) inside notebooks (`core.py:626,694-699`).
- Behind a reverse proxy, the proxy must preserve `Host` (nginx `proxy_set_header Host $host;`) or the Origin==Host comparison fails.

### 1.4 Login rate limiting and lockout

- OWASP: associate the failure counter with the account, not only the IP. Exponential lockout is acceptable. Beware of lockout being used as a DoS. Give no concrete numbers (Authentication Cheat Sheet).
- NIST 800-63B-4: the verifier *"SHALL limit consecutive failed authentication attempts ... to no more than 100 **by disabling that authenticator**"*. Lower limits are allowed. Increasing waits between attempts are listed as an *additional* technique (NIST's example is "30 seconds up to an hour"), not as a replacement for the disable. A successful login SHOULD reset the count.
- **Implication for this design:** the backoff below caps throughput at about 96 tries per day per key, but it never disables, so it does **not** satisfy the NIST 100-failure cap by itself. For admin accounts, add a persistent `consecutive_failures` column and set `active = false` at 100 or fewer, with an audit event and a CLI `protosrv user reset-password` to re-enable. Otherwise, record the deviation in the ASVS 6.1.1 documentation. With the 15 min cap, an attacker reaches 100 failures in about a day.
- ASVS 6.1.1/6.3.1: document the anti-automation controls and how they prevent malicious lockout.

**Recommendation:**

- Two in-memory backoff counters, `u:<username>` and `ip:<addr>`.
- The first 4 failures are free. After that the delay is `1 s × 2^(n-5)`, capped at 15 min. Success resets both counters.
- Respond `429` with `Retry-After`. Never lock permanently. Log every failure to an audit table.
- One uvicorn worker is the natural model here, since device connections are in-process state, so in-memory counters are fine. Use SQLite only if lockouts must survive restarts.
- `limits` 5.8.0 (`limits.aio.strategies.MovingWindowRateLimiter` + `MemoryStorage`, verified working) or `slowapi` 0.1.10 are options. slowapi's decorator model fits FastAPI better than FastHTML, so a ~20-line class is simpler:

```python
@dataclass
class Throttle:
    base: float = 1.0; cap: float = 900.0; free: int = 4
    fails: dict = field(default_factory=dict)          # key -> (count, locked_until_monotonic)
    def wait(self, key) -> float:
        _, until = self.fails.get(key, (0, 0.0)); return max(0.0, until - time.monotonic())
    def fail(self, key):
        n, _ = self.fails.get(key, (0, 0.0)); n += 1
        delay = 0.0 if n <= self.free else min(self.cap, self.base * 2 ** (n - self.free - 1))
        self.fails[key] = (n, time.monotonic() + delay)
    def ok(self, key): self.fails.pop(key, None)
```

Login handler (tested):

```python
pwd = PasswordHash.recommended(); DUMMY_HASH = pwd.hash("dummy-password-for-timing")
hash_limiter = anyio.CapacityLimiter(2)

@rt("/login", methods=["post"])
async def login(req, sess):
    form = await req.form()                                  # read form explicitly (see §7 gotcha)
    username = str(form.get("username", "")).strip().lower(); password = str(form.get("password", ""))
    keys = (f"u:{username}", f"ip:{req.client.host if req.client else '?'}")
    if (w := max(login_throttle.wait(k) for k in keys)) > 0:
        return FtResponse(P(f"Too many attempts. Try again in {int(w)+1}s."), status_code=429,
                          headers={"Retry-After": str(int(w) + 1)})
    user = await users.get(username)
    valid, new_hash = await anyio.to_thread.run_sync(
        pwd.verify_and_update, password, user.pw_hash if user else DUMMY_HASH, limiter=hash_limiter)
    if not (user and user.active and valid):
        for k in keys: login_throttle.fail(k)
        return FtResponse(P("Invalid username or password."), status_code=401)
    if new_hash: await users.set_hash(user.id, new_hash)
    for k in keys: login_throttle.ok(k)
    sess.clear(); sess["sid"] = await sessions.create(user.id, req)   # rotation
    return Redirect("/admin")       # FastHTML sends HX-Redirect for htmx requests, 303 otherwise
```

### 1.5 First-run admin bootstrap (no default password)

- ASVS 5.0 6.3.2: *"default user accounts (e.g., "root", "admin", or "sa") are not present"*. So do not auto-create a user named `admin`, and never ship a default password.
- Jenkins pattern: a random initial secret is written to the console log and to `/var/lib/jenkins/secrets/initialAdminPassword`, and the setup wizard requires it before anything else (https://www.jenkins.io/doc/book/installing/linux/).

**Recommendation:**

1. **Primary: a CLI.** `uv run protosrv user create <username> --role admin` (Typer or argparse) prompts twice with `getpass` and applies the password policy. It works over SSH and exposes nothing on the network. Add `protosrv user reset-password`, `protosrv user list` and `protosrv pin set`. The CLI also writes the secrets (`session_key`, `pin_pepper`) on first run.
2. **Optional: a setup page.** When the users table is empty at startup, generate `secrets.token_urlsafe(24)`, write it to `<data_dir>/secrets/setup_token` (0600), and log `First-run setup: open http://<host>:<port>/setup and paste the token from <path>`. `/setup` exists only while there are zero users. It requires the token in a POST field (not the URL), creates the first admin, deletes the token file, and is gone after that. All other admin routes redirect to `/setup` (or show a "run `protosrv user create`" notice) until a user exists.

### 1.6 Role model

| Permission | admin | operator | Panel (paired) | Panel + PIN |
|---|---|---|---|---|
| Recall lighting scenes, master volume, mute (basic panel) | ✓ | ✓ | ✓ | ✓ |
| Advanced controls (per-zone faders, extra scenes, blackout, etc.) | ✓ | ✓ | – | ✓ |
| View device status, logs | ✓ | ✓ | – | – |
| Edit scenes/presets/mappings | ✓ | (optional) | – | – |
| Users, roles, sessions, PIN, panels/pairing, device endpoints (QLC+/X32), branding, secrets | ✓ | – | – | – |

Implementation:

- `ROLE_PERMS = {"admin": ALL, "operator": {"control", "advanced", "status"}}`.
- A `require(perm)` helper used as a per-route `before=` (FastHTML supports per-route `before`, `core.py:767-768`) or as a FastAPI dependency.
- Panels are **devices**, not users. Each has a `panel_id` and its own permission set (`control`, plus `advanced` while elevated).

---

## 2. PIN-gated "advanced" page on a shared kiosk

### 2.0 Prerequisite: panel identity (pairing)

The panel URL alone, such as `/panel/gym`, is not authentication. Anyone on guest Wi-Fi could load it and change the volume. Recommended flow:

1. In the admin UI, the admin creates panel "Gym North". The server shows a 6-digit pairing code valid for 10 minutes and stores only its hash.
2. On first boot the kiosk opens `/pair` and the code is typed on the on-screen keypad. The server responds with `Set-Cookie: protosrv_panel=<signed {panel_id, token_id}>; Path=/; HttpOnly; SameSite=Strict; Max-Age=34560000`. The `token_id` is stored in the DB so it can be **revoked** from the admin UI.
   - **Correction (verification):** an earlier draft said `Max-Age=10y`. `Max-Age` takes integer seconds, and since Chrome M104 (August 2022) *"cookies can no longer set an expiration date more than 400 days in the future"* (https://developer.chrome.com/blog/cookie-max-age-expires). RFC 6265bis says *"The recommended cookie expiry upper limit is 400 days"* (draft-ietf-httpbis-rfc6265bis-20 §5.5). So use 400 days (34560000 s) at most, and **re-issue the cookie** on every panel page load (an HTTP response) to make the lifetime sliding. A panel that is powered off for more than 400 days must be re-paired.
3. Panel pages and the panel WebSocket require a valid `protosrv_panel` cookie. Combine this with `TrustedHostMiddleware` and, ideally, an AV VLAN or firewall rule that only lets panel IPs reach the server.

Do not put the token in the autostart URL; ASVS and OWASP guidance discourage secrets in URLs, and URLs end up in logs. Because the credential is a cookie, the kiosk must use a **persistent profile**: `--user-data-dir=…`, not `--incognito` (`chrome/common/chrome_switches.h:441-443`).

### 2.1 PIN storage

- A PIN has tiny entropy (10⁴–10⁸). Any leaked hash can be brute-forced offline whatever the KDF: about 10⁶ × 22 ms ≈ 6 CPU-hours for 6 digits. So **pepper it**: `argon2id(HMAC-SHA256(pepper, pin))`, with the pepper in `<data_dir>/secrets/pin_pepper` (0600), separate from the DB. OWASP: a pepper *"prevents an attacker from being able to crack any of the hashes if they only have access to the database"* and must be stored separately (Password Storage Cheat Sheet). A leaked DB or backup alone then reveals nothing.
- Accept only digits, length 4–8 (configurable). Default to **6 digits**.
- v1: one site-wide advanced PIN, optionally overridden per panel. Later: several named operator PINs (`label`, `hash`) so the audit log can record *who*.

### 2.2 Short-lived elevation

**Starlette cookie sessions cannot be updated from a WebSocket** (§1.2), and the elevation belongs to a physical panel rather than a browser tab. So **keep elevation state on the server, keyed by `panel_id`**:

```python
@dataclass
class Elevation: iat: float; last: float; via: str  # "pin:<label>"
elevations: dict[str, Elevation] = {}
ELEV_IDLE, ELEV_ABS = 120, 900            # 2 min idle, 15 min absolute (configurable)

def is_elevated(panel_id: str) -> bool:
    e = elevations.get(panel_id); now = time.monotonic()
    if not e or now - e.last > ELEV_IDLE or now - e.iat > ELEV_ABS:
        elevations.pop(panel_id, None); return False
    return True

def touch(panel_id): (e := elevations.get(panel_id)) and setattr(e, "last", time.monotonic())
```

- Every advanced HTTP action **and** every advanced WebSocket command checks `is_elevated(panel_id)`, then calls `touch()`. The server is authoritative.
- A background task scans every second. When an elevation expires, it sends `{"type":"elevation_end"}` to that panel's socket, and the client runs `location.replace('/panel/<id>')`.
- The client also runs its own idle timer as a fallback (`idle.js` below, with `returnAfterMs`). It shows a countdown chip ("Advanced · returns in 1:42") and an explicit **Exit** button that POSTs `/panel/<id>/lock`.
- OWASP's 2–5 min idle range for high-value apps supports the 2 min default.

### 2.3 Brute-force lockout per device

- Key the throttle on `panel:<panel_id>`, because pairing identifies the device. Also keep a global counter so the admin is alerted on spikes.
- The first 4 failures are free, then 30 s, 60 s, 120 s … capped at 15 min. **Never permanent**: a locked wall panel during a service is itself a denial of service. Success resets the counter.
- Throughput in the steady state at the cap is about 96 guesses/day. For a physically present attacker, the expected time to find the PIN is about 52 days for 4 digits and about 14 years for 6 digits. This is another reason for a 6-digit default.
- Return `429` with seconds remaining so the keypad can show a countdown. Write every attempt to the audit log, and notify the admin (dashboard badge) on any lockout.

### 2.4 PIN entry UI (on-screen keypad)

- Show a full-screen sheet over the panel: title "Advanced controls", a row of 6 dots (filled as digits are entered, **never echo digits**), and a 3×4 grid `1-9 / ⌫ 0 ✓`.
- Keys should be at least 72 px on a 7" 800×480 or 720×1280 display; never smaller than 48 px (§3.6). Use `type="button"` on every key.
- Submit automatically when the configured length is reached, or with ✓ for variable length. On failure, shake the dots, clear them, and announce "Incorrect PIN" in an `aria-live` region. When locked, disable the keys and show "Try again in 0:27".
- Keep the PIN in a JS variable and POST it as form field `pin` via `htmx.ajax` or `fetch`. Do not use a focused `<input>`, which could summon an OS on-screen keyboard. If an input is unavoidable, add `inputmode="none"`.
- Close the sheet automatically after 30 s of inactivity.

Prototype handler (tested: wrong PIN → 401, right PIN → redirect, other panel → not elevated):

```python
@rt("/panel/{panel_id}/pin", methods=["post"])
async def pin_submit(req, panel: PanelAuth, panel_id: str):       # PanelAuth = from protosrv_panel cookie
    pin = str((await req.form()).get("pin", ""))
    key = f"panel:{panel.id}"
    if (w := pin_throttle.wait(key)) > 0: return FtResponse(Div(f"Locked {int(w)+1}s", cls="pin-err"), status_code=429)
    ok = pin.isdigit() and 4 <= len(pin) <= 8 and await anyio.to_thread.run_sync(
        pwd.verify, hmac.new(PEPPER, pin.encode(), "sha256").hexdigest(), cfg.pin_hash)
    if not ok:
        pin_throttle.fail(key); audit("pin_fail", panel.id); return FtResponse(Div("Incorrect PIN", cls="pin-err"), status_code=401)
    pin_throttle.ok(key); now = time.monotonic()
    elevations[panel.id] = Elevation(now, now, "pin"); audit("pin_ok", panel.id)
    return Redirect(f"/panel/{panel.id}/advanced")
```

---

## 3. Wall-panel SBC kiosk

### 3.1 Platform facts (Raspberry Pi OS Bookworm/Trixie)

- *"From Raspberry Pi OS Bookworm onwards, all Raspberry Pi models run Wayland using `labwc` by default"* (`documentation/asciidoc/computers/configuration/localisation.adoc:292`). X11 is not recommended (lines 294-302).
- Raspberry Pi OS based on Trixie (Debian 13) was released on 2 October 2025 (official post, `datePublished` 2025-10-02: https://www.raspberrypi.com/news/trixie-the-new-version-of-raspberry-pi-os/).
- In the Raspberry Pi archive (`archive.raspberrypi.com/debian/dists/{bookworm,trixie}/main/binary-arm64/Packages.gz`, 2026-10-18):
  - `chromium` 155.0.8059.79 is the browser (`1:155.0.8059.79-1~deb12u1+rpt1` on bookworm, `…~deb13u1+rpt1` on trixie). **`chromium-browser` is a "transitional dummy package".**
  - labwc is 0.20.2 on trixie (`0.20.2-1~bpo13+1`) and 0.8.4 on bookworm.
  - `wlopm` and `wlr-randr` are in the Pi archive for **bookworm only**. On trixie they come from Debian's own `main` (`deb.debian.org/debian/dists/trixie/main/binary-arm64/Packages.xz`: `wlopm` 0.1.0-1+b1, `wlr-randr` 0.4.1-1, `swayidle` 1.8.0-1+b1). Pi OS normally has both the Debian and Raspberry Pi repositories enabled, so `apt install wlopm wlr-randr swayidle` should work on either release (the default apt sources were **UNVERIFIED** against an image).
- The official kiosk tutorial puts the browser in `~/.config/labwc/autostart`: `chromium <urls> --kiosk --noerrdialogs --disable-infobars --no-first-run --enable-features=OverlayScrollbar --start-maximized &` (https://www.raspberrypi.com/tutorials/how-to-use-a-raspberry-pi-in-kiosk-mode/). The same tutorial suggests the **Overlay File System** (raspi-config → Performance → Overlay FS) for SD-card protection. Note that this conflicts with a persistent Chromium profile unless the profile lives on a writable partition (see §8).

### 3.2 Autostart and flags (each verified in Chromium `main` source)

| Flag | Source | Purpose |
|---|---|---|
| `--kiosk` | `chrome/common/chrome_switches.h:478-479` | Fullscreen, no browser UI ("not Chrome OS kiosk mode") |
| `--noerrdialogs` | `base/base_switches.h:73-74` | Suppress error dialogs |
| `--disable-infobars` | `components/infobars/core/infobars_switches.h:10` | Hide infobars |
| `--no-first-run` | `chrome_switches.h:528` | Skip first-run UI |
| `--disable-pinch` | `components/input/switches.cc:16-17`; read by `IsPinchToZoomEnabled()` (`switches.cc:22-28`), which drops pinch gestures in `content/browser/renderer_host/render_widget_host_view_event_handler.cc:558-564` | "Disables compositor-accelerated touch-screen pinch gestures" |
| `--disable-features=OverscrollHistoryNavigation` | `content/public/common/content_features.cc:789-790` (enabled by default) | Disable swipe-back/forward. **The old `--overscroll-history-navigation=0` switch no longer exists in current source.** |
| `--pull-to-refresh=0` | `content/public/common/content_switches.cc:579-584` | Already "Defaults to disabled". Listed only for completeness. |
| `--user-data-dir=…` | `chrome_switches.h:774-776` | Persistent profile for the pairing cookie and theme cookie |
| `--hide-crash-restore-bubble` | `chrome_switches.h:410-414`; checked in `HasPendingUncleanExit()` (`chrome/browser/ui/startup/startup_browser_creator.cc:1663-1669`) | Suppresses the "Restore pages?" bubble after an unclean exit. The constant is defined for all platforms, although its comment talks about ChromeOS. Belt-and-braces, because `--kiosk` already skips the bubble (see below). Effect on the Pi build is **UNVERIFIED** on a device. |
| `--password-store=basic` | `components/password_manager/core/browser/password_manager_switches.cc:10-13` | Avoid keyring backend detection. Whether it is needed to suppress a keyring prompt on Pi OS is **UNVERIFIED** (community practice). |
| `--check-for-update-interval=31536000` | `chrome_switches.h:176-179` ("Should only be used for testing purposes") | Common trick to suppress update nags. Optional. |
| `--start-maximized` | `chrome_switches.h:718-719` | Matches the official tutorial |
| `--ozone-platform=wayland` | `ui/ozone/public/ozone_switches.cc:10` | Probably unnecessary because the Pi OS Chromium wrapper selects Wayland itself (**UNVERIFIED**) |

`--disable-session-crashed-bubble` appears in many guides, but it is not in current Chromium. GitHub code search of `chromium/chromium` returns 0 hits for both `"disable-session-crashed-bubble"` and `kDisableSessionCrashedBubble`, while the same search does find known switches such as `"disable-pinch"`. When it was removed is **UNVERIFIED**.

**What current source actually does with the "Restore pages?" bubble (Chromium `main`, 2026-10-18):**

- On desktop Linux the bubble is shown only from `AddInfoBarsIfNecessary` (`chrome/browser/ui/startup/infobar_utils.cc:216-224`).
- That function returns early when `--kiosk` is on the command line: *"Do not show any other info bars in Kiosk mode"* (`infobar_utils.cc:103-106,210-214`). **With `--kiosk`, the bubble should not appear.**
- Crash detection reads the profile pref `profile.exit_type`: `"Crashed"` means crashed, and `"Normal"` or `"SessionEnded"` mean clean (`chrome/common/pref_names.h:166-170`, `chrome/browser/sessions/exit_type_service.cc:30-44`).
- `exited_cleanly` is now a *metrics* pref, `user_experience_metrics.stability.exited_cleanly` (`components/metrics/metrics_pref_names.h:194-196`). It is not what triggers the bubble.

The community fix is to patch `exited_cleanly`/`exit_type` in `<profile>/Default/Preferences` before launch, or to delete that file (https://pimylifeup.com/raspberry-pi-kiosk/, https://community.volumio.com/t/how-can-remove-chromium-didnt-shut-down-correctly/7552). On current source, only the `exit_type` part matters. It is redundant with `--kiosk` and `--hide-crash-restore-bubble`, but harmless, so the launcher keeps it as a fallback. Behavior on the Pi's Chromium 155 build, which may carry Debian/RPi patches, is **UNVERIFIED** on a device.

**`~/.config/labwc/autostart`:**

```sh
# Optional OS-level blanking (what raspi-config writes; see 3.4). Keep it longer than the in-app dim.
swayidle -w timeout 1800 'wlopm --off \*' resume 'wlopm --on \*' &
/usr/local/bin/protosrv-kiosk &
```

**`/usr/local/bin/protosrv-kiosk`:**

```sh
#!/bin/sh
SERVER="http://protosrv.local:8000"          # from /etc/protosrv-kiosk.conf in practice
URL="$SERVER/panel"
PROFILE="$HOME/.local/share/protosrv-kiosk"
mkdir -p "$PROFILE"
# Wait for the server so Chromium never shows a net-error page at boot
until curl -fsS -o /dev/null --max-time 2 "$SERVER/healthz"; do sleep 2; done
# Fallback for "Restore pages?" after power loss. --kiosk and --hide-crash-restore-bubble should
# already suppress it on current Chromium (see above). Only "exit_type" is read for this; the
# exited_cleanly substitution is a legacy no-op. UNVERIFIED on the Pi's Chromium 155 build.
sed -i 's/"exited_cleanly":false/"exited_cleanly":true/; s/"exit_type":"[^"]*"/"exit_type":"Normal"/' \
    "$PROFILE/Default/Preferences" 2>/dev/null
while true; do                            # relaunch if Chromium ever exits/crashes
  chromium --kiosk --noerrdialogs --disable-infobars --no-first-run --start-maximized \
    --hide-crash-restore-bubble \
    --user-data-dir="$PROFILE" --password-store=basic \
    --disable-pinch --disable-features=OverscrollHistoryNavigation \
    --check-for-update-interval=31536000 \
    "$URL"
  sleep 2
done
```

An alternative to the curl wait is a local `file:///…/offline.html` that polls `fetch(SERVER + '/healthz', {mode: 'no-cors'})` and redirects when it resolves. It shows a branded "Connecting…" screen instead of a black screen.

### 3.3 Page-level hardening (kiosk pages only)

```html
<html lang="en" translate="no" data-theme="dark" data-theme-key="protosrv_theme_panel">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<meta name="google" content="notranslate">
```

```css
html, body { height: 100dvh; margin: 0; overflow: hidden;      /* layout fits the screen: nothing to scroll */
  overscroll-behavior: none;                                  /* no rubber-band, no scroll chaining */
  -webkit-user-select: none; user-select: none;               /* no text selection on long-press */
  -webkit-touch-callout: none;                                /* Safari only; harmless */
  -webkit-tap-highlight-color: transparent;
  touch-action: pan-x pan-y;                                  /* panning OK, pinch-zoom & double-tap-zoom off */
  cursor: none; }                                             /* touch-only panel */
button, .tile { touch-action: manipulation; }                 /* no double-tap-zoom delay on taps */
.fader input[type=range] { touch-action: none; }              /* we own every gesture on faders */
img, svg { -webkit-user-drag: none; pointer-events: none; }
input, textarea { user-select: text; }
```

```js
addEventListener('contextmenu', (e) => e.preventDefault());   // long-press on touch => contextmenu
addEventListener('dragstart', (e) => e.preventDefault());
```

Why each line:

- `manipulation` = `pan-x pan-y pinch-zoom`. It still **allows pinch** and only removes double-tap zoom and the click delay. To block pinch in CSS you need `pan-x pan-y` or `none` (MDN `touch-action`, https://developer.mozilla.org/en-US/docs/Web/CSS/touch-action). Use `--disable-pinch` as the browser-level backstop.
- Pointer Events spec: canceling a pointer event *"MUST NOT have an effect on whether click, auxclick, or contextmenu are fired"*. Panning **cannot** be suppressed by `preventDefault`; only `touch-action` controls it. The browser fires `pointercancel` before it starts panning (https://w3c.github.io/pointerevents/). This is why faders need `touch-action: none`.
- `overscroll-behavior: none` stops scroll chaining and overscroll effects (https://developer.chrome.com/blog/overscroll-behavior). That 2017 article says `overscroll-behavior-x` blocking swipe navigation was "still being implemented", so use the `--disable-features=OverscrollHistoryNavigation` flag instead.
- Whether desktop Linux Chromium honors `user-scalable=no` / `maximum-scale` in the viewport meta is **UNVERIFIED**. Do not rely on it.
- The Toradex community answer on long-press context menus in Chromium kiosks also recommends suppressing `contextmenu` in the page (https://community.toradex.com/t/press-and-hold-of-buttons-in-chromium-web-visualization/25986).

### 3.4 Screen blanking and dimming

- What raspi-config does: `do_blanking` on labwc appends `swayidle -w timeout 600 'wlopm --off \*' resume 'wlopm --on \*' &` to `~/.config/labwc/autostart` and to `/etc/xdg/labwc-greeter/autostart` (`raspi-config` trixie branch, lines 532-566, 553). The menu path is `2 Display Options > D2 Screen Blanking`. The documented default is 600 s, and you change it by editing `timeout 600` (`audio-display.adoc:185-250`).
- If an HDMI monitor wakes straight back up after blanking ("NO SIGNAL" and then back on), the docs say to append `vc4.force_hotplug=1` to `/boot/firmware/cmdline.txt` to prevent spurious hotplug wakeups (`audio-display.adoc:250-252`). This is an HDMI-specific tip; it is not documented for DSI touch displays.
- `wlr-randr --output HDMI-A-1 --off|--on` turns a display off or on from SSH (`audio-display.adoc:256-273`).
- Brightness on the Touch Display 2 is documented only through the Control Centre GUI (`touch-display-2/about.adoc:559-566`). A sysfs `/sys/class/backlight/*/brightness` path is **UNVERIFIED** for these panels; check with `ls /sys/class/backlight` on the device.

**Recommendation: dim inside the app (works for HDMI and DSI alike), and blank in the OS later or on a schedule.**

- After `dim_after` (default 2 min) the page shows a full-screen overlay: 85–90 % black, with a small slowly-drifting clock or logo. The overlay is a **real hit target**, so the waking tap lands on the overlay and not on a button underneath. Pointer-event `preventDefault` does not cancel `click` (spec, above), so swallowing the tap any other way is unreliable.
- Return the panel to its home page on wake (or after N minutes of idle), so the next person always starts from the same screen.
- The server can push `{"type":"sleep"}` / `{"type":"wake"}` on a schedule, e.g. outside service hours, or wake panels when the admin starts a "service" scene.
- OS-level `swayidle` blanking with a longer timeout (e.g. 30 min) saves the backlight. Whether the touch that wakes the screen through swayidle `resume` is also delivered to Chromium is **UNVERIFIED**. The in-app overlay covers both cases, because it is always up before the OS timeout.

```js
// idle.js - the overlay element is the hit target while asleep
export function idleManager({ overlay, dimAfterMs = 120000, returnAfterMs = null, returnUrl = null } = {}) {
  const html = document.documentElement; let dimT, retT;
  const arm = () => {
    clearTimeout(dimT); dimT = setTimeout(() => { html.dataset.asleep = '1'; }, dimAfterMs);
    if (returnAfterMs && returnUrl) { clearTimeout(retT); retT = setTimeout(() => location.replace(returnUrl), returnAfterMs); }
  };
  overlay.addEventListener('click', () => { html.dataset.asleep = '0'; arm(); });
  for (const t of ['pointerdown', 'keydown']) addEventListener(t, () => { if (html.dataset.asleep !== '1') arm(); }, { capture: true, passive: true });
  arm();
}
```

```css
#sleep { position: fixed; inset: 0; z-index: 1000; background: rgb(0 0 0 / .88); display: none; }
[data-asleep="1"] #sleep { display: grid; place-items: center; }
```

### 3.5 Auto-reconnecting WebSocket, backoff and offline banner

**Facts:**

- On shutdown, uvicorn closes WebSockets with **1012 (Service Restart)** (`uvicorn/protocols/websockets/websockets_impl.py:152-158`, `wsproto_impl.py:206-216`, `websockets_sansio_impl.py:177-187`). A crash or power cut shows up in the browser as 1006.
- htmx-ext-ws 2.0.3, the version FastHTML pins (`core.py:558`):
  - It reconnects **only** on close codes 1006, 1012 and 1013 (`ws.js:253-266`).
  - The default delay is "full-jitter": `random() × 1000 × 2^min(n,6)`, i.e. up to 64 s (`ws.js:26-28,389-402`). That is too slow for a wall panel. You can override it by setting `htmx.config.wsReconnectDelay` to a function (`ws.js:392-394`), but the queueing problem below remains.
  - Messages sent while disconnected are **queued and replayed** on reconnect (`ws.js:176,212-223`). Queued "volume +" commands firing late is unsafe for AV control.
  - The npm `latest` of `htmx-ext-ws` is 2.0.4 (registry, 2026-10-18). FastHTML still pins 2.0.3.
- A dropped Wi-Fi link or a server power cut can leave a socket half-open with no close event. Only a heartbeat detects this.
- **Do not wait for `onclose` after a heartbeat timeout.** When the page calls `ws.close()`, Chromium starts a 60 s timer for the server's close acknowledgement: `kClosingHandshakeTimeoutSeconds = 60` (`net/websockets/websocket_channel.cc:61-62`, armed at `:416-418`). A half-open peer never acknowledges, so `onclose` fires about 60 s later. The client must mark itself offline and reconnect immediately, as `drop()` below does.

**Recommendation:** for the control/state channel, use a ~60-line JSON `LiveSocket` instead of the htmx ws extension. Keep htmx for page and form interactions.

```js
// live.js
export class LiveSocket {
  constructor(url, { onMessage, onStatus, buildId } = {}) {
    Object.assign(this, { url, onMessage, onStatus, buildId, attempt: 0, ws: null, timer: null, hb: null, lastSeen: 0 });
  }
  connect() {
    clearTimeout(this.timer); this.status('connecting');
    const ws = (this.ws = new WebSocket(this.url));
    ws.onopen = () => {
      this.attempt = 0; this.lastSeen = Date.now(); this.status('online');
      ws.send(JSON.stringify({ type: 'hello', buildId: this.buildId }));   // server replies with a full snapshot
      clearInterval(this.hb);
      this.hb = setInterval(() => {                                      // half-open detection
        if (Date.now() - this.lastSeen > 10000) this.drop(ws);           // don't wait for onclose (up to 60 s in Chromium)
        else if (ws.readyState === WebSocket.OPEN) ws.send('{"type":"ping"}');
      }, 4000);
    };
    ws.onmessage = (ev) => {
      this.lastSeen = Date.now();
      const msg = JSON.parse(ev.data);
      if (msg.type === 'pong') return;
      if (msg.type === 'snapshot' && msg.buildId && this.buildId && msg.buildId !== this.buildId) { location.reload(); return; }
      this.onMessage?.(msg);
    };
    ws.onclose = () => this.drop(ws);
    ws.onerror = () => this.drop(ws);
  }
  drop(ws) {                                                           // idempotent: onerror+onclose+heartbeat
    if (ws !== this.ws) return;
    this.ws = null; ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
    try { ws.close(4000, 'client drop'); } catch {}
    clearInterval(this.hb); this.status('offline');
    const base = Math.min(10000, 500 * 2 ** this.attempt++);           // 0.5,1,2,4,8,10,10… s, "equal jitter"
    this.timer = setTimeout(() => this.connect(), base / 2 + Math.random() * base / 2);
  }
  send(obj) {                                                          // never queue control commands
    if (this.ws?.readyState === WebSocket.OPEN) { this.ws.send(JSON.stringify(obj)); return true; }
    return false;
  }
  status(s) { document.documentElement.dataset.conn = s; this.onStatus?.(s); }
}
```

```css
.offline-banner { position: fixed; inset: auto 0 0 0; transform: translateY(100%); transition: transform .2s; }
[data-conn="offline"] .offline-banner, [data-conn="connecting"] .offline-banner { transform: none; }
[data-conn="offline"] .controls { opacity: .45; pointer-events: none; }  /* never let taps silently fail */
```

Server side:

- Answer `hello` with `{"type":"snapshot", "buildId": <app version + git sha>, "state": {...}}`, and answer `ping` with `pong`.
- Broadcast deltas such as `{"type":"state","path":"audio.main.fader","value":0.62}`.
- Show the banner as "Reconnecting to control server…". Separate device chips handle "server up, X32 offline" (§6).

### 3.6 Touch target sizing

- Android/Material: touch targets of *"at least 48dp x 48dp. Larger is even better"* (https://developer.android.com/guide/topics/ui/accessibility/apps).
- WCAG 2.2: 2.5.8 Target Size (Minimum) is 24×24 CSS px (AA); 2.5.5 Target Size (Enhanced) is 44×44 CSS px (AAA) (https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html, https://www.w3.org/WAI/WCAG22/Understanding/target-size-enhanced.html).
- **For a wall panel used by passers-by, design well above these minimums:**
  - Scene tiles at least 120×96 px.
  - Primary buttons at least 64 px tall.
  - Fader thumb at least 56×40 px, with the track at least 280 px long.
  - Keypad keys at least 72 px.
  - At least 12 px gaps.
  - Define `--tap-min: 56px` as a token.

### 3.7 Debouncing double taps

Layer the defenses:

1. Make commands **idempotent** on the server. "Recall scene X" twice has the same result. Volume uses absolute values ("set fader 0.62"), never relative ("+3 dB"), except for explicit nudge buttons, which the server rate-limits.
2. htmx `hx-sync="this:drop"` drops a new request while one is in flight (`htmx.js:4334-4336`). `hx-disabled-elt="this"` disables the button during the request (`htmx.js:3385`).
3. A capture-phase guard ignores a second tap on the same element within 600 ms:

```js
export function guardTaps(root, { lockMs = 600 } = {}) {
  const last = new WeakMap();
  root.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-tap-guard]'); if (!btn) return;
    const now = performance.now();
    if (now - (last.get(btn) ?? -Infinity) < lockMs) { e.preventDefault(); e.stopImmediatePropagation(); return; }
    last.set(btn, now);
  }, true);   // capture: runs before htmx's listeners
}
```

4. Hold-to-confirm (about 800 ms with a progress ring) for destructive or disruptive actions such as "All lights off", "Mute all" or "System shutdown". This also defeats accidental brushes.

### 3.8 Volume slider UX

- **Vertical native range:** Chrome 123+ supports `writing-mode: vertical-lr; direction: rtl` on `<input type=range>`, giving bottom-to-top values (https://developer.chrome.com/blog/vertical-form-controls). Keyboard and ARIA come free. Style the thumb with `::-webkit-slider-thumb`.
- **Optimistic UI:** move the thumb and dB readout immediately on `input`.
- **Throttle sends** to about 20 Hz (50 ms), always with a **trailing send** so the final value is never lost. Send the final value on `pointerup`/`pointercancel`.
- **Ownership while touching:** while the user is touching the fader, and for about 400 ms afterwards, ignore server echoes for that channel. Otherwise the server's state wins (reconciliation). This keeps the thumb from jittering against round-trip latency while still reflecting changes made at the X32 itself.
- **Server side**, keep the latest value per channel and send to the X32 at most once per tick (e.g. every 20 ms), coalescing. Broadcast the confirmed value to every panel.
- The dB readout must use the X32's fader law. That mapping belongs in the OSC research doc and is **not verified here**. The `faderToDb` below is a placeholder.

```js
export function bindFader(input, live, { channel, intervalMs = 50, settleMs = 400 } = {}) {
  let dragging = false, lastSent = 0, pending = null, timer = null, settleUntil = 0;
  const readout = document.querySelector(`[data-readout="${channel}"]`);
  const show = (v) => { input.value = v; const t = faderToDb(v); if (readout) readout.textContent = t; input.setAttribute('aria-valuetext', t); };
  const flush = () => { timer = null; if (pending === null) return;
    live.send({ type: 'set', target: channel, value: pending }); lastSent = performance.now(); pending = null; };
  input.addEventListener('pointerdown', (e) => { dragging = true; input.setPointerCapture(e.pointerId); });
  const end = () => { if (!dragging) return; dragging = false; pending = Number(input.value); flush(); settleUntil = performance.now() + settleMs; };
  input.addEventListener('pointerup', end); input.addEventListener('pointercancel', end);
  input.addEventListener('input', () => {
    const v = Number(input.value); show(v); pending = v;
    const wait = intervalMs - (performance.now() - lastSent);
    if (wait <= 0) flush(); else if (!timer) timer = setTimeout(flush, wait);
  });
  return (v) => { if (!dragging && performance.now() >= settleUntil) show(v); };  // call on server updates
}
export function faderToDb(v) { return v <= 0 ? '-inf dB' : `${(20 * Math.log10(v)).toFixed(1)} dB`; } // PLACEHOLDER
```

```css
.fader input[type=range] { writing-mode: vertical-lr; direction: rtl; height: 320px; width: 64px; touch-action: none; }
```

Optionally cap the panel's maximum volume (`max_fader` per zone in config) so the wall panel cannot push the PA past a safe level. The advanced page can raise the cap.

### 3.9 Burn-in and image retention

- On LCD panels (the Pi Touch Displays are LCD), image retention is usually temporary. Vendors recommend screensavers and power management, not running at maximum brightness, and avoiding static elements fixed in one position for long periods. Some recommend pixel shifting (Elo: https://elosupport.elotouch.com/hc/en-us/articles/31652979962775; MicroTouch: https://help.microtouch.com/lcd-image-retention-/-burn-in; AVIXA Xchange: https://xchange.avixa.org/posts/what-are-the-most-effective-ways-to-prevent-image-retention-on-commercial-lcd-digital-signage). BenQ notes that long exposure can make it permanent (https://www.benq.com/en-ap/support/downloads-faq/faq/product/explanation/signage-faq-00015.html).
- Mitigations for the panel:
  - Dim after 2 min and blank after 30 min (§3.4).
  - The sleep overlay's clock or logo drifts position slowly.
  - Move static chrome (header, status chips) by a couple of pixels every few minutes with a CSS transform on the root container.
  - Avoid large pure-white areas in dark mode.
  - Keep brightness below maximum.
  - Schedule panels off overnight.

---

## 4. Theming (light, dark, system)

### 4.1 Tokens

- `light-dark(a, b)` resolves from the used color scheme, and *"the `color-scheme` must have a value of `light dark`"* for it to work. It is Baseline 2024, since May 2024 (https://developer.mozilla.org/en-US/docs/Web/CSS/color_value/light-dark).
  - The CSS Color 5 spec resolves `light-dark()` from the **element's color scheme**: the first value for `light`, the second for `dark` (https://drafts.csswg.org/css-color-5/, §7). So forcing `color-scheme: dark` (or `light`) on `:root`, as in §4.1's `[data-theme]` rules, picks one side of every `light-dark()`. MDN's "must be `light dark`" wording describes the follow-the-OS case.
- `color-mix()` became Baseline *newly available* on 2023-05-09 and *widely available* on 2025-11-09 (web-features 3.43.0 `color-mix`: Chrome 111, Firefox 113, Safari 16.2). An earlier draft said "widely available since May 2023", which mixed up the two dates.
- Relative color syntax, e.g. `oklch(from var(--accent) calc(l + 0.1) c h)`, is described at https://developer.mozilla.org/en-US/docs/Web/CSS/CSS_colors/Relative_colors. That MDN guide page shows no Baseline banner. However, the feature is **Baseline 2024, newly available since 2024-09-16** (web-features 3.43.0 `relative-color`: Chrome 125, Firefox 128, Safari 18). The kiosk's Chromium 155 supports it. An `@supports` guard is only needed for admin browsers older than that.
- The kiosk runs Chromium 155 and admins use evergreen browsers, so all of this is safe.

```css
:root {
  color-scheme: light dark;                     /* = "system" */
  /* brand inputs (overridden by /brand/theme.css) */
  --brand-accent: #3b82f6; --brand-accent-dark: #60a5fa; --brand-font: system-ui, sans-serif;
  /* semantic tokens */
  --bg:         light-dark(#f5f6f8, #0b0d12);
  --surface:    light-dark(#ffffff, #151922);
  --surface-2:  light-dark(#eceff3, #1e2330);
  --border:     light-dark(#d8dce3, #2a3142);
  --text:       light-dark(#10141d, #e9ecf2);
  --text-muted: light-dark(#5a6375, #9aa3b5);
  --accent:     light-dark(var(--brand-accent), var(--brand-accent-dark));
  --accent-soft: color-mix(in oklch, var(--accent) 18%, transparent);
  --ok:     light-dark(#15803d, #22c55e);
  --warn:   light-dark(#b45309, #f59e0b);
  --danger: light-dark(#b91c1c, #ef4444);
  --radius: 18px; --tap-min: 56px; --gap: 12px;
  font-family: var(--brand-font);
}
:root[data-theme="light"] { color-scheme: light; }
:root[data-theme="dark"]  { color-scheme: dark; }
/* data-theme="system" (or no attribute) keeps "light dark" -> follows prefers-color-scheme */
body { background: var(--bg); color: var(--text); }
```

### 4.2 No flash of the wrong theme

**Recommended: render it on the server.** Read a theme cookie in a FastHTML Beforeware and write `data-theme` to `<html>` through the per-request `htmlkw` copy (`core.py:760`; `htmlkw` and `hdrs` are injectable special params, docstring `core.py:23-37`). Also emit a matching `<meta name="color-scheme">`. The HTML Standard says it exists *"to aid user agents in rendering the page background with the desired color scheme immediately (rather than waiting for all CSS in the page to load)"* (https://html.spec.whatwg.org/multipage/semantics.html#meta-color-scheme). MDN documents the syntax (https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Elements/meta/name/color-scheme) but does not make the before-CSS claim itself. There is **no inline script**, so this is CSP-friendly and there is no flash. Tested (§7):

```python
THEMES = {"light", "dark", "system"}
def theme_before(req, htmlkw, hdrs):
    kiosk = req.url.path.startswith("/panel")
    key = "protosrv_theme_panel" if kiosk else "protosrv_theme_app"
    mode = req.cookies.get(key)
    if mode not in THEMES:                                  # also rejects injection attempts
        mode = panel_default_theme(req) if kiosk else "system"   # panel default from admin config, "dark" by default
    htmlkw.update({"data-theme": mode, "data-theme-key": key, "lang": "en", "translate": "no"})
    hdrs.insert(0, Meta(name="color-scheme", content={"dark": "dark", "light": "light"}.get(mode, "light dark")))
```

Verified results:

- `/panel/gym` with no cookie → `data-theme="dark"`.
- `/admin` with no cookie → `data-theme="system"`.
- `/panel/gym` with only `protosrv_theme_app=light` → still `dark` (the admin's choice does not leak to panels).
- `/panel/gym` with a garbage cookie → falls back to `dark`.

The alternative is the classic inline `<head>` script that reads `localStorage` and sets `data-theme` before first paint. It needs a CSP nonce or hash, and it cannot run before the HTML arrives. With a server that renders every page, the cookie approach is strictly better.

### 4.3 Per-surface defaults and persistence

| Surface | Default | Override stored in | Who can change it |
|---|---|---|---|
| Wall panel main page | **dark** (per-panel `theme` in admin config: dark, light or system) | cookie `protosrv_theme_panel` on that kiosk | Only from the **PIN-gated advanced page**, or by the admin per panel in config. No toggle on the public main page. |
| Advanced panel page | same as the panel | same cookie | advanced page |
| Admin, login, setup, other pages | **system** | cookie `protosrv_theme_app` | any user (toggle in the header) |

Why separate cookies and not shared localStorage: an admin who opens `/panel/gym` on a laptop to test it must see the panel's own default (dark), not their admin preference. A separate key per surface guarantees that. A cookie is used instead of localStorage so the server can render the theme (§4.2). Theme cookies are not sensitive, so they are JS-writable (not HttpOnly) with `SameSite=Lax`.

### 4.4 Theme toggle component

Use a three-way segmented control with `aria-pressed`. Server-render it with the current mode pressed.

```python
def ThemeToggle(mode):
    opt = lambda m, icon, label: Button(icon, Span(label, cls="sr-only"), type="button",
                                        data_theme_option=m, aria_pressed=str(m == mode).lower(), title=label)
    return Div(opt("light", "☀", "Light"), opt("system", "◐", "System"), opt("dark", "☾", "Dark"),
               cls="seg", role="group", aria_label="Theme")
```

```js
// theme.js
const root = document.documentElement;
const SCHEME = { light: 'light', dark: 'dark', system: 'light dark' };
export function setTheme(mode) {
  if (!(mode in SCHEME)) return;
  root.dataset.theme = mode;
  document.querySelector('meta[name="color-scheme"]')?.setAttribute('content', SCHEME[mode]);
  document.cookie = `${root.dataset.themeKey}=${mode}; Path=/; Max-Age=31536000; SameSite=Lax`;
  document.querySelectorAll('[data-theme-option]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.themeOption === mode)));
}
document.addEventListener('click', (e) => { const b = e.target.closest('[data-theme-option]'); if (b) setTheme(b.dataset.themeOption); });
```

---

## 5. White-labeling

**Principles:**

1. **The code is brand-neutral.**
   - The package, module, CLI, env-var prefix and default UI strings are generic (e.g. product "Control Server", `protosrv` only as an internal codename if you wish).
   - The built-in default brand is neutral ("Control Panel", grey/blue accent, system font).
   - No org names, logos or colours in `src/`.
   - Add a test that greps `src/` and the templates for a denylist (the organisation's name and abbreviations, its accent hex) and fails CI.
2. **Brand is instance data.** It lives in the instance data dir next to the DB and secrets, never in the package. Upgrades never touch it. A second org ships a different data dir, nothing else.
3. **Config-driven.** One `config.toml` is validated with pydantic-settings. `TomlConfigSettingsSource` exists in pydantic-settings 2.16.0 (`pydantic_settings/sources/providers/toml.py:32`). Env vars override for secrets and paths.

**Data dir:**

- `$PROTOSRV_DATA_DIR`. Under systemd, use `StateDirectory=protosrv`. systemd creates `/var/lib/protosrv`, owned by `User=`, and exports `$STATE_DIRECTORY` (https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html).
- For development, default to `./instance/` (git-ignored).

```text
$PROTOSRV_DATA_DIR/
  config.toml
  protosrv.db                      # SQLite: users, sessions, panels, pins, audit, scenes
  brand/
    logo.svg  logo-dark.svg  favicon.svg  apple-touch-icon.png
    fonts/Inter-Variable.woff2
  secrets/                     # 0700; files 0600
    session_key  pin_pepper  setup_token(first run only)
```

**`config.toml` (brand section):**

```toml
[brand]
org_name      = "Riverside Hall"
product_name  = "Riverside Control"
short_name    = "Riverside"               # PWA/manifest, tight headers
logo          = "brand/logo.svg"          # relative to data dir
logo_dark     = "brand/logo-dark.svg"     # optional
favicon       = "brand/favicon.svg"
accent        = "#C8102E"                 # validated ^#[0-9a-fA-F]{6}$
accent_dark   = "#FF5A6A"                 # optional; lighter variant for dark mode
font_family   = "Inter"
font_files    = ["brand/fonts/Inter-Variable.woff2"]
support_text  = "Need help? Call the AV team at x123"
```

**Serving:**

- `GET /brand/theme.css` is generated from config: `:root{--brand-accent:…;--brand-accent-dark:…;--brand-font:"Inter",system-ui,sans-serif}` plus the `@font-face` rules. Serve it with an `ETag` and `Cache-Control: no-cache`. Values are **validated, never interpolated raw**, so the CSS cannot be injected. Being an external stylesheet, it keeps CSP `style-src 'self'` viable.
- `GET /brand/<file>` uses `StaticFiles(directory=data_dir/"brand")`. Add a content-hash query string for cache busting.
- `GET /manifest.webmanifest` is generated (name, short_name, theme_color, icons).
- The page `<title>`, header and login screen use `brand.product_name` and `brand.org_name`.
- On save, compute WCAG contrast for `accent` against white and black. Pick `--accent-contrast` (the text colour on accent fills) server-side and warn the admin if the contrast is below 4.5:1.
- Self-host fonts (woff2). **No Google Fonts or other CDNs at runtime**: panels may have no internet, and it avoids third-party requests.
- QSC's UCI best-practice article also starts from the customer's branding guidelines (colours, fonts, logo rules) and recommends reusable style classes/templates (https://blogs.qsc.com/systems/fr/2022/03/15/best-practices-for-building-ucis-in-q-sys/). This matches a token-based design.

---

## 6. Touch UI design patterns for AV control panels

Sources are thin, because vendor UI guidelines are mostly gated or in proprietary tools:

- QSC recommends:
  - Map user functions and flow before layout.
  - Show context-specific pages so only the relevant controls appear.
  - Use templated CSS styles for consistency.
  - Lean on an established framework such as Material Design for sizing and type (QSC blog, above).
- An AV Technology column argues:
  - Any AV function should be reachable in **no more than three touches**.
  - Not every controllable function needs a button.
  - Panels should look consistent and template-driven.
  - Endless page flips, menus and pop-ups should be avoided (https://www.avnetwork.com/avt-blogs/2092).

The concrete patterns below are design synthesis (not sourced claims), consistent with those sources and with §3.6.

1. **Home equals the 90 % case.** A single screen with lighting scene tiles and master volume. No navigation is needed for normal use. "Advanced" is a small, labelled gear in a corner, behind the PIN.
2. **Scene tiles.**
   - A 2×3 or 3×2 grid of large rounded tiles (at least 120×96 px), each with an icon and a short label ("Stage", "Sports", "Cleaning", "Off").
   - **Active state** is driven by **device feedback, not the press**: an accent fill, a check badge and "Active" text, never colour alone.
   - Use three visual states:
     - *idle*
     - *pending* (tapped, waiting for QLC+ confirmation: pulsing outline or spinner, 1–2 s timeout, then an error toast)
     - *active*
   - Pressed state: `transform: scale(.97)` plus darker fill, so the UI responds within 100 ms even before the network does.
3. **Vertical faders.**
   - A tall track (at least 280 px) with a large grippy thumb.
   - A **numeric dB readout** above the fader, which updates live while dragging.
   - The zone **label** below.
   - Unity (0 dB) and max-cap tick marks on the track.
   - A level meter beside the track is optional (X32 meters are a later feature).
   - The fader dims, with a lock icon, when its device is offline.
4. **Mute buttons** sit directly under each fader, full fader width, at least 56 px tall.
   - Muted: solid red/danger fill, a crossed-speaker icon and the text **"MUTED"**.
   - Unmuted: neutral outline.
   - When muted, also dim the fader track, so a muted zone with the fader up never looks "on".
5. **Connection status chips** in the header, e.g. `● Lights` `● Sound` `● Server`.
   - Green dot plus "Connected".
   - Amber plus "Reconnecting…".
   - Red plus "Offline" with a tap-for-details popover (advanced page only).
   - Never colour alone: include text or an icon.
   - A global offline banner covers loss of the server connection (§3.5).
6. **One-touch macros with confirmation** for big actions ("Start Event": lights to Stage and audio unmuted at preset levels; "Shut Down"). Use hold-to-confirm for anything disruptive.
7. **Consistency and restraint.**
   - One accent colour.
   - Large type: labels at least 18 px, readouts at least 24 px, tabular numerals.
   - No hidden gestures (no swipes required).
   - Same position for "Home" and "Exit Advanced" on every page.
   - The idle return to Home (§3.4) resets the panel for the next person.
8. **Advanced page layout:**
   - Tabs or segments for "Lighting" and "Audio".
   - Per-zone faders in a horizontal row.
   - More scenes.
   - A countdown chip ("Returns in 1:42") and a prominent **Exit**.
   - The theme toggle (§4.3) lives here.
9. **Dark-first visuals for panels.**
   - Near-black background (`#0b0d12`) with slightly raised surfaces.
   - Avoid pure `#000` next to bright accents (halo on cheap LCDs).
   - Soft 16–20 px radii.
   - Subtle 120–180 ms transitions; respect `prefers-reduced-motion`.

---

## 7. Prototype verification log and FastHTML gotchas

Prototype files are in a scratch directory (`<scratch>/proto/`, not committed). Results with FastHTML 0.14.13, Starlette 1.9.0, pwdlib 0.3.1, argon2-cffi 25.1.0:

**Login and admin session:**

- Unauthenticated `/admin` → `303 /login` (Beforeware guard).
- POST with `Sec-Fetch-Site: cross-site` → **403**. POST with `Origin: http://evil.example` → **403**. Same-origin POST → passes to the handler.
- Failures 1–5 → 401. The 6th → **429, `Retry-After: 1`**.
- Successful htmx login → `200` with `HX-Redirect: /admin`. Cookie: `protosrv_session=…; path=/; Max-Age=43200; httponly; samesite=strict`. The prototype app was configured with `same_site="strict"`. With the §1.2 snippet's `same_site="lax"`, the header reads `samesite=lax` (re-verified).
- WebSocket results below come from `TestClient`. Under real uvicorn, a pre-accept close becomes an HTTP 403 handshake rejection, and the browser sees 1006, not 1008 (§1.3).
- After logout, replaying the old cookie (session_version variant) → `303 /login`.

**PIN elevation:**

- `/panel/gym/advanced` without PIN → redirect. Wrong PIN → 401. Right PIN → redirect to advanced, then 200. Another panel's advanced page → not elevated.

**WebSocket origin check:**

- `Origin: http://evil.example` → closed with **1008**. Same origin → messages flow.

**FastAPI + FastHTML composition and theming:**

- With FastAPI as the outer app (SessionMiddleware + TrustedHostMiddleware) and FastHTML mounted with `sess_cls=None`, the session is shared across both. A bad Host → **400**.
- Theme Beforeware gives the per-surface results listed in §4.2.

**Gotchas found in FastHTML source:**

1. **Param resolution order.** Handler params are looked up in *path, cookie, header, query, then form* (`core.py:21`). A param named `pin` or `password` could therefore be filled from a **query string or cookie**. For security-sensitive input, read `await req.form()` explicitly (as above) or use a dataclass body.
2. **Name prefixes.** `'session'.startswith(arg.lower())` and `'request'.startswith(arg.lower())` (`core.py:265,270-271`) mean unannotated params named `s`, `se`, `ses`, `r`, `re`… are injected as the session or request.
3. **No Beforeware on WebSockets** (`_ws_endp`, `core.py:345-365`). Authenticate in the `conn` callback. Session data there is read-only (no `Set-Cookie` path).
4. **Default headers pull CDN scripts.** These are `htmx.org@2.0.7`, `fasthtml-js@1.0.12`, `surreal@main` and `css-scope-inline@main` from jsDelivr (`core.py:567-571,613-623`). Use `default_hdrs=False` and serve vendored copies. npm `htmx.org` latest 2.x is **2.0.11**; `4.0.0` is on the `next` tag (2026-08-28). FastHTML's own comment says `fhjsscr` is untested with htmx 4 (`core.py:621`), so stay on htmx 2.x for v1.
5. **`canonical=True` default** emits `<link rel="canonical" href="https://…">` (observed in the test output). Set `canonical=False` for a LAN app.
6. **Session defaults** are a 365-day cookie and `.sesskey` in the current directory (`core.py:576-583,683-706`). Override both (§1.2).
7. htmx security config to set in `<meta name="htmx-config">`:
   - `selfRequestsOnly: true` (already the default, `htmx.js:241`).
   - `allowEval: false` (line 154), which disables `hx-on` and `js:` values.
   - `includeIndicatorStyles: false` (line 118) so htmx injects no inline `<style>`.
   - `allowScriptTags: false` (line 160) if no swapped fragment needs scripts.
   - Then a CSP of `default-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'` is feasible. Add `style-src 'self' 'unsafe-inline'` only if FT components emit `style=` attributes.

---

## 8. Open questions and UNVERIFIED items

- Does the kiosk run the Overlay File System? If so, the Chromium profile (pairing cookie, theme cookie) needs a writable location. Alternatively, re-pair on every boot (bad), or put the panel credential in a root-owned file read by the launcher. Decide before building pairing.
- `--password-store=basic`, `--ozone-platform=wayland` and the Preferences `sed` crash-bubble fix: community practice, untested on Chromium 155 / labwc 0.20.
- Removal of `--disable-session-crashed-bubble`: inferred from its absence in GitHub code search.
- Whether desktop Chromium honors viewport `user-scalable=no`. Mitigated by `--disable-pinch` plus `touch-action`.
- Whether the touch that wakes the screen through swayidle/wlopm reaches the page. Mitigated by the in-app overlay.
- The Touch Display 2 backlight sysfs path, for OS-level dimming.
- Chrome Local Network Access (Chrome 142+): now confirmed from the Chrome for Developers blog. How it treats DNS-rebinding pages was not checked.
- Whether `--kiosk` / `--hide-crash-restore-bubble` suppress "Restore pages?" on the Pi's patched Chromium 155 build. Source analysis says yes; not tested on a device.
- NIST 100-failure disable: decide whether admin accounts get a hard disable, or whether the deviation is documented (§1.4).
- The X32 fader-law dB mapping for the readout. Defer to the OSC research doc.
- Where the server runs (Pi or mini-PC). This decides the argon2 profile (§1.1) and the hash concurrency limit.

---

## Sources

**Installed source (scratch venv, `site-packages/…`):**
- `starlette/middleware/sessions.py:16-91`
- `starlette/middleware/trustedhost.py:13-43`
- `fasthtml/core.py:21,23-39,255-275,324-327,345-365,547-571,576-583,613-623,683-706,752-768,1005-1017`
- `argon2/profiles.py:20-79`, `argon2/_password_hasher.py:15-26,83`
- `pwdlib/_hash.py:35-127`, `pwdlib/hashers/argon2.py:24-51`
- `uvicorn/protocols/websockets/websockets_impl.py:152-158`, `wsproto_impl.py:206-216`, `websockets_sansio_impl.py:177-187`
- `pydantic_settings/sources/providers/toml.py:32`

**Fetched JS:**
- `htmx-ext-ws@2.0.3/ws.js` lines 26-28, 176, 212-223, 253-266, 389-402
- `htmx.org@2.0.7/dist/htmx.js` lines 118, 154, 160, 241, 3385, 3693, 4334-4336

**Chromium `main` (raw.githubusercontent.com/chromium/chromium/main/…, 2026-10-18):**
- `chrome/common/chrome_switches.h`
- `base/base_switches.h`
- `components/input/switches.cc`
- `components/infobars/core/infobars_switches.h`
- `components/password_manager/core/browser/password_manager_switches.cc`
- `content/public/common/content_features.cc`
- `content/public/common/content_switches.cc`
- `ui/ozone/public/ozone_switches.cc`

**Raspberry Pi:**
- `github.com/raspberrypi/documentation` @ `ddea98e`: `computers/configuration/audio-display.adoc`, `computers/configuration/localisation.adoc`, `accessories/touch-display-2/about.adoc`
- `github.com/RPi-Distro/raspi-config` (trixie) `raspi-config:532-566`
- `archive.raspberrypi.com/debian/dists/{bookworm,trixie}/main/binary-arm64/Packages.gz`
- https://www.raspberrypi.com/tutorials/how-to-use-a-raspberry-pi-in-kiosk-mode/

**OWASP:**
- Password Storage: https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html
- Session Management: https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html
- CSRF: https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html
- Authentication: https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html
- ASVS 5.0 (`github.com/OWASP/ASVS` `5.0/en/0x12-V3…`, `0x15-V6…`, `0x16-V7…`, commit of 2026-07-28)

**NIST:** SP 800-63B-4: https://pages.nist.gov/800-63-4/sp800-63b.html

**CSRF background:**
- Filippo Valsorda: https://words.filippo.io/csrf/
- Go `net/http.CrossOriginProtection`: https://pkg.go.dev/net/http#CrossOriginProtection

**Libraries and frameworks:**
- FastAPI password hashing tutorial: https://fastapi.tiangolo.com/tutorial/security/oauth2-jwt/
- argon2-cffi changelog: https://github.com/hynek/argon2-cffi/blob/main/CHANGELOG.md
- htmx docs: https://htmx.org/docs/
- PyPI JSON API (versions), npm registry `htmx.org`

**MDN and Chrome:**
- MDN: `Sec-Fetch-Site`, `touch-action`, `user-select`, `light-dark()`, `color-mix()`, relative colors, `<meta name="color-scheme">`
- Chrome for Developers: overscroll-behavior (2017), vertical form controls

**Standards:**
- W3C Pointer Events: https://w3c.github.io/pointerevents/
- WCAG 2.2 Understanding 2.5.5 / 2.5.8
- Android accessibility (48dp): https://developer.android.com/guide/topics/ui/accessibility/apps
- systemd.exec: https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html
- Jenkins Linux install (unlock): https://www.jenkins.io/doc/book/installing/linux/

**Kiosk community sources:**
- https://pimylifeup.com/raspberry-pi-kiosk/
- https://community.volumio.com/t/how-can-remove-chromium-didnt-shut-down-correctly/7552
- https://community.toradex.com/t/press-and-hold-of-buttons-in-chromium-web-visualization/25986

**Display retention:**
- Elo: https://elosupport.elotouch.com/hc/en-us/articles/31652979962775
- MicroTouch: https://help.microtouch.com/lcd-image-retention-/-burn-in
- AVIXA Xchange: https://xchange.avixa.org/posts/what-are-the-most-effective-ways-to-prevent-image-retention-on-commercial-lcd-digital-signage
- BenQ: https://www.benq.com/en-ap/support/downloads-faq/faq/product/explanation/signage-faq-00015.html

**AV UI:**
- QSC UCI best practices: https://blogs.qsc.com/systems/fr/2022/03/15/best-practices-for-building-ucis-in-q-sys/
- AV Technology "AV Touch Panels are Out of Control": https://www.avnetwork.com/avt-blogs/2092

**Chrome LNA:** primary source https://developer.chrome.com/blog/local-network-access. Secondary: https://blog.openreplay.com/chrome-local-network-access-lna-permission/

**Added during verification (2026-10-18):**
- Chromium `main`:
  - `chrome/common/chrome_switches.h:410-414,774-776`
  - `chrome/browser/ui/startup/infobar_utils.cc:103-106,210-224`
  - `chrome/browser/ui/startup/startup_browser_creator.cc:1663-1669`
  - `chrome/common/pref_names.h:166-170`
  - `chrome/browser/sessions/exit_type_service.cc:30-44`
  - `components/metrics/metrics_pref_names.h:194-196`
  - `components/input/switches.cc:22-28`
  - `content/browser/renderer_host/render_widget_host_view_event_handler.cc:558-564`
  - `net/websockets/websocket_channel.cc:61-62,416-418`
- uvicorn 0.54.0 `uvicorn/protocols/websockets/websockets_sansio_impl.py:462-470` (close before accept becomes HTTP 403)
- Go `src/net/http/csrf.go:130-171` (release-branch.go1.25)
- Cookie lifetime cap:
  - https://developer.chrome.com/blog/cookie-max-age-expires
  - draft-ietf-httpbis-rfc6265bis-20 §5.5
- HTML Standard, `<meta name="color-scheme">`: https://html.spec.whatwg.org/multipage/semantics.html#meta-color-scheme
- CSS Color 5 §7 `light-dark()`: https://drafts.csswg.org/css-color-5/#light-dark
- web-features 3.43.0 `data.json` (Baseline dates for `light-dark`, `color-mix` and `relative-color`), from unpkg
- Debian trixie `main/binary-arm64/Packages.xz` (deb.debian.org)
- Raspberry Pi OS Trixie announcement: https://www.raspberrypi.com/news/trixie-the-new-version-of-raspberry-pi-os/
- npm registry `htmx-ext-ws` (dist-tags)

---

## Verification log

An adversarial fact-check ran on 2026-10-18. Every load-bearing claim was re-checked against primary sources: installed package source, vendor repositories, specs and official docs. Where possible, the claim was also re-run in a fresh scratch venv (`<scratch>/verify-security/.venv`: FastHTML 0.14.13, Starlette 1.9.0, FastAPI 0.146.0, pwdlib 0.3.1, argon2-cffi 25.1.0, bcrypt 5.0.0, uvicorn 0.54.0, limits 5.8.0, pydantic-settings 2.16.0). The prototype in `verify-security/scripts/t_proto.py` re-implements the §1–§4 snippets verbatim. The JS snippets were syntax-checked with `node --check`. The patched `LiveSocket` was simulated against a fake half-open socket (`verify-security/js/sim_live.mjs`). Paths like `site-packages/…` refer to that venv. Status: **confirmed** (checked against the source), **corrected** (the doc was wrong or imprecise and has been fixed in place), **unverified** (could not be confirmed).

| # | Claim | Status | Source / evidence |
|---|---|---|---|
| 1 | PyPI latest and dates: argon2-cffi 25.1.0 (2025-06-03), pwdlib 0.3.1 (2026-08-12, Python ≥3.10, `argon2` extra needs argon2-cffi≥23.1.0), bcrypt 5.0.0 (2025-09-25), passlib 1.7.4 (2020-10-08) | confirmed | `https://pypi.org/pypi/<pkg>/json` |
| 2 | FastHTML 0.14.13, Starlette 1.9.0, limits 5.8.0, slowapi 0.1.10, pydantic-settings 2.16.0 | confirmed | PyPI JSON; `uv pip list` |
| 3 | `RFC_9106_LOW_MEMORY` = Argon2id t=3, m=65536, p=4, hash 32, salt 16; `get_default_parameters()` returns it | confirmed | `argon2/profiles.py:20-34,48-57` |
| 4 | argon2-cffi defaults switched to RFC 9106 low-memory in 21.2.0 | confirmed | `argon2/_password_hasher.py:82-83` |
| 5 | `PasswordHash.recommended()` = `cls((Argon2Hasher(),))`; `Argon2Hasher` wraps argon2 defaults | confirmed | `pwdlib/_hash.py:34-49`, `pwdlib/hashers/argon2.py:24-51` |
| 6 | `verify_and_update(password, hash)` → `(valid, new_hash)`; upgrades m=19456,t=2,p=1 → m=65536,t=3,p=4 | confirmed | `pwdlib/_hash.py:96-127`; re-run |
| 7 | bcrypt 5.0.0 raises `ValueError` above 72 bytes | confirmed | re-run: `ValueError: password cannot be longer than 72 bytes…` |
| 8 | Verify timings of about 52 ms (default) and 22 ms (OWASP-min) | corrected | re-run on the same CPU: 50.5 ms / 16.9 ms. Text now says 50–52 / 17–22 ms |
| 9 | OWASP: Argon2id min m=19 MiB, t=2, p=1; bcrypt work factor ≥10, 72-byte limit | confirmed | `OWASP/CheatSheetSeries` `Password_Storage_Cheat_Sheet.md:11,13,113` |
| 10 | FastAPI tutorial uses `uv add "pwdlib[argon2]"`, `PasswordHash.recommended()`, `DUMMY_HASH` | confirmed | `fastapi/fastapi` `docs/en/docs/tutorial/security/oauth2-jwt.md:67-80`; `docs_src/security/tutorial004_an_py310.py:49-51` |
| 11 | `anyio.to_thread.run_sync(..., limiter=CapacityLimiter)` | confirmed | `inspect.signature` in venv |
| 12 | FastHTML runs sync handlers in a threadpool | confirmed | `fasthtml/core.py:330-331` |
| 13 | NIST 800-63B-4: 15-char min (single-factor, SHALL), ≥64 max (SHOULD), no composition rules (SHALL NOT), blocklist (SHALL), no periodic change (SHALL NOT) | confirmed | https://pages.nist.gov/800-63-4/sp800-63b.html (page timestamp 2025-08-26) |
| 14 | ASVS 6.2.1 / 6.2.9 / 6.2.10 wording | confirmed | `OWASP/ASVS` master (2026-10-15) `5.0/en/0x15-V6-Authentication.md` |
| 15 | ASVS 6.2.12 cited for the bundled common-password list | corrected | 6.2.12 is *breached* passwords (L2). The bundled top-3000 list is 6.2.4 (L1). Added 6.2.5 and 6.2.8 |
| 16 | Starlette `SessionMiddleware`: signer (l.30), httponly always (34), secure only if `https_only` (35-36), samesite lax (24), 14-day max_age (22), runs on websocket (43), logout = expired cookie (79-88) | confirmed | `starlette/middleware/sessions.py` (1.9.0) |
| 17 | FastHTML defaults `session_cookie='session_'`, 365-day `max_age`, `same_site='lax'`, `sess_https_only=False`, `.sesskey`; `get_key()` writes a uuid4 to CWD | confirmed | `fasthtml/core.py:683-706,576-583` |
| 18 | OWASP Session Mgmt: regenerate ID on privilege change; server-side invalidation; 2–5 / 15–30 min idle; `Strict` preferred, `Lax` acceptable; `__Host-` | confirmed | `Session_Management_Cheat_Sheet.md:149,157,275,311,313-317` |
| 19 | ASVS 7.2.4, 7.3.1/7.3.2, 7.4.1 (quoted text), 7.4.2, 7.4.5 | confirmed | `5.0/en/0x16-V7-Session-Management.md` |
| 20 | `secrets.token_urlsafe(32)` is 43 chars | confirmed | re-run |
| 21 | FastAPI outer app + mounted FastHTML (`sess_cls=None`) share the session; `/api` routes take precedence; bad Host → 400 | confirmed | re-run (`t_proto.py`) |
| 22 | FastHTML `sess` reads `scope['session']`; Beforeware only on HTTP routes; WS endpoints have no `before` | confirmed | `fasthtml/core.py:265,271,345-365,752-768` |
| 23 | `Sec-Fetch-Site` is sent only to potentially trustworthy URLs | confirmed | Fetch Metadata spec, "append the Fetch metadata headers" (https://w3c.github.io/webappsec-fetch-metadata/); `mdn/content` `…/headers/sec-fetch-site/index.md:16` |
| 24 | Valsorda quote "not for HTTPS→HTTP or HTTP→HTTP requests" and the 5-step algorithm | confirmed | https://words.filippo.io/csrf/ |
| 25 | Go 1.25 `CrossOriginProtection` implements the same algorithm | confirmed | `golang/go` `release-branch.go1.25` `src/net/http/csrf.go:130-171` (checks are reordered but equivalent) |
| 26 | OWASP CSRF: Sec-Fetch-Site primary, Origin fallback mandatory, custom headers rely on preflight, SameSite = defense in depth, missing/`null` Origin is not proof | confirmed | `Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.md:171,175,192,318,468` |
| 27 | Middleware allowing a request with no `Origin` and no `Sec-Fetch-Site` | corrected (caveat added) | Allowed by Go/Valsorda, but the OWASP cheat sheet (l.468) says reject. Caveat added in §1.3 |
| 28 | ASVS 3.5.1 accepts non-CORS-safelisted headers (line 62) | confirmed | `5.0/en/0x12-V3-Web-Frontend-Security.md:62` (master; same text as the cited commit) |
| 29 | htmx 2.0.7: `HX-Request: true` (l.3693), `selfRequestsOnly: true` (241), `allowEval` (154), `includeIndicatorStyles` (118), `allowScriptTags` (160), `hx-disabled-elt` (3385), `hx-sync` drop (4334-4336) | confirmed | fresh download `cdn.jsdelivr.net/npm/htmx.org@2.0.7/dist/htmx.js` |
| 30 | `allowEval:false` disables `hx-on` and `js:` values | confirmed | `htmx.js:2889-2897` (hx-on → `maybeEval`), `3928-3937` (`js:`), `3964-3965` |
| 31 | htmx docs suggest `hx-headers` for CSRF tokens | confirmed | `bigskysoftware/htmx` `www/content/docs.md:1720-1727` |
| 32 | `TrustedHostMiddleware` covers http and websocket scopes | confirmed | `starlette/middleware/trustedhost.py:32-36` (class spans l.13-66) |
| 33 | Chrome 142 Local Network Access prompt | confirmed (upgraded from secondary) | https://developer.chrome.com/blog/local-network-access ("launching in Chrome 142") |
| 34 | OriginCheckMiddleware: cross-site SFS → 403, foreign Origin → 403, same origin passes, foreign-Origin WS → 1008, same-origin WS works | confirmed (TestClient) | re-run |
| 35 | "Foreign-Origin WebSocket → closed with 1008" in production | corrected | uvicorn turns a pre-accept `websocket.close` into an HTTP 403 rejection (`websockets_sansio_impl.py:462-470`), so the browser sees 1006 |
| 36 | FastHTML adds `cors_allow` (`allow_origins=['*']`) only in notebooks | confirmed | `fasthtml/core.py:626,695-699` |
| 37 | OWASP Authentication: counter tied to the account, exponential lockout, lockout-as-DoS, generic errors, timing | confirmed | `Authentication_Cheat_Sheet.md:146-160,269-279` |
| 38 | "Never lock out permanently (stay under the NIST cap of 100)" | corrected | NIST requires the 100 cap to be enforced *by disabling the authenticator* ("…to no more than 100 by disabling that authenticator"). Backoff is only an additional technique. Fixed in §0 and §1.4 |
| 39 | ASVS 6.1.1 / 6.3.1 / 6.3.2 wording | confirmed | `0x15-V6-Authentication.md` |
| 40 | Login throttle: failures 1–5 → 401, 6th → 429 `Retry-After: 1`; htmx login → 200 + `HX-Redirect: /admin` | confirmed | re-run |
| 41 | `limits` `MovingWindowRateLimiter` + `MemoryStorage` works | confirmed | re-run (3/minute → `[T,T,T,F,F]`) |
| 42 | FastHTML `Redirect` sends HX-Redirect for htmx requests, 303 otherwise | confirmed | `fasthtml/core.py:533-538` |
| 43 | Jenkins writes `/var/lib/jenkins/secrets/initialAdminPassword` | confirmed | https://www.jenkins.io/doc/book/installing/linux/ |
| 44 | FastHTML per-route `before=` | confirmed | `fasthtml/core.py:767-768` |
| 45 | Pairing cookie `Max-Age=10y` | corrected | Chrome caps expiry at 400 days since M104 (https://developer.chrome.com/blog/cookie-max-age-expires); RFC 6265bis-20 §5.5. Now 34560000 s with a sliding refresh |
| 46 | `--incognito` at `chrome_switches.h:441-443` | confirmed | Chromium `main` |
| 47 | OWASP pepper quote | confirmed | `Password_Storage_Cheat_Sheet.md:62` |
| 48 | PIN math: 10⁶ × 22 ms ≈ 6 h; 30 s doubling to a 15 min cap; 96 guesses/day; ≈52 days (4 digits), ≈14 years (6 digits) | confirmed | arithmetic; `Throttle(base=30)` re-run gives 30, 60, 120, 240, 480, 900, 900 |
| 49 | Pi docs: labwc default since Bookworm (localisation.adoc:292); X11 not recommended (294-302) | confirmed | `raspberrypi/documentation@ddea98e` (2026-10-13) |
| 50 | Trixie shipped October 2025 | confirmed (primary) | raspberrypi.com news post, `datePublished` 2025-10-02 |
| 51 | Pi archive: `chromium` 155.0.8059.79; `chromium-browser` "transitional dummy package"; labwc 0.20.2 (trixie) / 0.8.4 (bookworm) | confirmed | `archive.raspberrypi.com/debian/dists/{bookworm,trixie}/main/binary-arm64/Packages.gz` (2026-10-18) |
| 52 | `wlopm` and `wlr-randr` are in the Pi archive (both releases) | corrected | Pi archive for bookworm only. On trixie they come from Debian `main` (`wlopm` 0.1.0-1+b1, `wlr-randr` 0.4.1-1) |
| 53 | Official kiosk tutorial command line, `~/.config/labwc/autostart`, Overlay FS under Performance Options | confirmed | https://www.raspberrypi.com/tutorials/how-to-use-a-raspberry-pi-in-kiosk-mode/ |
| 54 | Chromium switch locations: `--kiosk` 478-479, `--noerrdialogs` base 73-74, `--disable-infobars` 10, `--no-first-run` 528, `--disable-pinch` 16-17, `OverscrollHistoryNavigation` 789-790 (enabled by default), `--pull-to-refresh` 579-584, `--password-store` 10-13, `--check-for-update-interval` 176-179, `--start-maximized` 718-719, `--ozone-platform` 10 | confirmed | raw `chromium/chromium` `main` files, 2026-10-18 |
| 55 | Each switch in the table is actually consumed (not a dead constant) | confirmed | code search: `kDisableInfoBars` → `infobar_manager.cc`; `kCheckForUpdateIntervalSec` → `upgrade_detector*.cc`; `kDisablePinch` → `IsPinchToZoomEnabled()` → `render_widget_host_view_event_handler.cc:558-564` |
| 56 | `--overscroll-history-navigation` switch no longer exists | confirmed | absent from `content/public/common/content_switches.{h,cc}` (main) |
| 57 | `--disable-session-crashed-bubble` removed | confirmed absent (removal date unverified) | GitHub code search: 0 hits for the string and for `kDisableSessionCrashedBubble` |
| 58 | "Restore pages?" handling | corrected (expanded) | `--kiosk` skips the bubble (`infobar_utils.cc:210-214`); `--hide-crash-restore-bubble` exists (`chrome_switches.h:410-414`); the trigger is `profile.exit_type` (`pref_names.h:166-170`), and `exited_cleanly` is now a metrics pref (`metrics_pref_names.h:194-196`) |
| 59 | `--password-store=basic` needed to avoid a keyring prompt on Pi OS | unverified | community practice only |
| 60 | `--ozone-platform=wayland` unnecessary on Pi OS | unverified | the Pi wrapper (`rpi-chromium-mods`) was not inspected |
| 61 | Preferences `sed` fix works on Chromium 155 | unverified | no device test; source says only `exit_type` matters |
| 62 | `manipulation` = `pan-x pan-y pinch-zoom` | confirmed | `mdn/content` `…/properties/touch-action/index.md:57-58` |
| 63 | Pointer Events: preventDefault does not affect click/auxclick/contextmenu; panning is not a cancellable default action; `pointercancel` precedes panning | confirmed | https://w3c.github.io/pointerevents/ |
| 64 | Chrome overscroll-behavior post (2017): `overscroll-behavior-x` to block navigation "still being implemented" | confirmed | https://developer.chrome.com/blog/overscroll-behavior (last updated 2017-11-14) |
| 65 | Desktop Chromium honors viewport `user-scalable=no` | unverified | not tested |
| 66 | Toradex answer suppresses `contextmenu` | confirmed | community.toradex.com thread 25986 |
| 67 | raspi-config `do_blanking` appends `swayidle -w timeout 600 'wlopm --off \*' …` to the user and greeter autostart; menu `2 Display Options > D2 Screen Blanking` | confirmed | `RPi-Distro/raspi-config` trixie (`293f4bb`, 2026-10-05) l.532-566, 553, 555 |
| 68 | Default 600 s; edit `timeout 600` | confirmed | `audio-display.adoc:185-246` |
| 69 | `vc4.force_hotplug=1` prevents spurious wakeups | corrected (scope) | `audio-display.adoc:250-252`: this is an HDMI-monitor tip |
| 70 | `wlr-randr --output HDMI-A-1 --off/--on` | confirmed | `audio-display.adoc:255-273` |
| 71 | Touch Display 2 brightness documented only via Control Centre | confirmed | `touch-display-2/about.adoc:559-566` |
| 72 | Touch Display 2 sysfs backlight path | unverified | needs a device |
| 73 | A wake touch through swayidle `resume` reaches Chromium | unverified | needs a device |
| 74 | uvicorn closes WebSockets with 1012 on shutdown | confirmed | uvicorn 0.54.0 `websockets_impl.py:152-158`, `wsproto_impl.py:206-216`, `websockets_sansio_impl.py:177-187` |
| 75 | htmx-ext-ws 2.0.3 pinned by FastHTML; reconnect only on 1006/1012/1013; full-jitter up to 64 s; send queue replayed | confirmed | `fasthtml/core.py:558`; fresh `htmx-ext-ws@2.0.3/ws.js:26-28,176,212-223,253-266,389-402`. Added: delay can be a function (`ws.js:392-394`); npm latest is 2.0.4 |
| 76 | `LiveSocket` heartbeat "half-open detection" via `ws.close()` + `onclose` | corrected | Chromium waits up to 60 s for the close ack (`net/websockets/websocket_channel.cc:61-62,416-418`). The code now drops and reconnects immediately; the simulation went offline at about 12 s and reconnected |
| 77 | Android touch targets ≥48dp ("Larger is even better") | confirmed | developer.android.com accessibility page |
| 78 | WCAG 2.2: 2.5.8 = 24×24 CSS px (AA), 2.5.5 = 44×44 CSS px (AAA) | confirmed | w3.org WCAG22 Understanding pages |
| 79 | Chrome 123+ vertical form controls; `writing-mode: vertical-lr; direction: rtl` gives bottom-to-top range | confirmed | https://developer.chrome.com/blog/vertical-form-controls |
| 80 | `light-dark()` Baseline 2024 (May 2024); MDN says `color-scheme` "must have a value of `light dark`" | confirmed | web-features 3.43.0 (`baseline_low_date` 2024-05-13); `mdn/content` light-dark `index.md:67`. Spec nuance added (CSS Color 5 §7) |
| 81 | `color-mix()` "Baseline widely available since May 2023" | corrected | newly available 2023-05-09; widely available 2025-11-09 (web-features 3.43.0) |
| 82 | Relative colors: "MDN gives no Baseline status" | corrected | the guide page has no banner, but the feature is Baseline 2024 (2024-09-16; Chrome 125) per web-features |
| 83 | `htmlkw`/`hdrs` per-request copies are injectable | confirmed | `fasthtml/core.py:23-37,283,760` |
| 84 | Theme Beforeware results (`/panel/gym` → dark; app pages → system; app cookie does not leak to panel; garbage cookie → dark) | confirmed | re-run (`/about` used as the app page) |
| 85 | `<meta name="color-scheme">` lets the browser apply the scheme before CSS loads (cited to MDN) | corrected (source) | the rationale comes from the HTML Standard (`#meta-color-scheme`); the MDN page does not say this |
| 86 | `TomlConfigSettingsSource` exists | confirmed | `pydantic_settings/sources/providers/toml.py:32` |
| 87 | systemd `StateDirectory=` → `/var/lib/…`, owned by `User=`, exports `$STATE_DIRECTORY` | confirmed | https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html |
| 88 | QSC UCI article recommendations (branding guidelines, flow first, context pages, style sheet per brand, Material Design) | confirmed | blogs.qsc.com (Emily Eicher, 2022-03-15) |
| 89 | AV Technology column: no more than three touches; templates; criticizes page flips and pop-ups | confirmed | avnetwork.com/avt-blogs/2092 (C. Maione, 2012-02-28). "Not every function needs a button" is implied rather than stated |
| 90 | LCD retention vendor guidance (MicroTouch, AVIXA, BenQ) | confirmed | pages fetched; claims present |
| 91 | Elo retention article | unverified | fetch failed |
| 92 | FastHTML default headers load `htmx.org@2.0.7`, `fasthtml-js@1.0.12`, `surreal@main`, `css-scope-inline@main` from jsDelivr | confirmed | `fasthtml/core.py:567-571,613-623` |
| 93 | npm `htmx.org` latest 2.0.11; `4.0.0` on `next` (2026-08-28) | confirmed | `registry.npmjs.org/htmx.org` |
| 94 | FastHTML comment that `fhjsscr` is untested with htmx 4 | confirmed | `fasthtml/core.py:621` ("TODO: Check if fhjsscr works with htmx4") |
| 95 | `canonical=True` default emits an `https://` canonical link | confirmed | `fasthtml/core.py:492-495,686` |
| 96 | Param lookup order path → cookie → header → query → form; `s`/`se`/`r`/`re` prefix injection | confirmed | `fasthtml/core.py:21,136,265,270-271` |
| 97 | §7 cookie shows `samesite=strict` | corrected (clarified) | the prototype used `same_site="strict"`; the §1.2 snippet (`lax`) yields `samesite=lax` (re-run) |
| 98 | CSP `script-src 'self'` is feasible with the htmx config listed | unverified | no browser test |
| 99 | Theme cookie `Max-Age=31536000` is under the 400-day cap | confirmed | Chrome cookie cap post |

**Checked:** 99 claims. **Corrected:** 14 rows (8, 15, 27, 35, 38, 45, 52, 58, 69, 76, 81, 82, 85, 97). **Unverified:** 8 rows (59, 60, 61, 65, 72, 73, 91, 98). Two sub-items are also unverified: when `--disable-session-crashed-bubble` was removed (row 57), and the default apt sources (§3.1). Everything else is confirmed.
