/**
 * Scene tiles (architecture §11.2; markup: web/components/controls.py SceneTiles / Tile).
 *
 * A TileGroup binds the tiles of one scene_group control and shows its state:
 *   idle · pressed (CSS :active, scale .97) · pending ("Sending…", pulsing outline) · active
 *   (accent fill, check badge, "Active") · assumed (accent fill, hollow badge) · error ("Not
 *   confirmed") · unavailable (dimmed, "Lights offline" / "Needs setup").
 *
 * Input rules:
 * - one tap selects (`onSelect(key)`), at most once per 600 ms per tile (a double tap or a bouncing
 *   finger never sends twice);
 * - tapping the tile that is already active (or pending, or assumed) sends nothing: it gives a
 *   gentle nudge instead (the server would answer `noop` anyway, and a QLC+ toggle must never be hit
 *   twice) — unless the group may re-apply its looks (`reapply`, from the panel model or the group's
 *   `data-reapply="true"`; every command driver re-applies harmlessly): then the repeat tap selects
 *   again, which restarts the look and stops every other one;
 * - `confirm = "hold"` tiles (data-hold="800") must be held: a ring fills over 800 ms (driven by
 *   requestAnimationFrame through the `--hold` custom property, so it also works under reduced
 *   motion); letting go early shows "Hold a moment longer". Enter/Space work the same way.
 * - unavailable tiles (aria-disabled) ignore input.
 *
 * A placement may show only some of the control's looks. When the live look is not one of the tiles
 * (it was chosen elsewhere, e.g. on the advanced page), no tile is active and the group's
 * `[data-other-look]` note ("Another look is active") is shown; tapping any tile selects as usual. The
 * server never sends a hidden look's key: the state then says `value: null, other: true`. A tile
 * whose look runs next to another one (`status: 'error', mixed: true`) shows active, "Active, another
 * look still on".
 * The `[data-look-note]` line shows the state's message (lookNote: "Previous look still running: …",
 * "Look applied, but these could not be stopped: …", "Not confirmed by …").
 *
 * Pure helpers (tileView) are exported for tests; the DOM side only uses classList, dataset,
 * attributes, textContent and style.setProperty (CSP: no inline styles).
 */

export const TAP_GUARD_MS = 600;
export const HOLD_MS = 800;
export const NUDGE_MS = 340;
export const HINT_MS = 1400;
const LIVE_STATUSES = new Set(['pending', 'confirmed', 'assumed']);
const STATE_CLASSES = ['is-active', 'is-assumed', 'is-pending', 'is-error', 'is-mixed', 'is-unavailable'];
export const MIXED_TILE_TEXT = 'Active, another look still on';

/** The look runs: pending, confirmed or assumed, or a mixed error (it runs next to another look). */
function lookRuns(state) {
  return LIVE_STATUSES.has(state?.status) || (state?.status === 'error' && state?.mixed === true);
}

/**
 * How one tile looks for a control state (mirrors controls.tile_state in Python).
 * state: {value, status, available, mixed}; opts: {broken, offlineText, hold}
 */
export function tileView(key, state, { broken = false, offlineText = 'Offline', hold = false } = {}) {
  const value = state?.value ?? null;
  const status = state?.status ?? 'unknown';
  const available = state?.available !== false;
  if (broken) return { classes: ['is-unavailable'], text: 'Needs setup', pressed: false, disabled: true };
  if (!available) return { classes: ['is-unavailable'], text: offlineText, pressed: false, disabled: true };
  if (value === key) {
    switch (status) {
      case 'pending':
        return { classes: ['is-pending'], text: 'Sending…', pressed: true, disabled: false };
      case 'error':
        if (state?.mixed === true) {
          // it runs, next to another look
          return { classes: ['is-active', 'is-mixed'], text: MIXED_TILE_TEXT, pressed: true, disabled: false };
        }
        return { classes: ['is-error'], text: 'Not confirmed', pressed: false, disabled: false };
      case 'assumed':
        return { classes: ['is-active', 'is-assumed'], text: 'Active', pressed: true, disabled: false };
      default:
        return { classes: ['is-active'], text: 'Active', pressed: true, disabled: false };
    }
  }
  return { classes: [], text: hold ? 'Press and hold' : '', pressed: false, disabled: false };
}

/**
 * True when the live look (pending, confirmed or assumed, or a mixed error) is none of `keys`, the
 * looks this group shows: the server's `other` sentinel (a look this placement hides; its key is never
 * sent), or a value that is no tile. False without tiles (mirrors controls.other_look_active in Python).
 */
