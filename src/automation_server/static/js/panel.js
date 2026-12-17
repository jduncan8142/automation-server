/**
 * The wall-panel page (architecture §7.3-7.6, §11.2-11.4): bootstraps from the
 * <script type="application/json" id="panel-model"> block (web/components/controls.py panel_model)
 * and keeps the page in step with the server over one LiveSocket.
 *
 * - Submodules (live, tiles, keypad, idle, guard) are imported by their content-hashed URLs from the
 *   model, so a new release never runs a stale cached submodule. slider.js, theme.js and toasts.js are
 *   loaded by the page shell; this file only talks to them through events (slider:input /
 *   slider:update, theme:apply, toast).
 * - Commands: tiles → `select` (repeat taps on the active tile never send, unless the model says the
 *   control can `reapply` its looks), sliders → `set` (the
 *   slider throttles to 20/s), mutes → `set` with the opposite of what is shown (never `toggle`),
 *   Re-send → `force_select`. Mute and Re-send take one tap per 600 ms (guard.js guardTap: a double
 *   tap never sends twice), and Re-send stays disabled until its ack. Each command has an id; the UI
 *   changes optimistically and reverts when the `ack` says no (with a toast), when it cannot be sent
 *   (offline: a toast, never a silent tap) or when the connection drops before the ack. An `ok` ack
 *   that carries an `error` (and is not a no-op) was sent but not completely, e.g. "Look applied, but
 *   these could not be stopped: …": it becomes a warning toast; a no-op ack with an `error` ("That
 *   look is already on") an info toast. Scene-group states carry `other` (a look this placement hides
 *   is live: `value` is null, the key is never sent) and `mixed` (the shown look runs next to another
 *   one). A tap on an unavailable level card says why in a toast.
 * - Faders: level cards render a vertical fader and a horizontal twin for portrait panels (CSS shows
 *   one). Server values and mute state go only to the faders on screen, so a hidden twin never writes
 *   the shared readout during a drag; a resize or a tab switch re-syncs the newly shown ones. A
 *   command-only level (model `feedback: false`) can never learn its value from a device: its fader
 *   starts operable at 0 and its readout says "Not set" until the first value.
 * - Server messages: `snapshot` replaces every state and seq baseline (and corrects the clock from
 *   `now`); `state` is applied when its seq is not older than the one shown; `health` updates the
 *   header chips, availability ("Lights offline" comes from `available` in state), the Panel tab and
 *   the device warnings; `elevation {active:false}` sends the advanced page back to the main page;
 *   `theme` re-themes without a reload; `reload` reloads.
 * - The advanced page: tabs (remembered per browser tab), the countdown chip, `activity` while touched
 *   (idle.js), Re-send, Re-sync devices (POST, answered with a toast), Reload. Going back to the main
 *   page by itself (idle return, countdown at zero) first POSTs the lock, so the elevation never
 *   outlives the page.
 * - While the control server is unreachable the header chips say "Connecting" (device health is
 *   unknown then); the next snapshot restores them.
 * - Boot: if a submodule fails to load (a server restart between the page and its modules) the page
 *   reloads itself after a few seconds instead of sitting frozen.
 */

const TOAST_ERROR_WINDOW_MS = 10000;
const OFFLINE_DIM_MS = 1500;
const PENDING_TTL_MS = 10000;
const EXIT_WAIT_MS = 1500;
const RESIZE_SETTLE_MS = 150;
const UNSET_TEXT = 'Not set';
const KIOSK_PROBLEM_TOAST_MS = 5000;
const STATUS_WORDS = Object.freeze({ connecting: 'Connecting…', open: 'Connected', offline: 'Offline' });
const CONN_STATES = Object.freeze({ connecting: 'connecting', open: 'connected', offline: 'offline' });
/** Fallback for Health.severity; the page model's `healthRank` (built from it) wins. */
export const HEALTH_RANK = Object.freeze({ error: 5, offline: 4, degraded: 3, unknown: 2, online: 1, disabled: 0 });
const WARNINGS = Object.freeze({
  degraded: '{name}: limited — changes may not be confirmed',
  offline: '{name} is offline',
  error: '{name} needs attention',
  unknown: '{name}: connecting…',
});
/** A device that only reads state back is offline while a command peer still takes commands (mirrors
 * advanced.FEEDBACK_OFFLINE_WARNING). */
