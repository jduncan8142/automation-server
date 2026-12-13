/**
 * Kiosk idle handling (architecture §11.2 "Hardening on kiosk pages", §11.4).
 *
 * - **Dim / sleep:** after `dimAfterS` without a touch the sleep overlay ([data-sleep]) covers the
 *   panel with a slowly drifting clock. The tap that wakes it is swallowed (pointer, click and key
 *   events never reach a control), so nobody changes the lights by waking the screen.
 * - **Return:** after `returnAfterS` without a touch `onReturn()` runs (the advanced page goes back to
 *   the main page; the main page closes its PIN sheet). A `kiosk:idle` event fires on the document.
 * - **Burn-in:** every few minutes the static chrome moves by a pixel or two (`--burn-x`/`--burn-y`
 *   on <html>, applied by panel.css to the header and footer).
 * - **Activity:** `onActivity()` is called on a touch at most every `activityEveryS` (15 s): the
 *   advanced page sends `{"type":"activity"}` so the elevation does not time out while in use.
 *
 * Only element.style.setProperty is used for styling (CSP). Timers are injectable for tests.
 */

export const BURN_OFFSETS = Object.freeze([
  [0, 0], [1, 0], [1, 1], [0, 1], [-1, 1], [-1, 0], [-1, -1], [0, -1], [1, -1], [2, 0], [0, 2], [-2, 0], [0, -2],
]);
export const DRIFT_OFFSETS = Object.freeze([
  [0, 0], [-18, -14], [16, 10], [-10, 18], [20, -16], [-22, 6], [8, -20], [14, 20],
]);
const SWALLOW_MS = 500;
const CHECK_MS = 1000;

function defaultTimers() {
  return {
    now: () => Date.now(),
    setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
    clearInterval: (id) => globalThis.clearInterval(id),
  };
}

export class IdleController {
  constructor({
    dimAfterS = 120,
    returnAfterS = 300,
    overlay = null,
    onReturn = null,
    onActivity = null,
    activityEveryS = 15,
    burnEveryS = 180,
    driftEveryS = 30,
    doc = typeof document !== 'undefined' ? document : null,
    timers,
  } = {}) {
    this.dimMs = Math.max(0, dimAfterS) * 1000;
    this.returnMs = Math.max(0, returnAfterS) * 1000;
    this.overlay = overlay;
    this.drift = overlay?.querySelector?.('[data-sleep-drift]') ?? null;
    this.onReturn = onReturn;
    this.onActivity = onActivity;
    this.activityMs = activityEveryS * 1000;
    this.burnMs = burnEveryS * 1000;
    this.driftMs = driftEveryS * 1000;
    this.doc = doc;
    this.root = doc?.documentElement ?? null;
    this.timers = timers ?? defaultTimers();
    this.lastTouch = this.timers.now();
    this.lastActivity = -Infinity;
    this.lastBurn = this.lastTouch;
    this.lastDrift = this.lastTouch;
    this.burnIndex = 0;
    this.driftIndex = 0;
    this.dimmed = false;
    this.returned = false;
    this.swallowUntil = 0;
    this.interval = null;
    this.handlers = null;
  }

  start() {
    if (this.interval !== null) return;
    const touch = (e) => this.#onInput(e);
    const swallow = (e) => {
      if (this.timers.now() < this.swallowUntil) {
        e.preventDefault?.();
        e.stopPropagation?.();
      }
    };
    this.handlers = { pointerdown: touch, keydown: touch, pointermove: touch, wheel: touch, click: swallow, pointerup: swallow };
    if (this.doc) {
      for (const [type, fn] of Object.entries(this.handlers)) this.doc.addEventListener(type, fn, { capture: true, passive: false });
    }
    this.interval = this.timers.setInterval(() => this.check(), CHECK_MS);
  }

  stop() {
    if (this.interval !== null) this.timers.clearInterval(this.interval);
    this.interval = null;
    if (this.doc && this.handlers) {
      for (const [type, fn] of Object.entries(this.handlers)) this.doc.removeEventListener(type, fn, { capture: true });
    }
    this.handlers = null;
  }

  /** Record a touch (also used by tests). */
  touch() {
    const now = this.timers.now();
    this.lastTouch = now;
    this.returned = false;
    if (this.onActivity && now - this.lastActivity >= this.activityMs) {
      this.lastActivity = now;
      this.onActivity();
    }
  }

  /** Run the timers' logic now (the interval calls it every second). */
  check() {
    const now = this.timers.now();
    const idle = now - this.lastTouch;
    if (!this.dimmed && this.dimMs > 0 && idle >= this.dimMs) this.dim();
    if (!this.returned && this.returnMs > 0 && idle >= this.returnMs) {
      this.returned = true;
      this.doc?.dispatchEvent?.(new Event('kiosk:idle'));
      this.onReturn?.();
    }
    if (this.burnMs > 0 && now - this.lastBurn >= this.burnMs) {
      this.lastBurn = now;
      this.burnIndex = (this.burnIndex + 1) % BURN_OFFSETS.length;
      const [x, y] = BURN_OFFSETS[this.burnIndex];
      this.root?.style?.setProperty('--burn-x', `${x}px`);
      this.root?.style?.setProperty('--burn-y', `${y}px`);
    }
    if (this.dimmed && this.drift && now - this.lastDrift >= this.driftMs) {
      this.lastDrift = now;
      this.driftIndex = (this.driftIndex + 1) % DRIFT_OFFSETS.length;
      const [x, y] = DRIFT_OFFSETS[this.driftIndex];
      this.drift.style.setProperty('--drift-x', `${x}vw`);
      this.drift.style.setProperty('--drift-y', `${y}vh`);
    }
  }

  dim() {
    if (this.dimmed) return;
    this.dimmed = true;
    this.lastDrift = this.timers.now();
    if (this.overlay) {
      this.overlay.hidden = false;
      this.overlay.classList?.add('is-on');
    }
    if (this.root?.dataset) this.root.dataset.idle = 'dim';
  }

  wake() {
    if (!this.dimmed) return;
    this.dimmed = false;
    if (this.overlay) {
      this.overlay.hidden = true;
      this.overlay.classList?.remove('is-on');
    }
    if (this.root?.dataset) delete this.root.dataset.idle;
  }

  #onInput(e) {
    if (e.type === 'pointermove' && !e.buttons && e.pointerType !== 'touch') return; // hover is not a touch
    if (this.dimmed && (e.type === 'pointerdown' || e.type === 'keydown')) {
      e.preventDefault?.();
      e.stopPropagation?.();
      this.swallowUntil = this.timers.now() + SWALLOW_MS;
      this.wake();
      this.touch();
      return;
    }
    if (this.dimmed) return;
    this.touch();
  }
}
