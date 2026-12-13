# QLC+ integration research: WebSocket API vs. OSC input

*Research date: 2026-10-18. Audience: whoever builds the lighting backend of this automation server.*

## TL;DR

- **Use the QLC+ WebSocket API** at `ws://<qlc-host>:9999/qlcplusWS`. It lets the server list functions, start and stop any function by ID without a Virtual Console widget, get pushed `FUNCTION|<id>|Running/Stopped` events, and set the Grand Master. That covers scenes, chasers and a master dimmer. For a zone level, a VC slider can be set and read back over the same socket.
- **Don't use OSC to talk to QLC+.** OSC input is UDP, one-way and unacknowledged, and it can only drive VC widgets. You have to bind each widget by hand in the QLC+ UI. Feedback is opt-in, goes per-universe to an IP you configure, and loses its path after a QLC+ restart unless you ship a custom input profile. Keep OSC for the X32.
- **Target QLC+ 4.14.4 (released 2026-03-15).** The core messages are the same in QLC+ 5.x (5.3.0, released 2026-10-05), so the same adapter can carry over. On QLC+ 5, launch with the long options (`--web-auth`, `--web-port`). Its Qt parser reads `-wa` as `-w -a <next arg>`, so auth stays **off**, and it exits on `-wp` (§2.1).
- **Watch out for these QLC+ 4.x quirks.** Each one is cited below.
  1. Widget and Grand-Master push messages only start after something fetches the VC web page (`GET /`). Every fetch adds another duplicate signal connection.
  2. There are no request IDs, and several commands never reply.
  3. `isProjectLoaded` clears its flag when you read it.
  4. `getWidgetSubIdList` with an unknown widget ID dereferences a null pointer, which would crash QLC+.
  5. Function and widget names aren't escaped, so a `|` in a name breaks list parsing.
  6. Loading a project resets the Grand Master to 255.
  7. QLC+ 4.13.x uses a hand-rolled WebSocket server that never answers client pings.
  8. Without `--web-auth`, any LAN host can send `QLC+SYS|REBOOT`, which runs `sudo shutdown -r now` on Linux. The reboot happens if the account running QLC+ has passwordless sudo.
  9. Send numeric arguments as plain integers. QLC+ parses them with Qt's `toInt()`/`toUInt()`, which return 0 on failure. So `GM_VALUE|80.5` sets the Grand Master to 0, and `setFunctionStatus|5|1.0` *stops* function 5 (§2.6).
- **There's a tested prototype** in [`qlcplus-proto/`](qlcplus-proto/): an asyncio client (reconnect with backoff, heartbeat, name-to-ID resolution, resync after a restart), an in-process mock QLC+ server, and 7 pytest tests. The tests pass against the mock with websockets 17.2 on Python 3.12. They have not been run against a real QLC+ instance.

---

## 0. Sources and method

All protocol details come from the QLC+ source, cloned and read locally:

| Tree | Ref | Commit |
|---|---|---|
| Latest v4 release | tag `QLC+_4.14.4` | `027e6d4fdb0680ce6fc6f1fd2c6d0eebe1d08c94` |
| Latest v5 release | tag `QLC+_5.3.0` | `f0f302f901b0bb56c2e8d5d6838c3aeed20013c0` |
| master (builds 4.14.5 and 5.3.1 dev) | `master` | `4c13ab36421a5618fbf6976eda0ec97e03983014` |
| Older, for version deltas | `QLC+_4.13.1`, `4.14.0`–`4.14.3` | single files fetched from raw.githubusercontent.com |

Release dates come from the GitHub releases API: 4.13.1 on 2024-05-31, 4.14.3 on 2025-07-03, 4.14.4 on 2026-03-15, 5.0.0 on 2025-10-05 and 5.3.0 on 2026-10-05.

Citations use the short forms below. Line numbers refer to the 4.14.4 tag unless stated otherwise.

- `V4:path#Lx-y` means `https://github.com/mcallegari/qlcplus/blob/QLC%2B_4.14.4/path#Lx-Ly`
- `V5:path#Lx-y` means the same file at tag `QLC%2B_5.3.0`
- `V413:path#Lx-y` means the same file at tag `QLC%2B_4.13.1`

