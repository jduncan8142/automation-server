# Behringer X32 / M32 OSC control from Python asyncio

Research notes for the Automation Server audio backend (v1: talk to the X32 directly over OSC; a show-controller backend may come later).

*Researched 2026-10-18. Every load-bearing claim has a citation. Anything I could not confirm against a primary source or a test is marked **UNVERIFIED**.*

---

## 0. TL;DR

| Topic | Answer |
|---|---|
| Transport | OSC 1.0 over **UDP 10023** (X32 and M32, every model). Replies go to the **sender's IP:port**, so one socket handles both sending and receiving. [PGM p.6] |
| Probe / identity | `/info`, `/xinfo`, and `/status` each reply with strings (`,ssss` / `,ssss` / `,sss`). [PGM p.10–12] |
| Live sync | Send `/xremote` (no args). The console then pushes every change made at the desk or by **another** client for **10 s**, to at most **4 clients**. Re-send it well inside 10 s. [PGM p.9] |
| Own writes | The console does **not** echo a SET back to the client that sent it. It echoes only to other `/xremote` clients. [PGM p.10 wording; X32.c:1174; Companion main.ts:248] |
| Main LR | `/main/st/mix/fader` takes `,f` 0.0–1.0. `/main/st/mix/on` takes `,i` where **1 = ON (unmuted)** and 0 = muted. [PGM p.35, p.144] |
| Fader float ↔ dB | Four linear pieces with breakpoints at −10, −30, and −60 dB. 1024 steps, `f = k/1023`. 0.0 = −∞, 0.75 ≈ 0 dB, 1.0 = +10 dB. [PGM p.131, p.145] |
| Quantisation | Quantise client-side to the **nearest** step (`floor(f·1023+0.5)/1023`) and send only on-grid values. The PDF's "optional rounding" `int(f*1023.5)/1023` is biased low and contradicts the PDF's own −85.4 → −85.3 example (see §6.3). The console's exact rule for off-grid floats, including ties, is **UNVERIFIED**; one hardware readback shows a tie rounding *down* (§6.3). [PGM p.13, p.80; wisq README.md:28-39; LAB] |
| Type tags | Faders and levels take `,f`. On/off and enums take `,i` (or `,s "ON"/"OFF"`). Names take `,s`. Always send faders as `,f`: the console's handling of `,i` on a float parameter is **UNVERIFIED**. |
| Library | **python-osc 1.10.2 used only as a codec**, plus a ~30-line custom `asyncio.DatagramProtocol`. Tested here: single socket, `/node` patch, keepalive, offline detection, throttling, and loss tolerance all pass (23/23). |
| Test rig | The **Python mock** in `docs/research/x32-osc-lab/mock_x32.py` covers CI and unit tests. **Maillot's C X32 emulator** (GPLv3, separate process) covers manual integration testing. |

---

## 1. Sources and citation keys

| Key | Source |
|---|---|
| **PGM p.N** | Patrick-Gilles Maillot, *Unofficial X32/M32 OSC Remote Protocol*, **v4.09-02 (Nov 30 2025)**, 180 pp. "p.N" is the **printed** page number in the footer (PDF page = N+1). Downloaded from the Drive link on the author's site: <https://sites.google.com/site/patrickmaillot/x32> → <https://drive.google.com/file/d/1Yt_S1mpPt3CAzeq3Dnpe_IqctQ-1GlTz/view>. File SHA-256 `b5c41d21…a4d11e`, 4,647,411 bytes, PDF CreationDate 2025-11-30. The site's link text still says "updated June 29, 2021", but the file behind it is v4.09-02. |
| **X32.c:L**, **X32Dca.h:L**, etc. | Maillot's open-source utilities and **X32 emulator**: <https://github.com/pmaillot/X32-Behringer> @ `73870aa`. GPLv3+ (README.md:13). |
| **Companion …:L** | Bitfocus Companion X32 module, a widely deployed production X32 client: <https://github.com/bitfocus/companion-module-behringer-x32> @ `777300c`. |
| **python-osc file:L** | `python-osc==1.10.2` from PyPI (uploaded 2026-04-02, Unlicense), <https://github.com/attwad/python-osc>. Line numbers refer to the installed package. |
| **aiosc.py:L** | `aiosc==0.3` from PyPI (uploaded 2026-07-11, MIT), <https://github.com/artfwo/aiosc>. |
| **osc4py3** | `osc4py3==1.0.8` from PyPI (last upload 2018-08-03, CeCILL-2.1). |
| **wisq …:L** | Elixir X32 client <https://github.com/wisq/x32_remote> @ `6973f27`. |
| **xair-api …:L** | Python X-Air/X32 client <https://github.com/onyx-and-iris/xair-api-python> @ `a239659`. |
| **LAB** | Verified by running `docs/research/x32-osc-lab/test_x32.py` in this research session (Python 3.12, python-osc 1.10.2). Result: **23/23 PASS** (output in §11). |

---

## 2. Transport basics

- **Port and reply routing.** "OSC packets are received on UDP port 10023 and replies are sent back to the requester's IP/port." Also: "The server replies on the UDP port used by the client when establishing communication." [PGM p.6]
  - This applies to the whole family: "X32 & M32 represent a family of digital mixers (Core, Rack, Producer, Compact and Standard)". [PGM p.6]
  - `/info` model strings are `X32`, `X32RACK`, `X32C`, `X32P`, `X32CORE`, `M32`, `M32C`, and `M32R`. [PGM p.11]
  - Replies come *from* port 10023. This is inferred: the PDF's Go example uses `net.DialUDP` (a connected socket, which only accepts datagrams from the connected peer) and reads the replies. [PGM p.177] A connected asyncio socket (`remote_addr=`) therefore works.
    - Supporting evidence: Maillot's emulator binds 10023 and replies through that same socket [X32.c:930, 964-965, 1165].
    - A loopback test confirmed that a connected asyncio socket drops datagrams from any other source port [verify-x32/tests/adversarial.py].
    - It has not been observed on a real console, so a console that replied from a different port would be silently ignored. If replies never arrive on real hardware, fall back to an unconnected socket.
- **Encoding.** The console follows standard OSC 1.0 rules [PGM p.11]:
  - Big-endian values, 4-byte aligned, null padding.
  - Only the four basic types: `i`, `f`, `s`, `b`.
  - Float parameters are always in 0.0–1.0.
  - Enums can be sent as an int or as a string.
  - Booleans map to enum `{OFF, ON}`, which is int `{0, 1}`.
- **Missing type tag.** A missing type-tag string is tolerated: both `/info~~~` and `/info~~~,~~~` work. [PGM p.11]
- **Multi-argument node sets.** The form `/ch/01/eq/1 ,ifff …` sets several leaf values at once. It works for int and float arguments only. A string sent to a *node* address (for example `/ch/01/config ,siii …`) does **not** work on X32/M32, although it works on X-Air. [PGM p.12, footnote 7]
- **Snapping.** Any float that falls between the parameter's "known values" is rounded to the nearest known value. [PGM p.13]
- **UDP loss.** UDP loss is silent. Maillot warns specifically about Wi-Fi bottlenecks: "no errors will be reported in UDP for loss of data." [PGM p.6]

---

## 3. Identity and status commands

| Request | Reply (`~` = NUL) | Source |
|---|---|---|
| `/info` | `/info~~~,ssss~~~V2.05~~~osc-server~~X32C~~2.08~~~~` → server_version, server_name, console_model, console_version | PGM p.10, p.11 |
| `/xinfo` | `/xinfo~~,ssss~~~192.168.1.62~~~~X32-02-4A-53~~~~X32~3.04~~~~` → network address, network name, model, firmware | PGM p.10 |
| `/status` | `/status~,sss~~~~active~~192.168.0.64~~~~osc-server~~` → state, IP, server name | PGM p.10, p.12 |

**Discovery.** Companion broadcasts `/xinfo` to `255.255.255.255:10023` every 30 s and lists the responders. [Companion device-detector.ts:51-58, 71, 138]

**Liveness.** `/xinfo` is also a good heartbeat because it always replies. `/xremote` never replies.

- Once Companion is synced, it sends `/xremote` plus `/xinfo` on every 1.5 s pulse. It reconnects if no `/xinfo` reply arrives within 5 s. [Companion main.ts:269-290, 351-353]
- Before the first `/xinfo` reply, the pulse sends only `/xremote`, and a separate 2 s loop sends `/xinfo`. [Companion main.ts:363-376, 407-424]