export function otherLookActive(keys, state, { broken = false } = {}) {
  if (broken || state?.available === false || keys.length === 0 || !lookRuns(state)) return false;
  if (state?.other === true) return true;
  return typeof state?.value === 'string' && !keys.includes(state.value);
}

/**
 * The scene group's message line for a state ('' when hidden; mirrors controls.look_note in Python):
 * the error of an error state, or the warning of a command that was sent but not completely.
 */
export function lookNote(state, { broken = false } = {}) {
  if (broken || state?.available === false || typeof state?.error !== 'string') return '';
  return state.error;
}

/**
 * True when tapping `key` must not send anything: it is already active, pending or assumed, or runs
 * next to another look (a mixed error). Never for the `other` sentinel (a hidden look is live).
 */
export function isRepeatTap(key, state) {
  if (state?.other === true || state?.available === false) return false;
  return state?.value === key && lookRuns(state);
}

/** Per-element tap guard: allow at most one activation per `ms`. */
export class TapGuard {
  constructor(ms = TAP_GUARD_MS, now = () => Date.now()) {
    this.ms = ms;
    this.now = now;
    this.last = new WeakMap();
  }

  allow(el) {
    const t = this.now();
    const prev = this.last.get(el);
    if (prev !== undefined && t - prev < this.ms) return false;
    this.last.set(el, t);
    return true;
  }
}

function defaultTimers() {
  const perf = globalThis.performance;
  return {
    now: perf && typeof perf.now === 'function' ? () => perf.now() : () => Date.now(),
    setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (id) => globalThis.clearTimeout(id),
    raf: (fn) => (globalThis.requestAnimationFrame ? globalThis.requestAnimationFrame(fn) : globalThis.setTimeout(() => fn(), 16)),
    caf: (id) => (globalThis.cancelAnimationFrame ? globalThis.cancelAnimationFrame(id) : globalThis.clearTimeout(id)),
  };
}

export class TileGroup {
  /**
   * root: the element holding the tiles (`.tiles` or the scene section);
   * options: {onSelect(key) -> bool, timers, offlineText, broken, reapply}
   */
  constructor(root, { onSelect, timers, offlineText = 'Offline', broken = false, reapply } = {}) {
    this.root = root;
    this.onSelect = onSelect ?? (() => false);
    this.timers = timers ?? defaultTimers();
    this.offlineText = offlineText;
    this.broken = broken;
    this.reapply = reapply === undefined ? root.dataset?.reapply === 'true' : Boolean(reapply);
    this.state = { value: null, status: 'unknown', available: true, error: null };
    this.guard = new TapGuard(TAP_GUARD_MS, () => this.timers.now());
    this.tiles = [...root.querySelectorAll('[data-tile]')].map((el) => this.#bind(el));
    this.note = root.querySelector('[data-other-look]');
    this.message = root.querySelector('[data-look-note]');
    this.messageText = root.querySelector('[data-look-note-text]');
  }

  /** Show a control state ({value, status, available}). */
  render(state, { broken } = {}) {
    if (state) this.state = { ...this.state, ...state };
    if (broken !== undefined) this.broken = broken;
    for (const tile of this.tiles) this.#paint(tile);
    if (this.note) {
      const keys = this.tiles.map((t) => t.key);
      this.note.hidden = !otherLookActive(keys, this.state, { broken: this.broken });
    }
    if (this.message) {
      const text = lookNote(this.state, { broken: this.broken });
      if (this.messageText) this.messageText.textContent = text;
      this.message.hidden = !text;
    }
  }

  /** The tile element for an option key (or null). */
  tile(key) {
    return this.tiles.find((t) => t.key === key)?.el ?? null;
  }

  /** Play the "already active" nudge on a tile. */
  nudge(key) {
    const tile = this.tiles.find((t) => t.key === key);
    if (!tile) return;
    tile.el.classList.remove('nudge');
    void tile.el.offsetWidth; // restart the animation
    tile.el.classList.add('nudge');
    if (tile.nudgeTimer) this.timers.clearTimeout(tile.nudgeTimer);
    tile.nudgeTimer = this.timers.setTimeout(() => {
      tile.nudgeTimer = null;
      tile.el.classList.remove('nudge');
    }, NUDGE_MS);
  }

  /** Unbind every listener. */
  destroy() {
    for (const tile of this.tiles) {
      for (const [type, fn] of Object.entries(tile.handlers)) tile.el.removeEventListener(type, fn);
      this.#stopHold(tile, false, true);
    }
  }

  // ---------------------------------------------------------------- internals
  #bind(el) {
    const tile = {
      el,
      key: el.dataset.option,
      hold: Number(el.dataset.hold) > 0 ? Number(el.dataset.hold) : 0,
      stateEl: el.querySelector('[data-tile-state]'),
      holding: false,
      holdStart: 0,
      frame: null,
      hintUntil: 0,
      hintTimer: null,
      nudgeTimer: null,
      handlers: {},
    };
    if (tile.hold) {
      tile.handlers = {
        pointerdown: (e) => {
          if (e.pointerType === 'mouse' && e.button !== 0) return;
          try {
            el.setPointerCapture?.(e.pointerId);
          } catch {
            /* pointer already gone */
          }
          this.#beginHold(tile);
        },
        pointerup: () => this.#stopHold(tile, false),
        pointercancel: () => this.#stopHold(tile, false),
        lostpointercapture: () => this.#stopHold(tile, false),
        keydown: (e) => {
          if ((e.key === 'Enter' || e.key === ' ') && !e.repeat) {
            e.preventDefault?.();
            this.#beginHold(tile);
          }
        },
        keyup: (e) => {
          if (e.key === 'Enter' || e.key === ' ') this.#stopHold(tile, false);
        },
        click: (e) => e.preventDefault?.(), // holds select, clicks never do
      };
    } else {
      tile.handlers = { click: () => this.#tap(tile) };
    }
    for (const [type, fn] of Object.entries(tile.handlers)) el.addEventListener(type, fn);
    return tile;
  }

  #disabled(tile) {
    return tile.el.getAttribute('aria-disabled') === 'true';
  }