Official docs used: [v5 Web API](https://docs.qlcplus.org/v5/advanced/web-interface/web-api), [v4 web interface](https://docs.qlcplus.org/v4/advanced/web-interface), [v4 command-line parameters](https://docs.qlcplus.org/v4/advanced/command-line-parameters) and [v4 OSC plugin](https://docs.qlcplus.org/v4/plugins/osc). The v4 docs URL `/v4/advanced/web-api` returned 404. The bundled test page `webaccess/res/Test_Web_API.html` is the de facto v4 API reference.

Python libraries were installed in a scratch venv and read from source: `websockets` 17.2, `python-osc` 1.10.2, `pytest-asyncio` 1.4.0.

---

## 1. Version landscape

- The `master` branch builds both product lines. `variables.cmake` sets `APPVERSION "5.3.1"` and binary `qlcplus5` when `qmlui` is on, and otherwise `"4.14.5"` with binary `qlcplus` (`master:variables.cmake#L57-L66`). QLC+ 4 is the QtWidgets UI and QLC+ 5 is the QML UI.
- Both lines share the HTTP and WebSocket server code (`webaccess/src/webaccessbase.cpp`) and the `QLC+API` command set. QLC+ 4 uses `webaccess.cpp` and QLC+ 5 uses `webaccess-qml.cpp`.
- Since 4.14.0 the WebSocket transport is Qt's `QWebSocketServer` (`V4:webaccess/src/qhttpserver/qhttpconnection.cpp#L376-L380`). 4.13.x used a custom frame parser (§2.9).
- **Recommendation:** run QLC+ **4.14.4**. It is the newest stable v4, it includes `getWidgetFunction`, and the first site's QLC+ show files are most likely v4 workspaces. *UNVERIFIED: which QLC+ version the first site actually runs. Check `qlcplus --version`.*

---

## 2. The Web / WebSocket API

### 2.1 Enabling it (QLC+ 4.14.4 command line)

The flags are listed in `printUsage()` (`V4:main/main.cpp#L155-L179`) and parsed in `V4:main/main.cpp#L241-L285`:

| Flag | Effect |
|---|---|
| `-w` / `--web` | Start the web server. |
| `-wp <port>` / `--web-port <port>` | Use a port other than the default. |
| `-wa` / `--web-auth` | Turn on the web server **and** HTTP Basic authentication. |
| `-a <file>` / `--web-auth-file <file>` | Password file. The default is `$HOME/.qlcplus/web_passwd` on Linux (`V4:webaccess/src/webaccessauth.cpp#L37-L42`, `V4:variables.cmake#L118-L125`, `V4:engine/src/qlcconfig.h.in#L9`). In 4.x, `-a` alone does not turn on the web server. |
| `-o <file>` / `--open <file>` | Load this workspace at startup. |
| `-p` / `--operate` | Start in Operate mode. **VC widgets ignore WebSocket and OSC input in Design mode** (§2.8). |
| `-k` / `--kiosk` | Kiosk mode: VC only, Operate mode forced. |
| `-n` / `--nogui`, `-m` / `--nowm` | Hide the GUI (help text says it "requires --nowm"); tell QLC+ there's no window manager. |

- **Port and bind address.** The default port is `DEFAULT_PORT_NUMBER 9999`, and the server listens on `QHostAddress::Any`, meaning all interfaces (`V4:webaccess/src/webaccessbase.cpp#L44`, `#L78`).
- **Startup order.** The web server is created *after* the `-o` workspace has loaded and Operate or kiosk mode has been applied (`V4:main/main.cpp#L350-L375`).

Example launch on the lighting PC:

```bash
qlcplus -o /srv/qlc/gym.qxw -p -wa -a /srv/qlc/web_passwd   # add -k for a locked kiosk
```

**QLC+ 5.** `qmlui/main.cpp` registers the option names `w/web`, `wp/web-port`, `wa/web-auth`, `a/web-auth-file`, `k/kiosk` and `o/open` with `QCommandLineParser` (`V5:qmlui/main.cpp#L71-L126`). **The two-letter short forms don't work.** By default, QCommandLineParser splits a single-dash word into single-letter options. This was checked with Qt 6.8.1's QCommandLineParser (PySide6), using the same option table:

- `-wa` parses as `-w` plus `-a <next arg>`. The web server starts, `--web-auth` is **not** set, and the next argument is taken as the password-file path.
- `-wp 9999` fails with "Unknown option 'p'", and `parser.process()` exits with status 1.
- `-p` also fails, because there is no `-p/--operate` option.
- `-o` takes no value. The workspace is the positional `[file]` argument (`V5:qmlui/main.cpp#L71-L75`, `#L213-L224`).
- Any of `--web`, `--web-port`, `--web-auth` or `--web-auth-file` turns on the web server (`V5:qmlui/main.cpp#L138-L142`).

A correct QLC+ 5 launch is `qlcplus5 --web-auth --web-auth-file /srv/qlc/web_passwd /srv/qlc/gym.qxw`. QLC+ 5 also has a separate "native server" on TCP 9998, enabled with `-s/--server` (`V5:qmlui/tardis/networkmanager.cpp#L40`, `V5:qmlui/main.cpp#L128-L134`, `#L230-L252`). It isn't covered here.

### 2.2 Transport

- **Endpoint.** The WebSocket upgrade is accepted only for `/qlcplusWS` (`V4:webaccess/src/webaccessbase.cpp#L276-L281`). In 4.x the match is on `req->url().toString()`, so don't add a query string (`V4:webaccess/src/webaccess.cpp#L70`). 5.x matches on the path only (`V5:webaccess/src/webaccess-qml.cpp#L443`). The bundled client uses `"ws://" + window.location.host + "/qlcplusWS"` (`V4:webaccess/res/websocket.js#L26`).
- **Authentication runs before the upgrade.** `slotHandleHTTPRequest` calls `authenticateRequest()` for every HTTP request, including the upgrade (`V4:webaccess/src/webaccess.cpp#L64-L75`). With `--web-auth`, a Python client must send `Authorization: Basic …`. It can pass `additional_headers=` or put the credentials in the URI: websockets builds Basic auth from `uri.user_info` (`websockets/client.py#L111-L112`). The user record, including its level, is attached to the connection (`V4:webaccess/src/webaccessbase.cpp#L188-L202`).
- **Server-side keepalive.** Each connection gets a `QTimer` that calls `m_webSocket->ping()` every 5000 ms (`V4:webaccess/src/qhttpserver/qhttpconnection.cpp#L403-L410`, `#L438-L442`).
- **Client pings.** Qt's `QWebSocketPrivate::processPing` replies to client pings with a pong automatically ([qtwebsockets 5.15 `qwebsocket_p.cpp` L1200-1215](https://github.com/qt/qtwebsockets/blob/5.15/src/websockets/qwebsocket_p.cpp#L1200-L1215)), so client keepalive pings work on 4.14+. They do **not** work on 4.13 (§2.9).
- **No compression or TLS.** QWebSocketServer supports no extensions, so permessage-deflate is never accepted ([qtwebsockets 5.15 `qwebsocketserver_p.cpp` L326-329](https://github.com/qt/qtwebsockets/blob/5.15/src/websockets/qwebsocketserver_p.cpp#L326-L329)). There is also no TLS. Plain `ws://` with Basic auth means credentials are only base64-encoded on the wire.
- **Writes are best-effort.** `webSocketWrite()` sends only if the socket is in `ConnectedState` and otherwise drops the message silently (`V4:webaccess/src/qhttpserver/qhttpconnection.cpp#L444-L450`).
- **Multiple clients are supported.** Pushes are broadcast to every socket in `m_webSocketsList` (`V4:webaccess/src/webaccessbase.cpp#L141-L145`).

### 2.3 Authentication levels and security

User levels (`V4:webaccess/src/webaccessauth.h#L32-L40`):

| Level | Value |
|---|---|
| `GUEST_LEVEL` | 0 |
| `LOGGED_IN_LEVEL` | 1 |
| `VC_ONLY_LEVEL` | 10 |
| `SIMPLE_DESK_AND_VC_LEVEL` | 20 |
| `SUPER_ADMIN_LEVEL` | 100 |

- **Password file format.** One user per line: `username:passwordHash:userLevel:hashType:salt`, where `passwordHash = hex(H(password + salt))` and H defaults to sha256 (`V4:webaccess/src/webaccessauth.cpp#L59-L61`, `#L234-L259`, `webaccessauth.h#L27`). ⚠️ Everything after the hash is optional. **A line with no `userLevel` gets `NOT_PROVIDED_LEVEL`, which is 100 (super-admin)** (`V4:webaccess/src/webaccessauth.cpp#L74`, `webaccessauth.h#L39`). An unknown `hashType` falls back to sha1 (`#L253-L257`). Always write all five fields.
- **Auth only works once an admin exists.** If no user has level 100 or higher, *authentication is silently disabled* and every request is treated as level 100 (`V4:webaccess/src/webaccessauth.cpp#L125-L127`). The [v4 docs](https://docs.qlcplus.org/v4/advanced/web-interface) say the same thing.

Required level per command (4.14.4):

| Command | Minimum level | Source |
|---|---|---|
| `QLC+API\|…` | 10 | `V4:webaccess/src/webaccess.cpp#L129-L130` |
| `getChannelsValues`, `sdReset*` | 20 | `V4:webaccess/src/webaccess.cpp#L398`, `#L414`, `#L429` |
| `CH\|…` | 20 | `V4:webaccess/src/webaccess.cpp#L449` |
| widget operations | 10 | `V4:webaccess/src/webaccess.cpp#L473-L474` |
| `GM_VALUE` | **no check at all** | `V4:webaccess/src/webaccess.cpp#L461-L466`. master and 5.x require 20 (`V5:webaccess/src/webaccessbase.cpp#L634-L645`). |
| `QLC+CMD\|opMode` (toggles Design/Operate) | **no check** | `V4:webaccess/src/webaccess.cpp#L115-L124` |
| `QLC+IO`, `QLC+AUTH`, `QLC+SYS` | 100 | `V4:webaccess/src/webaccessbase.cpp#L417-L632` |

- **Requests below the required level are dropped silently, with no reply.** A wrong level therefore looks like a hung server. If every request times out right after a successful connect, check the account's level first.
- ⚠️ **Security.** `QLC+SYS|REBOOT` and `QLC+SYS|HALT` run `sudo shutdown -r now` and `sudo shutdown -h now` on Linux (`V4:webaccess/src/webaccessbase.cpp#L619-L630`). This only works if QLC+'s user can sudo without a password. *UNVERIFIED for any particular image.* `QLC+IO|…` rewrites I/O patches, and `POST /loadProject` replaces the show. Without `--web-auth`, anyone on the LAN can do all of this. **Recommendation:**
  - Run with `--web-auth`.
  - Create one admin account for humans and a **level-20 service account** for the automation server. Level 20 is enough for everything we use, including `GM_VALUE` on master/5.x and `CH`.
  - Firewall TCP 9999 so only the automation server and the admin workstation can reach it.

### 2.4 Framing rules (applies to everything below)

- **Pipe-delimited text.** Every message is one text frame. QLC+ splits it with `data.split("|")` (`V4:webaccess/src/webaccess.cpp#L111`). There is no escaping or quoting, so a `|` inside a function or widget name corrupts list replies.
- **Reply shape.** Replies look like `QLC+API|<cmd>|<payload…>`. The prefix is built at `#L137`, and the reply is written once at the end of the handler (`#L444`).
- **No request IDs.** QLC+ handles each message synchronously on the Qt event loop and replies on the same socket. On one connection, **replies arrive in request order, interleaved with pushes**.
- **Some requests never get a reply:**
  - `setFunctionStatus`, which returns early (`#L189-L206`)
  - `CH`, `GM_VALUE`, `POLL`, `QLC+CMD`, and every widget operation
  - any `QLC+API` request with too few arguments, which hits the `if (cmdList.count() < N) return;` guards
  - any request from a user whose level is too low

  Unknown `QLC+API` names *do* get a reply with an empty payload, because control falls through to `#L444`.
- **Lists without a trailing pipe.** List replies strip their trailing `|` with `truncate(length - 1)` (`#L157-L158`, `#L218-L219`). With zero functions the reply is just `QLC+API|getFunctionsList`, with no trailing pipe or payload field.

### 2.5 `QLC+API` command reference (4.14.4)

All arguments are decimal strings. Function and widget IDs are QLC+ internal IDs. "Univ" and "addr" are **1-based** in this API.

| Request | Reply | Notes |
|---|---|---|
| `QLC+API\|isProjectLoaded` | `QLC+API\|isProjectLoaded\|true\|false` | ⚠️ In 4.x, reading `true` **resets the flag** (`#L139-L148`), so it is destructive. The flag is set when the VC emits `loaded()` (`#L2008-L2011`). In 5.x the read doesn't reset it (`V5:webaccess/src/webaccess-qml.cpp#L529-L532`). Don't use it as a heartbeat. |
| `QLC+API\|getFunctionsNumber` | `…\|<count>` | `#L149-L152`. Cheap and side-effect-free, so it's the **heartbeat of choice**. |
| `QLC+API\|getFunctionsList` | `…\|<id>\|<name>\|<id>\|<name>…` | `#L153-L159`. Uses `f->name()` only, not the folder path. Names aren't unique. |
| `QLC+API\|getFunctionType\|<fid>` | `…\|Scene\|Chaser\|EFX\|Collection\|Script\|RGBMatrix\|Show\|Sequence\|Audio\|Video\|Undefined` | `#L160-L171`. The strings are untranslated constants (`V4:engine/src/function.cpp#L47-L57`). An unknown ID returns `Undefined`. The reply does **not** echo the ID. |
| `QLC+API\|getFunctionStatus\|<fid>` | `…\|Running\|Stopped\|Undefined` | `#L172-L188`. The reply does **not** echo the ID. |
| `QLC+API\|setFunctionStatus\|<fid>\|<0\|1>` | *(none)* | `#L189-L206`. `1` calls `f->start(masterTimer, FunctionParent::master())` if the function is stopped. `0` calls `f->stop(FunctionParent::master())` if it is running. See §2.8. |
| `QLC+API\|getWidgetsNumber` | `…\|<count>` | `#L207-L212`. In master, a missing main frame returns `-1`. |
| `QLC+API\|getWidgetsList` | `…\|<wid>\|<caption>…` | `#L213-L220`. Includes all nested widgets, so frames count too. |
| `QLC+API\|getWidgetType\|<wid>` | `…\|<wid>\|<type>` | `#L221-L232`. ⚠️ The type strings are passed through `tr()` (`V4:ui/src/virtualconsole/vcwidget.cpp#L137-L157`): Button, Slider, XYPad, Frame, Solo frame, Speed dial, Cue list, Label, Audio Triggers, Animation, Clock, Unknown. **They are localized when QLC+ runs in a non-English locale.** |
| `QLC+API\|getWidgetFunction\|<wid>` | `…\|<wid>\|<fid>\|<ftype>\|<fname>`, or `…\|<wid>\|0\|Undefined\|` | **New in 4.14.4** (`#L233-L300`). Works for Button, Cue List, and Slider in Playback mode. |
| `QLC+API\|getWidgetStatus\|<wid>` | `…\|<wid>\|<status>` | `#L301-L356`. Button: `255` active, `127` monitoring, `0` off. Slider: `sliderValue()`. Cue list: `PLAY\|<idx>\|` or `STOP`. Animation: slider value. Other types: `0`. An unknown widget returns an empty payload. |
| `QLC+API\|getWidgetSubIdList\|<wid>` | `…\|<id>\|<label>…` | `#L357-L395`. Lists Animation custom controls or XY-Pad presets. ⚠️ **4.14.4 calls `widget->type()` without a null check** (`#L362-L364`), so an unknown ID dereferences a null pointer. The null check exists in the QLC+ 4 file `webaccess/src/webaccess.cpp` on master and at the 5.3.0 tag (`V5:webaccess/src/webaccess.cpp#L355-L364`), so it should ship in 4.14.5. QLC+ 5's own `webaccess-qml.cpp` doesn't implement this command at all; it returns the empty unknown-command reply (`V5:webaccess/src/webaccess-qml.cpp#L518-L762`). Never call it with an ID you haven't seen in `getWidgetsList`. |
| `QLC+API\|getChannelsValues\|<univ>\|<addr>[\|<count>]` | `…\|<idx>\|<value>\|<type>\|<override>\|…` | `#L396-L411`, format at `V4:webaccess/src/webaccesssimpledesk.cpp#L102-L128`. 4.14.4 added the 4th field `override`. 4.14.3 and earlier send 3 fields per channel. `type` is the channel-group number, or `<group>.#RRGGBB` for intensity channels. |
| `QLC+API\|sdResetChannel\|<absAddr>` | a `getChannelsValues` reply for the current Simple Desk page | `#L412-L426`. Releases a Simple-Desk override. |
| `QLC+API\|sdResetUniverse\|<univ>` | as above | `#L427-L441`. |

### 2.6 Non-`QLC+API` commands (client to QLC+)

| Message | Effect | Source |
|---|---|---|
| `CH\|<absAddr>\|<0-255>` | Sets a Simple Desk channel. `absAddr` is 1-based and runs continuously across universes, so universe 2 channel 1 is 513. Simple Desk values override functions until released with `sdResetChannel`. | `V4:webaccess/src/webaccess.cpp#L447-L460`, `V4:webaccess/res/Test_Web_API.html#L547-L552` |
| `GM_VALUE\|<0-255>` | Sets the Grand Master. Write-only: **there is no `get` API in 4.x**. The value is `uchar value = cmdList[1].toInt()`, so it isn't clamped. 256 wraps to 0, and a non-integer string such as `80.5` parses to **0 (Grand Master at zero)**. 4.x has no argument-count guard, so a bare `GM_VALUE` with no `\|` indexes past the end of the list. 5.x adds a guard (`V5:webaccess/src/webaccessbase.cpp#L639-L640`). Always send `GM_VALUE\|<int 0-255>`. | `#L461-L466` |
| `POLL` | Ignored. A client-side keepalive that gets no reply. | `#L467-L468` |
| `QLC+CMD\|opMode` | **Toggles** Design/Operate mode. There's no way to read the current mode, so don't use it and launch with `-p`/`-k` instead. | `#L115-L124` |
| `<wid>\|<value>` | Button: non-zero calls `pressFunction()` and `0` calls `releaseFunction()`. Slider: `setSliderValue(value, false, true)` + `updateFeedback()`. Audio triggers: on/off. | `#L480-L511` |
| `<wid>\|PLAY\|STOP\|PREV\|NEXT`, `<wid>\|STEP\|<idx>`, `CUE_STEP_NOTE`, `CUE_SHOWPANEL`, `CUE_SIDECHANGE` | Cue List control | `#L512-L535` |
| `<wid>\|NEXT_PG\|PREV_PG`, `<wid>\|FRAME_DISABLE\|<0\|1>` | Frame / Solo Frame | `#L536-L547` |
| `<wid>\|S` (play/pause), `<wid>\|R` (reset) | Clock | `#L548-L556` |
| `<wid>\|MATRIX_SLIDER_CHANGE\|v`, `MATRIX_COMBO_CHANGE\|name`, `MATRIX_COLOR_CHANGE\|COLOR_n\|rgb`, `MATRIX_KNOB\|id\|v`, `MATRIX_PUSHBUTTON\|id` | Animation (RGB Matrix) widget | `#L557-L579` |

Points to know before using widget commands:

- **Slider values aren't rescaled.** WebSocket slider values are applied in the slider's *own* range (`scale = false`, `V4:ui/src/virtualconsole/vcslider.cpp#L1350-L1395`). A Level slider with limits 0–100 takes 0–100. In 4.x the value is first cast to `uchar` (`V4:webaccess/src/webaccess.cpp#L482-L484`), so anything above 255 wraps.
- **Numbers must be plain integers.** Every numeric field is parsed with `QString::toInt()` or `toUInt()`, which return 0 when parsing fails. Examples: `<wid>|127.5` releases a button or sets a slider to 0, and `setFunctionStatus|<fid>|1.0` means status 0, so it stops the function. Checked with Qt 6.8.1 `QByteArray::toInt`/`toUInt`, which use the same parser: `"80.5"` and `"1.0"` both give `(0, False)`.
- **Buttons follow their action type.** A **Toggle** button toggles on every press (send `255` and optionally `0`). A **Flash** button is on while pressed. A **Blackout** or **Stop All** button acts on press (`V4:ui/src/virtualconsole/vcbutton.cpp#L714-L804`). To set a toggle button to a known state, read `getWidgetStatus` first.

**QLC+ 5.x additions** (`V5:webaccess/src/webaccess-qml.cpp#L504-L1030`; see the [v5 docs](https://docs.qlcplus.org/v5/advanced/web-interface/web-api)):

- `VC_PAGE|<n>`
- Frame `PAGE|<n>` and `COLLAPSE`
- Slider `SLIDER_OVERRIDE`, `CNG_PRESET` and `CNG_COLORS`
- XY Pad and Speed Dial commands
- Audio `AUDIO_VOLUME`
- Clock `CLOCK_PLAY` and `CLOCK_RESET`, with legacy `S`/`R` still accepted
- Animation commands renamed to `MATRIX_SLIDER|…` and `MATRIX_COLOR_n|…`
- `QLC+CMD` is ignored

### 2.7 Unsolicited push messages (QLC+ to client), and the big caveat

| Push | Meaning | Wired up | Source |
|---|---|---|---|
| `FUNCTION\|<fid>\|Running` / `FUNCTION\|<fid>\|Stopped` | Any function started or stopped, including chaser steps and collection children, from any source (desk, MIDI, VC, API) | **Always**, in the constructor | `V4:webaccess/src/webaccessbase.cpp#L84-L87`, `V4:webaccess/src/webaccess.cpp#L600-L612`, emitted by `V4:engine/src/mastertimer.cpp#L259`, `#L300` |
| `<wid>\|BUTTON\|<0\|127\|255>`, `<wid>\|BUTTON_DISABLE\|<0\|1>` | Button state | Only when the VC HTML is generated | `#L895-L922`, connected at `#L949-L952` |
| `<wid>\|SLIDER\|<value>\|<display text>`, `<wid>\|SLIDER_DISABLE\|…` | Slider moved by anyone (desk, MIDI, OSC, web) | Only when the VC HTML is generated | `#L957-L976`, connected at `#L1047-L1050` |
| `GM_VALUE\|<value>\|<display>` | Grand Master changed. Display is `NNN` in Limit mode and `NN%` in Reduce mode. | Only when the VC HTML is generated **and** the GM slider is set visible in VC properties | `#L1895-L1910`, connected at `#L1950-L1951` after the early return at `#L1914-L1915` |
| `<wid>\|CUE\|idx`, `CUE_STEP_NOTE`, `CUE_PROGRESS`, `CUE_SIDECHANGE`, `CUE_CHANGE`, `CUE_SHOWPANEL`, `CUE_DISABLE` | Cue list | VC HTML | `#L1126-L1235` |
| `<wid>\|FRAME\|page`, `FRAME_DISABLE`, `LABEL_DISABLE`, `AUDIOTRIGGERS`, `CLOCK`, `CLOCK_DISABLE`, `MATRIX_*` | Other widgets | VC HTML | `#L657-L675`, `#L1055-L1099`, `#L1523-L1636` |
| `ALERT\|<text>` | Message for the user, for example from admin commands | n/a | `V4:webaccess/src/webaccessbase.cpp#L501-L616` |

> **The big caveat (QLC+ 4.x).**
>
> - **Widget and GM pushes need the VC page.** The `connect()` calls that feed every widget and GM push live inside `getButtonHTML()`, `getSliderHTML()`, `getGrandMasterSliderHTML()` and the other HTML generators. They run only when someone requests the VC page (`GET /` → `getVCHTML()`, `V4:webaccess/src/webaccess.cpp#L84`, `#L1956-L2000`). A bare WebSocket client that never fetches `/` gets **`FUNCTION|…` pushes only**.
> - **Every fetch adds duplicates.** The `connect()` calls don't pass `Qt::UniqueConnection`; `grep UniqueConnection webaccess/src/*.cpp` finds nothing in 4.14.4, 5.3.0 or master. So **each `GET /` adds another copy of every connection**, and from then on every widget change is pushed N times to every client. Per Qt's `QObject::connect` documentation, duplicate connections emit once per connection.
> - **A project reload clears only the widget connections.** Loading a project destroys the old widgets, and their connections go with them. The **GM** connection is on `m_doc->inputOutputMap()` (`#L1950`). That `InputOutputMap` is created once in the `Doc` constructor and deleted only in its destructor (`V4:engine/src/doc.cpp#L68`, `#L106`). A project load clears the `Doc`'s contents but doesn't recreate the `Doc` (`V4:ui/src/app.cpp#L474-L488`, `#L495-L498`). So every `GET /` while the GM slider is visible adds one more GM connection, and those duplicates stay until QLC+ exits.
> - **`GET /` isn't the only trigger.** Any HTTP request that `handleCommonHTTPRequest` doesn't handle falls through to `getVCHTML()`. That includes a `.png`, `.jpg`, `.bmp` or `.svg` path that fails to load (`V4:webaccess/src/webaccessbase.cpp#L354-L373`, `#L394-L400`, `V4:webaccess/src/webaccess.cpp#L84`). A browser opening QLC+'s own web UI adds connections too.
> - **Field reports match.** A [forum user](https://forum.qlcplus.org/viewtopic.php?p=72439) (Mar–Apr 2024) saw no button or fader feedback until they opened QLC+'s own web page. Their workaround was "I simply send a HTTP GET request to the QLC+ server". They guessed at the cause, but the code path above explains it.
>
> **QLC+ 5.x** wires the GM push in the constructor (`V5:webaccess/src/webaccess-qml.cpp#L418-L430`). Widget pushes are wired while building `GET /vc.json`, deduplicated per widget ID, and the dedupe set is cleared when a project loads (`V5:webaccess/src/webaccess-qml.cpp#L1135-L1141`, `#L1383-L1391`, `#L1058-L1062`). The push formats for `FUNCTION`, `BUTTON`, `SLIDER` and `GM_VALUE` are unchanged (`V5:…#L1046-L1056`, `#L1534`, `#L1575`, `#L1831`). One difference: the 5.x `GM_VALUE` display field is always `NN%`, with no `NNN` Limit-mode form (`#L1827-L1833`).

**Implication for our server:**

- Treat `FUNCTION|…` pushes as the primary live-state feed.
- Poll `getWidgetStatus` at about 1 Hz for the few VC sliders we expose.
- Treat every push as idempotent state, not as a delta, and deduplicate.
- Optionally do one `GET /` per QLC+ process lifetime to enable slider pushes. This needs Basic auth when `--web-auth` is on. Widget pushes stop after a project load. If you `GET /` again to bring them back, the GM push doubles, because GM connections survive loads.

### 2.8 Can functions be started without a VC widget? Yes. Semantics:

- **Starting.** `setFunctionStatus|<fid>|1` calls `Function::start(..., FunctionParent::master())` directly (`V4:webaccess/src/webaccess.cpp#L198-L204`). No VC widget is involved, and the code path has no Design/Operate check. *UNVERIFIED on hardware, but nothing in `Function::start` (`V4:engine/src/function.cpp#L1141-L1174`) checks the doc mode.*
- **Fade times.** The function uses its own fade and duration settings. The API has no override for fade, intensity or flash.
- **No restart.** Starting a running function is a no-op. The source is already in `m_sources`, and the handler only starts a function when `!f->isRunning()`.
- **Stopping is a hard stop.** `stop(FunctionParent::master())` **clears all sources** (`V4:engine/src/function.cpp#L1184-L1206`), so it also stops a function that a VC button or a parent chaser started.
- **IDs survive restarts.** Function IDs are saved in the `.qxw` file (`Function` `ID` attribute) and re-used on load: `Function::loader` → `doc->addFunction(function, id)` (`V4:engine/src/function.cpp#L959`, `V4:engine/src/doc.cpp#L1020-L1054`). VC widget IDs persist the same way (`V4:ui/src/virtualconsole/vcwidget.cpp#L839-L840`, `#L1023`). **IDs stay the same across QLC+ restarts while the same project file is loaded.** They change only when the project is edited (delete and re-create) or a different project is loaded.
- **VC widgets need Operate mode.** VC widget actions from WebSocket or OSC are ignored in Design mode: `pressFunction` and `releaseFunction` start with `if (mode() == Doc::Design) return;` (`V4:ui/src/virtualconsole/vcbutton.cpp#L716-L718`, `#L790-L792`), and external input is dropped when `acceptsInput() == false` (`#L548-L550`). Sliders are a partial exception. A WebSocket `<wid>|<v>` still stores the value, but Level and Playback sliders are unregistered as DMX sources in Design mode, so nothing is output (`V4:ui/src/virtualconsole/vcslider.cpp#L345-L371`). Launch with `-p` or `-k`.
- **Grand Master defaults.** The GM defaults to `Reduce` mode on `Intensity` channels at 255 (`V4:engine/src/grandmaster.cpp` constructor). **It resets to 255 whenever a project loads** (`V4:ui/src/virtualconsole/virtualconsole.cpp#L1900-L1910`, `V4:engine/src/inputoutputmap.cpp#L315-L318`). The server has to re-assert its value after a restart or reload.
- **Submasters only dim button-started functions.** A Submaster slider dims only *active buttons in the same frame* (`V4:ui/src/virtualconsole/vcframe.cpp#L655-L666`, `vcbutton.cpp#L893-L903`). Functions started with `setFunctionStatus` put their button in *Monitoring* (127) state instead (`vcbutton.cpp#L806-L814`), so **a submaster won't dim them**. Use the GM for "master", or trigger presets by pressing the VC buttons.

### 2.9 Version differences that matter to a client

| Behaviour | 4.13.1 | 4.14.0–4.14.3 | 4.14.4 | 5.x (5.3.0) |
|---|---|---|---|---|
| WS implementation | custom (`V413:webaccess/src/qhttpserver/qhttpconnection.cpp#L336-L464`) | QWebSocketServer | QWebSocketServer | QWebSocketServer |
| Answers client **Ping** | **No.** Only Text and Close opcodes are handled (`V413:…#L442-L461`). | yes (Qt) | yes | yes |
| Server frame length > 65535 | broken: only a 16-bit length is written (`V413:…#L357-L364`) | ok | ok | ok |
| `getWidgetType` reply | `…\|<type>` | `…\|<wid>\|<type>` | same | same |
| `getWidgetStatus` reply | `…\|<status>` | `…\|<wid>\|<status>` | same | same |
| `getWidgetFunction` | – | – | yes | yes |
| `getChannelsValues` fields per channel | 3 | 3 | 4 (+override) | 4 |
| `getWidgetSubIdList` null check | no | no | no | not implemented in QML web access (empty reply); the null-check fix is in the 4.x file at the 5.3.0 tag (→ 4.14.5) |
| `GM_VALUE` auth check | none | none | none | level ≥ 20 |
| `GM_VALUE` handler | **no `return`: control falls through into the widget handler**, which runs `"GM_VALUE".toUInt()` = widget 0 with the same value (`V413:webaccess/src/webaccess.cpp#L768-L793`) | returns | returns | returns, plus a count guard |
| `isProjectLoaded` destructive read | yes | yes | yes | no |
| Widget/GM pushes need a page fetch | yes (`GET /`) | yes | yes | widgets: `GET /vc.json`; GM: no |

Consequence: **set `ping_interval=None` in the websockets client** and use an application-level heartbeat (`getFunctionsNumber`). That works on every version. Parse widget replies leniently: strip a leading `<wid>` field if it is present.

### 2.10 Other pitfalls

- **Names aren't unique, and `|` in a name breaks lists.** Detect an odd field count and refuse to guess. Adopt a show-file convention: unique preset names and no `|`.
- **Widget type strings are localized** (§2.5). Classify widgets by the `getWidgetStatus` shape or by configuration, not by matching `getWidgetType` strings.
- **`FUNCTION` pushes fire for child functions too.** A chaser stepping through scenes emits `Running`/`Stopped` for each step scene. The UI should show only the functions it maps.
- **`POST /loadProject` needs level 100** (`V4:webaccess/src/webaccessbase.cpp#L282-L298`). The automation server should not load projects.
- **`Test_Web_API.html` isn't installed with QLC+.** It's not in `WEBFILES` (`V4:webaccess/res/CMakeLists.txt`). Open it from a source checkout in a browser and point it at `<ip>:9999`. It's handy for manual checks.

---

## 3. The OSC input plugin

All references are 4.14.4 `plugins/osc/*`.

- **Lines are network interfaces.** One line exists per local IPv4 address, including 127.0.0.1 (`V4:plugins/osc/oscplugin.cpp#L35-L72`).
- **Ports.** For universe index *u* (0-based; QLC+ "Universe 1" is u=0):
  - input listens on UDP **7700 + u**, bound on `QHostAddress::Any` with `ShareAddress | ReuseAddressHint` (`V4:plugins/osc/osccontroller.cpp#L63`, `#L131`)
  - feedback and output go to UDP **9000 + u** (`#L74-L75`)
  - the docs agree: "listen on ports starting from 7700, plus the QLC+ universe minus one" and output "starting from 9000" ([OSC plugin docs](https://docs.qlcplus.org/v4/plugins/osc))
  - every port is configurable per universe (`#L104-L185`)
- **Feedback is off by default except on loopback.** The default feedback and output address is `QHostAddress::Null`, so *nothing is sent*, unless the line is 127.0.0.1, where it defaults to localhost (`#L64-L73`). For a remote controller you must set the feedback IP in the universe's **Inputs** section. Per the docs: "When patching a Input+Feedback line, the output IP/port you need to change are the ones in the 'Inputs' section."
- **Path to channel mapping (hashing).** Every OSC path is hashed to a 16-bit input channel with `Utils::getChecksum(path.toUtf8())` (`V4:plugins/osc/osccontroller.cpp#L226-L239`). That function is a nibble-table CRC-16 matching Qt's ISO 3309/X.25 `qChecksum` (`V4:plugins/interfaces/utils.h#L62-L103`).
  - A Python port is in [`qlcplus-proto/osc_channel_hash.py`](qlcplus-proto/osc_channel_hash.py). **Verified:** it reproduces all 307 OSC channel numbers in the bundled TouchOSC and Lemur `.qxi` profiles, and it returns the CRC-16/X-25 check value `0x906e` for `"123456789"`.
  - The QLC+ UI shows the hash **+1**. Per the docs: "There is an offset of 1 between the calculator and what you see in the Input Profile Editor." The raw value is what's stored in `.qxi` and `.qxw` files. The configuration dialog has a calculator for it (`V4:plugins/osc/configureosc.cpp#L251-L254`).
  - Hash collisions between paths are possible because it's only 16 bits.
- **Values:**
  - float `f` is converted with `(char)(255.0 * f)` and **truncated**, so 0.5 becomes 127 and values outside 0–1 overflow
  - double `d` is handled the same way
  - int `i` is taken as-is when below 256, and anything else becomes `iVal / 0xFFFFFF` (`V4:plugins/osc/oscpacketizer.cpp#L144-L201`)
  - strings are skipped; blobs aren't handled and misalign the arguments that follow (`#L121-L131`, `#L203-L222`)
  - a message with no numeric argument is dropped (`osccontroller.cpp#L358-L359`)
  - checked locally by encoding with python-osc and decoding with a Python transcription of `parseMessage`: `[0.5]→127`, `[1.0]→255`, `[128]→128`, `[0.25, 0.75]→[63, 191]`
- **Multi-argument messages and bundles.** A multi-argument message becomes the separate channels `<path>_0`, `<path>_1`, … (`osccontroller.cpp#L367-L377`). `#bundle` packets are supported (`oscpacketizer.cpp#L228-L277`).
- **Input buffering.** Input passes through `InputPatch`'s buffer. Only the latest value per channel per tick is kept, but on/off transitions always pass (`V4:engine/src/inputpatch.cpp#L213-L241`).
- **Binding to QLC+.** OSC input reaches **VC widgets** (buttons, sliders, cue lists, frames and so on). The only other consumers are the Grand Master slider's input binding and Channel Groups' input source (`V4:ui/src/grandmasterslider.cpp#L102`, `V4:engine/src/channelsgroup.cpp#L152-L185`). You bind each one with the widget's *External Input → Auto Detect* while sending the message, or by entering the channel number. There is **no OSC path that starts a function by ID**, and no query. Buttons press on value > 0 and release on 0 (Flash) or toggle on press (Toggle) (`V4:ui/src/virtualconsole/vcbutton.cpp#L546-L576`). Widgets in multipage frames use `(page << 16) | channel` (`#L552`). Input is ignored in Design mode.
- **Feedback path.** QLC+ sends a float in 0–1 to `feedbackIP:9000+u`, using the path from the universe's **input profile** (the OSC profile's channel *name* is the path: `V4:engine/src/qlcinputprofile.cpp#L338-L349`, `V4:ui/src/virtualconsole/vcwidget.cpp#L613-L636`, and it's passed through in `VCWidget::sendFeedback`, `#L719-L737`; float encoding is `value / 255.f`, `V4:plugins/osc/oscpacketizer.cpp#L81-L91`). Without a profile it reverse-looks-up the hash table, which "works only if the OSC widget has been previously moved by the user" (`osccontroller.cpp#L290-L294`). That table is in memory only, **so after a QLC+ restart feedback has no path until our server sends to that path again**. A custom `.qxi` profile fixes this.
- **OSC output.** QLC+ can also send DMX as OSC: `/<u>/dmx/<ch0>` with a float value, sent only for changed channels (`V4:plugins/osc/oscpacketizer.cpp#L37-L57`, `osccontroller.cpp#L241-L276`). It's useful for monitoring but chatty.

---

## 4. Comparison for our requirements

| Requirement | WebSocket API | OSC input plugin |
|---|---|---|
| Trigger scenes/chasers | ✅ `setFunctionStatus` by **function ID**; no VC needed; works in any mode per source | ⚠️ Only through a VC button bound by hand per preset; Operate mode required |
| Discover what exists | ✅ `getFunctionsList`, `getWidgetsList` | ❌ none |
| Master dimmer | ✅ `GM_VALUE` (write-only in 4.x; server owns the value). Optional VC slider through `<wid>\|v` plus `getWidgetStatus` | ⚠️ Through a bound VC slider (or GM input mapping in VC properties) |
| Live state on many panels | ✅ `FUNCTION` pushes always; slider/button by polling or by pushes after `GET /`; one socket, server fans out | ⚠️ Feedback only for bound widgets, needs a feedback IP plus an input profile, UDP with no delivery guarantee, no snapshot query after reconnect |
| Detect "QLC+ is down" | ✅ TCP/WS close, plus heartbeat timeout | ❌ only silence |
| Auth | Basic auth (weak but present) | none (anyone who can send UDP) |
| Survives QLC+ restart | ✅ reconnect and full resync | ⚠️ works, but feedback paths are lost without a profile |
| Setup in the show file | none beyond `-w`/`-wa` (+ `-p` if VC widgets are used) | one binding per control, plus a profile, plus per-universe IP config |

**Verdict: WebSocket API.** OSC adds nothing for this use case.

---

## 5. Recommended design

### 5.1 Architecture

- **One device adapter.** A single `QlcPlusClient` asyncio task per QLC+ instance holds **one** WebSocket. The server fans state out to the panels over its own SSE or WebSocket channel. Panels never talk to QLC+ directly.
- **A backend-agnostic interface.** Put the adapter behind an interface such as `LightingBackend` with `list_presets()`, `activate(preset)`, `set_master(pct)`, `state()` and an event stream. A later show-controller adapter can then replace it. *Out of scope here: any such controller's control API.*
- **Presets are referenced by name.** The white-label config names QLC+ functions (for example `"Full Gym"`) and resolves them to IDs at every connect and catalog change. An optional pinned `id:` disambiguates duplicates. Duplicate or missing names are reported on the admin page rather than guessed.

  ```toml
  [lighting.qlcplus]
  url = "ws://192.0.2.21:9999/qlcplusWS"
  username = "automation"           # level-20 account in QLC+'s web_passwd
  password_env = "QLC_PASSWORD"

  [[lighting.presets]]              # exclusive group = radio buttons on the panel
  group = "gym"
  label = "Full Gym"
  function = "Full Gym"
  [[lighting.presets]]
  group = "gym"
  label = "Stage"
  function = "Stage Wash"
  id = 2                            # optional pin if the name is ambiguous

  [lighting.master]
  kind = "grand_master"             # or { kind = "vc_slider", widget = "Master" }
  ```

- **Activating a preset.** Call `activate_exclusive(fid, group)`: start the target first, then stop the other running members of the group, so the functions' fade times can cross-fade. Alternatively, design the QLC+ VC with a Solo Frame and press its buttons, at the cost of the toggle semantics and the Operate-mode dependency.
- **Master level.** Use `GM_VALUE` with UI percent ×2.55, then `round()` and clamp to 0–255. Use `round()`, not `int()`, because `int(100 * 2.55)` is 254 in Python. Clamping matters because QLC+ wraps out-of-range values (§2.6). The server stores the desired value, re-sends it after every reconnect and catalog change, and is the source of truth because 4.x can't read the GM.

### 5.2 Robust client behaviour (implemented in the prototype)

- **Connect** with `websockets.asyncio.client.connect(url, additional_headers={"Authorization": "Basic …"}, ping_interval=None, compression=None, open_timeout=5)`. The keyword names were checked in the websockets 17.2 source (`websockets/asyncio/client.py#L272-L285`). **Also pass `proxy=None`.** The default is `proxy=True` (`#L276`), which sends the connection through any `ws_proxy`, `https_proxy`, `http_proxy` or SOCKS proxy in the environment unless `no_proxy` exempts the host (`#L357-L358`, `websockets/proxy.py#L97-L125`). A LAN-only device connection shouldn't depend on that. The prototype doesn't set this yet.
- **Write the reconnect loop yourself** rather than using `async for ws in connect(...)`.
  - The built-in iterator only retries `OSError`, timeouts, EOF and HTTP 500/502/503/504, and treats **401 as fatal** (`websockets/client.py#L360-L406`). For an unattended kiosk server we want to keep retrying with a long delay and surface "bad credentials" on the admin page.
  - The prototype uses capped exponential backoff with full jitter, 0.5 s → 30 s, and resets to the initial delay after a session that lasted more than 30 s.
  - For comparison, websockets' own default backoff is a random 0–5 s first delay, then 3.1 s × 1.618ⁿ capped at 90 s (`websockets/client.py#L409-L436`).
- **Resync after every connect.** `getFunctionsList` + `getWidgetsList` → re-resolve names → `getFunctionStatus` for each mapped function → re-assert the GM. QLC+ may have restarted, which resets GM and running state, or loaded a different project, which changes IDs.
- **Request/response matching.** Keep exactly one outstanding `QLC+API` request, guarded by a lock, and match the reply by command name. On a timeout (3 s), **close the socket and resync**, because a late reply could otherwise be mis-attributed (no request IDs). In-flight requests fail immediately when the socket closes. One exception to matching by name: `sdResetChannel` and `sdResetUniverse` reply under the name `getChannelsValues` (`V4:webaccess/src/webaccess.cpp#L422`, `#L437`). If the server ever sends them, it must expect that name.
- **Heartbeat.** Send `QLC+API|getFunctionsNumber` every 5 s. A timeout means a hung QLC+, so reconnect. A count change, or every 12th beat, triggers a catalog refresh, which catches project swaps that keep the same count.
- **Pushes.** Apply `FUNCTION|…`, `<wid>|SLIDER|…`, `<wid>|BUTTON|…` and `GM_VALUE|…` as idempotent state and emit events only on change. That absorbs the duplicate pushes from §2.7.
- **Listener callbacks run inline in the reader.** Keep them O(1), for example a `queue.put_nowait`, so a slow UI can't stall the device loop.

### 5.3 QLC+ host checklist

1. Run QLC+ 4.14.4 with `-o <show>.qxw -p -wa -a <passwd>` under systemd, restarting on failure. QLC+ 5 needs `--web-auth --web-auth-file <passwd> <show>.qxw` and no `-p` (§2.1). QLC+ 4 is a QtWidgets app and needs a display session. *UNVERIFIED: running it truly headless (Xvfb or `QT_QPA_PLATFORM=offscreen`); the help text documents `-n` as "requires --nowm".*
2. Create an admin user (level 100) and an `automation` user (level 20). Write all five password-file fields, because a line with no level becomes an admin (§2.3).
3. Firewall TCP 9999 to the automation server and the admin workstation.
4. In the show file:
   - give each preset function a unique name with no `|`
   - set fade-in and fade-out times on the functions themselves
   - leave GM mode at `Reduce`/`Intensity` unless there's a reason to change it
5. If a zone fader is wanted, add a VC Slider (Level mode on that zone's intensity channels, range 0–255) and reference it by caption. Expose it read/write through `<wid>|v` and `getWidgetStatus`.

---

## 6. Python client sketch

The full tested code is [`qlcplus-proto/qlcplus_client.py`](qlcplus-proto/qlcplus_client.py) (≈355 lines). These are the load-bearing parts:

```python
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

async def run(self) -> None:
    delay = self.backoff_initial
    while not self._stop.is_set():
        started = loop.time()
        try:
            async with connect(self.url,
                               additional_headers=self._headers or None,  # Basic auth for --web-auth
                               open_timeout=5,
                               ping_interval=None,   # QLC+ <= 4.13 never answers client pings
                               close_timeout=2,
                               compression=None,     # QLC+ never negotiates permessage-deflate
                               max_size=4 * 2**20) as ws:
                self._ws = ws
                await self._session(ws)   # reader + resync + heartbeat (+ widget poll)
        except InvalidStatus as exc:      # 401 bad creds / 404 wrong path: keep retrying, surface it
            log.error("QLC+ refused the handshake: HTTP %s", exc.response.status_code)
        except (OSError, TimeoutError, ConnectionClosed) as exc:
            log.info("QLC+ connection lost/failed: %r", exc)
        finally:
            self._ws = None               # emit {"connected": False} to the UI here
        if loop.time() - started > 30:
            delay = self.backoff_initial  # healthy session -> reset backoff
        await sleep_unless_stopped(random.uniform(0, delay))   # full jitter
        delay = min(self.backoff_max, delay * 2)

async def request(self, cmd: str, *args) -> list[str]:
    """QLC+API has no request ids: one outstanding request, match by command name."""
    async with self._api_lock:
        fut = loop.create_future()
        self._pending = (cmd, fut)
        try:
            await self._ws.send("|".join(["QLC+API", cmd, *map(str, args)]))
            return await asyncio.wait_for(fut, self.request_timeout)
        except TimeoutError:
            await self._ws.close(code=1011, reason="request timeout")  # resync from scratch
            raise
        finally:
            self._pending = None

async def _dispatch(self, msg: str) -> None:
    parts = msg.split("|")
    if parts[0] == "QLC+API":
        if self._pending and self._pending[0] == parts[1]:
            self._pending[1].set_result(parts[2:])
    elif parts[0] == "FUNCTION":            # always pushed, all versions
        self._set_running(int(parts[1]), parts[2] == "Running")
    elif parts[0] == "GM_VALUE":            # only after GET / (4.x) or always (5.x)
        self._set_gm(int(parts[1]))
    elif parts[0].isdigit() and parts[1] in ("SLIDER", "BUTTON"):
        self._set_widget(int(parts[0]), int(parts[2]))

async def activate_exclusive(self, fid: int, group: list[int]) -> None:
    await self._ws.send(f"QLC+API|setFunctionStatus|{fid}|1")      # no reply
    for other in group:
        if other != fid and other in self.state.running:
            await self._ws.send(f"QLC+API|setFunctionStatus|{other}|0")
```

**Mapping by ID or by name, and what a restart does:**

| Event | Effect on IDs | What the client does |
|---|---|---|
| QLC+ restarts with the same `.qxw` | IDs unchanged (persisted, §2.8) | Socket closes → backoff → reconnect → `_resync()` re-reads the list and statuses and re-sends the GM, since GM reset to 255. |
| Show file edited (scene deleted and re-created) | the re-created function gets a **new ID** | Catalog refresh, caught by the count change or the periodic refresh, re-resolves configured names. Pinned IDs that vanished are reported. |
| A different project is loaded through the QLC+ UI or web without a restart | arbitrary | Socket stays open. The periodic `getFunctionsList` refresh catches it, then re-resolve and re-send the GM. Widget-push connections in 4.x are gone, so polling covers that. |
| Network blip or QLC+ hangs | – | The heartbeat or a request timeout closes the socket, then the reconnect path runs. |

---

## 7. Testing without QLC+

**Mock server design.** See [`qlcplus-proto/mock_qlcplus.py`](qlcplus-proto/mock_qlcplus.py). It's an in-process `websockets.asyncio.server.serve()` on an ephemeral port that reproduces the 4.14.4 byte formats:

- `process_request` returns **404** for any path other than `/qlcplusWS` and **401** with `WWW-Authenticate: Basic realm="QLC+ web access"` when credentials are configured and don't match. Those are the same realm and 401 status QLC+ uses (`V4:webaccess/src/webaccessbase.cpp#L66`, header set at `V4:webaccess/src/webaccessauth.cpp#L132-L133`, 401 body at `#L191-L213`). The mock differs from real QLC+ in three known ways:
  - Real QLC+ answers `/` (and failed static-image paths) with **200** and the VC HTML, not 404 (`V4:webaccess/src/webaccessbase.cpp#L394-L400`).
  - Real QLC+ checks auth *before* the path, so wrong path plus bad credentials gives 401, not 404 (`V4:webaccess/src/webaccess.cpp#L66-L75`).
  - The mock clamps `GM_VALUE` to 0–255, but real QLC+ wraps it through a `uchar` cast (§2.6).
- It implements `getFunctionsNumber`, `getFunctionsList` (including the truncation quirk for an empty list), `getFunctionType`, `getFunctionStatus`, `setFunctionStatus` (no reply, broadcasts `FUNCTION|…`), `getWidgetsList`, `getWidgetType`, `getWidgetStatus`, `isProjectLoaded`, `GM_VALUE`, `POLL`, `CH`, and `<wid>|<v>` for sliders and toggle buttons.
- It replies with an empty payload for unknown API names and sends no reply for malformed requests.
- Quirk switches:
  - `flavor="4.13"`: widget replies without the widget ID
  - `vc_push_enabled`: widget and GM pushes only after "GET /"
  - `mute`: a hung QLC+
  - `credentials`: Basic auth
- Scenario hooks:
  - `restart(renumber=False|True)`: drops every socket, stops all functions and resets GM to 255; with `renumber=True` the same names come back with new IDs
  - `external_set_function(fid, on)`: a tech using the desk

**Tests.** See [`qlcplus-proto/test_qlcplus_client.py`](qlcplus-proto/test_qlcplus_client.py). There are 7 tests, all passing in a scratch venv: Python 3.12.12, websockets 17.2, pytest 9.1.1, pytest-asyncio 1.4.0. Run with `pytest -o asyncio_mode=auto`. They cover:

- pair parsing, including the `|`-in-name guard and ambiguous-name resolution
- catalog and widget polling
- start, push and exclusive activation, including a function started from the "desk"
- GM re-asserted after a restart
- names re-resolved after a renumbering restart
- reconnect after a hung server
- 401 handling and the 4.13 reply flavor

**Recommended test layers for the real project:**

1. **Unit:** the parser and state reducer, fed with recorded QLC+ message strings. Copy the formats from §2.5 and §2.7.
2. **Contract:** the adapter against `MockQlcPlus` (above). Run this in CI.
3. **Recorded fixtures:** once a real QLC+ 4.14.4 is available, log every frame the adapter sends and receives (`websockets` debug logging) during a scripted session. Replay the transcript in the mock to catch drift. *UNVERIFIED until run against real QLC+: everything in this doc is from source reading. The behaviours most worth confirming on real hardware are the §2.7 push wiring and duplicates, `setFunctionStatus` in Design mode, and the 4.14.4 `getWidgetSubIdList` crash. Test the crash on a throwaway instance only.*
4. **Manual:** open `webaccess/res/Test_Web_API.html` from a QLC+ source checkout and point it at the lighting PC to poke at the API by hand.
5. **UI development without hardware:** `python mock_qlcplus.py --port 9999` serves a fake gym show (4 functions and a master slider) that the FastAPI app can point at.

---

## 8. If OSC is ever needed (not recommended for QLC+)

Use it only if the WebSocket API is unavailable, for example because a site forbids enabling web access:

```python
from pythonosc.udp_client import SimpleUDPClient
qlc = SimpleUDPClient("192.0.2.21", 7700)           # universe 1 input port
qlc.send_message("/gym/preset/full", 1.0)           # float 0..1 -> 255 (press a bound button)
qlc.send_message("/gym/preset/full", 0.0)           # release
qlc.send_message("/gym/master", 0.8)                # -> 204 on a bound slider
# Channel number to type into QLC+ (UI shows +1): qlc_osc_channel("/gym/master")
```

Ship a custom `.qxi` OSC input profile whose channel names are these paths, so feedback survives restarts. Set the universe's feedback IP to the automation server, and listen on UDP 9000+u with `pythonosc.osc_server.AsyncIOOSCUDPServer`. The class was confirmed present in python-osc 1.10.2 (`pythonosc/osc_server.py#L147`).

---

## Verification log

*Adversarial fact-check, 2026-10-18.*

**Method:**

- Re-cloned `github.com/mcallegari/qlcplus` independently and checked out worktrees at `QLC+_4.13.1`, `4.14.0`, `4.14.3`, `4.14.4`, `5.3.0` and `master`.
- Re-read every cited line in those trees.
- Ran scripts in a scratch venv (`verify-qlcplus/`):
  - Python 3.12.12, websockets 17.2, python-osc 1.10.2, pytest 9.1.1, pytest-asyncio 1.4.0
  - PySide6 6.8.1, used only to run Qt's real `QCommandLineParser` and `QByteArray::toInt`
- Fetched the cited docs, the forum thread, the Qt sources and the GitHub releases API.

**Limits:** no live QLC+ instance was run. Behaviour on hardware is still *UNVERIFIED* (see the last rows). "V4", "V5" and "V413" mean the 4.14.4, 5.3.0 and 4.13.1 tags.

**Changes applied in this pass:**

- Corrected: rows 14, 15, 50 and 64.
- Refined: rows 44, 55, 78 and 86.
- Nuance or citation added: rows 7, 9, 10, 23, 35, 48, 52, 58, 66 and 70.
- New findings added: rows 82, 87, 88 and 89.

Every other row is confirmed as written, except row 91, which stays unverified.

| # | Claim | Status | Source / evidence |
|---|---|---|---|
| 1 | Tag commits: 4.14.4 = `027e6d4f…`, 5.3.0 = `f0f302f9…`, master = `4c13ab36…` | confirmed | `git rev-parse` on a fresh clone |
| 2 | Release dates: 4.13.1 on 2024-05-31, 4.14.3 on 2025-07-03, 4.14.4 on 2026-03-15, 5.0.0 on 2025-10-05, 5.3.0 on 2026-10-05; 4.14.4 is the newest v4 release | confirmed | GitHub API `releases/tags/QLC%2B_<v>` and `releases?per_page=8` (no 4.14.5 release; 5.3.0 is the latest) |
| 3 | master builds 5.3.1/`qlcplus5` (qmlui) and 4.14.5/`qlcplus` | confirmed | `master:variables.cmake#L57-L66` |
| 4 | QLC+ 4 uses `webaccess.cpp`, QLC+ 5 uses `webaccess-qml.cpp`; both share `webaccessbase.cpp` | confirmed | `V4:webaccess/src/CMakeLists.txt#L39-L45` |
| 5 | QWebSocketServer since 4.14.0; custom frame parser in 4.13.1 | confirmed | `V4:…/qhttpconnection.cpp#L376-L380`; 4.14.0 tree `#L351`; `V413:…#L336-L464` |
| 6 | v4 docs `/v4/advanced/web-api` returns 404; other cited doc URLs return 200 | confirmed | `curl -w %{http_code}` |
| 7 | v4 CLI flags `-w`, `-wp`, `-wa` (also enables web), `-a`, `-o`, `-p`, `-k`, `-n` ("requires --nowm"), `-m` | confirmed | `V4:main/main.cpp#L162-L177`, `#L241-L285`; printUsage cite corrected to `#L155-L179` |
| 8 | Default port 9999, listen on `QHostAddress::Any` | confirmed | `V4:webaccess/src/webaccessbase.cpp#L44`, `#L78` |
| 9 | Web server created after the `-o` load and Operate/kiosk mode | confirmed | `V4:main/main.cpp#L350-L375` (cite widened) |
| 10 | Default password file is `$HOME/.qlcplus/web_passwd` | confirmed | `webaccessauth.cpp#L37-L42`; `variables.cmake#L118-L125`; `engine/src/qlcconfig.h.in#L9` (cite corrected) |
| 11 | QLC+ 5 registers `w`/`wp`/`wa`/`a`/`k`/`o` | confirmed | `V5:qmlui/main.cpp#L71-L126` |
| 12 | QLC+ 5 has no `-p/--operate` | confirmed | same; `-p` → "Unknown option 'p'", exit 1 (QCommandLineParser test) |
| 13 | QLC+ 5 native server on TCP 9998 | confirmed | `V5:qmlui/tardis/networkmanager.cpp#L40`; enabled by `-s/--server` (`V5:qmlui/main.cpp#L128-L134`) |
| 14 | *Was UNVERIFIED:* whether QCommandLineParser accepts `-wp` | **corrected** | Qt 6.8.1 QCommandLineParser with QLC+ 5's option table (`scripts/qcmdline_check.py`): `-wp 9999` → "Unknown option 'p'" and `process()` exits 1. `-wa X` → web on, **web-auth off**, `web-auth-file='X'`. Long forms work. §2.1 and the TL;DR were rewritten. |
| 15 | QLC+ 5 `-o <file>` takes a value | **corrected** | `o/open` has no valueName. The file is the positional `[file]` (`V5:qmlui/main.cpp#L71-L75`, `#L213-L224`). The parser test shows `-o f` → `open=True`, `pos=['f']`. |
| 16 | WS upgrade only on `/qlcplusWS` | confirmed | `V4:webaccess/src/webaccessbase.cpp#L276-L281`; 4.x matches `url().toString()` (`webaccess.cpp#L70`), 5.x `url().path()` (`V5:webaccess-qml.cpp#L443`) |
| 17 | Bundled client URL `ws://host/qlcplusWS` | confirmed | `V4:webaccess/res/websocket.js#L26` |
| 18 | Auth runs before the upgrade and the user record is attached to the connection | confirmed | `V4:webaccess/src/webaccess.cpp#L64-L75`; `webaccessbase.cpp#L173-L202` |
| 19 | websockets builds Basic auth from `uri.user_info` | confirmed | `websockets/client.py#L111-L112` (17.2) |
| 20 | Server pings every 5000 ms | confirmed | `V4:…/qhttpconnection.cpp#L403-L410`, `#L438-L442` |
| 21 | Qt answers client pings | confirmed | qtwebsockets 5.15 `qwebsocket_p.cpp#L1200-L1216` (`processPing` writes `OpCodePong`) |
| 22 | 4.13.x doesn't answer pings, and server frames > 65535 bytes are broken | confirmed | `V413:…/qhttpconnection.cpp#L442-L461` (only Text and Close opcodes handled), `#L357-L364` (16-bit length only). The 4.13.0 tag has the same custom parser (`git show QLC+_4.13.0:…/qhttpconnection.cpp`, `#L442`, `#L457`). 4.13.0 and 4.13.1 are the only 4.13 tags. |
| 23 | No permessage-deflate | confirmed, cite added | Qt's `supportedExtensions()` returns an empty list ("no extensions are currently supported"), qtwebsockets 5.15 `qwebsocketserver_p.cpp#L326-L329` |
| 24 | `webSocketWrite` silently drops when not connected | confirmed | `V4:…/qhttpconnection.cpp#L444-L450` |
| 25 | Pushes broadcast to all sockets | confirmed | `V4:webaccess/src/webaccessbase.cpp#L141-L145` |
| 26 | User levels 0/1/10/20/100 | confirmed | `V4:webaccess/src/webaccessauth.h#L32-L40` |
| 27 | Password line format, `hex(H(pw+salt))`, sha256 default | confirmed | `webaccessauth.cpp#L59-L61`, `#L75`, `#L234-L259`; `.h#L27` |
| 28 | No admin (level ≥ 100) means auth silently disabled | confirmed | `webaccessauth.cpp#L125-L127`; v4 docs: without an admin "you will not be asked for any password" |
| 29 | `QLC+API` needs level 10 | confirmed | `V4:webaccess/src/webaccess.cpp#L129-L130` |
| 30 | `getChannelsValues`/`sdReset*` and `CH` need level 20 | confirmed | `#L398`, `#L414`, `#L429`, `#L449` |
| 31 | Widget operations need level 10 | confirmed | `#L473-L474` |
| 32 | `GM_VALUE` has no level check in 4.14.4; level 20 in 5.3.0 and master | confirmed | `V4:webaccess.cpp#L461-L466`; `V5:webaccessbase.cpp#L634-L645`; `master:webaccessbase.cpp#L634-L644` |
| 33 | `QLC+CMD\|opMode` has no check (4.x) | confirmed | `V4:webaccess.cpp#L115-L124`; 5.x ignores `QLC+CMD` (`V5:webaccess-qml.cpp#L504-L507`) |
| 34 | `QLC+IO`, `QLC+AUTH`, `QLC+SYS` need level 100 | confirmed | `V4:webaccessbase.cpp#L417-L632` |
| 35 | `REBOOT`/`HALT` run `sudo shutdown -r/-h now` | confirmed, nuance added | `V4:webaccessbase.cpp#L619-L630`; Linux-only `#if` (`#L558`). Succeeds only if sudo needs no password (*UNVERIFIED per image*). |
| 36 | `POST /loadProject` needs level 100 | confirmed | `V4:webaccessbase.cpp#L282-L298` (method not checked) |
| 37 | Pipe split, no escaping | confirmed | `V4:webaccess.cpp#L111`, `#L156`, `#L217` |
| 38 | Reply prefix built at `#L137`, written at `#L444` | confirmed | `V4:webaccess.cpp#L137`, `#L444` |
| 39 | `setFunctionStatus`, `CH`, `GM_VALUE`, `POLL`, `QLC+CMD` and widget operations get no reply; too-few-args and low-level requests get no reply; unknown API names get an empty payload | confirmed | `V4:webaccess.cpp#L132-L446`, `#L447-L584` |
| 40 | Empty `getFunctionsList` reply is `QLC+API\|getFunctionsList` (truncation) | confirmed | `#L153-L159`, `#L213-L220` |
| 41 | `isProjectLoaded` is destructive in 4.x and not in 5.x; flag set on VC `loaded()` | confirmed | `V4:webaccess.cpp#L139-L148`, `#L56-L57`, `#L2008-L2011`; `V5:webaccess-qml.cpp#L529-L532`. Also destructive in 4.13.1 (`#L526`), 4.14.0 (`#L541`) and 4.14.3 (`#L570`). |
| 42 | `getFunctionType` strings and `Undefined` for unknown IDs; `getFunctionStatus` reply formats; neither echoes the ID | confirmed | `V4:webaccess.cpp#L160-L188`; `V4:engine/src/function.cpp#L47-L57`, `#L241-L259` |
| 43 | `setFunctionStatus` → `f->start(masterTimer, master())` / `f->stop(master())` | confirmed | `V4:webaccess.cpp#L189-L206` |
| 44 | Arguments are decimal strings | **refined** | Non-integers parse to **0**: Qt `toInt`/`toUInt` return 0 on failure (`QByteArray("80.5").toInt()` → `(0, False)` with Qt 6.8.1). So `setFunctionStatus\|5\|1.0` stops function 5 and `GM_VALUE\|80.5` sets the GM to 0. Added to TL;DR item 9 and §2.6. |
| 45 | `getWidgetsNumber` returns `-1` on master when the main frame is missing | confirmed | `master:webaccess/src/webaccess.cpp#L198-L208` |
| 46 | `getWidgetsList` includes nested widgets; `getWidgetType` reply is `<wid>\|<type>`, localized through `tr()` | confirmed | `V4:webaccess.cpp#L213-L232`; `V4:ui/src/virtualconsole/vcwidget.cpp#L137-L157` |
| 47 | `getWidgetFunction` is new in 4.14.4 (Button, Cue List, Playback slider); `0\|Undefined\|` when there's none | confirmed | `V4:webaccess.cpp#L233-L300`; absent in the 4.13.1, 4.14.0 and 4.14.3 trees (grep) |
| 48 | `getWidgetStatus` formats (255/127/0, slider value, `PLAY\|<idx>\|`/`STOP`); unknown widget gives empty payload | confirmed | `V4:webaccess.cpp#L301-L356`. 5.x sends `PLAY\|<idx>` with no trailing pipe (`V5:webaccess-qml.cpp#L696`). |
| 49 | `getWidgetSubIdList` null dereference in 4.14.4 | confirmed by source | `V4:webaccess.cpp#L362-L364`. The crash itself is *UNVERIFIED on hardware*. |
| 50 | `getWidgetSubIdList` "fixed in master/5.3.0" | **corrected** | The null check is in the **QLC+ 4** file at the 5.3.0 tag (`V5:webaccess/src/webaccess.cpp#L355-L364`), so it should ship in 4.14.5. QLC+ 5's `webaccess-qml.cpp` has no such command and returns the empty unknown-command reply (`V5:webaccess-qml.cpp#L518-L762`). §2.5 and the §2.9 table were fixed. |
| 51 | `getChannelsValues` has 4 fields in 4.14.4 and 3 in ≤ 4.14.3; intensity type is `<group>.#RRGGBB` | confirmed | `V4:webaccess/src/webaccesssimpledesk.cpp#L102-L128`; 4.13.1, 4.14.0 and 4.14.3 `#L118` |
| 52 | `sdResetChannel`/`sdResetUniverse` reply as `getChannelsValues` | confirmed, client note added | `V4:webaccess.cpp#L412-L441` (`#L422`, `#L437`) |
| 53 | `CH` absolute address is 1-based with 512 per universe (universe 2 channel 1 = 513) | confirmed | `V4:webaccess.cpp#L447-L460`; `Test_Web_API.html#L547-L552`; `ui/src/simpledesk.cpp#L412-L418`; `universe << 9` in `webaccesssimpledesk.cpp#L99` |
| 54 | `POLL` ignored | confirmed | `V4:webaccess.cpp#L467-L468` |
| 55 | `GM_VALUE` parsing | **refined** | `uchar value = cmdList[1].toInt()` wraps (256 → 0). 4.x has no count guard, so bare `GM_VALUE` indexes `cmdList[1]` out of range (`V4:webaccess.cpp#L461-L466`); 5.x adds a guard (`V5:webaccessbase.cpp#L639-L640`). |
| 56 | Widget commands (button press/release, slider `setSliderValue(v,false,true)` + `updateFeedback`, cue list, frame, clock, animation) | confirmed | `V4:webaccess.cpp#L480-L579` |
| 57 | QLC+ 5 additions (`VC_PAGE`, `PAGE`, `COLLAPSE`, `SLIDER_OVERRIDE`, `CNG_*`, XY pad, speed dial, `AUDIO_VOLUME`, `CLOCK_*` plus legacy `S`/`R`, `MATRIX_SLIDER`/`MATRIX_COLOR_n`) | confirmed | `V5:webaccess-qml.cpp#L504-L1023` |
| 58 | Slider values are not rescaled | confirmed | `V4:ui/src/virtualconsole/vcslider.cpp#L1350-L1398`; 4.x casts to `uchar` first (`webaccess.cpp#L482-L484`) |
| 59 | Button actions (Toggle/Flash/Blackout/StopAll) | confirmed | `V4:ui/src/virtualconsole/vcbutton.cpp#L714-L804` |
| 60 | `FUNCTION` pushes wired in the constructor and emitted from MasterTimer | confirmed | `V4:webaccessbase.cpp#L84-L87`; `webaccess.cpp#L600-L612`; `engine/src/mastertimer.cpp#L259`, `#L300` |
| 61 | Button, slider and GM push formats and their `connect()` sites; GM push only when the GM slider is visible | confirmed | `V4:webaccess.cpp#L895-L976`, `#L949-L952`, `#L1047-L1050`, `#L1895-L1910`, `#L1914-L1915`, `#L1950-L1951` |
| 62 | Widget and GM push wiring happens only in the HTML generators, from `GET /` | confirmed | `V4:webaccess.cpp#L84`, `#L1956-L2000`. Same pattern in 4.13.1, 4.14.0 and 4.14.3 (grep of `connect(btn…`, `connect(slider…`, `grandMasterValueChanged`). |
| 63 | No `Qt::UniqueConnection` in 4.14.4, 5.3.0 or master; duplicate connections emit once each | confirmed | `grep` found none; Qt 5 `QObject::connect` docs: "two signals are emitted for duplicate connections" |
| 64 | "A project reload clears them" | **corrected** | True for widget connections only. The GM connection is on `InputOutputMap`, which is created once per `Doc` (`V4:engine/src/doc.cpp#L68`, `#L106`), and a project load reuses the `Doc` (`V4:ui/src/app.cpp#L474-L498`). So GM duplicates persist for the process lifetime. Failed static-image requests also call `getVCHTML()` (`V4:webaccessbase.cpp#L354-L400`). |
| 65 | Forum report (Mar–Apr 2024): no feedback until the page was opened; workaround "I simply send a HTTP GET request to the QLC+ server" | confirmed | forum thread `viewtopic.php?p=72439`, posts dated 2024-03-29 to 2024-04-01 |
| 66 | QLC+ 5: GM wired in the constructor; widgets wired from `/vc.json` with per-ID dedupe, cleared on load; push formats unchanged | confirmed, nuance added | `V5:webaccess-qml.cpp#L425-L426`, `#L448-L458`, `#L1135-L1141`, `#L1383-L1391`, `#L1058-L1062`. The 5.x GM display is always `NN%` (`#L1827-L1833`). |
| 67 | `setFunctionStatus` has no Design/Operate check | confirmed by source | `V4:webaccess.cpp#L198-L204`; `engine/src/function.cpp#L1141-L1174`. *UNVERIFIED on hardware.* |
| 68 | Starting a running function is a no-op; `stop(master())` clears all sources | confirmed | `V4:engine/src/function.cpp#L1150-L1154`, `#L1184-L1206` |
| 69 | Function IDs persist through the `.qxw`; widget IDs too | confirmed | `function.cpp#L959`; `doc.cpp#L1020-L1054`; `vcwidget.cpp#L839-L840`, `#L1022-L1023` |
| 70 | VC buttons ignore input in Design mode | confirmed, slider nuance added | `vcbutton.cpp#L716-L718`, `#L790-L792`, `#L548-L550`. Sliders store the value but output no DMX in Design mode (`vcslider.cpp#L345-L371`). |
| 71 | GM constructor defaults (Reduce, Intensity, 255); reset to 255 on project load | confirmed | `engine/src/grandmaster.cpp#L32-L39`; `ui/src/virtualconsole/virtualconsole.cpp#L1901-L1910`; `engine/src/inputoutputmap.cpp#L315-L318` (called from `ui/src/app.cpp#L483`) |
| 72 | Submaster dims only *Active* buttons in the same frame; `setFunctionStatus` puts toggle buttons in Monitoring | confirmed | `vcframe.cpp#L655-L666`; `vcbutton.cpp#L893-L903`, `#L806-L814` |
| 73 | `Test_Web_API.html` not installed | confirmed | `V4:webaccess/res/CMakeLists.txt` (not in `WEBFILES_*`) |
| 74 | OSC: one line per local IPv4 address including loopback; ports 7700+u and 9000+u; bind `Any` with `ShareAddress\|ReuseAddressHint`; feedback address `Null` except on loopback; ports configurable | confirmed | `V4:plugins/osc/oscplugin.cpp#L35-L72`; `osccontroller.cpp#L52-L86`, `#L104-L185`, `#L131`; OSC docs quotes match |
| 75 | OSC path hash is a nibble-table CRC-16 (X-25); UI shows +1; calculator in the config dialog | confirmed | `plugins/interfaces/utils.h#L62-L103`; `osccontroller.cpp#L226-L239`; `configureosc.cpp#L251-L254`; docs: "offset of 1 between the calculator and…". Independent **bitwise** CRC-16/X-25 (`scripts/crc_check.py`, parsing the XML with ElementTree) gives `0x906e` for "123456789" and matches **307/307** OSC channels in the bundled TouchOSC and Lemur `.qxi` files. `osc_channel_hash.py` also prints `ok 307 bad 0`. |
| 76 | OSC value conversion (`[0.5]→127`, `[1.0]→255`, `[128]→128`, `[0.25,0.75]→[63,191]`; `0.8→204`); strings skipped; blobs misalign; empty messages dropped; `_n` suffix for multi-arg messages; bundles | confirmed | `oscpacketizer.cpp#L98-L277`; `osccontroller.cpp#L339-L382`. `scripts/osc_parse_check.py` (python-osc encode plus a transcription of `parseMessage`) reproduces all listed vectors, plus int `256→0`. On x86 the `(char)(255.0f*1.0)` cast is technically out of range for signed `char`, but gives 255 in practice. |
| 77 | InputPatch keeps the latest value per channel per tick and passes on/off transitions | confirmed | `V4:engine/src/inputpatch.cpp#L214-L244` |
| 78 | "OSC input reaches VC widgets only" | **refined** | Also the GM slider and Channel Groups' input source (`ui/src/grandmasterslider.cpp#L102`, `engine/src/channelsgroup.cpp#L152-L185`). Still no function-by-ID or query path. |
| 79 | OSC feedback uses the profile channel name as the path; hash reverse lookup without a profile is memory-only | confirmed | `engine/src/qlcinputprofile.cpp#L338-L349`; `vcwidget.cpp#L613-L637`, `#L719-L737`; `osccontroller.cpp#L278-L337` |
| 80 | OSC DMX output `/<u>/dmx/<ch0>`, sent only for changed channels | confirmed | `oscpacketizer.cpp#L37-L57`; `osccontroller.cpp#L241-L276` |
| 81 | websockets 17.2 `connect()` kwargs; `process_exception` retries OSError, timeouts, EOF and 500/502/503/504 (401 fatal); default backoff `rand·5 s`, then 3.1 s × 1.618ⁿ capped at 90 s | confirmed | `websockets/asyncio/client.py#L264-L294`; `websockets/client.py#L360-L436` |
| 82 | *New:* websockets defaults to `proxy=True` (environment proxies) | added | `asyncio/client.py#L276`, `#L357-L358`; `proxy.py#L97-L125`. Recommend `proxy=None` (§5.2). |
| 83 | `InvalidStatus.response.status_code` used in the sketch | confirmed | `websockets/exceptions.py#L311-L323` |
| 84 | `AsyncIOOSCUDPServer` exists in python-osc 1.10.2 | confirmed | `pythonosc/osc_server.py#L147` |
| 85 | Prototype: 7 tests pass on Python 3.12, websockets 17.2, pytest 9.1.1, pytest-asyncio 1.4.0; client is about 355 lines | confirmed | Re-ran a copy: `7 passed in 1.17s`; `qlcplus_client.py` is 356 lines |
| 86 | The mock reproduces the 4.14.4 formats | **refined** | Three divergences documented in §7: `/` returns 200 in real QLC+; auth is checked before the path; the mock clamps `GM_VALUE` where real QLC+ wraps it. |
| 87 | *New:* 4.13.1 `GM_VALUE` falls through into the widget handler (widget ID 0) | added | `V413:webaccess/src/webaccess.cpp#L768-L793` (no `return`). Added to the §2.9 table. |
| 88 | *New:* a password-file line with no level becomes super-admin | added | `webaccessauth.cpp#L74`; `webaccessauth.h#L39` (`NOT_PROVIDED_LEVEL = 100`) |
| 89 | *New:* `int(100 * 2.55)` is 254 | added | Python 3.12: `100*2.55 == 254.99999999999997`. Use `round()` (§5.1). |
| 90 | `Function::name()` only, no folder path; names not unique | confirmed | `webaccess.cpp#L156`; `function.cpp#L953-L954` (`setPath` is separate); `doc.cpp#L1020-L1054` (no name-uniqueness check) |
| 91 | Push wiring and duplicates, `setFunctionStatus` in Design mode, `getWidgetSubIdList` crash, sudo reboot on the site's image, which QLC+ version the first site runs | **unverified** | Needs a live QLC+ 4.14.4. Every finding above comes from source reading or from running library code, not from a running QLC+. |