---

## 4. Staying in sync: `/xremote` and the subscribe family

### 4.1 `/xremote`

- **What it does.** "Triggers X32 to send all parameter changes to maximum four active clients. Timeout is 10 seconds, e.g. the /xremote command has to be renewed before this delay." [PGM p.9]
- **Gaps.** "Some changes or user actions will not be reported", such as surface-local view buttons. [PGM p.9]
- **Who gets the echo.** The console echoes a value "in response to a set command from **another** client or X32 parameter change". [PGM p.10]
  - The emulator implements exactly this. Clients are tracked by **IP:port**, with at most 4 (`MAX_CLIENTS 4`) and a TTL of 11 s (`XREMOTE_TIME 11`) [X32.c:79-81]. Expired slots are reused [X32.c:3108-3137].
  - When a value changes, the update goes to every valid, unexpired client **except the sender's IP:port** [X32.c:1156-1190, comparison at 1174].
    - The comment "no need for sending to local client" marks the sender exclusion: a changed SET sets `p_status = S_REM`, not `S_SND` [X32.c:2973-2977].
    - Nothing is sent at all if the value did not change. `update` is set only when the new int/float/string differs from the stored one, and otherwise `p_status = 0` [X32.c:2895-2978, `funct_params()`].
    - Emulator quirk: it matches clients with `strcmp()` on the raw `sockaddr.sa_data` bytes (port, then IPv4 address), which stops at the first zero byte [X32.c:1174, 3115]. Two clients can therefore be confused, for example if both use the same port on a `192.168.0.x` network. This affects only the emulator, not the console.
  - Companion relies on the same behaviour with real hardware: "We send commands on a different port than we run /xremote on, so that we get change events for what we send. Otherwise we can have no confirmation that a command was accepted." [Companion main.ts:248-249]
- **Renewal interval.** Maillot's examples renew every **9 s** [PGM p.171 `XREMOTE_TIMEOUT 9`, p.177]. Companion renews every **1.5 s** [Companion main.ts:351-353].
  - Renewing only at 9 s means a single lost packet drops the subscription, and nothing is received for roughly 8 s until the next renewal.
  - Recommendation: renew every **2–3 s**.

### 4.2 `/subscribe`, `/formatsubscribe`, `/batchsubscribe`, `/renew`, `/unsubscribe`

All of these last 10 s. A renewal that arrives after the 10 s is up "will have no effect". [PGM p.76]

| Command | Form | Notes |
|---|---|---|
| `/subscribe` | `,si <addr> [tf]` | Periodic reports of one address. `tf` = 0 gives about 200 updates per 10 s (every 50 ms); `tf` = 2 → 100; `tf` = 40 → 5; `tf` = 80–99 → 3. Values outside 0–99 count as 0. [PGM p.76] |
| `/formatsubscribe` | `,ss[s…]iii <alias> <addr…> <start> <end> <tf>` | `*` stands for a range digit, e.g. `/ch/**/mix/on 6 9 80`. Replies arrive as `<alias> ,b`. The OSC blob-size prefix is big-endian, as in standard OSC. The blob *payload* starts with a 32-bit **little-endian** byte length, followed by little-endian ints/floats. Strings in the blob are fixed at 32 bytes. Start the alias with `/` so OSC libraries can parse the reply. [PGM p.76-77, p.79, footnote 53] |
| `/batchsubscribe` | `,ssiii <alias> <cmd> <i> <i> <tf>` | For meters and similar data, e.g. `/batchsubscribe ,ssiii /x_meters_0 /meters/0 0 69 1`. [PGM p.9, p.78] |
| `/renew` | `[,s <name-or-alias>]` | With no argument it renews all subscriptions. [PGM p.78-79] |
| `/unsubscribe` | `[,s <name-or-alias>]` | With no argument it stops all subscriptions. [PGM p.79] |

- `/meters` sends 50 ms updates for 10 s as a blob: a big-endian byte length, then a little-endian float count, then little-endian floats. Meter floats are linear, with 1.0 = 0 dBFS and up to 8.0 = +18 dBFS. [PGM p.16]
  - Useful later if a panel wants a level meter. Not needed for v1.
- **UNVERIFIED:** whether `/subscribe` and `/formatsubscribe` count against the same 4-client limit as `/xremote`.

---

## 5. `/node` (read a group) and `/` (write a group as text)

- **`/node ,s <path>`** reads a group of parameters. Write the path **without** a leading `/`, e.g. `/node~~~,s~~headamp/124~`.
  - The reply's OSC address is **`node` with no leading slash**: `node~~~~,s~~/headamp/124 +0.0 OFF\n~~~~`. The payload is one text line ending in `\n`. [PGM p.81]
  - The emulator does the same for `/node` [X32.c:3804] and for `/showdump` [X32.c:5360].
  - The full list of nodes is on PGM p.81-82, e.g. `ch/[01…32]/config`, `ch/NN/mix`, `main/st/mix`, `dca/[1…8]`, `dca/[1…8]/config`, `config/mute`.
  - ⚠️ **python-osc's server/dispatcher path silently drops these replies.**
    - `OscPacket` accepts a message only if `OscMessage.dgram_is_message()` is true, which requires a leading `b"/"` [python-osc osc_message.py:101-103]. Otherwise it raises `ParseError` [osc_packet.py:70-74], and the dispatcher swallows that error [dispatcher.py:333-334]. [LAB] confirms this.
    - Calling `OscMessage(data)` directly does **not** check for the slash. It parses the reply with address `"node"` [osc_message.py:20-23, 28-93; verified in verify-x32].
    - Fix: rewrite the first 8 bytes from `node\0\0\0\0` to `/node\0\0\0`. The length is unchanged, so alignment is preserved. This lets the dispatcher route the reply and gives a uniform `/node` key. See `decode()` in §9.
- **`/ ,s "<path> <values…>"`** writes a group using human-readable units, e.g. `/ ,s "ch/01/mix/fader -85.4"` (dB) or `/~~~,s~~ch/01 newname 10 CY 1`.
  - The value list can be partial. The leading `/` inside the string is optional.
  - The console stores the nearest known value: −85.4 is stored as −85.3. [PGM p.80]
  - "The X32/M32 will echo back the '/' commands it receives", which can be used for flow control. [PGM p.80]
  - Node text for faders is in dB, e.g. `/~~~,s~~/ch/01/mix/fader 3~~` = +3 dB. Pan is −100…+100. [PGM p.13-14]

---

## 6. Addresses and value encoding

### 6.1 Address map (X32/M32)

Leaf types come from the PGM tables: "level [0.0…1.0(+10dB), 1024]" means a float with 1024 steps, and "enum {OFF, ON}, int with value 0 or 1" means an int.

| Purpose | Address | Type | Source |
|---|---|---|---|
| Main LR fader | `/main/st/mix/fader` | `,f` level 1024 | PGM p.35 |
| Main LR on (mute) | `/main/st/mix/on` | `,i` 0/1 (enum OFF/ON) | PGM p.35 |
| Main LR name | `/main/st/config/name` | `,s` max 12 chars | PGM p.35 |
| Mono/centre fader, on, name | `/main/m/mix/fader`, `/main/m/mix/on`, `/main/m/config/name` | as above | PGM p.37 |
| Input channel 01–32 | `/ch/NN/mix/fader`, `/ch/NN/mix/on`, `/ch/NN/config/name`, `/ch/NN/config/color` (int 0–15) | f, i, s, i | PGM p.25-26 |
| Aux in 01–08 | `/auxin/NN/mix/fader`, `/auxin/NN/mix/on`, `/auxin/NN/config/name` | f, i, s | PGM p.28 |
| FX return 01–08 | `/fxrtn/NN/mix/fader`, `/fxrtn/NN/mix/on`, `/fxrtn/NN/config/name` | f, i, s | PGM p.30 |
| Mix bus 01–16 | `/bus/NN/mix/fader`, `/bus/NN/mix/on`, `/bus/NN/config/name` | f, i, s | PGM p.31 |
| Matrix 01–06 | `/mtx/NN/mix/fader`, `/mtx/NN/mix/on`, `/mtx/NN/config/name` | f, i, s | PGM p.33 |
| DCA 1–8 | `/dca/N/fader`, `/dca/N/on`, `/dca/N/config/name` | f, i, s | PGM p.39; X32Dca.h:13-17 |
| Mute group 1–6 | `/config/mute/N` | `,i` 0/1 (1 = group engaged, i.e. muting) | PGM p.21 (enum OFF/ON); X32CfgMain.h:55-61. Semantics: Companion maps `1 = 'Mute'` and `0 = 'Unmute'` for mute groups [Companion choices.ts:31-35, actions/mute.ts:105]. This is the inverse of `mix/on` [choices.ts:26-30]. |
| Channel→send level | `/ch/NN/mix/MM/level` | `,f` level **161** | PGM p.26 |
| Scene recall | `/-action/goscene ,i N` (N = 0–99) | int | PGM p.70 |
| Snippet recall | `/-action/gosnippet ,i N` (N = 0–99) | int | PGM p.70 |
| Cue recall | `/-action/gocue ,i N` (N = 0–99) | int | PGM p.69-70 |
| Load with status | `/load ,si scene N` → reply `/load ,si scene [1]` (1 = OK, 0 = failed). Same pattern for `snippet`, `libchan`, `libfx`, `librout`, `libmon`. | | PGM p.52 (footnote 41: "not necessarily fully completed when the status is returned") |
| Scene name / notes | `/-show/showfile/scene/NNN/name`, `…/notes` | `,s` | PGM p.48 |
| Highlighted scene/cue line | `/-show/prepos/current` | `,i` | PGM p.45 |
| Show name | `/-show/showfile/show/name` | `,s` | PGM p.46 |