const FEEDBACK_OFFLINE_WARNING = "{name} is offline — commands still go out, but the state shown can't be confirmed";

/** A feedback-only device's status as its group chip counts it: at most degraded (controls.cap_health). */
export function capHealth(status, rank = HEALTH_RANK) {
  return (rank[status] ?? 2) > rank.degraded ? 'degraded' : status;
}

/** The status a group chip shows: the worst live one (mirrors controls.worst_health). */
export function worstHealth(statuses, rank = HEALTH_RANK) {
  if (!statuses.length) return 'unknown';
  const live = statuses.filter((s) => s !== 'disabled');
  const pool = live.length ? live : statuses;
  return pool.reduce((a, b) => ((rank[b] ?? 2) > (rank[a] ?? 2) ? b : a));
}

/** Device health under which commands are still sent (mirrors controls.TAKES_COMMANDS). */
const TAKES_COMMANDS = new Set(['online', 'degraded', 'unknown']);

/** Whether commands for what a feedback-only device reads still go out: one of its `peers` (model
 * `devices[id].command_peers`) takes commands by its live health (mirrors advanced.commands_go_out). */
export function commandsGoOut(peers, health) {
  return (peers ?? []).some((peer) => TAKES_COMMANDS.has(health[peer] ?? 'unknown'));
}

/** The tab-bar warning for a device, or null (mirrors advanced.device_warning). `commandsStillSent`: the
 * device only reads state back and a command peer still takes commands ({@link commandsGoOut}). */
export function deviceWarning(name, status, commandsStillSent = false) {
  const template = commandsStillSent && status === 'offline' ? FEEDBACK_OFFLINE_WARNING : WARNINGS[status];
  return template ? template.replace('{name}', name) : null;
}

/** True when a `state` message with `seq` may replace what is shown (drops stale messages). */
export function isFresh(current, seq) {
  return !current || typeof seq !== 'number' || seq >= (current.seq ?? -Infinity);
}

/** "m:ss". */
export function mmss(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
}

/** Spoken countdown: "1 minute 5 seconds", "2 minutes", "45 seconds". */
export function spokenDuration(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  const m = Math.floor(total / 60);
  const s = total % 60;
  const minutes = m ? `${m} minute${m === 1 ? '' : 's'}` : '';
  const secs = s || !m ? `${s} second${s === 1 ? '' : 's'}` : '';
  return [minutes, secs].filter(Boolean).join(' ');
}

/**
 * True when a scene group's Re-send button is disabled (mirrors controls.resend_disabled; the admin
 * dashboard has its own rule). `keys`: the looks this placement shows; `state`: its view of the control.
 * Re-send recovers a wrong *assumed* look; a confirmed one is never re-pulsed (it would toggle off) unless
 * the control re-applies looks harmlessly (`reapply`), and a look this placement does not show is never
 * re-sent from here (the server refuses it). `busy`: a Re-send is waiting for its ack.
 */
export function resendDisabled(keys, state, { broken = false, reapply = false, busy = false } = {}) {
  const up = state?.available !== false && !broken;
  const shown = state?.other !== true && keys.includes(state?.value);
  const confirmed = state?.status === 'confirmed' && !reapply;
  return !up || typeof state?.value !== 'string' || !shown || confirmed || busy;
}

/** True when an element is on screen (not inside display:none / a hidden tab panel). */
function isShown(el) {
  if (typeof el.checkVisibility === 'function') return el.checkVisibility();
  return el.offsetParent !== null; // fakes without layout report undefined: treated as shown
}

/** Write text into a readout (<output> with .readout-value/.readout-unit children). */
function writeReadout(el, value, unit = '') {
  const valueEl = el.querySelector('.readout-value');
  if (!valueEl) {
    el.textContent = value;
    return;
  }
  valueEl.textContent = value;
  const unitEl = el.querySelector('.readout-unit');
  if (unitEl) unitEl.textContent = unit;
}

