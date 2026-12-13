/**
 * The shared custom slider (implementation-plan §2, critic C5 and R1; architecture §7.4).
 *
 * Markup comes from web/components/slider.py (`Slider(...)`): an element with `data-slider`,
 * `role="slider"` and these data attributes, which this module reads:
 *
 *   data-value        0..1, "" when unknown          data-display      "x32_db" | "percent"
 *   data-cap          0..1 cap, absent = none          data-orientation  "vertical" | "horizontal"
 *   data-step         keyboard arrow step (0.01)       data-page-step    PageUp/PageDown step (10 x step)
 *   data-grid         snap grid (1023 for x32_db)      data-control      control id, echoed in events
 *   data-readout      id of an <output class="readout"> to keep in sync
 *
 * Behaviour:
 * - Relative drag with pointer capture: the value moves by the finger's travel from wherever it
 *   lands; a few pixels of dead zone mean a tap never changes the value.
 * - Keyboard: arrows, PageUp/PageDown, Home (0), End (the ceiling).
 * - Unknown value (data-value=""): the slider ignores pointer and key input until the first server
 *   value arrives, so nobody can send a blind level (a drag from an assumed 0 would silence a room).
 * - Caps ("never raise above the cap", R1): the ceiling is max(cap, current), mirroring
 *   core/mapping.py apply_cap. A level someone else set above the cap can be lowered, never raised.
 *   On a snap grid the cap is rounded down to a grid step (a cap within 0.06 of a step above it,
 *   i.e. one rounded to 4 decimals, counts as that step).
 * - Events (bubbling CustomEvents, detail {value, control, display, text}):
 *     slider:input   throttled to one per 50 ms while the value changes, always with a trailing
 *                    send: live consumers send their `set` command on this event only;
 *     slider:change  once when a gesture that changed the value ends (pointer release, key up);
 *                    its value equals the last slider:input.
 * - Server updates: `setValue(v, {fromServer: true})` (or a `slider:update` event) is ignored
 *   while the slider is being touched and for 400 ms after a gesture that changed the value; the
 *   newest ignored value is applied when that window ends (at once after a tap, a no-op key or a
 *   drag pinned at the cap), so the slider always settles on the server's state.
 * - Readouts, aria-valuetext, the event `text` and formatLevel() all use the real minus sign U+2212
 *   ("−6.0 dB"), exactly like core/mapping.py (displayText() still upgrades an ASCII "-").
 * - CSP-safe: positions are written with element.style.setProperty('--pos', ...) only.
 *
 * Other modules never need to import this file: they listen for slider:input/slider:change and
 * dispatch `slider:update` ({value, fromServer, cap, muted, disabled}) on the slider element. The
 * instance registry is global (Symbol.for), so a second copy of this module can never bind an
 * element twice.
 */

// ------------------------------------------------------------------ display law (core/mapping.py)
export const MINUS = '\u2212'; // U+2212 MINUS SIGN (mapping.MINUS): readouts never use ASCII "-"
export const MINUS_INFINITY_DISPLAY = `${MINUS}\u221e dB`; // "−∞ dB"
export const X32_FADER_STEPS = 1024;

/** Clamp to 0..1; NaN becomes 0 (mapping.clamp01). */
export function clamp01(value) {
  if (Number.isNaN(value)) return 0;
  return Math.min(1, Math.max(0, value));
}

/** Step index k (0..steps-1) nearest to value (mapping.x32_step). */
export function x32Step(value, steps = X32_FADER_STEPS) {
  return Math.floor(clamp01(value) * (steps - 1) + 0.5);
}

/** Snap to the console grid k/(steps-1), round-to-nearest (mapping.x32_quantize). */
export function x32Quantize(value, steps = X32_FADER_STEPS) {
  return x32Step(value, steps) / (steps - 1);
}