Notes:

- **Zero-padding.** Two-digit, zero-padded indices apply to `ch`, `auxin`, `fxrtn`, `bus`, and `mtx`. Single digits apply to `dca/N` and `config/mute/N`. DCAs have **no `mix/` segment**.
  - The surface-controls appendix diagram labels DCAs as `/dca/1...8/mix/on` [PGM p.130]. That conflicts with the table on PGM p.39 and with the emulator's address table [X32Dca.h:13-15]. Use `/dca/N/on` and `/dca/N/fader`.
- **Scene safes.** Scene recall honours scene safes [PGM p.44-45].
  - **UNVERIFIED:** whether a scene recall pushes *every* changed parameter to `/xremote` clients. Re-sync after any recall (§7.4).
  - Companion uses exactly `/-action/goscene`, `/-action/gosnippet`, and `/-action/gocue` with an `,i` argument [Companion actions/go-command.ts:99-140].
  - wisq/x32_remote uses `/load ,si scene N` and checks the `[1]`/`[0]` reply [wisq scene.ex:38-43].
- **Other `/-action` values.** The same page lists `/-action/initall`, `setip`, `savestate`, `formatcard`, and so on [PGM p.69-70]. **Never** expose these to the panel UI.

### 6.2 Mute semantics

`mix/on` is an *on* switch, not a *mute* switch:

```
Setting channel 01 mute ON (muting the channel):  /ch/01/mix/on ,i [0]   or  ,s OFF
Unmuting channel 01:                              /ch/01/mix/on ,i [1]   or  ,s ON
```

Source: [PGM p.144]. The console replies with `,i` [PGM p.77, dumps such as `/ch/09/mix/on~~~,i~~[1]`].

### 6.3 Fader float ↔ dB (exact)

X32 faders use four linear segments with breakpoints at −10, −30, and −60 dB. "0db maps to 0.75 and 10dB maps to 1.0". [PGM p.131]

```c
// float -> dB   (f in [0,1], d in [-oo, +10])            PGM p.131
if      (f >= 0.5)    d = f * 40.  - 30.;   // [-10, +10]
else if (f >= 0.25)   d = f * 80.  - 50.;   // [-30, -10)
else if (f >= 0.0625) d = f * 160. - 70.;   // [-60, -30)
else if (f >= 0.0)    d = f * 480. - 90.;   // [-90, -60)  (f == 0 -> -oo)

// dB -> float
if      (d < -60.)  f = (d + 90.) / 480.;
else if (d < -30.)  f = (d + 70.) / 160.;
else if (d < -10.)  f = (d + 50.) / 80.;
else if (d <= 10.)  f = (d + 30.) / 40.;
// "Optionally round f to a X32 known value":
f = int(f * 1023.5) / 1023.0;     // <- see finding below
```

**Quantisation.**

- **Faders** (`…/mix/fader`, `/dca/N/fader`) have **1024 steps**. The fader table maps index *i* = 1…1024 to `(i−1)/1023`.
  - Examples: index 2 = 0.0010 (0x3a802008) = −89.5 dB; index 1024 = 1.0 = +10 dB. [PGM p.145-150]
  - [LAB] checks indices 1, 2, 65, 257, 513, 768, 769, and 1024 against the table.
  - The verification pass parsed all 1024 rows of PGM p.145-150. Every hex value equals float32((i−1)/1023) exactly.
    - 1020 of the printed dB values match the §6.3 formula rounded to 0.1 dB.
    - The other 4 are display quirks of the table, not formula errors: index 343 prints −23.2 (formula −23.26), 548 prints −8.7 (−8.61), 766 prints 0 (−0.09), and 770 prints 0 (+0.07).
- **Send and other "level" parameters** have **161 steps** (`k/160`, e.g. 0.0063 = −87.0 dB). They use the same four-segment formula. [PGM p.10, p.157]
- **"0 dB" is not exactly on the grid.**
  - 0.75 × 1023 = 767.25, so the nearest step is 767/1023 = 0.7498, which is −0.0098 dB. The table prints it as `0`. [PGM p.149, index 768]
  - +3 dB → step k = 844 (table index 845) → 0.825024 → `3f5334cd`. This exactly matches the hex in the PDF's "+3 dB" example [PGM p.13; LAB] and the table row [PGM p.149, index 845].

**Finding: use round-to-nearest, not the PDF's `int(f*1023.5)/1023`.**

- `int(f*1023.5)` equals `floor(f*1023 + f/2)`. That rounds correctly near f = 1 but truncates near f = 0.
- The PDF itself says −85.4 dB is stored as **−85.3** [PGM p.80]:
  - Round-to-nearest gives −85.3.
  - The PDF formula gives **−85.8**. [LAB]
- Use `k = floor(f*1023 + 0.5)` and `f = k/1023`. All 1023 non-zero steps round-trip float→dB→float. [LAB]
- **Caveat on the console's own rounding of binary floats: UNVERIFIED.**
  - PGM p.13 says only that off-grid floats are "rounded to the nearest known value". The −85.4 example on p.80 uses the text (`/`) path.
  - One hardware readback in wisq's README (an X32 Rack) sets `ch/18` to 0.5, which is exactly 511.5 steps. It reads back the stereo-linked partner `ch/17` as `0.4995112419128418` = float32(511/1023) [wisq README.md:28-39]. The value passed through the console's channel link, so this is indirect.
  - So at an exact tie the console went **down**. That matches `int(f*1023.5)` and plain truncation, but not `floor(x+0.5)`, which gives 512.
  - This does not change the recommendation. The client always sends on-grid values, so the console never has to round. Do not assume the console rounds off-grid values the same way the client does.

```python
def float_to_db(f):
    if f <= 0: return float("-inf")
    if f >= 0.5:    return f * 40 - 30
    if f >= 0.25:   return f * 80 - 50
    if f >= 0.0625: return f * 160 - 70
    return f * 480 - 90

def db_to_float(db, steps=1024):           # steps=161 for send/level params
    if db <= -90: return 0.0
    db = min(db, 10.0)
    f = ((db + 90) / 480 if db < -60 else (db + 70) / 160 if db < -30
         else (db + 50) / 80 if db < -10 else (db + 30) / 40)
    n = steps - 1
    return math.floor(f * n + 0.5) / n
```

### 6.4 Type tags the console expects

- **Floats.** Faders, levels, pan, EQ, and so on are `,f`, and GET replies return `,f`. [PGM p.13; LAB mock]
- **Ints.** On/off, enums, ints, and bitmaps are `,i`. Enums also accept `,s` with the enum name, e.g. `,s GATE` ≡ `,i 3` and `,s OFF` ≡ `,i 0`. [PGM p.12, p.144]
- **Strings.** Names are `,s`, at most 12 characters. [PGM p.25]
- **Does the console accept `,i` for a fader? UNVERIFIED.**
  - The PGM doc never shows this.
  - wisq/x32_remote claims set commands "can accept either" an int 0–1023 or a float [wisq types.ex:12-23], and its `set_fader` forwards the Python/Elixir value unchanged [wisq mixing.ex:130-132]. I could not confirm this against hardware or the PGM doc.
  - Under that interpretation, `,i 1` means step 1 (about −89.5 dB), not 1.0. An accidental integer 1 would therefore nearly silence the room.
  - **Always send faders as `,f`** and treat any other behaviour as undefined.
