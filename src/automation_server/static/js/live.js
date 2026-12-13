/**
 * LiveSocket: the client of the live JSON protocol (architecture §7.6). Shared by the kiosk
 * (panel.js, terminalRedirect "/kiosk") and the admin console (admin.js, terminalRedirect "/login").
 *
 *   const live = new LiveSocket('/ws/panel/main', {
 *     hello: () => ({ type: 'hello', build, section }),   // object or function; sent after EVERY (re)connect
 *     onMessage: (msg) => { ... },                         // every parsed server message except "pong"
 *     onStatus: (status) => { ... },                       // "connecting" | "open" | "offline"
 *     buildId: '1.0.0',                                    // a snapshot with another build -> location.reload()
 *     terminalRedirect: '/kiosk',                          // 4401/4403 or a terminal error frame -> replace()
 *   });
 *   live.start();
 *   live.send({ type: 'cmd', id: 1, control: 'room.volume', op: 'set', value: 0.5 }); // false when not open
 *   live.close();
 *
 * Behaviour (kept from the research LiveSocket, [SEC §3.5]):
 * - Reconnects with equal-jitter backoff from 0.5 s up to 10 s; a fresh `hello` (and so a fresh
 *   `snapshot`) after every reconnect. The backoff only starts over once the server has answered
 *   (its first non-error message, normally the snapshot): a server that accepts and then refuses
 *   (overload 1013, an invalid frame 1008) is retried ever more slowly, never every few hundred ms.
 * - A socket stuck connecting (a half-open network drops the SYN) is abandoned after 10 s and
 *   retried with backoff, instead of waiting for the OS connect timeout (about two minutes).
 * - Heartbeat: a client `ping` every 5 s; after 10 s without ANY server traffic the socket is dropped
 *   at once (handlers detached, the close handshake is not awaited: Chromium may take a minute to
 *   notice a dead peer) and a new one is opened immediately.
 * - `send()` never queues: a command that cannot be sent now must not fire later.
 * - Close codes 4401/4403, or an `{"type":"error"}` frame with a terminal code (unpaired, revoked,
 *   forbidden, unauthorized), stop the socket for good and `location.replace(terminalRedirect)`.
 *   Other error frames (invalid, rate, overload) are not terminal: the socket keeps (re)trying.
 * - `document.documentElement.dataset.conn` mirrors the status; CSS shows the offline banner from
 *   `[data-conn="offline"]` after 1.5 s. After a connection was lost the status stays "offline" while
 *   reconnect attempts run (no flicker through "connecting"), until a socket opens again.
 *
 * Options beyond the contract (tests): WebSocket (constructor), timers ({now, setTimeout,
 * clearTimeout, setInterval, clearInterval}), location, random, root (element for data-conn).
 */

export const TERMINAL_CLOSE_CODES = Object.freeze([4401, 4403]);
export const TERMINAL_ERRORS = Object.freeze(['unpaired', 'revoked', 'forbidden', 'unauthorized']);
export const BACKOFF_MIN_MS = 500;
export const BACKOFF_MAX_MS = 10000;
export const PING_EVERY_MS = 5000;
export const DEAD_AFTER_MS = 10000;
const WATCH_EVERY_MS = 1000;
const OPEN = 1;

/** Equal-jitter backoff for the n-th consecutive failed attempt (0-based): half fixed, half random. */
export function backoffDelay(attempt, random = Math.random) {
  const base = Math.min(BACKOFF_MAX_MS, BACKOFF_MIN_MS * 2 ** Math.max(0, attempt));
  return base / 2 + random() * (base / 2);
}