/** Fader float (0..1) to dB in [-Infinity, +10] (mapping.x32_float_to_db). */
export function x32FloatToDb(value) {
  const f = clamp01(value);
  if (f <= 0) return -Infinity;
  if (f >= 0.5) return f * 40 - 30;
  if (f >= 0.25) return f * 80 - 50;
  if (f >= 0.0625) return f * 160 - 70;
  return f * 480 - 90;
}

/** "−6.0 dB", "0.0 dB", "+10.0 dB", "−∞ dB" with a real minus sign (mapping.format_db). */
export function formatDb(db) {
  if (Number.isNaN(db)) throw new RangeError('dB value is NaN');
  if (db === -Infinity) return MINUS_INFINITY_DISPLAY;
  const tenths = Math.floor(Math.abs(db) * 10 + 0.5);
  if (tenths === 0) return '0.0 dB';
  const sign = db < 0 ? MINUS : '+';
  return `${sign}${Math.floor(tenths / 10)}.${tenths % 10} dB`;
}

/** 0.62 -> "62%" (mapping.format_percent). */
export function formatPercent(level) {
  return `${Math.floor(clamp01(level) * 100 + 0.5)}%`;
}

/** Readout for a normalized level under a display law (mapping.format_level). */
export function formatLevel(level, law) {
  return law === 'x32_db' ? formatDb(x32FloatToDb(level)) : formatPercent(level);
}

/** Typographic form of a readout: a leading ASCII "-" becomes U+2212 ("-6.0 dB" -> "−6.0 dB").
 * formatLevel() already uses U+2212, so this is a no-op for its output (kept for other callers). */
export function displayText(text) {
  return text.startsWith('-') ? `${MINUS}${text.slice(1)}` : text;
}

/** Split a readout into number and unit: "−6.0 dB" -> {value: "−6.0", unit: "dB"}. */
export function splitReadout(text) {
  if (text.endsWith('%')) return { value: text.slice(0, -1), unit: '%' };
  const i = text.lastIndexOf(' ');
  return i < 0 ? { value: text, unit: '' } : { value: text.slice(0, i), unit: text.slice(i + 1) };
}

/** "Never raise above the cap": min(value, max(cap, current)) (mapping.apply_cap). */
export function applyCap(value, cap, current) {
  const ceiling = current === null || current === undefined ? cap : Math.max(cap, clamp01(current));
  return Math.min(clamp01(value), ceiling);
}

// ------------------------------------------------------------------ timing
/** The real clock and timers; tests pass a fake with the same shape. */
export function defaultTimers() {
  const perf = globalThis.performance;
  return {
    now: perf && typeof perf.now === 'function' ? () => perf.now() : () => Date.now(),
    setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (id) => globalThis.clearTimeout(id),
  };
}

/**
 * Leading + trailing throttle: at most one call per interval, and the last pushed value is always
 * delivered (by a timer, or by flush()).
 */
export class Throttle {
  constructor(fn, intervalMs = 50, timers = defaultTimers()) {
    this.fn = fn;
    this.interval = intervalMs;
    this.timers = timers;
    this.last = -Infinity;
    this.timer = null;
    this.hasPending = false;
    this.pending = undefined;
  }

  push(value) {
    const now = this.timers.now();
    const wait = this.interval - (now - this.last);
    if (wait <= 0 && this.timer === null) {
      this.hasPending = false;
      this.#fire(value, now);
      return;
    }
    this.pending = value;
    this.hasPending = true;
    if (this.timer === null) {
      this.timer = this.timers.setTimeout(() => {
        this.timer = null;
        this.flush();
      }, Math.max(0, wait));
    }
  }

  /** Deliver a pending value now (if any). */
  flush() {
    if (this.timer !== null) {
      this.timers.clearTimeout(this.timer);
      this.timer = null;
    }
    if (this.hasPending) {
      const value = this.pending;
      this.hasPending = false;
      this.pending = undefined;
      this.#fire(value, this.timers.now());
    }
  }

  /** Drop a pending value. */
  cancel() {
    if (this.timer !== null) this.timers.clearTimeout(this.timer);
    this.timer = null;
    this.hasPending = false;
    this.pending = undefined;
  }