- **python-osc type inference is a trap.**
  - `True` encodes as `,T` with **no payload** [python-osc osc_message_builder.py:125-128].
  - Python `int` encodes as `,i` [python-osc osc_message_builder.py:129-133]. An `int` with `bit_length() > 31` silently becomes `,h` (int64), which is not one of the X32's four types [same lines; verified in verify-x32].
  - [LAB] shows both. Pass explicit type tags (`builder.add_arg(v, "f")`), or use `encode()` from §9, which rejects `bool`.

---

## 7. Concurrency and robustness design

### 7.1 Data flow

```
 wall-panel browsers ──WS/SSE──► FastAPI server (single owner of X32 session) ──UDP 10023──► X32
          ▲                            │   cache: {address: value}                          │
          └──────── fan-out ◄──────────┴──────────── /xremote pushes (X32-Edit, Mixing Station, surface)
```

- **Only the server talks to the console.**
  - Panels must not open their own OSC sessions. Each `/xremote` client uses one of the console's **4 slots** [PGM p.9].
    - Those slots are presumably shared with X32-Edit, Mixing Station, and similar apps.
    - **UNVERIFIED:** no primary source says these apps use `/xremote` rather than `/subscribe`.
  - If 4 other clients already hold slots, our `/xremote` is presumably silently ignored.
    - The emulator drops a new client when all 4 slots are valid and unexpired [X32.c:3122-3137].
    - PGM does not describe what happens to a fifth client, so real-console behaviour is **UNVERIFIED**.
  - Detect this with periodic re-sync diffs, or fall back to polling the few addresses the panel uses.
- **Our own writes are not echoed back** (§4.1). On a local SET the server must:
  1. Quantise the value.
  2. Update its cache.
  3. Fan the value out to the *other* panels itself.
- **Changes by others** (desk, X32-Edit, Mixing Station) arrive as normal OSC messages, e.g. `/main/st/mix/fader ,f 0.6`. Update the cache and push to the panels.
- **Conflicting writers.** The console is last-writer-wins.
  - While a finger is down on a panel slider, that panel should ignore inbound updates for that address.
  - After release (a trailing debounce of about 300 ms), send one GET to confirm and adopt the console's value.
  - wisq warns that a GET issued immediately after a SET may still return the old value [wisq session.ex:106-108]. Wait at least ~100–200 ms before confirming. The exact delay is **UNVERIFIED**.

### 7.2 Keepalive, online/offline, reconnect

- Every **2 s**, send `/xremote` (no reply) and `/xinfo` (always replies).
- Any received datagram refreshes `last_rx`. Mark the console **offline** after about 6 s of silence, i.e. 3 missed heartbeats.
  - Companion's equivalent is a 1.5 s pulse with a 5 s reconnect timeout [Companion main.ts:269-290, 351-353].
  - [LAB] with a 0.3 s keepalive and 1.0 s threshold: offline was detected 1.05 s after the mock stopped, and online again 0.30 s after it restarted.
- When the console comes back online, send `/xremote` immediately and **re-GET every watched address**. Pushes during the outage were lost.
  - Bound the number of requests in flight. Companion uses at most 20 concurrent GETs with a 500 ms timeout [Companion main.ts:63-66].
- With a **connected** UDP socket on Linux, "host up but nothing on 10023" (for example the emulator not running) shows up as `ConnectionRefusedError` in `error_received`. Treat this as a hint only. A powered-off console produces no ICMP response, so the heartbeat timeout is still the authority.

### 7.3 Slider drags: throttle and coalesce

- No Behringer or PGM source states a maximum message rate. PGM warns about UDP overflow on 54 Mb/s Wi-Fi [PGM p.6, p.54]. Companion's fades default to **10 fps** and are configurable from 5 to 60 [Companion config.ts:4, 26-35].
- Use a **per-address, latest-value-wins coalescer**:
  - Send the first move immediately (leading edge).
  - Then send at most one packet per 33–50 ms (20–30 Hz).
  - **Always** send the final value (trailing edge).
- [LAB]: 300 UI moves over 1.66 s produced 47 packets on the wire, and the final value (1.0) was delivered.
- Throttle on the browser side as well, e.g. at most one WebSocket message per 50 ms, so the server is not flooded by several panels at once.

### 7.4 Packet loss

- **GETs** need a timeout and retries. [LAB]: 20/20 GETs succeeded with 30 % loss in **each** direction, using a 100 ms timeout and 8 retries. Settings like 300 ms × 3 are fine on wired LAN.
- **SETs** carry absolute values, so they are idempotent and resending is safe.
  - For one-shot actions (mute, scene recall), verify with a GET after about 150 ms and retry on mismatch.
  - For scene recall prefer `/load ,si scene N`, which returns a status [PGM p.52], and then re-sync.
- **Periodic background re-sync**, e.g. re-GET the few panel addresses every 30–60 s. This heals missed pushes. It costs a handful of packets.
- **Avoid `/showdump` and large `/node` floods over Wi-Fi** [PGM p.6, p.54]. Keep the server-to-X32 link wired.

---

## 8. Python OSC libraries

| | **python-osc 1.10.2** | **aiosc 0.3** | **osc4py3 1.0.8** |
|---|---|---|---|
| Maintenance | Active; repo pushed 2026-10-17; ~586 stars; Unlicense | Small (263-line single module); last release 2026-07-11; ~40 stars; MIT | Last release 2018-08-03; CeCILL-2.1 |
| asyncio | `AsyncIOOSCUDPServer` [osc_server.py:147-216] | Native `DatagramProtocol` [aiosc.py:213-257] | **None.** Uses its own `osc_process()` loop or threads (`as_eventloop` / `as_comthreads` / `as_allthreads`) [osc4py3/as__common.py:28-58] |
| Single socket send + receive | **Yes.** `transport, _ = await srv.create_serve_endpoint()` then `transport.sendto(dgram, (ip, 10023))` [LAB] | Yes: `aiosc.connect(local_addr=…, remote_addr=…)` [aiosc.py:260-263]. Tested in `aiosc_check.py`, a scratch script that is **not** in `docs/research/x32-osc-lab/`; re-run in verify-x32: `/info` and `node` replies were received. | Uses separate client and server "channels"; awkward for reply-to-sender |
| X32 `node` replies (no `/`) | **Dropped silently by `OscPacket`/`Dispatcher`** [osc_message.py:101-103; osc_packet.py:70-74; dispatcher.py:333-334] → needs a patch. `OscMessage(data)` alone parses them with address `node`. | Parsed (no `/` check) [aiosc.py:98-135] | not tested |
| Type control | Explicit tags via `add_arg(v, "f")`; inference maps bool→T/F, int→i [osc_message_builder.py:113-144] | Inference only (int→i, float→f, bool→T/F) [aiosc.py:164-193] | Explicit typetags supported (not tested) |
| Gotchas | Handler return values are **sent back** to the sender [osc_server.py:184-189]: a handler that accidentally returns something transmits to the console. `test_x32.py` does not exercise this; it was reproduced in verify-x32/tests/adversarial.py, where a handler returning `"oops"` caused a datagram with OSC address `oops` to be sent back. Handlers are synchronous; async handlers exist only for the TCP server [osc_tcp_server.py:303, 338]. The UDP server protocol has no `error_received`. Ints of 2³¹ or more infer to `,h`. | An unknown type tag raises `RuntimeError` inside `datagram_received`, with no try/except [aiosc.py:130, 236-246]. Its `*` pattern does not cross `/`. | Not asyncio |

**Recommendation.** Depend on **python-osc**, but use it **only as a codec**: `OscMessageBuilder` to encode and `OscMessage` to decode. Own the asyncio `DatagramProtocol` yourself (about 30 lines). That gives you:

- `error_received` handling.
- The `node` fix.
- No surprise auto-replies from handlers.
- Explicit type tags.
- async-friendly request/response futures.

xair-api-python uses the same single-socket idea with python-osc, but synchronously: a `BlockingOSCUDPServer` bound to `('', 0)` sends through `self.socket.sendto` [xair-api xair.py:32-45]. Its query method sleeps a fixed delay and reads a shared "last message" variable [xair.py:92-94, 100-103], which is racy. **Don't copy that pattern.** Key replies by address instead (§9).