/** ws(s)://host/path for a relative URL (http -> ws, https -> wss). */
export function socketUrl(url, location) {
  if (/^wss?:\/\//i.test(url)) return url;
  const base = location ?? globalThis.location;
  if (!base?.href) return url; // no page to resolve against (never the case in a browser)
  const absolute = new URL(url, base.href);
  absolute.protocol = absolute.protocol === 'https:' ? 'wss:' : 'ws:';
  return absolute.href;
}

function defaultTimers() {
  const perf = globalThis.performance;
  return {
    now: perf && typeof perf.now === 'function' ? () => perf.now() : () => Date.now(),
    setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (id) => globalThis.clearTimeout(id),
    setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
    clearInterval: (id) => globalThis.clearInterval(id),
  };
}

export class LiveSocket {
  constructor(url, { hello, onMessage, onStatus, buildId, terminalRedirect = '/kiosk', ...options } = {}) {
    this.url = url;
    this.hello = hello;
    this.onMessage = onMessage;
    this.onStatus = onStatus;
    this.buildId = buildId;
    this.terminalRedirect = terminalRedirect;
    this.WebSocket = options.WebSocket ?? globalThis.WebSocket;
    this.timers = options.timers ?? defaultTimers();
    this.location = options.location ?? globalThis.location;
    this.random = options.random ?? Math.random;
    this.root = options.root ?? (typeof document !== 'undefined' ? document.documentElement : null);
    this.ws = null;
    this.status = null;
    this.attempt = 0;
    this.stopped = true;
    this.lastRx = 0;
    this.healthy = false;
    this.retryTimer = null;
    this.pingTimer = null;
    this.watchTimer = null;
    this.connectTimer = null;
  }

  /** Connect (idempotent). */
  start() {
    if (!this.stopped) return;
    this.stopped = false;
    this.#connect();
  }

  /** Send a message now; false when the socket is not open. Never queues. */
  send(msg) {
    const ws = this.ws;
    if (this.stopped || !ws || ws.readyState !== OPEN) return false;
    try {
      ws.send(JSON.stringify(msg));
      return true;
    } catch {
      return false;
    }
  }

  /** Stop for good (no reconnect). */
  close() {
    this.stopped = true;
    this.#clearTimers();
    this.#detach(1000);
  }

  // ---------------------------------------------------------------- internals
  #setStatus(status) {
    if (this.status === status) return;
    this.status = status;
    if (this.root?.dataset) this.root.dataset.conn = status;
    try {
      this.onStatus?.(status);
    } catch (error) {
      console.error('LiveSocket onStatus failed', error);
    }
  }

  #connect() {
    if (this.stopped) return;
    this.#clearTimers();
    if (this.status === null || this.status === 'connecting') this.#setStatus('connecting');
    let ws;
    try {
      ws = new this.WebSocket(socketUrl(this.url, this.location));
    } catch (error) {
      console.error('LiveSocket could not open', error);
      this.#scheduleReconnect();
      return;
    }
    this.ws = ws;
    this.healthy = false;
    ws.onopen = () => this.#onOpen(ws);
    ws.onmessage = (event) => this.#onMessage(ws, event);
    ws.onclose = (event) => this.#onClose(ws, event);
    ws.onerror = () => {}; // a close event always follows
    this.connectTimer = this.timers.setTimeout(() => {
      this.connectTimer = null;
      if (ws !== this.ws || this.stopped || ws.readyState === OPEN) return;
      this.#detach(4000); // never opened: give up on it without waiting for the OS
      this.#scheduleReconnect();
    }, DEAD_AFTER_MS);
  }

  #onOpen(ws) {
    if (ws !== this.ws || this.stopped) return;
    if (this.connectTimer !== null) this.timers.clearTimeout(this.connectTimer);
    this.connectTimer = null;
    this.lastRx = this.timers.now();
    this.#setStatus('open');
    const hello = typeof this.hello === 'function' ? this.hello() : this.hello;
    if (hello) this.send(hello);
    this.pingTimer = this.timers.setInterval(() => this.send({ type: 'ping' }), PING_EVERY_MS);
    this.watchTimer = this.timers.setInterval(() => {
      if (this.timers.now() - this.lastRx > DEAD_AFTER_MS) this.#drop();
    }, WATCH_EVERY_MS);
  }

  #onMessage(ws, event) {
    if (ws !== this.ws || this.stopped) return;
    this.lastRx = this.timers.now();
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    if (!msg || typeof msg !== 'object') return;
    if (!this.healthy && msg.type !== 'error') {
      this.healthy = true; // the server answered: the next drop starts the backoff over
      this.attempt = 0;
    }
    if (msg.type === 'pong') return;
    if (msg.type === 'snapshot' && this.buildId && msg.build && msg.build !== this.buildId) {
      this.stopped = true;
      this.#clearTimers();
      this.#detach(1000);
      this.location?.reload();
      return;
    }
    try {
      this.onMessage?.(msg);
    } catch (error) {
      console.error('LiveSocket onMessage failed', error);
    }
    if (msg.type === 'error' && TERMINAL_ERRORS.includes(msg.code)) this.#terminal();
  }

  #onClose(ws, event) {
    if (ws !== this.ws) return;
    this.ws = null;
    this.#clearTimers();
    if (this.stopped) return;
    if (TERMINAL_CLOSE_CODES.includes(event?.code)) {
      this.#terminal();
      return;
    }
    this.#scheduleReconnect();
  }

  /** Heartbeat timeout: abandon the socket without waiting for the close handshake, reconnect now. */
  #drop() {
    this.#clearTimers();
    this.#detach(4000);
    this.#setStatus('offline');
    this.#connect();
  }

  #scheduleReconnect() {
    this.#setStatus('offline');
    const delay = backoffDelay(this.attempt, this.random);
    this.attempt += 1;
    this.retryTimer = this.timers.setTimeout(() => {
      this.retryTimer = null;
      this.#connect();
    }, delay);
  }

  #terminal() {
    this.stopped = true;
    this.#clearTimers();
    this.#detach(1000);
    this.location?.replace(this.terminalRedirect);
  }

  #detach(code) {
    const ws = this.ws;
    this.ws = null;
    if (!ws) return;
    ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
    try {
      ws.close(code);
    } catch {
      /* already closing */
    }
  }

  #clearTimers() {
    if (this.retryTimer !== null) this.timers.clearTimeout(this.retryTimer);
    if (this.connectTimer !== null) this.timers.clearTimeout(this.connectTimer);
    if (this.pingTimer !== null) this.timers.clearInterval(this.pingTimer);
    if (this.watchTimer !== null) this.timers.clearInterval(this.watchTimer);
    this.retryTimer = this.connectTimer = this.pingTimer = this.watchTimer = null;
  }
}