  #fire(value, now) {
    this.last = now;
    this.fn(value);
  }
}

// ------------------------------------------------------------------ the slider
const REGISTRY = (globalThis[Symbol.for('automation_server.slider.registry')] ??= new WeakMap());
const DEFAULTS = Object.freeze({ throttleMs: 50, settleMs: 400, deadZonePx: 4, capFlashMs: 600 });
const KEYS = new Set(['ArrowUp', 'ArrowRight', 'ArrowDown', 'ArrowLeft', 'PageUp', 'PageDown', 'Home', 'End']);
const EPS = 1e-9;
const GRID_TOLERANCE = 0.06; // in grid steps: absorbs caps rounded to 4 decimals (<= 0.051 steps)

function positive(text, fallback) {
  const n = Number(text);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

function parseCap(text) {
  if (text === undefined || text === null || text === '') return null;
  const n = Number(text);
  return Number.isFinite(n) && n < 1 ? clamp01(n) : null;
}

function round4(v) {
  return String(Math.round(v * 10000) / 10000);
}

/** Exact decimal (shortest round-trip) for data-value/aria-valuenow/data-cap. */
function exact(v) {
  return String(v + 0); // + 0 turns -0 into 0
}

export class Slider {
  /** The instance bound to `el`, or null. */
  static from(el) {
    return REGISTRY.get(el) ?? null;
  }

  /** Bind `el` (idempotent). */
  static attach(el, options = {}) {
    return REGISTRY.get(el) ?? new Slider(el, options);
  }

  constructor(el, options = {}) {
    const existing = REGISTRY.get(el);
    if (existing) return existing;
    REGISTRY.set(el, this);
    this.el = el;
    this.opts = { ...DEFAULTS, ...options };
    this.timers = options.timers ?? defaultTimers();
    const d = el.dataset;
    this.display = d.display === 'x32_db' ? 'x32_db' : 'percent';
    this.vertical = (d.orientation ?? el.getAttribute('aria-orientation')) !== 'horizontal';
    this.grid = Math.floor(positive(d.grid, this.display === 'x32_db' ? X32_FADER_STEPS - 1 : 0)) || 0;
    this.step = positive(d.step, 0.01);
    this.pageStep = positive(d.pageStep, this.step * 10);
    this.cap = parseCap(d.cap);
    this.control = d.control || null;
    this.unknown = d.value === undefined || d.value === '';
    this.valueNow = this.unknown ? 0 : clamp01(Number(d.value));
    this.muted = el.classList.contains('is-muted');
    this.disabled = el.getAttribute('aria-disabled') === 'true';
    this.track = el.querySelector('.slider-track') ?? el;
    this.readout = d.readout ? (el.ownerDocument?.getElementById(d.readout) ?? null) : null;
    this.drag = null;
    this.keyActive = false;
    this.dirty = false;
    this.settleUntil = -Infinity;
    this.deferred = undefined;
    this.settleTimer = null;
    this.flashTimer = null;
    this.throttle = new Throttle((v) => this.#emit('slider:input', v), this.opts.throttleMs, this.timers);
    this.handlers = {
      pointerdown: (e) => this.#onPointerDown(e),
      pointermove: (e) => this.#onPointerMove(e),
      pointerup: (e) => this.#onPointerEnd(e),
      pointercancel: (e) => this.#onPointerEnd(e),
      lostpointercapture: (e) => this.#onPointerEnd(e),
      keydown: (e) => this.#onKeyDown(e),
      keyup: (e) => this.#onKeyUp(e),
      blur: () => this.#onBlur(),
      'slider:update': (e) => this.#onUpdate(e),
    };
    for (const [type, fn] of Object.entries(this.handlers)) el.addEventListener(type, fn);
    this.#applyMarks();
    this.#render();
  }

  /** The current value (0..1). */
  get value() {
    return this.valueNow;
  }

  /** True while a finger, the mouse or a held key is moving the slider. */
  get interacting() {
    return this.drag !== null || this.keyActive;
  }

  /**
   * Show a value. With `fromServer`, the update is deferred while the slider is being touched and
   * for `settleMs` after release (the newest deferred value is applied when that window ends).
   * `null`/`undefined` mean "unknown". Returns true when the value was applied now.
   */
  setValue(value, { fromServer = false } = {}) {
    const unknown = value === null || value === undefined;
    const v = unknown ? 0 : clamp01(Number(value));
    if (fromServer && (this.interacting || this.timers.now() < this.settleUntil)) {
      this.deferred = unknown ? null : v;
      return false;
    }
    this.deferred = undefined;
    this.unknown = unknown;
    this.valueNow = v;
    this.#render();
    return true;
  }

  /** Change the cap (0..1; null or >= 1 removes it). */
  setCap(cap) {
    this.cap = parseCap(cap === null || cap === undefined ? '' : String(cap));
    if (this.cap === null) delete this.el.dataset.cap;
    else this.el.dataset.cap = exact(this.cap);
    this.#applyMarks();
    this.#render();
  }

  /** Paired mute state: dims the track and prefixes the spoken value with "Muted". */
  setMuted(muted) {
    this.muted = Boolean(muted);
    this.el.classList.toggle('is-muted', this.muted);
    this.readout?.classList.toggle('is-muted', this.muted);
    this.#render();
  }

  /** Unavailable/broken controls: no interaction, not focusable. */
  setDisabled(disabled) {
    this.disabled = Boolean(disabled);
    if (this.disabled) {
      this.el.setAttribute('aria-disabled', 'true');
      this.el.setAttribute('tabindex', '-1');
      this.#cancelGesture();
    } else {
      this.el.removeAttribute('aria-disabled');
      this.el.setAttribute('tabindex', '0');
    }
  }

  /** Unbind (the element stays in the DOM). */
  destroy() {
    for (const [type, fn] of Object.entries(this.handlers)) this.el.removeEventListener(type, fn);
    this.throttle.cancel();
    if (this.settleTimer !== null) this.timers.clearTimeout(this.settleTimer);
    if (this.flashTimer !== null) this.timers.clearTimeout(this.flashTimer);
    REGISTRY.delete(this.el);
  }

  // ---------------------------------------------------------------- input
  #onPointerDown(e) {
    if (this.disabled || this.unknown || this.drag !== null) return; // unknown: no blind levels
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    e.preventDefault?.();
    try {
      this.el.setPointerCapture?.(e.pointerId);
    } catch {
      /* the pointer is already gone */
    }
    this.el.focus?.({ preventScroll: true });
    this.drag = { id: e.pointerId, x: e.clientX, y: e.clientY, v0: this.valueNow, moved: false, len: this.#trackLength() };
    this.dirty = false;
    this.el.classList.add('is-touching');
  }

  #onPointerMove(e) {
    const d = this.drag;
    if (d === null || e.pointerId !== d.id) return;
    const delta = this.vertical ? d.y - e.clientY : e.clientX - d.x;
    if (!d.moved) {
      if (Math.abs(delta) < this.opts.deadZonePx) return; // a tap never moves the value
      // Re-anchor here, so motion starts smoothly instead of jumping by the dead zone.
      d.moved = true;
      d.x = e.clientX;
      d.y = e.clientY;
      d.v0 = this.valueNow;
      this.el.classList.add('is-dragging');
      this.readout?.classList.add('is-live');
      return;
    }
    this.#userSet(d.v0 + delta / d.len);
  }

  #onPointerEnd(e) {
    const d = this.drag;
    if (d === null || e.pointerId !== d.id) return;
    this.drag = null;
    this.el.classList.remove('is-touching', 'is-dragging');
    this.readout?.classList.remove('is-live');
    this.#endGesture();
  }

  #onKeyDown(e) {
    if (this.disabled || this.unknown || !KEYS.has(e.key)) return;
    const v = this.valueNow;
    const ceiling = this.#ceiling(v);
    let target;
    switch (e.key) {
      case 'ArrowUp':
      case 'ArrowRight':
        target = v + this.step;
        break;
      case 'ArrowDown':
      case 'ArrowLeft':
        target = v - this.step;
        break;
      case 'PageUp':
        target = v + this.pageStep;
        break;
      case 'PageDown':
        target = v - this.pageStep;
        break;
      case 'Home':
        target = 0;
        break;
      default:
        target = ceiling; // End
    }
    e.preventDefault?.();
    if (!this.keyActive) {
      this.keyActive = true;
      this.dirty = false;
      this.readout?.classList.add('is-live');
    }
    this.#userSet(target, true);
  }

  #onKeyUp(e) {
    if (!this.keyActive || !KEYS.has(e.key)) return;
    this.keyActive = false;
    this.readout?.classList.remove('is-live');
    this.#endGesture();
  }

  #onBlur() {
    if (!this.keyActive) return;
    this.keyActive = false;
    this.readout?.classList.remove('is-live');
    this.#endGesture();
  }

  #onUpdate(e) {
    const d = e.detail ?? {};
    if ('cap' in d) this.setCap(d.cap);
    if ('muted' in d) this.setMuted(d.muted);
    if ('disabled' in d) this.setDisabled(d.disabled);
    if ('value' in d) this.setValue(d.value, { fromServer: d.fromServer !== false });
  }

  // ---------------------------------------------------------------- value changes
  /** A user-driven value: cap ceiling, grid snap, render, throttled slider:input. */
  #userSet(raw, nudge = false) {
    const current = this.valueNow;
    const ceiling = this.#ceiling(current);
    let v = this.#snap(clamp01(raw));
    if (nudge && this.grid) {
      // A key always moves at least one grid step, and never the wrong way (an off-grid value
      // plus a step smaller than the grid could otherwise snap backwards).
      const direction = Math.sign(raw - current);
      if (direction > 0 && v <= current) v = clamp01((Math.floor(current * this.grid + EPS) + 1) / this.grid);
      else if (direction < 0 && v >= current) v = clamp01((Math.ceil(current * this.grid - EPS) - 1) / this.grid);
    }
    let hit = false;
    if (v > ceiling + EPS) {
      v = ceiling;
      hit = this.cap !== null;
    }
    if (hit) this.#flashCap();
    if (v === current && !this.unknown) return false;
    this.valueNow = v;
    this.unknown = false;
    this.dirty = true;
    this.#render();
    this.throttle.push(v);
    return true;
  }

  #snap(v) {
    return this.grid ? clamp01(Math.floor(v * this.grid + 0.5) / this.grid) : v;
  }

  /** The cap as a reachable value: rounded down to the grid (tolerating 4-decimal rounding). */
  #capLevel() {
    if (this.cap === null) return 1;
    return this.grid ? clamp01(Math.floor(this.cap * this.grid + GRID_TOLERANCE) / this.grid) : this.cap;
  }

  /** The highest value a user gesture may reach: max(cap, current) (R1, mapping.apply_cap). */
  #ceiling(current) {
    return this.cap === null ? 1 : Math.max(this.#capLevel(), current);
  }

  #endGesture() {
    if (this.dirty) {
      this.dirty = false;
      this.throttle.flush(); // the slider:input stream always ends with the final value
      this.#emit('slider:change', this.valueNow);
      this.settleUntil = this.timers.now() + this.opts.settleMs;
    }
    // Whether or not this gesture changed anything (a tap, a no-op key, a drag pinned at the cap),
    // a server value that arrived meanwhile lands when the settle window ends: now, if none is open.
    if (this.settleTimer !== null) this.timers.clearTimeout(this.settleTimer);
    this.settleTimer = null;
    const wait = this.settleUntil - this.timers.now();
    if (wait > 0) this.settleTimer = this.timers.setTimeout(() => this.#settled(), wait);
    else this.#settled();
  }

  #cancelGesture() {
    this.drag = null;
    this.keyActive = false;
    this.el.classList.remove('is-touching', 'is-dragging');
    this.readout?.classList.remove('is-live');
    this.#endGesture();
  }

  #settled() {
    this.settleTimer = null;
    if (this.interacting || this.deferred === undefined) return;
    const v = this.deferred;
    this.deferred = undefined;
    this.setValue(v);
  }

  #flashCap() {
    if (this.flashTimer !== null) return;
    this.el.classList.add('hit-cap');
    this.flashTimer = this.timers.setTimeout(() => {
      this.flashTimer = null;
      this.el.classList.remove('hit-cap');
    }, this.opts.capFlashMs);
  }

  // ---------------------------------------------------------------- DOM
  #trackLength() {
    const rect = this.track.getBoundingClientRect?.() ?? { width: 0, height: 0 };
    const view = this.el.ownerDocument?.defaultView;
    const pad = view?.getComputedStyle ? parseFloat(view.getComputedStyle(this.el).getPropertyValue('--pad')) || 0 : 0;
    return Math.max(40, (this.vertical ? rect.height : rect.width) - 2 * pad);
  }

  #applyMarks() {
    this.el.style.setProperty('--cap', this.cap === null ? '1' : round4(this.cap));
    for (const mark of this.el.querySelectorAll('[data-at]')) mark.style.setProperty('--at', mark.dataset.at);
    let lock = this.el.querySelector('.slider-lock');
    if (this.cap !== null && lock === null) {
      const clip = this.el.querySelector('.slider-clip');
      if (clip) {
        lock = this.el.ownerDocument.createElement('div');
        lock.className = 'slider-lock';
        lock.setAttribute('aria-hidden', 'true');
        clip.prepend(lock);
      }
    }
    if (lock) lock.hidden = this.cap === null;
  }

  #render() {
    const v = this.valueNow;
    const el = this.el;
    el.style.setProperty('--pos', round4(v));
    el.dataset.value = this.unknown ? '' : exact(v);
    el.setAttribute('aria-valuenow', this.unknown ? '0' : exact(v));
    const text = this.unknown ? 'No value yet' : displayText(formatLevel(v, this.display));
    el.setAttribute('aria-valuetext', this.muted ? `Muted, ${text}` : text);
    el.classList.toggle('is-unknown', this.unknown);
    el.classList.toggle('is-above-cap', this.cap !== null && v > this.#capLevel() + EPS);
    if (this.readout) renderReadout(this.readout, this.unknown ? '—' : text);
  }

  #emit(type, value) {
    const detail = { value, control: this.control, display: this.display, text: formatLevel(value, this.display) };
    this.el.dispatchEvent(new CustomEvent(type, { bubbles: true, detail }));
  }
}

/** Write a readout: into .readout-value/.readout-unit children when present, else as text. */
export function renderReadout(el, text) {
  const valueEl = el.querySelector('.readout-value');
  if (!valueEl) {
    el.textContent = text;
    return;
  }
  const { value, unit } = splitReadout(text);
  valueEl.textContent = value;
  const unitEl = el.querySelector('.readout-unit');
  if (unitEl) unitEl.textContent = unit;
}

/** Bind every [data-slider] in `root` (and root itself). Returns the instances. */
export function initSliders(root = document) {
  const found = [];
  if (root.matches?.('[data-slider]')) found.push(Slider.attach(root));
  for (const el of root.querySelectorAll?.('[data-slider]') ?? []) found.push(Slider.attach(el));
  return found;
}

// ------------------------------------------------------------------ auto-init (browsers only)
const AUTO = Symbol.for('automation_server.slider.auto');
if (typeof document !== 'undefined' && !globalThis[AUTO]) {
  globalThis[AUTO] = true;
  const start = () => {
    initSliders(document);
    new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) if (node.nodeType === 1) initSliders(node);
      }
    }).observe(document.documentElement, { childList: true, subtree: true });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
}