---

## 9. Recommended minimal asyncio client (tested)

The full file is `docs/research/x32-osc-lab/x32lib.py` (288 lines, including the coalescer and dB helpers). The core is below; [LAB] exercises every path.

```python
import asyncio, math
from pythonosc.osc_message import OscMessage, ParseError
from pythonosc.osc_message_builder import OscMessageBuilder

def encode(address, *args) -> bytes:
    b = OscMessageBuilder(address=address)
    for a in args:
        if isinstance(a, bool):  raise TypeError("send 0/1 ints, not bools")
        elif isinstance(a, int):   b.add_arg(a, "i")
        elif isinstance(a, float): b.add_arg(a, "f")
        elif isinstance(a, str):   b.add_arg(a, "s")
        else: raise TypeError(a)
    return b.build().dgram

def decode(data: bytes):
    if data.startswith(b"node\x00\x00\x00\x00"):          # X32 /node reply quirk
        data = b"/node\x00\x00\x00" + data[8:]            # same length -> aligned
    m = OscMessage(data)
    return m.address, list(m.params)

class _Proto(asyncio.DatagramProtocol):
    def __init__(self, owner): self.owner = owner
    def datagram_received(self, data, addr): self.owner._on_datagram(data)
    def error_received(self, exc): pass                   # ICMP refused etc.

class X32Client:
    def __init__(self, host, port=10023, keepalive=2.0, offline_after=6.0):
        self.host, self.port = host, port
        self.keepalive, self.offline_after = keepalive, offline_after
        self.state, self.online, self.on_change = {}, False, []
        self._waiters, self._last_rx = {}, -math.inf

    async def start(self):
        loop = asyncio.get_running_loop()
        self._tr, _ = await loop.create_datagram_endpoint(
            lambda: _Proto(self), remote_addr=(self.host, self.port))
        self._ka = asyncio.create_task(self._keepalive_loop())

    def send(self, address, *args):
        self._tr.sendto(encode(address, *args))

    def _on_datagram(self, data):
        self._last_rx = asyncio.get_running_loop().time()
        self.online = True
        try:
            address, args = decode(data)
        except ParseError:
            return
        key = ("node:" + args[0].split(" ", 1)[0]) if address == "/node" else address
        if address not in ("/node", "/info", "/xinfo", "/status") and args:
            v = args[0] if len(args) == 1 else args
            if self.state.get(address) != v:
                self.state[address] = v
                for cb in self.on_change: cb(address, v)
        fut = self._waiters.pop(key, None)
        if fut and not fut.done(): fut.set_result(args)

    async def query(self, address, *args, key=None, timeout=0.3, retries=3):
        key = key or address
        for _ in range(retries):
            fut = self._waiters.get(key)
            if fut is None or fut.done():
                fut = self._waiters[key] = asyncio.get_running_loop().create_future()
            self.send(address, *args)
            try:
                return await asyncio.wait_for(asyncio.shield(fut), timeout)
            except asyncio.TimeoutError:
                pass
        self._waiters.pop(key, None)
        raise TimeoutError(address)

    def set_fader(self, address, f):                      # ,f, on-grid, cache locally
        f = math.floor(min(max(float(f), 0.0), 1.0) * 1023 + 0.5) / 1023
        self.state[address] = f                           # console won't echo to us
        self.send(address, f)                             # (wrap in Coalescer for drags)

    def set_on(self, address, on: bool):                  # 1 = ON = unmuted
        self.state[address] = int(on); self.send(address, int(on))

    async def _keepalive_loop(self):
        loop = asyncio.get_running_loop()
        while True:
            self.send("/xremote"); self.send("/xinfo")
            await asyncio.sleep(self.keepalive)
            if self.online and loop.time() - self._last_rx > self.offline_after:
                self.online = False                       # -> notify UI, resync on return

# usage
async def main():
    x = X32Client("192.168.1.64")
    await x.start()
    print(await x.query("/xinfo"))                        # ['192.168.1.64', 'X32-..', 'X32', '4.06']
    x.on_change.append(lambda a, v: print("console changed", a, v))
    lr = (await x.query("/main/st/mix/fader"))[0]
    x.set_fader("/main/st/mix/fader", db_to_float(-10.0))
    x.set_on("/main/st/mix/on", True)
```

**Verification of the snippet itself.** The verification pass ran the block above verbatim (everything before `# usage`) against `mock_x32.py`. `query`, `set_fader`, `set_on`, `/node` via `query(..., key="node:/ch/01/config")`, push to another client, and offline detection all worked [verify-x32/tests/adversarial.py]. It surfaced two issues:

- **float32 vs double cache mismatch.** `set_fader` caches the Python double `k/1023`, e.g. 0.5004887585532747. Every value that comes back from the console (GET reply or push) is float32, e.g. 0.5004887580871582. The `self.state.get(address) != v` check therefore fires a spurious `on_change` when the confirming GET arrives. Fix: cache `struct.unpack(">f", struct.pack(">f", f))[0]`, or compare step indices `round(v*1023)`.
- **A `/node` reply with no arguments** would raise `IndexError` at `args[0]`. `x32lib.py` guards this (`if address == "/node" and args`); the condensed snippet does not.
- The snippet also uses `db_to_float` from §6.3 without importing it.

Notes on productionising this (not part of the research claims):

- Put the address map behind a per-console-model config file, so the white-label build can target X32 or X-Air (§12) without code changes.
- Expose a backend-neutral interface (`set_level(target, db)`, `set_mute(target, bool)`, `recall(scene)`). A future show-controller backend can then replace the X32 backend.

---

## 10. Testing without hardware

### 10.1 Python mock (recommended for CI and unit tests)

`docs/research/x32-osc-lab/mock_x32.py` is about 145 lines of asyncio and has no dependencies beyond python-osc. It models the behaviours that matter for us:

- Replies go to the sender's IP:port.
- `/info`, `/xinfo`, and `/status` are answered.
- GET/SET work across every address family in §6.1, with floats snapped to k/1023.
- **No echo to the sender**; pushes go only to other, unexpired `/xremote` clients.
- 4 `/xremote` slots with a configurable TTL (10 s by default; tests use 1 s).
- `/node` replies use the bare `node` address.
- `/-action/goscene` is accepted.
- Optional random packet loss in both directions.

What it deliberately does not do:

- It ignores type-tag mismatches. This is a conservative choice; real behaviour is **UNVERIFIED**.
- It does not model meters, `/subscribe`, or full node text formats.
- Its float snapping uses round-half-up (`quantize()`). At an exact tie this differs from the one hardware observation (§6.3). Irrelevant while clients send on-grid values.
- Its module docstring cites "doc p.8" for the `node` reply. The correct page is PGM p.81, and the emulator's `/node` reply is at X32.c:3804; X32.c:5360 is the `/showdump` path. The lab file was left unedited.

Run it as a pytest fixture on an ephemeral port (`serve("127.0.0.1", 0)`), or standalone with `python mock_x32.py 10023` for UI development.

### 10.2 Patrick-Gilles Maillot's X32 emulator (manual integration testing)

- **What it is.** `X32.c` in <https://github.com/pmaillot/X32-Behringer>, firmware 4.06 [X32.c:70]. It handles all 32 channels, 16 buses, 8 FX returns, 8 aux ins, 6 matrices, 8 DCAs, the mains, and FX parameters, and keeps **up to 4 `/xremote` clients** updated. "Not all X32 commands are supported." [README.md:276]
- **Usage.** Options are `X32 [-d 0/1] [-v 0/1] [-x 0/1 xremote echo] …`.
  - A non-Behringer `/shutdown` command saves state to `.X32res.rc`, which is reloaded at the next start [README.md:279-307; X32.c:5400, 5543].
