# Research: FastHTML + FastAPI in one uv project

**Date:** 2026-10-18
**Scope:** How the current python-fasthtml release works, and the best way to run it alongside FastAPI (JSON REST + OpenAPI) in this control-automation server. Also covers persistence, MonsterUI vs. hand-written CSS, and a `src/` layout.
**Method:** I installed the latest packages into a scratch venv, read the installed source, and ran every claim below as a snippet using Starlette `TestClient` and httpx. The recommended wiring was also tested under a real `uvicorn` with a real `websockets` client. Each claim gives a `file:line` in the installed package, a URL, or both. Anything I could not confirm is marked **UNVERIFIED**.

Source paths such as `fasthtml/core.py:567` are relative to the scratch venv's `site-packages` (a
throwaway Python 3.12 virtual environment, `fh-research/.venv`, on the researcher's machine).

A runnable copy of the recommended wiring is in [`fasthtml-fastapi-proof/`](./fasthtml-fastapi-proof/): `recommended.py`, `check.py` and `test_recommended.py`.

---

## 0. TL;DR

- **Versions verified (installed 2026-10-18):** python-fasthtml **0.14.13** (PyPI upload 2026-09-03), fastapi **0.146.0**, starlette **1.9.0**, uvicorn **0.54.0**, fastcore 2.2.33, pydantic 2.14.1.
- **Recommended wiring ("Option A′"):**
  - **FastAPI is the outer ASGI app.** It owns the `lifespan`, the OpenAPI docs and the single `SessionMiddleware`.
  - **FastHTML is mounted at `/`, and that mount is the last route** (`api.mount("/", ui)`). It runs with `sess_cls=None` and `default_hdrs=False`, with htmx served from our own `/static/vendor/` instead of a CDN.
  - **Shared services reach both sides through lifespan state.** The lifespan yields device drivers and the websocket hub, and handlers on either side read them as `request.state.*` / `websocket.state.*`.
  - Every part of this was proven end to end (§10.5).
- **Mount FastHTML at `/`, not under a prefix.** Under a prefix, `hx_get=route_fn`, `route_fn.to()`, `req.url_for(name)` and Beforeware `skip` patterns are all wrong or need workarounds (§10.3).
- **Lifespan quirks:**
  - **A mounted app's lifespan never runs.** This applies to both FastAPI and FastHTML (proven, §10.2). Put device-driver startup in the outer app's lifespan only.
  - **Run a single uvicorn worker.** With `--workers 2` the lifespan ran twice, once per process (proven).
  - **`FastHTML(lifespan=...)` rejects the standard `@asynccontextmanager` form** with a `TypeError` and accepts only a bare async-generator function. That is one more reason to let FastAPI own the lifespan (§1.3).