function attrValue(text) {
  return String(text).replace(/["\\]/g, '\\$&');
}

function swapIcon(svgParent, name) {
  const use = svgParent?.querySelector('use');
  if (!use) return;
  const href = use.getAttribute('href') || '';
  use.setAttribute('href', `${href.split('#')[0]}#${name}`);
}

export class PanelApp {
  /** mods: {LiveSocket, TileGroup, IdleController, guardTap}; options: {location, fetch} (tests). */
  constructor(model, mods, doc = document, { location, fetch: fetchFn } = {}) {
    this.model = model;
    this.mods = mods;
    this.doc = doc;
    this.location = location ?? globalThis.location;
    this.section = model.section;
    this.state = new Map(Object.entries(model.state ?? {}));
    this.health = { ...(model.health ?? {}) };
    this.healthRank = model.healthRank ?? HEALTH_RANK;
    this.clockOffset = typeof model.now === 'number' ? model.now - Date.now() : 0;
    this.nextId = 1;
    this.pending = new Map();
    this.sentAt = new Map();
    this.groups = new Map();
    this.live = null;
    this.idle = null;
    this.countdown = null;
    this.lostTimer = null;
    this.guardTap = mods.guardTap ?? (() => true);
    this.fetch = fetchFn ?? ((...args) => globalThis.fetch(...args));
    this.resending = new Set();
    this.resyncing = false;
    this.connDown = false;
    this.exiting = false;
    this.resizeTimer = null;
  }

  /** Bind the page and show the embedded state (no timers, no socket). */
  mount() {
    this.#bindTiles();
    this.#bindInputs();
    this.#bindTabs();
    this.#bindResize();
    this.renderAll();
    this.renderHealth();
  }

  /** mount(), then the clock, countdown, idle handling and the live socket. */
  start() {
    this.mount();
    this.#startClock();
    const elevation = this.model.elevation ?? {};
    if (this.section === 'advanced' && typeof elevation.expires_in === 'number') this.setCountdown(elevation.expires_in);
    const settings = this.model.settings ?? {};
    this.idle = new this.mods.IdleController({
      dimAfterS: settings.dim_after_s,
      returnAfterS: settings.idle_return_s,
      overlay: this.doc.querySelector('[data-sleep]'),
      onReturn: () => {
        if (this.section === 'advanced') this.exitAdvanced();
      },
      onActivity: this.section === 'advanced' ? () => this.live?.send({ type: 'activity' }) : null,
    });
    this.idle.start();
    this.live = new this.mods.LiveSocket(this.model.urls.ws, {
      hello: () => ({ type: 'hello', build: this.model.build, section: this.section }),
      onMessage: (msg) => this.onMessage(msg),
      onStatus: (status) => this.onStatus(status),
      buildId: this.model.build,
      terminalRedirect: this.model.urls.kiosk,
    });
    this.live.start();
  }

  // ---------------------------------------------------------------- server messages
  onMessage(msg) {
    switch (msg.type) {
      case 'snapshot':
        this.applySnapshot(msg);
        break;
      case 'state':
        this.applyState(msg.control, msg);
        break;
      case 'health':
        this.health[msg.device] = msg.status;
        this.renderHealth();
        break;
      case 'ack':
        this.onAck(msg);
        break;
      case 'elevation':
        this.onElevation(msg);
        break;
      case 'theme':
        this.doc.dispatchEvent(new CustomEvent('theme:apply', { detail: { mode: msg.mode } }));
        break;
      case 'reload':
        this.location.reload();
        break;
      default:
        break;
    }
  }

  applySnapshot(msg) {
    if (typeof msg.now === 'number') this.clockOffset = msg.now - Date.now();
    this.connDown = false; // device health is known again
    for (const [id, s] of Object.entries(msg.state ?? {})) {
      if (this.model.controls[id]) this.state.set(id, { ...s }); // snapshots replace every baseline
    }
    for (const [device, h] of Object.entries(msg.health ?? {})) {
      if (device in this.health || this.model.devices?.[device]) this.health[device] = h.status;
    }
    this.renderAll();
    this.renderHealth();
    this.#tickClock();
    if (msg.elevation) this.onElevation(msg.elevation);
  }

  applyState(id, msg) {
    if (!this.model.controls[id]) return;
    const current = this.state.get(id);
    if (!isFresh(current, msg.seq)) return;
    const next = {
      value: msg.value,
      status: msg.status,
      available: msg.available,
      seq: msg.seq,
      error: msg.error ?? null,
      other: msg.other === true, // a look this placement hides is live (its key is never sent)
      mixed: msg.mixed === true, // the shown look runs next to another one
    };
    this.state.set(id, next);
    if (next.status === 'error' && current?.status !== 'error') {
      const sent = this.sentAt.get(id);
      if (sent !== undefined && Date.now() - sent < TOAST_ERROR_WINDOW_MS) {
        this.toast(`${this.#label(id)}: ${next.error || 'not confirmed by the device'}`, 'error');
      }
    }
    this.renderControl(id);
  }

  onAck(msg) {
    const entry = this.pending.get(msg.id);
    if (!entry) return;
    this.pending.delete(msg.id);
    if (msg.ok) {
      entry.onOk?.(msg);
      // sent, but not completely (a look that could not be stopped, a device that missed it)
      if (!msg.noop && msg.error) this.toast(`${this.#label(entry.control)}: ${msg.error}`, 'warning');
      return;
    }
    if (msg.code === 'rate') this.toast('Slow down a little — too many changes at once.', 'warning');
    else this.toast(msg.error || 'That did not work. Try again.', 'error');
    entry.revert?.();
  }

  onElevation(info) {
    if (info.active === false) {
      if (this.section === 'advanced') this.location.replace(this.model.urls.main);
      return;
    }
    if (this.section === 'advanced' && typeof info.expires_in === 'number') this.setCountdown(info.expires_in);
  }

  onStatus(status) {
    for (const el of this.doc.querySelectorAll('.kiosk-conn[data-conn]')) {
      el.dataset.conn = CONN_STATES[status] ?? status;
      const label = el.querySelector('.kiosk-conn-label');
      if (label) label.textContent = STATUS_WORDS[status] ?? status;
    }
    for (const el of this.doc.querySelectorAll('[data-conn-text]')) el.textContent = STATUS_WORDS[status] ?? status;
    const root = this.doc.documentElement;
    if (this.lostTimer) clearTimeout(this.lostTimer);
    this.lostTimer = null;
    if (status === 'offline') {
      this.#dropPending();
      // same moment the CSS banner appears: dim the controls and stop taps (until then a tap is
      // answered with a "not connected" toast, never silently); device health is unknown from now
      this.lostTimer = setTimeout(() => {
        if (root.dataset.conn !== 'offline') return;
        root.dataset.connLost = '';
        this.connDown = true;
        this.renderHealth();
      }, OFFLINE_DIM_MS);
    } else {
      delete root.dataset.connLost;
    }
  }

  /** Show a toast (toasts.js listens on the document). Problems stay 5 s on a wall panel: long enough
   * to read, short enough not to sit over the controls (taps go through them anyway). */
  toast(message, kind = 'info') {
    const detail = { message, kind };
    if (kind === 'error' || kind === 'warning') detail.timeout = KIOSK_PROBLEM_TOAST_MS;
    this.doc.dispatchEvent(new CustomEvent('toast', { detail }));
  }

  // ---------------------------------------------------------------- commands
  send(cmd, { revert, onOk } = {}) {
    const id = this.nextId++;
    if (!this.live || !this.live.send({ ...cmd, type: 'cmd', id })) {
      this.toast('Not connected to the control server. Try again in a moment.', 'warning');
      revert?.();
      return 0;
    }
    this.pending.set(id, { control: cmd.control, revert, onOk, at: Date.now() });
    this.sentAt.set(cmd.control, Date.now());
    return id;
  }

  select(control, key) {
    const before = this.#get(control);
    if (!before.available || this.model.controls[control]?.broken) return false;
    const sent = this.send(
      { control, op: 'select', value: key },
      {
        revert: () => this.#restore(control, before),
        // a no-op changes nothing on the server, so no state message follows: show its state again;
        // one with a reason ("That look is already on": a pulse would turn it off) says why
        onOk: (ack) => {
          if (!ack.noop) return;
          this.#restore(control, before);
          if (ack.error) this.toast(`${this.#label(control)}: ${ack.error}`, 'info');
        },
      },
    );
    if (!sent) return false;
    this.#optimistic(control, { ...before, value: key, status: 'pending', error: null, other: false, mixed: false });
    return true;
  }

  resend(control) {
    if (this.resending.has(control)) return; // one pulse at a time (a double pulse toggles QLC+ off)
    const current = this.#get(control);
    if (typeof current.value !== 'string') {
      this.toast('No scene is active, so there is nothing to re-send.', 'info');
      return;
    }
    const option = this.model.controls[control]?.options?.find((o) => o.key === current.value);
    const done = () => {
      this.resending.delete(control);
      this.renderControl(control);
    };
    this.resending.add(control);
    const sent = this.send(
      { control, op: 'force_select', value: current.value },
      {
        revert: done,
        onOk: (ack) => {
          done();
          if (ack?.noop) {
            // a confirmed look is never re-pulsed: a second pulse would toggle it off
            this.toast(`“${option?.label ?? current.value}” is already on (confirmed).`, 'info');
            return;
          }
          this.toast(`Re-sent “${option?.label ?? current.value}”`, 'success');
        },
      },
    );
    if (sent) this.renderControl(control);
  }

  /**
   * Panel tab "Re-sync devices": the server reads every device of this panel again and the values
   * arrive as ordinary `state` pushes. One request at a time (the button is busy meanwhile); the
   * server's answer becomes a toast, and a failed request says so too (never a silent tap).
   */
  async resyncDevices(button = null) {
    const url = this.model.urls?.resync;
    if (!url || this.resyncing) return;
    this.resyncing = true;
    if (button) {
      button.disabled = true;
      button.setAttribute('aria-busy', 'true');
    }
    let message = 'Could not re-sync the devices. Try again in a moment.';
    let kind = 'error';
    try {
      const response = await this.fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        redirect: 'manual',
        headers: { 'HX-Request': 'true' },
      });
      let body = null;
      try {
        body = await response.json();
      } catch {
        body = null;
      }
      if (typeof body?.message === 'string' && body.message) message = body.message;
      if (response.ok && body?.ok) kind = 'info';
      else if (response.ok || response.status === 429 || response.status === 403) kind = 'warning';
    } catch {
      message = 'Not connected to the control server. Try again in a moment.';
      kind = 'warning';
    } finally {
      this.resyncing = false;
      if (button) {
        button.disabled = false;
        button.removeAttribute('aria-busy');
      }
    }
    this.toast(message, kind);
  }

  /** Leave the advanced page by itself (idle return, countdown at zero): lock first, then go. */
  exitAdvanced() {
    if (this.exiting) return;
    this.exiting = true;
    const go = () => this.location.replace(this.model.urls.main);
    const url = this.model.urls.lock;
    if (!url) {
      go();
      return;
    }
    let request;
    try {
      request = this.fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        keepalive: true,
        redirect: 'manual',
        headers: { 'HX-Request': 'true' },
      });
    } catch {
      request = Promise.resolve();
    }
    let timer = null;
    const timeout = new Promise((resolve) => {
      timer = setTimeout(resolve, EXIT_WAIT_MS); // a hung server never keeps the page here
    });
    const leave = () => {
      clearTimeout(timer);
      go();
    };
    Promise.race([Promise.resolve(request).catch(() => {}), timeout]).then(leave, leave);
  }

  setLevel(control, value) {
    const entry = this.model.controls[control];
    if (!entry || entry.kind !== 'level') return;
    this.send(
      { control, op: 'set', value },
      {
        revert: () => this.renderControl(control),
      },
    );
  }

  setMute(control) {
    const before = this.#get(control);
    if (!before.available || this.model.controls[control]?.broken) return;
    const target = before.value !== true;
    const restore = () => this.#restore(control, before);
    const sent = this.send({ control, op: 'set', value: target }, { revert: restore, onOk: (ack) => ack.noop && restore() });
    if (sent) this.#optimistic(control, { ...before, value: target, status: 'pending' });
  }

  // ---------------------------------------------------------------- rendering
  renderAll() {
    for (const id of Object.keys(this.model.controls)) this.renderControl(id);
  }

  renderControl(id) {
    const entry = this.model.controls[id];
    if (!entry) return;
    const s = this.#get(id);
    const broken = Boolean(entry.broken);
    const up = s.available !== false && !broken;
    if (entry.kind === 'scene_group') {
      for (const group of this.groups.get(id) ?? []) group.render(s, { broken });
      const busy = this.resending.has(id);
      const keys = (entry.options ?? []).map((o) => o.key);
      for (const btn of this.doc.querySelectorAll(`[data-resend="${attrValue(id)}"]`)) {
        btn.disabled = resendDisabled(keys, s, { broken, reapply: Boolean(entry.reapply), busy });
        btn.classList.toggle('is-pending', busy);
      }
      return;
    }
    if (entry.kind === 'level') {
      const known = typeof s.value === 'number';
      const unset = !known && entry.feedback === false; // command-only: operable from 0
      const value = known ? s.value : unset ? 0 : null;
      for (const slider of this.#sliders(id)) {
        const detail = { fromServer: true, disabled: !up };
        if (isShown(slider)) detail.value = value; // a hidden twin never writes the shared readout
        slider.dispatchEvent(new CustomEvent('slider:update', { detail }));
      }
      for (const out of this.#readouts(id)) {
        out.classList.toggle('is-unset', unset);
        if (unset) writeReadout(out, UNSET_TEXT);
      }
      for (const card of this.doc.querySelectorAll(`[data-level-card][data-control="${attrValue(id)}"]`)) {
        card.classList.toggle('is-unavailable', !up);
      }
    }
    if (entry.kind === 'mute') this.#renderMute(id, s, up);
    for (const marker of this.doc.querySelectorAll(`[data-assumed="${attrValue(id)}"]`)) {
      const error = s.status === 'error';
      marker.hidden = !(error || s.status === 'assumed');
      marker.textContent = error ? 'Not confirmed' : 'Assumed';
      marker.classList.toggle('is-error', error);
    }
  }

  renderHealth() {
    const presentation = this.model.presentation ?? {};
    const down = this.connDown; // the control server is unreachable: device health is unknown
    const show = (el, status) => {
      const shown = presentation[status] ?? presentation.unknown ?? { icon: 'circle-dashed', word: status };
      el.dataset.status = status;
      swapIcon(el, shown.icon);
      const word = el.querySelector('.chip-state');
      if (word) word.textContent = shown.word;
    };
    for (const chip of this.doc.querySelectorAll('.kiosk-status .chip[data-devices]')) {
      const devices = (chip.dataset.devices || '').split(' ').filter(Boolean);
      const capped = new Set((chip.dataset.capped || '').split(' ').filter(Boolean)); // feedback-only
      const statuses = devices.map((d) => {
        const status = this.health[d] ?? 'unknown';
        return capped.has(d) ? capHealth(status, this.healthRank) : status;
      });
      show(chip, down ? 'unknown' : worstHealth(statuses, this.healthRank));
    }
    for (const chip of this.doc.querySelectorAll('[data-device-chip]')) {
      show(chip, down ? 'unknown' : (this.health[chip.dataset.deviceChip] ?? 'unknown'));
    }
    const box = this.doc.querySelector('[data-device-warnings]');
    if (box) this.#renderWarnings(box, presentation);
  }

  setCountdown(seconds) {
    const chip = this.doc.querySelector('[data-elevation-countdown]');
    if (!chip) return;
    const deadline = Date.now() + seconds * 1000;
    if (this.countdown) clearInterval(this.countdown);
    const tick = () => {
      const left = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
      const value = chip.querySelector('.chip-value');
      if (value) value.textContent = mmss(left);
      chip.classList.toggle('is-low', left < 30);
      chip.setAttribute('aria-label', `Returns to the main page in ${spokenDuration(left)}`);
      if (left <= 0) {
        clearInterval(this.countdown);
        this.countdown = null;
        this.exitAdvanced();
      }
    };
    tick();
    this.countdown = setInterval(tick, 1000);
  }

  // ---------------------------------------------------------------- internals
  #get(id) {
    return this.state.get(id) ?? { value: null, status: 'unknown', available: true, seq: -1, error: null };
  }

  #label(id) {
    const placed = (this.model.placements ?? []).find((p) => p.control === id);
    return placed?.label ?? this.model.controls[id]?.label ?? id;
  }

  #optimistic(id, next) {
    this.state.set(id, next); // seq unchanged: the server's own (newer) state replaces it
    this.renderControl(id);
  }

  #restore(id, before) {
    const now = this.#get(id);
    if ((now.seq ?? -1) !== (before.seq ?? -1)) return; // the server spoke meanwhile: keep that
    this.state.set(id, before);
    this.renderControl(id);
  }

  #dropPending() {
    const entries = [...this.pending.values()];
    this.pending.clear();
    for (const entry of entries) entry.revert?.();
  }

  #sliders(id) {
    return this.doc.querySelectorAll(`[data-slider][data-control="${attrValue(id)}"]`);
  }

  #readouts(id) {
    const found = new Set();
    for (const slider of this.#sliders(id)) {
      const out = slider.dataset.readout ? this.doc.getElementById(slider.dataset.readout) : null;
      if (out) found.add(out);
    }
    return found;
  }

  #renderMute(id, s, up) {
    const muted = s.value === true;
    for (const btn of this.doc.querySelectorAll(`button[data-mute][data-control="${attrValue(id)}"]`)) {
      btn.setAttribute('aria-pressed', String(muted));
      btn.classList.toggle('is-muted', muted);
      btn.classList.toggle('is-pending', s.status === 'pending');
      btn.disabled = !up;
      const label = btn.querySelector('.mute-label');
      if (label) label.textContent = muted ? 'MUTED' : 'Mute';
      swapIcon(btn, muted ? 'volume-x' : 'volume-2');
    }
    for (const card of this.doc.querySelectorAll(`[data-level-card][data-mute="${attrValue(id)}"]`)) {
      card.classList.toggle('is-muted', muted);
      const level = card.dataset.control;
      if (level === id) continue;
      for (const slider of this.#sliders(level)) {
        if (isShown(slider)) slider.dispatchEvent(new CustomEvent('slider:update', { detail: { muted } }));
      }
    }
  }

  #renderWarnings(box, presentation) {
    const sprite = this.model.sprite || '/static/icons/sprite.svg';
    const items = [];
    for (const [device, info] of Object.entries(this.model.devices ?? {})) {
      const status = this.health[device] ?? 'unknown';
      const text = deviceWarning(info.name, status, commandsGoOut(info.command_peers, this.health));
      if (!text) continue;
      const item = this.doc.createElement('span');
      item.className = 'adv-warning';
      item.dataset.status = status;
      item.dataset.device = device;
      const svg = this.doc.createElementNS('http://www.w3.org/2000/svg', 'svg');
      svg.setAttribute('class', 'icon');
      svg.setAttribute('viewBox', '0 0 24 24');
      svg.setAttribute('aria-hidden', 'true');
      const use = this.doc.createElementNS('http://www.w3.org/2000/svg', 'use');
      use.setAttribute('href', `${sprite}#${(presentation[status] ?? {}).icon ?? 'alert-triangle'}`);
      svg.append(use);
      const span = this.doc.createElement('span');
      span.textContent = text;
      item.append(svg, span);
      items.push(item);
    }
    box.replaceChildren(...items);
  }

  #bindTiles() {
    for (const section of this.doc.querySelectorAll('[data-scene-group]')) {
      const control = section.dataset.sceneGroup;
      const entry = this.model.controls[control];
      if (!entry) continue;
      const group = new this.mods.TileGroup(section, {
        onSelect: (key) => this.select(control, key),
        offlineText: entry.offline,
        broken: Boolean(entry.broken),
        reapply: Boolean(entry.reapply),
      });
      if (!this.groups.has(control)) this.groups.set(control, []);
      this.groups.get(control).push(group);
    }
  }

  #bindInputs() {
    this.doc.addEventListener('slider:input', (e) => {
      const { control, value } = e.detail ?? {};
      if (!control || typeof value !== 'number') return;
      for (const out of this.#readouts(control)) out.classList.remove('is-unset'); // the slider writes it now
      this.setLevel(control, value);
    });
    this.doc.addEventListener('click', (e) => {
      const target = typeof e.target?.closest === 'function' ? e.target : null;
      if (!target) return;
      const mute = target.closest('button[data-mute][data-control]');
      if (mute && !mute.disabled) {
        if (this.guardTap(mute)) this.setMute(mute.dataset.control); // a double tap is one tap
        return;
      }
      const resend = target.closest('[data-resend]');
      if (resend && !resend.disabled) {
        if (this.guardTap(resend)) this.resend(resend.dataset.resend);
        return;
      }
      const resync = target.closest('[data-action="resync"]');
      if (resync) {
        if (!resync.disabled && this.guardTap(resync)) this.resyncDevices(resync);
        return;
      }
      if (target.closest('[data-action="reload"]')) this.location.reload();
    });
    // taps never fail silently: an unavailable fader or mute says why
    this.doc.addEventListener('pointerdown', (e) => {
      const card = typeof e.target?.closest === 'function' ? e.target.closest('[data-level-card].is-unavailable') : null;
      if (!card || !this.guardTap(card)) return;
      const entry = this.model.controls[card.dataset.control];
      if (!entry) return;
      const why = entry.broken ? 'Needs setup — ask an administrator' : `${entry.offline} — try again when it reconnects`;
      this.toast(why, 'warning');
    });
  }

  #bindResize() {
    const view = this.doc.defaultView;
    if (!view?.addEventListener) return;
    view.addEventListener('resize', () => {
      if (this.resizeTimer) clearTimeout(this.resizeTimer);
      this.resizeTimer = setTimeout(() => {
        this.resizeTimer = null;
        this.renderAll(); // portrait/landscape may have swapped which fader twin is on screen
      }, RESIZE_SETTLE_MS);
    });
  }

  #bindTabs() {
    const list = this.doc.querySelector('[data-tabs]');
    if (!list) return;
    const tabs = [...list.querySelectorAll('[role="tab"]')];
    const key = `as_tab:${this.model.slug}`;
    const select = (tab, focus = false) => {
      for (const t of tabs) {
        const on = t === tab;
        t.setAttribute('aria-selected', String(on));
        t.tabIndex = on ? 0 : -1;
        const panel = this.doc.getElementById(t.getAttribute('aria-controls'));
        if (panel) panel.hidden = !on;
      }
      this.renderAll(); // faders of the newly shown tab get the current values
      if (focus) tab.focus();
      try {
        sessionStorage.setItem(key, tab.dataset.tab);
      } catch {
        /* storage unavailable */
      }
    };
    tabs.forEach((tab, i) => {
      tab.addEventListener('click', () => select(tab));
      tab.addEventListener('keydown', (e) => {
        let next = null;
        if (e.key === 'ArrowRight') next = tabs[(i + 1) % tabs.length];
        else if (e.key === 'ArrowLeft') next = tabs[(i - 1 + tabs.length) % tabs.length];
        else if (e.key === 'Home') next = tabs[0];
        else if (e.key === 'End') next = tabs[tabs.length - 1];
        if (next) {
          e.preventDefault();
          select(next, true);
        }
      });
    });
    try {
      const saved = sessionStorage.getItem(key);
      const tab = tabs.find((t) => t.dataset.tab === saved);
      if (tab) select(tab);
    } catch {
      /* storage unavailable */
    }
  }

  #startClock() {
    this.#tickClock();
    setInterval(() => this.#tickClock(), 1000);
  }

  #tickClock() {
    const now = new Date(Date.now() + this.clockOffset);
    const text = now.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    for (const el of this.doc.querySelectorAll('[data-clock]')) {
      if (el.textContent !== text) el.textContent = text;
      if (el.tagName === 'TIME') el.setAttribute('datetime', now.toISOString());
    }
    const stale = Date.now() - PENDING_TTL_MS;
    for (const [id, entry] of this.pending) if (entry.at < stale) this.pending.delete(id);
  }
}