- **Builds.**
  - Linux: `make X32` (gcc, linked against the repo's `X32lib`) [Makefile].
  - Windows and macOS binaries are linked from the author's site (<https://sites.google.com/site/patrickmaillot/x32>):
    - A Windows build dated May 28 2022.
    - A macOS build v0.84 "compiled by a kind user".
    - A second macOS link credited to Rouven Schandl, with no version given.
  - I did **not** compile or run it in this session, and neither did the verification pass; the third-party binary/build was left for the developer. Whether it builds cleanly on current gcc is **UNVERIFIED**.
- **Fidelity caveats from reading the source (verification pass).**
  - **No type-tag validation.** Parameter values live in a C `union {int ii; float ff; char* str;}` [X32.c:213-218]. An `,i` SET stores the raw int bits into whatever parameter it targets [X32.c:2924-2933], so `,i 1` on a fader becomes a ~1.4e-45 float.
  - **No snapping.** It does not snap floats to the 1024-step grid; it stores the exact float sent.
  - **Approximate client matching.** It identifies `/xremote` clients with `strcmp()` on `sa_data` (§4.1).
  - The emulator therefore **cannot settle** §13 item 1 (`,i` to a fader) or the rounding question in §6.3.
- **Licence.** GPLv3+ [README.md:13]. Fine to run as a separate dev tool, but do **not** vendor its code into the white-label product.
- **X32-Edit and Mixing Station.** **UNVERIFIED** whether they connect fully to the emulator. It implements most commands, but "some X32 commands are not implemented … developed before FW2.14" [README.md:309].

**Recommendation.** Use the Python mock for automated tests, since it is fast, deterministic, and its loss and TTL are controllable. Use Maillot's emulator, or a borrowed console, for a manual pre-deployment check together with X32-Edit. Before go-live, do one session on the real X32 to settle the **UNVERIFIED** items in §13.

---

## 11. Lab results (this session)

Command: `.venv/bin/python docs/research/x32-osc-lab/test_x32.py` (Python 3.12.12, python-osc 1.10.2, loopback).

```
[PASS] python-osc AsyncIOOSCUDPServer single socket send+receive local=('127.0.0.1', 48079) echo=('127.0.0.1', 46222) got=[('/ch/01/mix/fader', (0.5,))]
[PASS] default handler sees normal messages ['/ch/02/mix/fader']
[PASS] python-osc Dispatcher drops X32 'node' replies (needs patch) handled=[]
[PASS] python-osc infers True -> ',T' (no payload) - wrong for X32
[PASS] python-osc infers int 1 -> ',i' - not ',f'
[PASS] /xremote encodes as '/xremote\0\0\0\0,\0\0\0' (OSC1.0, accepted p.11)
[PASS] db_to_float(+3) bytes match doc p.13 example 2f63682f30312f6d69782f6661646572000000002c6600003f5334cd
[PASS] encode() rejects bools
[PASS] fader index i -> float (i-1)/1023 -> dB matches doc table
[PASS] round-to-nearest gives -85.3 like the console (doc p.80) ours=-85.3 doc_formula=-85.8
[PASS] 0 dB -> 0.7498 (k=767), +10 -> 1.0, -inf -> 0.0
[PASS] float->dB->float round-trips all 1023 non-zero steps
[PASS] /info and /status replies arrive on the sending socket ['V2.05', 'osc-server', 'X32', '4.06'] ['active', '127.0.0.1', 'osc-server']
[PASS] GET /main/st/mix/fader -> ',f' float 0.75
[PASS] /node reply ('node' address) decoded after patch '/ch/01/config CH01'
[PASS] SET by B is pushed to /xremote client A [('/main/st/mix/on', 0)]
[PASS] SET by B is NOT echoed back to B []
[PASS] C (xremote fresh) also got it
[PASS] expired /xremote (C) stops receiving; renewed (A) still receives A=[('/main/st/mix/on', 1)] C=[]
[PASS] Coalescer: 300 UI moves -> ~30 Hz on the wire, final value delivered 47 packets in 1.66s, final=1.0
[PASS] client detects console offline after 1.05s
[PASS] client detects console back online after 0.30s
[PASS] GET with retries survives 30% loss each way 20/20

23/23 passed
```

What the lab does and does not prove:

- **Proven against real code:** the python-osc and asyncio claims (single-socket send and receive via both `AsyncIOOSCUDPServer.create_serve_endpoint()` + `transport.sendto` and a custom protocol; the `node` drop; type inference).
  - The handler auto-reply gotcha is only a comment in `test_x32.py`. It was proven separately in the verification pass.
  - Re-run on 2026-10-18 in a fresh venv (verify-x32, Python 3.12.12, python-osc 1.10.2): **23/23 PASS**. Only timings varied, e.g. offline after 1.06 s.
- **Proven against the PGM tables:** the dB maths.
- **Modelled, not observed on a console:** the "no echo to sender", `/xremote` expiry, and slot behaviour. The model follows PGM, the emulator source, and Companion.

---

## 12. X-Air (XR12/XR16/XR18, X18) differences, in brief

| | X32 / M32 | X-Air |
|---|---|---|
| UDP port | 10023 | **10024** [PGM p.11; XAir_Command.c:289; xair-api xair.py:143] |
| Main | `/main/st/…`, `/main/m/…` | `/lr/…` (`/lr/mix`, `/lr/config`); no mono bus [XAirSetScene.h:623-635] |
| Inputs | `/ch/01…32` | `/ch/01…16` [XAirSetScene.h:407-431, the `/ch/16/…` block; no `/ch/17`] |
| Aux in / FX returns | `/auxin/01…08`, `/fxrtn/01…08` | `/rtn/aux/…`, `/rtn/1…4/…` [XAirSetScene.h:432-526] |
| Buses | `/bus/01…16` | `/bus/1…6` (no zero padding) [XAirSetScene.h:527-610]; FX sends `/fxsend/1…4` [:611-622] |
| Matrix | `/mtx/01…06` | none |
| DCA | `/dca/1…8` | `/dca/1…4` [XAirSetScene.h:636-643] |
| Mute groups | `/config/mute/1…6` | `/config/mute/1…4` [XAirSetSceneParse.c:191-193] |
| Node + string set | not accepted | accepted [PGM p.12, footnote 7] |
| `/info` | `…X32…` | `/info ,ssss V0.04 XR18-1D-DA-B4 XR18 1.12` [PGM p.11] |
| `/xremote` | 10 s | same mechanism; Maillot's XAir_Command renews every 9 s [XAir_Command.c:74, 106-110] |
| Scenes | `/-action/goscene`, `/load` | snapshots: `/-snap/load ,i N` (1–64). Corroborated by a production client, the Bitfocus Companion X-Air module: `sendOSCCmd('/-snap/load', { type: 'i', value: snap })` with a 1–64 range check [companion-module-behringer-xair actions.js:152-175 @ `b172eb0`]. It also reads `/-snap/index`, `/-snap/name`, and `/-snap/NN/name` [index.js:539-540, 777]. Behringer has no official X-Air OSC document, and the community wiki still returns 403, so this is **not hardware-verified**. |

The fader dB law is the same in xair-api's converter [xair-api util.py `db_from`/`db_to`], so the formula in §6.3 can be reused for both families.

---

## 13. UNVERIFIED items: check on the real X32 before go-live

1. Whether `,i` sent to a float parameter (fader) is accepted, and how it is interpreted (step index or ignored). §6.4. Until then, always send `,f`.
2. Whether `/-action/goscene` sends any reply or acknowledgement. Whether a scene recall pushes every changed value to `/xremote` clients. §6.1.
3. Whether `/subscribe` and `/formatsubscribe` share the 4-client limit with `/xremote`. §4.2.
4. The safe delay between a SET and a confirming GET (wisq warns a GET can be stale). §7.1.
5. The maximum sustained message rate the console tolerates. Companion's 10–60 fps and the recommended 20–30 Hz per address are empirical, not documented limits. §7.3.
6. Whether a powered-off console or an unplugged cable produces any ICMP error. Assume not; rely on the heartbeat. §7.2.
7. X-Air `/-snap/load` on hardware (only relevant for white-label customers on X-Air). Now corroborated by Companion's X-Air module, but not tested on a mixer. §12.
8. Whether Maillot's emulator builds on current Linux and whether X32-Edit connects to it. §10.2.
9. How the console rounds an **off-grid** binary float, including ties. PGM p.13 says "nearest"; one hardware readback shows 0.5 → 511/1023, a tie rounding down. Irrelevant if the client only sends on-grid values. §6.3.
10. That a real console replies *from* UDP 10023, which the connected-socket design depends on. Inferred from PGM p.177 and the emulator. §2.
11. Whether X32-Edit and Mixing Station consume `/xremote` slots, and what a fifth `/xremote` client experiences. §7.1.

---

## 14. Files

- `docs/research/x32-osc-lab/x32lib.py`: client sketch, codec, dB helpers, coalescer.
- `docs/research/x32-osc-lab/mock_x32.py`: asyncio X32 mock.
- `docs/research/x32-osc-lab/test_x32.py`: the verification suite (§11).
- Scratch copies, the extracted PDF text, and cloned reference repos are in the scratch directory (`<scratch>/x32/`). They are not needed to reproduce the tests: `uv venv && uv pip install python-osc==1.10.2` then run `test_x32.py`.
- The verification pass lives in `<scratch>/verify-x32/`:
  - an independently re-downloaded PDF (same SHA-256) and `check_tables.py`, which parses all 1024 fader rows and 161 level rows;
  - fresh clones of all cited repos at the cited commits, plus `companion-module-behringer-xair` @ `b172eb0`;
  - a venv with python-osc 1.10.2, aiosc 0.3, and osc4py3 1.0.8;
  - `tests/adversarial.py` (16/16 PASS).

---

## Verification log

Adversarial fact-check performed 2026-10-18 against primary sources. Method:

- Re-downloaded the PGM PDF; it was byte-identical (SHA-256 above). Text was extracted with `pdftotext -layout`, and each "p.N" was read from PDF page N+1.
- Re-cloned every cited repo and confirmed the pinned commits: X32-Behringer `73870aa`, Companion X32 `777300c`, wisq `6973f27`, xair-api `a239659`.
- Installed the exact PyPI versions in a fresh venv and read the installed source.
- Ran `test_x32.py` (23/23) and a new independent suite, `verify-x32/tests/adversarial.py` (16/16).

Status meanings:

- **confirmed:** the source says exactly this.
- **corrected:** the doc was wrong or imprecise and has been fixed above.
- **unverified:** no primary source or test could settle it.

| # | Claim (section) | Status | Source / evidence |
|---|---|---|---|
| 1 | PGM is v4.09-02, Nov 30 2025, 180 pp; Drive ID `1Yt_S1…` (§1) | confirmed | PDF title page line 13; pdfinfo (180 pages, CreationDate 2025-11-30); Maillot site links the same Drive ID but labels it "updated June 29, 2021" (note added) |
| 2 | UDP 10023; replies to requester's IP/port; quotes (§0, §2) | confirmed | PGM p.6 (both quotes verbatim) |
| 3 | Family = Core/Rack/Producer/Compact/Standard (§2) | confirmed | PGM p.6 (footnote 3: Core discontinued Q4 2017) |
| 4 | `/info` model strings X32, X32RACK, X32C, X32P, X32CORE, M32, M32C, M32R (§2) | confirmed | PGM p.11 |
| 5 | Replies originate from port 10023, so a connected socket works (§2) | confirmed as inference; hardware **unverified** | PGM p.177 (`net.DialUDP`); emulator binds 10023 and replies on the same fd (X32.c:930, 964-965, 1165); loopback test shows a connected socket rejects other source ports. Added to §13 #10 |
| 6 | OSC 1.0, big-endian, 4-byte padding, types i/f/s/b, floats 0–1, enums int or string, bool = enum {OFF,ON} (§2) | confirmed | PGM p.11 |
| 7 | Missing type tag tolerated (`/info~~~` and `/info~~~,~~~`) (§2) | confirmed | PGM p.11 |
| 8 | Multi-arg node set works for int/float only; string to node address fails on X32, works on X-Air (§2, §12) | confirmed | PGM p.12 footnote 7; emulator comment X32.c:2901-2905 |
| 9 | Off-grid floats rounded to nearest known value (§2) | confirmed (documented) | PGM p.13 |
| 10 | Wi-Fi/UDP loss warning quote (§2, §7.3) | confirmed | PGM p.6; p.54 ("54Mbits/s WIFI is not recommended…") |
| 11 | `/info` `,ssss`, `/xinfo` `,ssss`, `/status` `,sss` example strings (§3) | confirmed | PGM p.10, p.12 |
| 12 | Companion discovery: broadcast `/xinfo` to 255.255.255.255:10023 every 30 s (§3) | confirmed | Companion device-detector.ts:51-58, 71, 138 |
| 13 | Companion sends `/xremote`+`/xinfo` every pulse, reconnects after 5 s (§3) | corrected (nuance) | main.ts:269-290: `/xinfo` is on the pulse only after the initial sync; before that, doSync sends it every 2 s (main.ts:363-376, 407-424) |
| 14 | `/xremote`: max 4 clients, 10 s timeout; quote (§0, §4.1) | confirmed | PGM p.9 |
| 15 | "Some changes … will not be reported" (§4.1) | confirmed | PGM p.9 |
| 16 | Echo only for a set "from another client" (§0, §4.1) | confirmed | PGM p.10 |
| 17 | Emulator: `MAX_CLIENTS 4`, `XREMOTE_TIME 11`, expired slots reused, 5th client dropped (§4.1, §7.1) | confirmed | X32.c:79-81, 3108-3137 |
| 18 | Emulator excludes sender IP:port (§4.1) | confirmed, with quirk added | X32.c:1174 compares `sa_data` with `strcmp()`, which stops at the first NUL byte |
| 19 | "Nothing is sent if value unchanged ('no need for sending to local client')" (§4.1) | corrected | The quoted comment refers to sender exclusion (`p_status = S_REM`, X32.c:2973-2977). Unchanged-value suppression is `update`/`p_status = 0` in `funct_params()` (X32.c:2895-2978) |
| 20 | Companion comment about sending on a different port to get change events (§4.1) | confirmed | Companion main.ts:248-249 (prefixed "HACK:") |
| 21 | Maillot renews every 9 s; Companion every 1.5 s (§4.1) | confirmed | PGM p.171 `XREMOTE_TIMEOUT 9`, p.177; Companion main.ts:351-353 |
| 22 | Subscriptions last 10 s; late renew "will have no effect" (§4.2) | confirmed | PGM p.76 |
| 23 | `/subscribe` tf → 200/100/5/3 updates; outside 0–99 = 0 (§4.2) | confirmed | PGM p.76 |
| 24 | `/formatsubscribe` form, `*` wildcards, `/ch/**/mix/on 6 9 80`, alias should start with `/` (§4.2) | confirmed | PGM p.76-77, footnote 53 |
| 25 | `/formatsubscribe` blob: little-endian length + LE values; 32-byte strings (§4.2) | corrected (precision) | PGM p.77: the OSC blob-size header is big-endian and the payload's first int is a LE length; p.79: 32-byte strings |
| 26 | `/batchsubscribe ,ssiii /x_meters_0 /meters/0 0 69 1` (§4.2) | confirmed | PGM p.9, p.78 |
| 27 | `/renew`, `/unsubscribe` with no argument = all (§4.2) | confirmed | PGM p.78-79 |
| 28 | `/meters` blob format; 1.0 = 0 dBFS, up to 8.0 = +18 dBFS; 50 ms; 10 s (§4.2) | confirmed | PGM p.16 |
| 29 | `/subscribe` shares the 4-client limit? (§4.2) | unverified | No source found |
| 30 | `/node ,s path` without leading `/`; reply address `node`; text line ending in `\n` (§5) | confirmed | PGM p.80-81; X32.c:3804 (`/node`), 5360 (`/showdump`) |
| 31 | Node list includes `ch/[01…32]/config`, `main/st/mix`, `dca/[1…8]`, `config/mute`, etc. (§5) | confirmed | PGM p.81-82 |
| 32 | python-osc drops `node` replies (§5, §8) | corrected (mechanism) | The drop happens in `OscPacket` (osc_packet.py:70-74) and dispatcher.py:333-334, via osc_message.py:101-103. `OscMessage(data)` alone parses it as address `node` (tested) |
| 33 | `/ ,s` text set; partial lists; optional leading `/`; −85.4 → −85.3; echo of `/` commands (§5) | confirmed | PGM p.80 (quotes verbatim) |
| 34 | Node text fader in dB; pan −100…+100 (§5) | confirmed | PGM p.13-14 |
| 35 | Address map: ch, auxin, fxrtn, bus, mtx, main/st, main/m: `mix/fader` level 1024, `mix/on` enum, `config/name` 12 chars (§6.1) | confirmed | PGM p.25-26, 28, 30, 31, 33, 35, 37 |
| 36 | DCA `/dca/N/on`, `/dca/N/fader` (no `mix/`); p.130 diagram shows `/dca/1...8/mix/…` (§6.1) | confirmed | PGM p.39, p.130; X32Dca.h:13-17 |
| 37 | Mute group `/config/mute/N` `,i`; 1 = engaged/muting (§6.1) | confirmed (semantics source added) | PGM p.21 (enum only); X32CfgMain.h:55-61; meaning from Companion choices.ts:31-35 (1 = 'Mute') |
| 38 | Send level `/ch/NN/mix/MM/level` level 161 (§6.1) | confirmed | PGM p.26 |
| 39 | `/-action/goscene`, `gosnippet`, `gocue` with `,i 0–99`; dangerous `/-action/*` listed (§6.1) | confirmed | PGM p.69-70; Companion actions/go-command.ts:99-140 |
| 40 | `/load ,si scene N` → `/load ,si scene [1]` or `[0]`; types scene/snippet/libchan/libfx/librout/libmon; footnote 41 (§6.1) | confirmed | PGM p.52; wisq scene.ex:38-43 |
| 41 | Scene name/notes, show name, `/-show/prepos/current` (§6.1) | confirmed | PGM p.45, 46, 48 |
| 42 | Scene recall honours scene safes (§6.1) | confirmed | PGM p.44-45 |
| 43 | Whether scene recall pushes every change to `/xremote` clients; whether goscene replies (§6.1) | unverified | No source |
| 44 | `mix/on` 0 = muted, 1 = unmuted; `,s OFF`/`ON` equivalents (§6.2) | confirmed | PGM p.144; Companion choices.ts:26-30 |
| 45 | Four-segment fader formula and the PDF's "optional rounding" `int(f*1023.5)/1023` (§6.3) | confirmed | PGM p.131 (verbatim, incl. footnote 62) |
| 46 | Fader index i ↔ (i−1)/1023; index 2 = 0x3a802008 = −89.5 dB (§6.3) | confirmed (strengthened) | All 1024 rows of PGM p.145-150 parsed: 1024/1024 hex values match exactly; 4 printed-dB display quirks noted |
| 47 | 161-step level table k/160; 0.0063 = −87.0 dB; same formula (§6.3) | confirmed | PGM p.157 table parsed: 161/161 floats match; dB values match (printed .x5 values round away from zero) |
| 48 | 0 dB → k = 767 → −0.0098 dB; table prints `0` (§6.3) | confirmed | PGM p.149 index 768; computed |
| 49 | +3 dB → `3f5334cd` (§6.3) | confirmed (clarified k=844 vs table index 845) | PGM p.13 hex; PGM p.149 index 845; tested |
| 50 | `int(f*1023.5)` = `floor(f*1023 + f/2)`, biased low; gives −85.8 vs the PDF's −85.3 (§6.3) | confirmed | Algebra; tested; dense sweep shows every disagreement is the PDF formula rounding lower |
| 51 | Console uses round-to-nearest, "does not match console behaviour" (§0, §6.3) | corrected (softened) | PGM p.13 and p.80 support "nearest", but wisq README.md:28-39 (X32 Rack; set ch/18, read linked ch/17) shows a tie (0.5 → 511/1023) rounding down, which `floor(x+0.5)` does not reproduce. The off-grid rule is now **unverified** (§13 #9); the recommendation is unchanged |
| 52 | All 1023 non-zero steps round-trip (§6.3) | confirmed | Re-run in LAB and with the §6.3 snippet verbatim |
| 53 | Enum `,s GATE` ≡ `,i 3` (§6.4) | confirmed | PGM p.12 |
| 54 | `,i` accepted for fader? (§6.4) | unverified | wisq types.ex:7-29 claims "Commands that set volume can accept either value"; mixing.ex:130-133 forwards unchanged. No PGM or hardware evidence; the emulator cannot answer (no type checks, X32.c:213-218, 2924-2933) |
| 55 | python-osc: True → `,T` no payload; int → `,i` (§6.4) | confirmed (+ int64 trap added) | osc_message_builder.py:125-133; tested |
| 56 | Companion: 20 concurrent GETs, 500 ms timeout (§7.2) | confirmed | Companion main.ts:63-66 |
| 57 | Connected socket on Linux → `ConnectionRefusedError` in `error_received` (§7.2) | confirmed | Tested on loopback (verify-x32) |
| 58 | Companion fades default 10 fps, 5–60 (§7.3) | confirmed | Companion config.ts:4, 26-35 |
| 59 | wisq: GET right after SET may be stale (§7.1) | confirmed | wisq session.ex:106-108 |
| 60 | 4 slots shared with X32-Edit/Mixing Station; 5th client ignored on a real console (§7.1) | unverified (labelled) | PGM p.9 gives only the limit; drop behaviour comes from the emulator (X32.c:3122-3137) |
| 61 | python-osc 1.10.2: upload 2026-04-02, Unlicense, repo pushed 2026-10-17, 586 stars (§1, §8) | confirmed | PyPI JSON API; GitHub API |
| 62 | aiosc 0.3: 2026-07-11, MIT, 263 lines, ~40 stars (§1, §8) | confirmed | PyPI JSON; `wc -l aiosc.py`; GitHub API (40) |
| 63 | osc4py3 1.0.8: 2018-08-03, CeCILL-2.1, no asyncio (§1, §8) | confirmed | PyPI JSON; METADATA; no `asyncio` in package |
| 64 | `AsyncIOOSCUDPServer` lines 147-216; handler returns sent back (184-189); no `error_received` (§8) | confirmed | osc_server.py; auto-reply reproduced (adversarial.py) |
| 65 | aiosc: DatagramProtocol 213-257; `connect` 260-263; parser has no `/` check 98-135; inference 164-193; RuntimeError at 130; `*` does not cross `/` (§8) | confirmed | aiosc.py (installed); `OSC_ADDR_REGEXP` excludes `/` (line 38); aiosc_check re-run |
| 66 | xair-api: `('', 0)` blocking server, `socket.sendto`, sleep-then-read query (§8) | corrected (line range) | xair.py:32-45 (was 32-44), 92-94, 100-103 |
| 67 | x32lib.py 288 lines; mock_x32.py ~145 lines (§9, §10.1) | confirmed | `wc -l` (288, 145) |
| 68 | §9 snippet "tested" (§9) | corrected (issues noted) | The snippet now runs verbatim against the mock (adversarial.py). Found: float32-vs-double cache mismatch causes spurious `on_change`; missing `/node` empty-args guard |
| 69 | LAB 23/23 (§0, §11) | confirmed | Re-run in fresh venv: 23/23 |
| 70 | LAB proves handler auto-reply (§11) | corrected | Not exercised by `test_x32.py`; proven separately in adversarial.py |
| 71 | Emulator: FW "4.06"; README usage; `/shutdown` → `.X32res.rc`; GPLv3+; "not all X32 commands supported"; pre-FW2.14 note; `make X32` (§10.2) | confirmed | X32.c:70, 5400, 5543; README.md:13, 276, 279-288, 309; Makefile:54-55 |
| 72 | Windows emulator build May 28 2022; macOS v0.84 by a user (§10.2) | confirmed (+ second Mac build credited to Rouven Schandl) | <https://sites.google.com/site/patrickmaillot/x32> |
| 73 | Emulator builds on current gcc; X32-Edit/Mixing Station connect (§10.2) | unverified | Not compiled (third-party code not executed) |
| 74 | X-Air port 10024 (§12) | confirmed | PGM p.11; XAir_Command.c:289; xair-api xair.py:143 |
| 75 | X-Air addresses `/lr`, `/ch/01…16`, `/rtn/aux`, `/rtn/1…4`, `/bus/1…6`, `/fxsend/1…4`, `/dca/1…4`, `/config/mute/1…4`, no `/mtx`, no `/main/m` (§12) | confirmed (line ranges corrected) | XAirSetScene.h:407-431, 432-526, 527-610, 611-622, 623-635, 636-643; XAirSetSceneParse.c:191-193; grep finds no `/mtx`, `/main`, `/ch/17`, `/bus/7`, `/dca/5` |
| 76 | X-Air `/info` example; XAir_Command renews `/xremote` every 9 s (§12) | confirmed | PGM p.11; XAir_Command.c:74, 106-110 |
| 77 | X-Air `/-snap/load ,i N` (1–64) (§12) | corrected (unverified → corroborated by a production client) | companion-module-behringer-xair actions.js:152-175 @ `b172eb0`; still not hardware-verified |
| 78 | Same fader dB law in xair-api (§12) | confirmed | xair-api util.py:50-94 (`db_from`/`db_to`) |

**Not fixed (outside this file):** `docs/research/x32-osc-lab/mock_x32.py`'s docstring cites "doc p.8" for the `node` reply. It should cite PGM p.81 and X32.c:3804.