  /** A repeat tap only nudges, unless this group may re-apply its looks. */
  #nudgeOnly(tile) {
    return !this.reapply && isRepeatTap(tile.key, this.state);
  }

  #tap(tile) {
    if (this.#disabled(tile)) return;
    if (!this.guard.allow(tile.el)) return;
    if (this.#nudgeOnly(tile)) {
      this.nudge(tile.key);
      return;
    }
    this.onSelect(tile.key);
  }

  #beginHold(tile) {
    if (tile.holding || this.#disabled(tile)) return;
    if (this.#nudgeOnly(tile)) {
      if (this.guard.allow(tile.el)) this.nudge(tile.key);
      return;
    }
    tile.holding = true;
    tile.holdStart = this.timers.now();
    tile.el.classList.add('is-holding');
    this.#hint(tile, 'Keep holding…', 0);
    const step = () => {
      if (!tile.holding) return;
      const p = Math.min(1, (this.timers.now() - tile.holdStart) / tile.hold);
      tile.el.style.setProperty('--hold', String(p));
      if (p >= 1) this.#stopHold(tile, true);
      else tile.frame = this.timers.raf(step);
    };
    tile.frame = this.timers.raf(step);
  }

  #stopHold(tile, done, silent = false) {
    if (!tile.holding) return;
    tile.holding = false;
    if (tile.frame !== null) this.timers.caf(tile.frame);
    tile.frame = null;
    tile.el.classList.remove('is-holding');
    tile.el.style.setProperty('--hold', '0');
    if (silent) return;
    if (done) {
      tile.hintUntil = 0;
      if (this.guard.allow(tile.el)) this.onSelect(tile.key);
      this.#paint(tile);
    } else {
      this.#hint(tile, 'Hold a moment longer', HINT_MS);
    }
  }

  #hint(tile, text, ms) {
    if (tile.hintTimer) this.timers.clearTimeout(tile.hintTimer);
    tile.hintTimer = null;
    tile.hintUntil = ms > 0 ? this.timers.now() + ms : Infinity;
    if (tile.stateEl) tile.stateEl.textContent = text;
    if (ms > 0) {
      tile.hintTimer = this.timers.setTimeout(() => {
        tile.hintTimer = null;
        tile.hintUntil = 0;
        this.#paint(tile);
      }, ms);
    }
  }

  #paint(tile) {
    const view = tileView(tile.key, this.state, { broken: this.broken, offlineText: this.offlineText, hold: Boolean(tile.hold) });
    const el = tile.el;
    for (const cls of STATE_CLASSES) el.classList.toggle(cls, view.classes.includes(cls));
    el.setAttribute('aria-pressed', String(view.pressed));
    if (view.disabled) el.setAttribute('aria-disabled', 'true');
    else el.removeAttribute('aria-disabled');
    if (view.disabled && tile.holding) this.#stopHold(tile, false, true);
    const hinting = tile.holding || this.timers.now() < tile.hintUntil;
    if (tile.stateEl && !hinting) tile.stateEl.textContent = view.text;
  }
}