// ------------------------------------------------------------------ bootstrap (browsers only)
async function boot() {
  const node = document.getElementById('panel-model');
  if (!node) return;
  let model;
  try {
    model = JSON.parse(node.textContent);
  } catch (error) {
    console.error('panel model is not valid JSON', error);
    return;
  }
  const urls = model.modules ?? {};
  let live, tiles, idle, guard;
  try {
    [live, tiles, idle, guard] = await Promise.all([import(urls.live), import(urls.tiles), import(urls.idle), import(urls.guard)]);
    await import(urls.keypad); // self-initialising
  } catch (error) {
    // e.g. the server restarted between the page and its modules: without the socket nothing (not
    // even a `reload` push) could ever recover this page, so try again shortly
    console.error('panel modules failed to load; reloading soon', error);
    setTimeout(() => location.reload(), 2000 + Math.random() * 8000);
    return;
  }
  const app = new PanelApp(model, {
    LiveSocket: live.LiveSocket,
    TileGroup: tiles.TileGroup,
    IdleController: idle.IdleController,
    guardTap: guard.guardTap,
  });
  globalThis[Symbol.for('automation_server.panel')] = app;
  app.start();
}

const AUTO = Symbol.for('automation_server.panel.auto');
if (typeof document !== 'undefined' && !globalThis[AUTO]) {
  globalThis[AUTO] = true;
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => boot(), { once: true });
  else boot();
}