- **Security issue (open upstream as #912):** the static route that `fast_app()` registers by default allows path traversal. `/%2e%2e/secret.yml` returned a file outside `static_path` on 0.14.13 (reproduced, §6). Use `FastHTML()` plus a Starlette `StaticFiles` mount, never `fast_app()`'s static route.
- **Added by verification:**
  - Beforeware/`before` never runs on websocket routes, so authorize sockets in the `conn` handler (§7).
  - A bare `@ui.route` inside `create_ui()` gets a `/create_ui_*` path and name, so always pass explicit paths and `name=` (§2, §10.3).
  - `after` hooks must be sync (§1.1).
- **Persistence:** SQLModel on SQLite, behind a small repository layer. fastlite is no longer a hard dependency of python-fasthtml, and it does not give us Pydantic/OpenAPI schemas (§11).
- **UI styling:** hand-written CSS with design tokens (CSS custom properties). Do not use MonsterUI: it loads the Tailwind *Play CDN* compiler in the browser, depends on a CDN unless you pre-download its assets, and uses its own theme system (§12).

---

## 1. `FastHTML()` and `fast_app()`: the options that matter

`FastHTML` is a subclass of `Starlette` (`fasthtml/core.py:679`). `fast_app()` is a convenience wrapper that returns `(app, app.route)`, plus tables when you pass `db_file` (`fasthtml/fastapp.py:27-89`).

### 1.1 `FastHTML.__init__` signature (`fasthtml/core.py:681-686`)

```python
FastHTML(debug=False, routes=None, middleware=None, title="FastHTML page", exception_handlers=None,
         on_startup=None, on_shutdown=None, lifespan=None, hdrs=None, ftrs=None, exts=None,
         before=None, after=None, surreal=True, htmx=True, htmx4=False, default_hdrs=True,
         sess_cls=SessionMiddleware, secret_key=None, session_cookie='session_', max_age=365*24*3600,
         sess_path='/', same_site='lax', sess_https_only=False, sess_domain=None, key_fname='.sesskey',
         body_wrap=noop_body, htmlkw=None, nb_hdrs=False, canonical=True, max_part_size=DEF_MAXPART,
         **bodykw)
```

| Option | Behaviour (verified) | Source |
|---|---|---|
| `hdrs` | Extra FT elements for `<head>`, appended after the default headers. | core.py:689, 693-694 |
| `default_hdrs` | When True, adds `charset`, `viewport`, htmx, fasthtml.js and (if `surreal`) surreal.js plus css-scope-inline. **All of these scripts load from jsdelivr** (the two `<meta>` tags are inline). | core.py:613-623, 693 |
| `htmx` / `htmx4` | Default is htmx **2.0.7**. `htmx4=True` switches to htmx 4.0.0, adds a `metaCharacter "-"` config meta tag and rewrites `exts='ws'` to `'ws4'`; the code says `# TODO: Check if fhjsscr works with htmx4`. | core.py:567-568, 617-622, 690 |
| `surreal` | Default True. Loads `surreal@main` and `css-scope-inline@main` (**unpinned branch refs**). | core.py:570-571, 616 |
| `exts` | Names looked up in `htmx_exts` (`'ws'` loads htmx-ext-ws 2.0.3). **There is no `'sse'` key for htmx 2, only `'sse4'`** (§8). | core.py:548-564, 690-694 |
| `pico` | **Only in `fast_app()`**, where it defaults to on when `default_hdrs` is set. Loads `@anyblades/pico@latest` (unpinned). `FastHTML()` never adds pico. | fastapp.py:44, 67-68; pico.py:24-26 |
| `secret_key` / `key_fname` | `get_key()` reads the key from a file **or writes `./.sesskey`** when no key is passed. This runs even with `sess_cls=None`, so always pass `secret_key`. | core.py:576-583, 703 |
| `sess_cls`, `session_cookie`, `max_age`, `sess_path`, `same_site`, `sess_https_only`, `sess_domain` | When `sess_cls` is truthy, wraps the app in that middleware (Starlette `SessionMiddleware`). `sess_cls=None` disables it. | core.py:704-707 |
| `before` / `after` | App-level functions run inside each FastHTML **HTTP** route wrapper (not as ASGI middleware). A `before` that returns a truthy value short-circuits the handler. **They never run for `app.ws(...)` routes**, so websockets need their own auth check (verified: a `before` guard that denies every HTTP request did not stop a ws reply). **`after` functions are called without `await`** (core.py:774): an `async def` after-hook is never awaited, and its coroutine object replaces the response (verified: `coroutine ... was never awaited` and the page body was lost). Keep `after` hooks sync. | core.py:752-777, 345-365 |
| `Beforeware(f, skip=[regex,...])` | `skip` uses `re.fullmatch(r, req.url.path)`, which is the **full** path including any mount prefix. | core.py:324-327, 762-766 |
| `htmlkw` | Attributes for the `<html>` tag (for example `{'data-theme': 'dark'}`). Deep-copied for every request. | core.py:466, 760 |
| `**bodykw` | **Any unknown kwarg becomes a `<body>` attribute** (for example `cls='kiosk'`). | core.py:686, 465 |
| `canonical` | Default True. Adds `<link rel=canonical>` with `https://` forced; turn it off for a LAN app. | core.py:492-495 |
| `title` | Default `<title>` when the handler returns none. | core.py:503 |
| `lifespan`, `on_startup`, `on_shutdown` | Combined by FastHTML's own `Lifespan` class (§1.3). | core.py:661-676, 700 |
| `exception_handlers` | Defaults to a `404 Not Found` text body, sent as a bare Starlette `Response` with **no `Content-Type` header** (verified). | core.py:708-712 |

`fast_app()` adds `db_file`, `tbls`, `live`, `pico`, `static_path`, `reload_attempts` and `reload_interval`. It also **always calls `app.static_route_exts(static_path=static_path)`, with `static_path` defaulting to `"."`**, i.e. the project root (fastapp.py:62, 76). See §6 for why that is dangerous.

### 1.2 Smaller verified quirks

- `fast_app(live=True)` leaks `reload-attempts="1" reload-interval="1000"` onto `<body>`. `FastHTMLWithLiveReload.__init__` forwards all its kwargs, including `reload_attempts`/`reload_interval`, to `FastHTML.__init__`, where they land in `**bodykw` (live_reload.py:57-61; core.py:686, 465; reproduced). The live-reload JS hard-codes `ws://` (live_reload.py:12), so it is for dev only.
- `fast_app(db_file=...)` runs `from fastlite import database` (fastapp.py:79), but **fastlite is only a `dev` extra** of python-fasthtml 0.14.13 (package METADATA: `Requires-Dist: fastlite; extra == "dev"`). You must install it yourself.
- python-fasthtml depends on **`httpx2`**, not `httpx` (METADATA; `Client`/`get_client` import `httpx2`, core.py:941, 1173).

### 1.3 Lifespan gotcha (reproduced)

FastHTML wraps any `lifespan` you pass in its own `Lifespan` class. That class iterates it with `async for state in self.ls(app)` (core.py:669-674). Starlette 1.x **deprecates** bare async-generator lifespans in favour of `@asynccontextmanager` (starlette/routing.py:601-607). FastHTML, however, **requires** the bare form:

```python
@contextlib.asynccontextmanager
async def lifespan(app): ...; yield          # FastHTML(lifespan=lifespan) -> TypeError at startup:
# "'async for' requires an object with __aiter__ method, got _AsyncGeneratorContextManager"

async def lifespan(app): ...; yield          # works with FastHTML(lifespan=...)
```

`app.set_lifespan(cm)` (core.py:870-873) assigns `router.lifespan_context` directly. That bypasses `on_startup`/`on_shutdown`. The recommended wiring avoids the problem entirely because FastAPI owns the lifespan (§10).

---

## 2. Routing

From the module docstring (core.py:1-39) and the code at core.py:834-866, all verified in `snippets/t1_basics.py`:

- **`@rt` with no arguments** routes to `'/' + function name`, or `/` when the function is named `index`. It accepts **GET and POST** (core.py:840, 850).
  - **Gotcha with app factories (verified):** the "function name" is `__qualname__` with `.<locals>.` replaced by `_` (`nested_name`, core.py:817-819, 836). Inside `def create_ui(): ... @ui.route def panel()`, the route becomes **`/create_ui_panel`** (name `create_ui_panel`), and even `index` becomes `/create_ui_index`, not `/`. Our layout builds the UI in `create_ui()`, so always pass an explicit path (and `name=` if you use `url_for`/`uri`), or define routes at module level with `UIRouter`.
- **A function named after an HTTP verb** handles only that verb: `@rt('/login') def get(): ...` and `@rt('/login') def post(): ...` (core.py:849). Verified: `PUT /` returned 405.
- **`methods=`** can be given explicitly, for example `@app.route('/x', methods=['get'])`. Shortcuts `app.get`, `app.post` and friends also exist (core.py:866).
- **Class route groups:** `@rt('/cards/{id}') class Cards: def get(...)` (core.py:822-831).
- **Path params use Starlette syntax** `/panel/{pid}`. Values are cast by calling the annotation, so `pid: int` works. **A failed cast returns 404 and a missing required param returns 400** (core.py:294-301). Verified: `/panel/x` returned 404.
- **Parameter lookup order is path → cookie → header (snake_case to Hyphen-Case) → query → form** (core.py:286-292).
  - **Security note:** a param named `pin` can also be filled from a cookie or header named `pin`. Read secrets from the form explicitly, or use a dataclass body.
- **Special parameter names** need no annotation: `req`, `ws`, `sess`, `app`, `state`, `scope`, `auth`, `htmx`, `body`, `data`, `api`, `send`, `hdrs`, `ftrs`, `htmlkw` and `bodykw`, plus `resp` in `after` hooks (core.py:23-37, 268-284, 773).
  - **Prefix matching (verified):** the check is `'request'.startswith(name)` / `'session'.startswith(name)` (core.py:270-271), so an unannotated param named `r`, `re`, `s`, `se`, `ses` and so on silently receives the Request or the session. Don't use such short names for ordinary params.
- **Unannotated params that aren't special names are ignored**, with a `UserWarning` (core.py:136, 755). Verified.
- **The decorated function doubles as a URL builder:**
  - `str(fn)` gives the raw path pattern.
  - `fn.to(pid=9)` fills path params, and any extra kwargs become query params (core.py:803-814). Verified: `/panel/2?a=1`.
  - **Neither form includes the mount `root_path`** (§10.3).
- **Organizing routes across files:** use FastHTML's own `APIRouter(prefix=...)` and then `ar.to_app(app)`. Both HTTP and `ar.ws(...)` routes work (core.py:962-999, verified). It is **not** FastAPI's `APIRouter`. Import it as `from fasthtml.core import APIRouter as UIRouter`.
  - Small quirk: the `@ar.ws(...)` decorator returns `None` (it returns `self.wss.append(...)`, core.py:998), so the decorated name is rebound to `None`. The route still registers (verified). `@ar(...)` HTTP routes return the usual URL-builder object.

---

## 3. FT components and rendering

- **Every HTML tag is an FT function** (`Div`, `Form`, `Input`, `Button`, `Title`, `Meta`, `Link` and so on), built by `ft_hx` (components.py:102-121).
  - **Attribute mapping:** `cls` becomes `class`, and underscores become hyphens (`hx_post` → `hx-post`, `data_state` → `data-state`, `ws_connect` → `ws-connect`). Dicts passed as children merge into attributes (components.py:87-99).
  - **`True` renders as a bare boolean attribute.** For example, `ws_send=True` renders `ws-send` (verified).
  - **Tags in the `named` set** (a, button, form, input, select, textarea and others) get `name=id` automatically when you give an `id` and no `name` (components.py:46, 98).
- **`Script(code)` and `Style(*css)` do not escape their content** (xtend.py:61-69). `Form` defaults to `enctype="multipart/form-data"` (xtend.py:39-41).
- **Return-value handling** (core.py:513-530):

  | Handler returns | Response |
  |---|---|
  | FT or tuple | HTML |
  | `str` | HTML |
  | `dict` | JSON, using FastHTML's own `JSONResponse` |
  | Starlette `Response` | Passed through untouched |
  | `HttpHeader` items in a returned tuple | Become response headers |
  | `BackgroundTask` items in a returned tuple | Run after the response |

- **Full page vs. partial** (`is_full_page`, core.py:469-472; `_xt_cts`, core.py:497-505):
  - Without an `HX-Request` header, the result is wrapped as `Html(Head(*head_items, title, canonical, *app.hdrs), Body(...), **htmlkw)` (core.py:460-466).
  - With `HX-Request` (and no `HX-History-Restore-Request`), **the bare fragment is returned**. Verified: `'<span id="out">3:77</span>'`.
- **Head placement:** a top-level `Title`, `Meta`, `Link`, `Style` or `Base` that the handler returns goes into `<head>` **before** the app `hdrs`. A `Script` that the handler returns goes into `<body>` (core.py:499-504, verified in `t1b_head.py`).
- **Range slider example (verified output):**

```python
Input(type='range', min=0, max=100, value=50, name='vol', id='vol',
      hx_post=vol.to(pid=pid), hx_trigger='input changed throttle:100ms', hx_target='#out')
# -> <input type="range" min="0" max="100" value="50" name="vol" hx-post="/panel/3/vol"
#      hx-trigger="input changed throttle:100ms" hx-target="#out" id="vol">
```

  The `throttle:`/`changed` modifiers are standard htmx `hx-trigger` syntax (https://htmx.org/attributes/hx-trigger/). `100ms` is a valid timing value: htmx's `parseInterval` accepts `ms`, `s` and `m` suffixes (htmx.org 2.0.11 `dist/htmx.js:373-385`). Slider feel was **not tested in a browser** (UNVERIFIED UX).

---

## 4. htmx specifics

- **Bundled versions:** htmx **2.0.7** (core.py:567) and htmx-ext-ws **2.0.3** (core.py:558). On npm today, `htmx.org` latest is **2.0.11** (`next` = 4.0.0), `htmx-ext-ws` is 2.0.4 and `htmx-ext-sse` is 2.2.4 (npm registry, queried 2026-10-18). **Recommendation:** vendor pinned htmx 2.0.11 and htmx-ext-ws 2.0.4 into `static/vendor/`, and use `default_hdrs=False`. Kiosk SBCs on a venue LAN must not depend on jsdelivr.
- **fasthtml.js** (`fasthtml-js@1.0.12`, core.py:569) only provides helpers: `_$`, `_$$`, `$H`, `$E`, `proc_htmx`, `domReadyExecute` and `hx_multipart` (fetched source). `Surreal`/`On`/`HtmxOn` depend on its `domReadyExecute`, and `Surreal`/`On` also need surreal.js's `me()` (xtend.py:120-173). If you don't use those helpers, you need neither.
- **`hx_*` keyword arguments:** `components.py:48-68` lists most htmx attributes for signatures and autocomplete, but omits a few (`hx_boost`, `hx_encoding`, `hx_disinherit`). That doesn't matter at runtime: any `hx_*` kwarg passes through `**kwargs` and renders with hyphens (verified: `hx_boost='true'` → `hx-boost="true"`). `hx_vals=dict` is JSON-encoded, and `target_id='x'` becomes `hx-target="#x"` (components.py:103-107).
- **Gotcha (reproduced): `bool(htmx)` is always `True`**, even without htmx headers. `HtmxHeaders.__bool__` tests `hasattr` on dataclass fields that always exist (core.py:119). Use `htmx.request` (the string `"true"` or `None`) instead.
- **`Redirect(loc)`** sends an `HX-Redirect` header for htmx requests and a 303 otherwise (core.py:533-538). `HtmxResponseHeaders(refresh='true', trigger=..., retarget=..., ...)` builds `HX-*` response headers (core.py:171-179).

## 5. Toasts

`setup_toasts(app, duration=5000)` appends CSS and JS to `app.hdrs` and an `after` hook to `app.after` (toaster.py:61-64). Call `add_toast(sess, msg, 'info'|'success'|'warning'|'error')` (toaster.py:48-51).

The hook injects `Div(id='fh-toast-container', hx_swap_oob='beforeend:#fh-toast-container')` into FT responses (toaster.py:52-60). It needs a session and htmx's `htmx.onLoad`.

Verified: a toast added during `POST /login` → `Redirect('/')` appeared on the next full page. The stock styling (`min-width: 400px`, hard-coded colors) does not match our design. Either restyle `.fh-toast*` with our tokens or write a small custom toast. Both are cheap.

## 6. Static files: use a Starlette `StaticFiles` mount (security)

- `fast_app()` registers `/{fname:path}.{ext:static}` and serves it with `FileResponse(f'{static_path}/{fname}.{ext}')` (core.py:1030-1037; fastapp.py:76). The default `static_path` is `"."`.
- The extension list includes `yml`, `yaml`, `xml`, `csv`, `txt`, `html`, `zip` and more (core.py:1030).
- **The path is not normalized. Upstream issue [#912](https://github.com/AnswerDotAI/fasthtml/issues/912) (open, filed 2026-08-02) reports directory traversal, and a follow-up comment on it rates it "unauthenticated arbitrary file read". The fix, PR [#919](https://github.com/AnswerDotAI/fasthtml/pull/919), was still unmerged on 2026-10-18, and the `main` branch still has the vulnerable code. I reproduced it on 0.14.13** (`snippets/t5_static.py`; re-verified independently):

```
fast_app static_route_exts /%2e%2e/secret.yml 200 LEAKED
StaticFiles mount          /static/%2e%2e/secret.yml 404
```

- **Related upstream issues:**
  - [#888](https://github.com/AnswerDotAI/fasthtml/issues/888) reports that the same route shadows dynamic `{path:path}` routes. On 0.14.13 the static route is GET/HEAD only (verified: `POST /ok.css` returns 405), so its POST shadowing appears fixed. Extension shadowing remains possible.
  - [#918](https://github.com/AnswerDotAI/fasthtml/issues/918) covers the default `static_path='.'`, which serves files from the app root even without traversal. The maintainer closed it as "working as designed". Verified: `fast_app()` with defaults served `./cfg.yml` from the working directory.
- **Do this instead:** `FastHTML(...)` (no auto static route) plus `app.mount('/static', StaticFiles(directory=...), name='static')`. For cache control, fasthtml also provides `StaticNoCache`, `StaticImmutable` and `vurl(path)` content-hash URLs (core.py:1047-1071).

## 7. WebSockets

- **Declaring a route:** `app.ws(path, conn=None, disconn=None, name=None, middleware=None)` creates a Starlette `WebSocketEndpoint` with text encoding (core.py:345-365, 780-794).
  - **App-level `before`/Beforeware does not run on websocket routes** (core.py:345-365 never calls it, verified). Do auth in the `conn` handler, for example by checking `ws.scope['session']` and calling `await ws.close(code=4401)`. Verified: the client received close code 4401. The ws extension does not retry 4xxx codes, so a denied kiosk won't hammer the server.
  - Incoming messages are JSON-decoded. The htmx ws extension sends the form fields plus a `HEADERS` object, which FastHTML exposes as headers for param lookup (core.py:334-337). A param `hx_trigger: str` therefore receives the triggering element's id (verified).
  - Handler params are injected exactly as for HTTP handlers. **`send` is a per-connection async callable that renders FT to HTML and sends it** (core.py:278-280, 340-343). **A truthy return value is also sent** (core.py:352).
  - A missing required param doesn't close the socket. The `ValueError` text (for example `Missing required field: msg`) is sent back to the client as a plain text frame (core.py:296, 353, verified). Give every ws param a default.
  - `conn`/`disconn` handlers get the same injection, so `async def on_conn(ws, send)` works.
- **Server→client swaps:** the htmx ws extension swaps incoming HTML **by element id, as if each element had `hx-swap-oob="true"`**, and the server can override the swap strategy per message (`api.oobSwap(getAttributeValue(child,'hx-swap-oob') || 'true', ...)`, htmx-ext-ws 2.0.4 `ws.js:143`).
  - **Reconnect:** it reconnects automatically using "full-jitter" exponential backoff, with a random delay of up to `1000 * 2^min(retries, 6)` ms, so 64 s at most (`ws.js:27-28, 390-398`; https://htmx.org/extensions/ws/).
  - **But only for close codes 1006, 1011, 1012 and 1013** (`ws.js:256`; 2.0.3, the version FastHTML bundles, lacks 1011). A clean close (1000/1001) is **not** retried. If the server ever closes panel sockets on purpose, the kiosk page needs its own `htmx:wsClose` handler or a page reload.
- **Markup:** `Div(hx_ext='ws', ws_connect='/ws')(..., Form(..., ws_send=True))` (verified output).
- **Bug (reproduced): the built-in `app.setup_ws()` helper is broken in 0.14.13.** It does `conns[scope.client]` on the plain `scope` dict (core.py:1148-1157), which raises `AttributeError: 'dict' object has no attribute 'client'`. Write your own registry instead.
- **Registry + broadcast pattern (verified with TestClient and a real uvicorn/websockets client):**

```python
class Hub:
    def __init__(self): self.clients: set = set()          # per-connection `send` callables
    async def broadcast(self, ft):
        dead = []
        for send in list(self.clients):
            try: await send(ft)
            except Exception: dead.append(send)            # socket already closed
        for d in dead: self.clients.discard(d)

async def on_conn(ws, send):    ws.state.hub.clients.add(send)      # hub comes from lifespan state
async def on_disconn(ws, send): ws.state.hub.clients.discard(send)
@ui.ws('/ws', conn=on_conn, disconn=on_disconn)
async def ws(msg: str = '', send=None): ...                         # inbound messages, if any
```

  A background task started in the lifespan (for example X32 meter polling or QLC+ state) calls `await hub.broadcast(Div(..., id='volume'))`, and every connected panel updates. Proven: `POST /api/v1/volume` → the ws client received `<div id="volume"><input type="range" ... value="72">`.
- **Sessions on websockets:** with the outer `SessionMiddleware`, `ws.scope['session']` is populated (verified). Use it to authorize sockets, for example to tie a socket to a panel id.
- **For a future JSON client (for example a show controller):** a plain FastAPI `@api.websocket('/api/v1/ws')` sending JSON is cleaner than the HTML-fragment socket. Both can share the same Hub/event bus.

## 8. SSE alternative

`EventStream(gen)` returns a `text/event-stream` `StreamingResponse` (core.py:368-370). `sse_message(ft, event='vol')` formats `event:`/`data:` lines (components.py:250-255). Both were verified in `snippets/t6_sse.py`.

**For htmx 2 you must add the SSE extension script yourself.** `exts='sse'` is not supported: `'sse' in htmx_exts` is False and only `'sse4'` (htmx 4) exists (core.py:548-564).

**SSE vs. websockets:** SSE is one-way, and each client has to manage its own `asyncio.Queue` for fan-out. Websockets fit better here: panels both send (slider moves) and receive (state changes), and FastHTML's `send` makes broadcasting trivial. SSE is a valid fallback if websockets cause trouble on some kiosk browser.

## 9. Theming: `<html data-theme>` per page, without a flash of the wrong theme

- **Per app:** `FastHTML(htmlkw={'data-theme': 'dark'})`.
- **Per request:** add a `htmlkw` param and mutate it. It is a fresh deep copy for every request (core.py:760), and changes did not leak between requests (verified). `before` functions get the same injection, so one Beforeware can set the theme for whole URL groups.
- **Recommended: render the theme server-side from a cookie, so no JavaScript is needed before paint.** Verified in `snippets/t10_theme.py`:

```python
KIOSK = re.compile(r'/(panel|advanced)(/.*)?')
def theme_before(req, htmlkw, as_theme: str = ''):          # `as_theme` is filled from the cookie
    default = 'dark' if KIOSK.fullmatch(req.url.path) else 'system'
    mode = as_theme if as_theme in ('light', 'dark', 'system') else default
    if mode != 'system': htmlkw['data-theme'] = mode         # 'system' => no attr; CSS media query decides
    htmlkw['data-theme-pref'] = mode
# /panel -> <html data-theme="dark" data-theme-pref="dark">   /admin -> <html data-theme-pref="system">

@ui.route('/theme', methods=['post'])
def set_theme(mode: str):                                     # toggle: cookie + HX-Refresh
    return HtmxResponseHeaders(refresh='true'), cookie('as_theme', mode, max_age=31536000, samesite='lax')
```

- **Use separate cookies for kiosk and other pages** (for example `as_theme_kiosk` and `as_theme`), or store a per-panel theme in the DB. Otherwise toggling the admin page to light on a shared browser also flips the panels.
- **CSS tokens.** One way is to declare each token once with `light-dark()`:

```css
:root               { color-scheme: light dark; }        /* system default */
:root[data-theme=light] { color-scheme: light; }
:root[data-theme=dark]  { color-scheme: dark; }
:root {
  --bg:      light-dark(#f5f7fa, #0b0d12);
  --surface: light-dark(#ffffff, #151922);
  --text:    light-dark(#0f172a, #e6e9ef);
  --accent:  var(--brand-accent, #3b82f6);                 /* white-label hook */
}
body { background: var(--bg); color: var(--text); }
```

  `light-dark()` needs a 2024-or-newer engine: Chrome 123, Firefox 120 or Safari 17.5 (MDN browser-compat-data `css/types/color.json`). It only takes effect when `color-scheme` allows both schemes, which the `:root { color-scheme: light dark }` rule above does. The kiosk SBC browser version is **UNVERIFIED**. If it is older, use `@media (prefers-color-scheme: dark) { :root:not([data-theme=light]) {...} }` plus `:root[data-theme=dark] {...}` blocks.
- **If you also want a client-side-only preference** (localStorage), put the bootstrap script in `<head>`. Insert it per request with `hdrs.insert(0, Script("..."))`: it renders inside `<head>` before the app scripts, but after any Title/Style the handler returned (core.py:466, verified). Or put it first in the app `hdrs`.

---

## 10. Key question: wiring FastAPI and FastHTML

All three options plus two variants were run in `snippets/t3_options.py` and `snippets/t3b_urls.py`. Each probe served an HTML page, a JSON endpoint, a websocket, the docs, a session and a Beforeware check, and counted lifespan runs.

### 10.1 Results matrix

| | **A** `api.mount("/", ui)` | **A′** = A + one `SessionMiddleware` on FastAPI, `FastHTML(sess_cls=None)` | **B** `ui.mount("/api", api)` | **C** `Starlette(routes=[Mount('/api',api), Mount('/',ui)])` |
|---|---|---|---|---|
| Whose lifespan runs | FastAPI ✅ (1×); FastHTML's **ignored** (0×) | FastAPI ✅ (1×) | FastHTML ✅ (1×); FastAPI's **ignored** (0×) | Starlette's ✅ (1×); both sub-apps' ignored |
| Lifespan state (`yield {...}`) visible in **both** FastAPI and FastHTML handlers via `request.state` | ✅ | ✅ | ✅ (when yielded by the outer app) | ✅ |
| Session in FastHTML routes | ✅ | ✅ | ✅ | ✅ (outer middleware) |
| Session in FastAPI routes | ❌ (FastHTML's middleware wraps only the UI) | ✅ shared | ✅ shared | ✅ shared |
| Websocket route in mounted FastHTML | ✅ | ✅ | ✅ | ✅ |
| OpenAPI docs | `/docs` by default; configurable (`docs_url='/api/docs'`, `openapi_url='/api/openapi.json'`) | same | `/api/docs`; Swagger correctly loads `/api/openapi.json` via `root_path` | `/api/docs` ✅ |
| Route-order pitfall | **Yes:** routes added after `mount('/')` are shadowed (proven 404) | same | No | `Mount('/')` must be listed last |
| Lifespan style | `@asynccontextmanager` (standard) | same | bare async-gen only (§1.3) | standard |

### 10.2 Lifespan: device drivers must start exactly once

- **Only the outermost app's lifespan runs.** In A, FastHTML's lifespan counter stayed at 0. In B, FastAPI's stayed at 0. The FastAPI docs say the same: *"lifespan events … will only be executed for the main application, not for Sub Applications - Mounts"* (https://fastapi.tiangolo.com/advanced/events/). Put driver start/stop in the outer app's lifespan and nowhere else.
- **Run one uvicorn worker.** With `uvicorn recommended:app --workers 2` the log showed `LIFESPAN START` twice, once per pid. Device connections (X32 OSC subscriptions, the QLC+ websocket) must live in a single process. `--reload` is fine: it runs one worker.
- **Exceptions on the mounted FastHTML app:**
  - Its `state` special param and `req.app` are the **FastHTML** app, not FastAPI's (verified: `data-app="FastHTML"`). This is upstream issue [#687](https://github.com/AnswerDotAI/fasthtml/issues/687), still open.
  - **Do not share services through `app.state`.** Yield them as lifespan state and read `req.state.devices`, or use one explicit module-level container.

### 10.3 URL generation and mount prefixes (why the UI goes at `/`)

The same UI was tested mounted at `/` and at `/ui` (`snippets/t3b_urls.py`):

| Expression | Mounted at `/` | Mounted at `/ui` |
|---|---|---|
| `A(hx_get=about)` (route fn as value) | `/about` ✅ | `/about` ❌ |
| `A(get=about)` / `A(link=about)` (FastHTML resolves these via `url_path_for` + `root_path`) | `/about` ✅ | `/ui/about` ✅ |
| `A(link=uri('item', iid=5))` | `/item/5` ✅ | `/ui/item/5` ✅ |
| `href=item.to(iid=1)` | `/item/1` ✅ | `/item/1` ❌ |
| `req.url_for('about')` | **NoMatchFound** | **NoMatchFound** |
| `req.url_for('ui:about')` (requires `mount(..., name='ui')`) | ✅ | ✅ |
| Beforeware `skip=[r'/login']` | matches | **does not match** (`req.url.path` is `/ui/login`) |

Why:
- `_find_targets` only resolves the special attribute names `get`, `post`, `put`, `delete`, `patch` and `link` (core.py:415-433). `url_path_for` is patched to prepend `root_path` (core.py:409-412).
- `.to()` just formats the path pattern (core.py:811).
- `req.url_for` uses `scope["router"]`, which the **outer** router sets once and inner routers do not overwrite (starlette/routing.py:683-684; starlette/requests.py:200).

Mounting the UI at `/` makes all of these behave. Upstream has a long-open feature request for base-URL support ([#530](https://github.com/AnswerDotAI/fasthtml/issues/530)).

**Route names in a factory.** The table above used explicit `name='about'` / `name='item'`. Without `name=`, a route defined inside `create_ui()` is named `create_ui_about` (§2), so `uri('about')` and `url_for('ui:about')` raise `NoMatchFound` (verified). `get=fn` / `link=fn` / `hx_get=fn` keep working because the route function carries its real name (`__routename__`, core.py:419, 855). Pass `name=` on any route you reference by string.

### 10.4 Other combination gotchas (all reproduced)

1. **Name clashes when star-importing.** `from fasthtml.common import *` exports 705 names, including `APIRouter`, `Request`, `Response`, `Form`, `File`, `Body`, `Header`, `Path`, `HTTPException`, `UploadFile`, `WebSocket`, `BackgroundTasks` and more. **These clash with FastAPI's names.** One test crashed because FastHTML's `APIRouter` shadowed FastAPI's and `include_router` failed. Use explicit imports in every module.
2. **FastHTML globally patches Starlette's path convertors on import**, which changes routing even for plain FastAPI routes:
   - `{param}` regex goes from `[^/]+` to `[^/]*` (core.py:399).
   - `{x:path}` regex goes from `.*` to `.*?` (core.py:1029).
   - Proven effect: after importing fasthtml, FastAPI `GET /api/v1/panels/` matched `/api/v1/panels/{panel_id}` with `panel_id=""`. Defend with typed/validated params (`int` IDs, `Path(min_length=1)`).
3. **Unknown `/api/...` paths fall through to the FastHTML mount** and get its `404 Not Found` text response, which has no `Content-Type` header (proven). Register a catch-all after the API routers and before the UI mount, so API clients get JSON 404s:
   ```python
   @app.api_route('/api/{rest:path}', methods=['GET','POST','PUT','PATCH','DELETE'], include_in_schema=False)
   def api_404(rest: str): raise HTTPException(404, f'No API route /api/{rest}')   # proven: JSON 404
   ```
4. **`Mount('/')` must be the last route.** In A, `include_router` after `mount('/')` gave 404 (proven).
5. **FastAPI 0.146 has built-in OpenTelemetry hooks** in its `__call__`/lifespan (fastapi/applications.py:1175-1195). They export only when a provider is configured or `OTEL_*` exporter env vars are set (fastapi/telemetry/_runtime.py:42-70; `_asgi.py:174-190`). Nothing to do for us. Note that under Option B this lifespan never runs. (`opentelemetry-api` is now a transitive dependency of fastapi.)

### 10.5 Recommendation and proof

**Option A′:**
- FastAPI is the outer app. It owns `lifespan` (an `@asynccontextmanager` that yields services as state), OpenAPI under `/api/docs`, the single `SessionMiddleware`, `/static` (`StaticFiles`) and the JSON API at `/api/v1`.
- The FastHTML UI is mounted at `/` last, with `sess_cls=None`, `default_hdrs=False`, local vendored htmx, `canonical=False` and an explicit `secret_key`.

Why A′ over B:
- **API-first:** the JSON API, OpenAPI and its own exception handling sit at the top level. That suits a future show-controller integration and keeps the device/service layer independent of the UI.
- **One standard lifespan:** the Starlette/FastAPI-recommended form, instead of FastHTML's bare async-gen requirement.
- **One shared session:** login works for both HTML routes and any JSON route that wants a cookie.

B also works if you prefer FastHTML at the top. It gets shared sessions for free and docs at `/api/docs`, but you must use FastHTML's lifespan form, and FastAPI's own lifespan never runs. C adds boilerplate without a benefit.

Proof file: [`fasthtml-fastapi-proof/recommended.py`](./fasthtml-fastapi-proof/recommended.py). Core excerpt:

```python
from fastapi import APIRouter, FastAPI, Request          # explicit imports, no fasthtml star-import
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles
from fasthtml.common import FastHTML, Beforeware, Div, Input, Link, Main, Script, Span, Title

@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    hub = Hub(); devices = Devices(hub); await devices.start()     # drivers + poll tasks, ONCE
    try: yield {'hub': hub, 'devices': devices}                     # -> request.state / websocket.state
    finally: await devices.stop()

api_v1 = APIRouter(prefix='/api/v1', tags=['v1'])
@api_v1.post('/volume')
async def set_volume(body: VolumeIn, request: Request):
    await request.state.devices.set_volume(body.value)              # broadcasts to every panel
    return {'volume': request.state.devices.volume}

def create_ui() -> FastHTML:
    ui = FastHTML(secret_key=SECRET, sess_cls=None, default_hdrs=False, canonical=False,
                  hdrs=[Script(src='/static/vendor/htmx.min.js'), Script(src='/static/vendor/htmx-ext-ws.js'),
                        Link(rel='stylesheet', href='/static/app.css')],
                  before=Beforeware(require_user, skip=[r'/', r'/panel', r'/ui/volume', r'/login', r'/ws']))
    @ui.route('/panel', methods=['get'])
    def panel(req, htmlkw):
        htmlkw['data-theme'] = 'dark'
        return Title('Gym Panel'), Main(Div(hx_ext='ws', ws_connect='/ws')(
            Span(id='tick'), volume_widget(req.state.devices.volume)))
    @ui.route('/ui/volume', methods=['post'])
    async def ui_volume(req, value: int): await req.state.devices.set_volume(value)
    async def on_conn(ws, send): ws.state.hub.clients.add(send)
    async def on_disconn(ws, send): ws.state.hub.clients.discard(send)
    @ui.ws('/ws', conn=on_conn, disconn=on_disconn)
    async def ws(msg: str = '', send=None): pass
    return ui

def create_app() -> FastAPI:
    app = FastAPI(title='Control API', lifespan=lifespan,
                  docs_url='/api/docs', openapi_url='/api/openapi.json', redoc_url=None)
    app.add_middleware(SessionMiddleware, secret_key=SECRET, session_cookie='as_session', same_site='lax')
    app.include_router(api_v1)
    app.mount('/static', StaticFiles(directory=HERE / 'static'), name='static')
    app.mount('/', create_ui(), name='ui')       # MUST be last
    return app
app = create_app()
```

Verification note: `r'/ws'` in that `skip` list does nothing, because Beforeware never runs on websocket routes (§7). The proof's `/ws` is therefore unauthenticated. The real app must check the session (or a panel token) in `on_conn`.

**Real-server run** (`uvicorn recommended:app --port 8765`, then `check.py` using httpx + websockets 17.2):

```
GET /panel 200 True | ws-connect True                       # <html data-theme="dark">
GET /admin (no session) 200 ... <div id="denied">login required</div>
GET /admin (session) 200 True
GET /api/v1/status {'volume': 50, 'lifespan_starts': 1, 'session_user': 'admin'}   # shared session
OpenAPI paths ['/api/v1/status', '/api/v1/volume']
Swagger UI 200                                               # /api/docs
static 200 :root{--bg:#0b0d12}
ws recv (background tick): <span id="tick">tick 3</span>     # lifespan task -> ws broadcast
POST /api/v1/volume {'volume': 72}
ws recv (API-triggered broadcast): <div id="volume"> <input type="range" ... value="72" ...
lifespan_starts after all requests: 1
```

No `.sesskey` file was created. `pytest test_recommended.py` (TestClient used as a context manager, so the lifespan runs) passes.

---

## 11. Persistence: users, panels, controls, settings

| | **fastlite** (0.2.4) | **SQLModel** (0.0.48, on SQLAlchemy 2.1.5) | **stdlib `sqlite3`** |
|---|---|---|---|
| Install | **No longer pulled in by python-fasthtml** (dev extra only). Depends on `apswutils` + `apsw` | `sqlmodel` (+ SQLAlchemy) | none |
| API | Dataclass-based "MiniDataAPI": `db.create(Panel, pk='id')`, `tbl.insert`, `tbl[pk]`, `tbl(where=...)`, `tbl.update` (verified `snippets/t7_fastlite.py`) | Pydantic models that are also tables; `Session`, `select()` (verified `snippets/t11_sqlmodel.py`) | Raw SQL |
| FastAPI/OpenAPI synergy | None: dataclasses, so you duplicate Pydantic schemas | **High:** the same models/bases serve as `response_model`/request bodies | None |
| Migrations | `create(..., transform=True)` auto-alters (fastapp.py:13-15); no versioned migrations | Alembic, when needed | Hand-rolled `PRAGMA user_version` scripts |
| Async | Sync (apsw) | Sync engine is fine; async is available via SQLAlchemy asyncio + aiosqlite | Sync |
| Maturity/docs | Small and notebook-documented | Widely used, still 0.0.x versioning | stdlib |

**Recommendation: SQLModel with a sync engine on SQLite.**
- Turn on `PRAGMA journal_mode=WAL` and `foreign_keys=ON` through a connect event (verified).
- Wrap it in a thin `repo.py` so routes never touch the ORM directly.
- Sync DB calls are fine. FastAPI runs `def` endpoints in a threadpool, and **FastHTML runs sync handlers via `run_in_threadpool`** (core.py:330-331). The DB is tiny.
- **Do not put live device state in the DB** (current volume, active preset). It lives in memory in the service layer and is rebuilt from the devices on startup. Store only configuration: users, panels, controls, settings, and white-label branding.
- Plain `sqlite3` is a valid zero-dependency fallback, but you would hand-write the Pydantic schemas and migrations.

## 12. MonsterUI vs. hand-written CSS

**MonsterUI 1.0.47** (released 2026-07-31) builds its theme headers from these CDN URLs (monsterui/core.py:84-97, 186-201):
- Franken UI 2.0.0
- **`https://cdn.tailwindcss.com/3.4.17`**, i.e. Tailwind's in-browser *Play CDN* JIT compiler
- DaisyUI 4.12.24
- optionally highlight.js and others

Tailwind itself says the Play CDN is *"designed for development purposes only"* (https://v3.tailwindcss.com/docs/installation/play-cdn).

`Theme.local_headers()` is not a real offline mode:
- It re-downloads every CDN file **on every call** (that is, every app start), with no cache check, so it needs network access each time (core.py:99-105, 260-264).
- It does `import httpx`, but httpx is only a `dev` extra of monsterui 1.0.47, and python-fasthtml now depends on `httpx2`. In an environment without httpx it raises `ModuleNotFoundError` (simulated by blocking the `httpx` import).
- The KaTeX imports stay hard-coded to jsdelivr even in local mode (core.py:236-239).

The theme mode lives in `localStorage["__FRANKEN__"]` and a `.dark` class (core.py:52-79), which competes with our server-rendered `data-theme`.

**Verdict: don't use MonsterUI here.** For a few touch-first screens (big preset buttons, a large volume fader, a PIN pad) on low-power SBC kiosks, hand-written CSS is better on every count:
- **No runtime CSS compiler and no CDN.** It works offline, which matters on low-power kiosks.
- **Easier white-labeling:** brand colors, logo and fonts are a handful of `--brand-*` tokens.
- **We fully control touch targets and motion.**

Keep it to roughly 3 to 5 small CSS files (`tokens.css`, `base.css`, `panel.css`, `admin.css`). MonsterUI's component vocabulary is nice for admin CRUD pages, but it is not worth two theme systems.

---

## 13. Recommended `src/` layout

The package name stays generic, and the brand lives in data, which keeps the app white-label friendly.

```
automation-server/
├── pyproject.toml                 # uv project; [project.scripts] automation-server = "automation_server.cli:main"
├── uv.lock
├── config/settings.example.toml   # host/port, db path, device IPs, brand dir, secret via env
├── brands/
│   └── <site>/                    # white-label pack: brand.toml (name, colors), logo.svg, favicon.svg, overrides.css
├── src/automation_server/
│   ├── main.py                    # create_app(settings) -> FastAPI (Option A′); `app = create_app()`
│   ├── cli.py                     # runs uvicorn with workers=1
│   ├── settings.py                # pydantic-settings (env + TOML)
│   ├── lifespan.py                # builds Services; starts/stops drivers; yields {'services': ...}
│   ├── services/
│   │   ├── hub.py                 # websocket registry + broadcast (§7)
│   │   ├── state.py               # in-memory live state + change events
│   │   └── controls.py            # set_volume / recall_preset -> drivers; emits events -> hub
│   ├── drivers/
│   │   ├── base.py                # Protocols: AudioDriver, LightingDriver (start/stop/health)
│   │   ├── x32.py                 # X32 over OSC/UDP
│   │   ├── qlcplus.py             # QLC+ (OSC or its web API)
│   │   ├── conductor.py           # future: show-controller slot
│   │   └── mock.py                # simulators for dev/tests
│   ├── db/  engine.py  models.py  repo.py                 # SQLModel + SQLite (WAL)
│   ├── auth/ passwords.py  sessions.py  pin.py  api_keys.py  # admin login, PIN unlock w/ expiry + rate limit, API keys
│   ├── api/                       # FastAPI: JSON + OpenAPI
│   │   ├── __init__.py            # api_router = APIRouter(prefix="/api/v1"); JSON 404 catch-all
│   │   ├── deps.py  schemas.py
│   │   └── routes/ status.py audio.py lighting.py panels.py admin.py
│   ├── ui/                        # FastHTML: HTML + htmx + ws
│   │   ├── app.py                 # create_ui(settings) -> FastHTML(sess_cls=None, default_hdrs=False, ...)
│   │   ├── theme.py               # theme Beforeware (§9) + brand tokens
│   │   ├── components/ layout.py controls.py toasts.py icons.py
│   │   └── pages/ panel.py advanced.py login.py admin/…   # each: ar = UIRouter(); ar.to_app(ui)
│   └── static/
│       ├── css/ tokens.css base.css panel.css admin.css
│       ├── js/ theme.js panel.js
│       └── vendor/ htmx-2.0.11.min.js  htmx-ext-ws-2.0.4.js
└── tests/  conftest.py (TestClient(create_app(test_settings)) as ctx manager)  test_api.py  test_ui.py  test_ws.py  drivers/
```

Conventions:
- **Imports:** never `from fasthtml.common import *` in a module that touches FastAPI. Import `from fasthtml.core import APIRouter as UIRouter`.
- **Dependency direction:** `services/` and `drivers/` import nothing from `api/` or `ui/`. Both web layers call `services`.
- **One process:** `uvicorn automation_server.main:app --workers 1`.

---

## 14. Gotchas checklist (all reproduced on 0.14.13 unless noted)

1. The default static route from `fast_app()` allows path traversal (#912). Use a `StaticFiles` mount.
2. `FastHTML(lifespan=@asynccontextmanager fn)` raises `TypeError`. Use a bare async-gen, or let FastAPI own the lifespan.
3. A mounted app's lifespan never runs, and `--workers N` runs the lifespan N times.
4. `app.setup_ws()` is broken (`AttributeError`).
5. `bool(htmx)` is always True. Check `htmx.request`.
6. `fasthtml.common` star-import shadows FastAPI names (`APIRouter`, `Request` and more).
7. Importing fasthtml lets `{param}` match empty segments in *all* Starlette/FastAPI routes.
8. Under a mount prefix, `hx_get=fn`, `fn.to()`, `req.url_for()` and Beforeware `skip` need care. Mount the UI at `/`.
9. `Mount('/')` must be added last. Unknown `/api/*` paths get FastHTML's text 404 (no `Content-Type`) unless you add a catch-all.
10. Without `secret_key`, FastHTML writes `./.sesskey`, even with `sess_cls=None`.
11. All default JS/CSS comes from CDNs, some of it unpinned (`surreal@main`, `pico@latest`). Vendor what you use.
12. Handler params can be filled from cookies or headers of the same name.
13. The session cookie is signed, not encrypted: base64 JSON with an itsdangerous `TimestampSigner` signature (fasthtml core.py:1183-1187; Starlette's `SessionMiddleware`, which A′ uses, does the same: starlette/middleware/sessions.py:30, 54, 69). Store only ids and flags in it, never secrets.
14. `fast_app(db_file=...)` needs `fastlite` installed separately.
15. App-level `before`/Beforeware never runs on websocket routes. Authorize sockets in the `conn` handler.
16. `after` hooks must be sync. An `async def` after-hook is never awaited and corrupts the response.
17. A bare `@rt` inside a factory function gets a path and name prefixed with the factory name (`/create_ui_panel`). Use explicit paths and `name=`.
18. An unannotated param named `r`/`s` (any prefix of `request`/`session`) silently receives the Request/session.

## 15. UNVERIFIED / not tested

- Real browser behaviour: the htmx ws extension's reconnect, slider feel with `throttle:`, `light-dark()` support on the kiosk SBC's browser. Only server-side output and protocol were tested.
- htmx 4 (`htmx4=True`) with fasthtml.js (FastHTML's own TODO, core.py:621). Not evaluated; stay on htmx 2.
- Sending slider values over the websocket (`ws_send` with `hx_trigger`) instead of HTTP POST was not tested in a browser. HTTP POST plus a ws broadcast is proven.

## Sources

- Installed source (scratch venv paths above): `fasthtml/core.py`, `fastapp.py`, `components.py`, `xtend.py`, `toaster.py`, `live_reload.py`, `pico.py` (python-fasthtml 0.14.13); `starlette/routing.py`, `starlette/requests.py`, `starlette/middleware/sessions.py` (starlette 1.9.0); `fastapi/applications.py`, `fastapi/routing.py`, `fastapi/telemetry/*` (fastapi 0.146.0); `monsterui/core.py` (1.0.47); `fastlite` 0.2.4 metadata.
- Test snippets: `fh-research/snippets/` in the scratch directory (`t1_basics.py` to `t11_sqlmodel.py`) and `fh-research/proof/`; they were not kept. A copy of the proof is in `docs/research/fasthtml-fastapi-proof/`.
- PyPI JSON API (release dates): https://pypi.org/pypi/python-fasthtml/json (also fastlite, sqlmodel, monsterui)
- npm registry: https://registry.npmjs.org/htmx.org, https://registry.npmjs.org/htmx-ext-ws, https://registry.npmjs.org/htmx-ext-sse
- htmx ws extension: https://htmx.org/extensions/ws/; hx-trigger: https://htmx.org/attributes/hx-trigger/
- fasthtml.js source: https://cdn.jsdelivr.net/gh/answerdotai/fasthtml-js@1.0.12/fasthtml.js
- FastHTML issues: #912 https://github.com/AnswerDotAI/fasthtml/issues/912, #888 https://github.com/AnswerDotAI/fasthtml/issues/888, #687 https://github.com/AnswerDotAI/fasthtml/issues/687, #530 https://github.com/AnswerDotAI/fasthtml/issues/530, #88 https://github.com/AnswerDotAI/fasthtml/issues/88 (the maintainer suggests returning dicts from FastHTML instead of FastAPI; that gives no OpenAPI, which we need for integrations)
- FastHTML docs, Combining Routes (`Mount`, `uri("books:list")`): https://www.fastht.ml/docs/explains/routes.html
- FastAPI lifespan / sub-app note: https://fastapi.tiangolo.com/advanced/events/; sub-applications: https://fastapi.tiangolo.com/advanced/sub-applications/
- Tailwind Play CDN note: https://v3.tailwindcss.com/docs/installation/play-cdn
- Added by verification: FastHTML #918 https://github.com/AnswerDotAI/fasthtml/issues/918, PR #919 https://github.com/AnswerDotAI/fasthtml/pull/919; htmx-ext-ws source https://cdn.jsdelivr.net/npm/htmx-ext-ws@2.0.4/ws.js (and `@2.0.3`); htmx 2.0.11 source https://cdn.jsdelivr.net/npm/htmx.org@2.0.11/dist/htmx.js; MDN browser-compat-data https://github.com/mdn/browser-compat-data/blob/main/css/types/color.json

---

## Verification log

**Date:** 2026-10-18. **Method:** this was an adversarial re-check: each claim was treated as false until a primary source or a run confirmed it.
- **Environment:** a fresh scratch venv (`verify-fasthtml/.venv` in a temporary directory), built independently of the original `fh-research` venv. `uv pip install python-fasthtml fastapi uvicorn monsterui fastlite sqlmodel httpx websockets pytest` resolved to the same versions the doc names.
- **Probe scripts:** `verify-fasthtml/tests/v1_core.py`, `v2_more.py` and `v3_options.py`, plus inline runs. Each ran with its working directory set to an empty scratch dir.
- **Proof re-run:** the proof in `fasthtml-fastapi-proof/` was copied to `verify-fasthtml/proof/` and re-run under pytest, a real `uvicorn` (port 8765) and `--workers 2`.
- **Upstream checks:** GitHub issues and PRs were checked with `gh`. The doc's line numbers were checked against the installed source, given relative to `site-packages`.

**Result:** 97 claims checked. 82 confirmed (some with caveats added), 11 corrected in place (row 28 counts as corrected), 4 unverified. Fixes were also added for gotchas the original missed, marked *new*.

| # | Claim (section) | Status | Evidence / source |
|---|---|---|---|
| 1 | python-fasthtml 0.14.13, PyPI upload 2026-09-03 (§0) | confirmed | PyPI JSON `upload_time 2026-09-03T01:18:38`; GitHub release v0.14.13 (`gh release list`) |
| 2 | fastapi 0.146.0, starlette 1.9.0, uvicorn 0.54.0, fastcore 2.2.33, pydantic 2.14.1 (§0) | confirmed | fresh `uv pip install`; PyPI JSON |
| 3 | monsterui 1.0.47 (2026-07-31), fastlite 0.2.4, sqlmodel 0.0.48 on SQLAlchemy 2.1.5 (§11-12) | confirmed | PyPI JSON; installed dist-info |
| 4 | npm: htmx.org latest 2.0.11 / next 4.0.0; htmx-ext-ws 2.0.4; htmx-ext-sse 2.2.4 (§4) | confirmed | registry.npmjs.org dist-tags |
| 5 | Bundled htmx 2.0.7, htmx-ext-ws 2.0.3, fasthtml-js 1.0.12, `surreal@main`, `css-scope-inline@main` (§1.1, §4) | confirmed | fasthtml/core.py:558, 567-571; rendered default page |
| 6 | `htmx4=True` → htmx 4.0.0, `metaCharacter "-"` meta, TODO comment (§1.1) | confirmed (detail added) | core.py:617-622; also rewrites `ws`→`ws4`, core.py:690 |
| 7 | `FastHTML.__init__` signature (§1.1) | confirmed | `inspect.signature` output identical; core.py:681-686 |
| 8 | `FastHTML` subclasses `Starlette` (§1) | confirmed | core.py:679 |
| 9 | `fast_app` at fastapp.py:27-90 (§1) | **corrected** | file has 89 lines; range is 27-89 |
| 10 | `hdrs` appended after default headers (§1.1) | confirmed | core.py:693-694; rendered `<head>` order |
| 11 | `exts='ws'` → htmx-ext-ws 2.0.3; no `'sse'`, only `'sse4'` (§1.1, §8) | confirmed | core.py:548-564; `FastHTML(exts='sse')` raises `KeyError: 'sse'` |
| 12 | pico only in `fast_app`, `@anyblades/pico@latest` (§1.1) | confirmed | fastapp.py:44, 68; pico.py:24; rendered page |
| 13 | No `secret_key` → writes `./.sesskey` even with `sess_cls=None` (§1.1, §14.10) | confirmed | core.py:576-583, 703; reproduced in empty dir |
| 14 | `sess_cls=None` disables session middleware (§1.1) | confirmed | core.py:704-707; `app.user_middleware == []` |
| 15 | `before`/`after` run in route wrapper; `before` short-circuits (§1.1) | confirmed; **new** caveats added | core.py:752-777. *New:* not run for ws routes (core.py:345-365, reproduced); `after` not awaited (core.py:774, async hook corrupted the response) |
| 16 | Beforeware `skip` = `re.fullmatch` on full path incl. mount prefix (§1.1, §10.3) | confirmed | core.py:766; `/ui/login` not skipped by `r'/login'` |
| 17 | `htmlkw` deep-copied per request, no leak (§1.1, §9) | confirmed | core.py:760; `/a` sets dark, `/b` renders bare `<html>` |
| 18 | Unknown kwargs → `<body>` attrs (§1.1) | confirmed | core.py:686, 465; `cls='kiosk'` → `<body class="kiosk">` |
| 19 | `canonical` forces `https://` (§1.1) | confirmed | core.py:492-495; `http://192.168.1.5:8000` → `https://192.168.1.5:8000/` |
| 20 | Default 404 is "plain-text" (§1.1, §10.4, §14.9) | **corrected** (nuance) | core.py:710 `Response('404 Not Found')` has **no Content-Type header** (verified) |
| 21 | `fast_app` always calls `static_route_exts(static_path='.')` (§1.1) | confirmed | fastapp.py:62, 76 |
| 22 | live-reload body leak at live_reload.py:196-200, `ws://` at :151 (§1.2) | **corrected** | live_reload.py is 60 lines; correct refs are 57-61 and 12. Behaviour reproduced: `<body reload-attempts="1" reload-interval="1000">` |
| 23 | fastlite is only a `dev` extra (§1.2) | confirmed | python_fasthtml METADATA `Requires-Dist: fastlite; extra == "dev"` |
| 24 | Depends on `httpx2`, not `httpx` (§1.2) | confirmed | METADATA; core.py:941, 1173 |
| 25 | `FastHTML(lifespan=@asynccontextmanager)` → `TypeError` (exact message) (§1.3) | confirmed | core.py:669-674; reproduced verbatim |
| 26 | Starlette 1.x deprecates async-gen lifespans (§1.3) | confirmed | starlette/routing.py:601-607 |
| 27 | `set_lifespan` assigns `router.lifespan_context` directly (§1.3) | confirmed | core.py:870-873 (also auto-wraps a bare async-gen) |
| 28 | Bare `@rt` → `'/' + fn name`, `index` → `/`, GET+POST (§2) | confirmed for module level; **corrected** for factories | core.py:834-850. Inside `create_ui()` the path becomes `/create_ui_panel`, even for `index` (nested_name, core.py:817-819; reproduced) |
| 29 | Verb-named fn handles only that verb; `PUT /` → 405 (§2) | confirmed | core.py:849; reproduced |
| 30 | Failed cast → 404; missing required → 400 (§2) | confirmed | core.py:293-301; `/panel/x` 404, `/need` 400 |
| 31 | Lookup order path → cookie → header → query → form (§2) | confirmed | core.py:286-292; cookie value beat query value |
| 32 | `pin` param fillable from cookie or header (§2) | confirmed | reproduced both |
| 33 | Special-name list (§2) | **corrected** | missing `ws` and `resp`; *new:* prefix match (`r`, `s`, …) gives Request/session (core.py:270-271, reproduced) |
| 34 | Unannotated non-special params ignored with `UserWarning` (§2) | confirmed | core.py:136, 755; warning text captured |
| 35 | `str(fn)` = pattern; `fn.to(pid=2, a=1)` → `/panel/2?a=1` (§2) | confirmed | core.py:803-814 |
| 36 | FastHTML `APIRouter` + `ar.ws` work via `to_app` (§2) | confirmed (quirk added) | core.py:962-999; `@ar.ws` returns `None` (core.py:998) |
| 37 | Attribute mapping; `True` → bare attr; `name=id` for named tags (§3) | confirmed | components.py:46, 87-99; `<form ... ws-send>`, `<input id="vol" name="vol">` |
| 38 | `Script`/`Style` unescaped; `Form` default multipart (§3) | confirmed | xtend.py:39-41, 61-69 |
| 39 | Return-value handling (dict → FastHTML JSONResponse, Response passthrough, HttpHeader, BackgroundTask) (§3) | confirmed | core.py:245, 475-489, 513-530; dict → `application/json` |
| 40 | `HX-Request` → bare fragment (§3) | confirmed | core.py:469-472; `'<span id="out">3:77</span>'` reproduced |
| 41 | Head placement; `hdrs.insert(0, Script)` lands after handler heads (§3, §9) | confirmed | core.py:497-505, 466; rendered order Title, Meta, Style, Base, BOOT script, defaults, app hdrs; handler `Script` in body |
| 42 | Range-slider example output (§3) | confirmed | byte-identical render |
| 43 | `throttle:`/`changed` modifiers; `100ms` valid (§3) | confirmed | htmx.org/attributes/hx-trigger; htmx 2.0.11 `parseInterval`, htmx.js:373-385 |
| 44 | fasthtml.js helper list (§4) | confirmed | fetched fasthtml-js@1.0.12 (52 lines): `_$`, `_$$`, `$H`, `$E`, `proc_htmx`, `domReadyExecute`, `hx_multipart` |
| 45 | `hx_*` kwargs supported "for every htmx v2 attribute (components.py:48-68)" (§4) | **corrected** (nuance) | the list omits `hx_boost`/`hx_encoding`/`hx_disinherit`, but any `hx_*` kwarg passes through (rendered `hx-boost="true"`) |
| 46 | `bool(htmx)` always True (§4) | confirmed | core.py:119; `bool=True req=None` without headers |
| 47 | `Redirect` → `HX-Redirect` / 303 (§4) | confirmed | core.py:533-538; reproduced |
| 48 | `HtmxResponseHeaders` builds `HX-*` headers (§4, §9) | confirmed | core.py:171-179; `hx-refresh: true` |
| 49 | Toasts: setup/add/inject; survives redirect; stock CSS `min-width: 400px` (§5) | confirmed | toaster.py:19, 48-64; toast text present after `POST /login` → 303 → `/` |
| 50 | `/%2e%2e/secret.yml` leaks via `fast_app` static route; `StaticFiles` → 404 (§6) | confirmed | reproduced: `(200, 'SECRET')` vs `(404)`; core.py:1033-1037 |
| 51 | #912 open, filed 2026-08-02, "calls it unauthenticated arbitrary file read" (§6) | **corrected** | open and dated as stated, but that phrase is in a *comment* (lackas), not the issue. Fix PR #919 still open; `main` still vulnerable (`gh api .../contents/fasthtml/core.py`) |
| 52 | Static extension list includes yml/yaml/xml/csv/txt/html/zip (§6) | confirmed | core.py:1030 |
| 53 | Static route GET/HEAD only on 0.14.13 (#888) (§6) | confirmed | route methods `['GET','HEAD']`; `POST /ok.css` → 405 |
| 54 | `StaticNoCache`, `StaticImmutable`, `vurl` (§6) | confirmed | core.py:1047-1071 |
| 55 | `app.ws(path, conn, disconn, name)` (§7) | **corrected** (minor) | also takes `middleware=None` (core.py:791) |
| 56 | ws JSON-decoded; `HEADERS` → header lookup; `hx_trigger` gets element id (§7) | confirmed | core.py:334-337; reply `echo hello from f1` |
| 57 | "A non-`None` return value is also sent" (§7) | **corrected** | code is `if resp:` (truthy), core.py:352; *new:* missing-param `ValueError` text is sent to client (core.py:353, reproduced) |
| 58 | `conn`/`disconn` get injection (`ws`, `send`) (§7) | confirmed | reproduced `('conn','WebSocket',True)` |
| 59 | ws ext swaps by id as `hx-swap-oob="true"`; server can override (§7) | confirmed | htmx-ext-ws 2.0.4 ws.js:143; htmx.org/extensions/ws |
| 60 | ws ext auto-reconnects with exponential backoff + jitter (§7) | confirmed (caveat added) | ws.js:27-28, 390-398; *new:* only on close codes 1006/1011/1012/1013 (ws.js:256; 2.0.3 lacks 1011) |
| 61 | `setup_ws()` broken: `AttributeError` (§7) | confirmed | core.py:1148-1157; reproduced exact message |
| 62 | Hub/broadcast; API POST → ws broadcast (§7, §10.5) | confirmed | proof pytest passes; real uvicorn `check.py` output reproduced |
| 63 | `ws.scope['session']` populated by outer `SessionMiddleware` (§7) | confirmed | A′ probe: `sess={'user': 'admin'}`; *new:* `await ws.close(4401)` in `conn` works (client got close 4401) |
| 64 | `EventStream`, `sse_message(ft, event=...)` (§8) | confirmed | core.py:368-370; components.py:250-255 (default `event='message'` omits the `event:` line) |
| 65 | Theme Beforeware output (§9) | confirmed | `/panel` → `data-theme="dark" data-theme-pref="dark"`; `/admin` → `data-theme-pref="system"` |
| 66 | `set_theme` returns `HX-Refresh` + cookie (§9) | confirmed | reproduced headers |
| 67 | A single shared theme cookie also flips the kiosk pages (§9) | confirmed | after `as_theme=light`, `/panel` rendered light |
| 68 | `light-dark()` needs Chromium 123+ (§9) | confirmed | MDN BCD: Chrome 123, Firefox 120, Safari 17.5 |
| 69 | Kiosk SBC browser supports `light-dark()` (§9) | **unverified** | depends on SBC image, not testable here |
| 70 | Options matrix A / A′ / B / C (§10.1) | confirmed | independent probe `v3_options.py`: lifespan counts, `request.state` visibility, session sharing, ws, docs URLs and route-order 404 all match every cell |
| 71 | Only outermost lifespan runs; FastAPI docs quote (§10.2) | confirmed | probe counts; https://fastapi.tiangolo.com/advanced/events/ |
| 72 | `--workers 2` runs lifespan twice; `--reload` is one worker (§10.2) | confirmed | two `LIFESPAN START` pids; uvicorn/main.py:625-628, config.py:368 |
| 73 | Mounted FastHTML's `app`/`state`/`req.app` are FastHTML; #687 open (§10.2) | confirmed | `app=FastHTML reqapp=FastHTML`; `gh issue view 687` OPEN |
| 74 | URL-generation table, `/` vs `/ui` (§10.3) | confirmed (note added) | every row reproduced; *new:* without `name=`, factory routes are `create_ui_*`, so string lookups fail |
| 75 | `_find_targets` verbs; `url_path_for` patched with `root_path`; `.to()` formats only (§10.3) | confirmed | core.py:409-433, 811 |
| 76 | `scope["router"]` set by outer router only (§10.3) | confirmed | starlette/routing.py:683-684; requests.py:200 |
| 77 | #530 open (§10.3) | confirmed | `gh issue view 530` OPEN |
| 78 | Star-import exports 705 names incl. FastAPI-clashing names (§10.4) | confirmed | `exec('from fasthtml.common import *')` → 705; all 12 listed names present |
| 79 | Convertor patch; `/api/v1/panels/` → `panel_id=""`; `int` defends (§10.4) | confirmed | core.py:399, 1029; starlette/convertors.py:21, 34; `{"panel_id":""}`; int → 422 |
| 80 | Unknown `/api/*` falls through; catch-all gives JSON 404 (§10.4) | confirmed | reproduced both |
| 81 | `Mount('/')` must be last (§10.4) | confirmed | router added after mount → 404 |
| 82 | FastAPI OTel hooks at applications.py:1174-1194, _runtime.py:43-75, _asgi.py:174-182 (§10.4) | **corrected** (line refs) | behaviour confirmed; refs are applications.py:1175-1195, _runtime.py:42-70, _asgi.py:174-190 |
| 83 | Real-server run transcript (§10.5) | confirmed | re-run matched line for line (only the tick counter differs, which is timing) |
| 84 | No `.sesskey` created; `pytest test_recommended.py` passes (§10.5) | confirmed | proof dir listing; `1 passed` |
| 85 | SQLModel + WAL + `foreign_keys=ON` via connect event (§11) | confirmed | ran: `PRAGMA journal_mode` → `wal`, `foreign_keys` → 1 |
| 86 | fastlite MiniDataAPI calls; deps `apswutils` + `apsw`; `create(..., transform=True)` (§11) | confirmed | ran `db.create/insert/[pk]/(where=)/update`; apswutils METADATA `Requires-Dist: apsw`; fastapp.py:13-14 |
| 87 | FastHTML runs sync handlers in threadpool; FastAPI `def` endpoints too (§11) | confirmed | core.py:330-331; fastapi/routing.py:139 |
| 88 | MonsterUI CDN URLs (Franken UI 2.0.0, Tailwind Play CDN 3.4.17, DaisyUI 4.12.24) (§12) | confirmed | monsterui/core.py:84-97, 186-201 |
| 89 | Tailwind: Play CDN "designed for development purposes only" (§12) | confirmed | https://v3.tailwindcss.com/docs/installation/play-cdn |
| 90 | `local_headers()` downloads files "the first time it runs" (§12) | **corrected** | downloads on **every** call with no cache (core.py:99-105, 260-264); needs `httpx` (dev extra only, `ModuleNotFoundError` when blocked); KaTeX stays on CDN (core.py:236-239) |
| 91 | MonsterUI mode in `localStorage["__FRANKEN__"]` + `.dark` (§12) | confirmed | monsterui/core.py:52-79 |
| 92 | Session cookie is signed, not encrypted (§14.13) | confirmed (source added) | decoded payload `b'{"user": "admin"}'`; starlette/middleware/sessions.py:30, 54, 69 |
| 93 | #88: maintainer suggests returning dicts from FastHTML (Sources) | confirmed | jph00 comment on #88 |
| 94 | FastHTML docs show `Mount` + `uri("books:list")` (Sources) | confirmed | https://www.fastht.ml/docs/explains/routes.html |
| 95 | htmx 4 + fasthtml.js compatibility (§15) | **unverified** | upstream TODO, core.py:621; not evaluated |
| 96 | Real-browser ws reconnect and slider feel (§15) | **unverified** | server/protocol only; reconnect *rules* confirmed from ws.js source (row 60) |
| 97 | Slider values over `ws_send` in a browser (§15) | **unverified** | not browser-tested |
