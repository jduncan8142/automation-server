/**
 * On-screen keypads (architecture §11.3, §9.5-9.6; markup: web/components/keypad.py).
 *
 * PIN sheet ([data-pin-sheet], main panel page):
 * - opened by the header gear ([data-kiosk-action="gear"]); when the sheet carries data-skip-url
 *   (a signed-in user with panel.advanced; never a PIN elevation) the gear goes there, but only to a
 *   path on this site (sameOriginPath);
 * - six dots that never echo digits; auto-submits at data-length digits (✓ submits 4+ digits);
 * - POSTs the form field `pin` with fetch (same-origin, HX-Request header) to data-url; the answer
 *   is JSON: {ok, redirect} → location.assign(redirect); 401 {message, remaining?, retry_after?} →
 *   shake + aria-live "Incorrect PIN"; 429 {retry_after} → a countdown with the keys locked;
 * - closes on Cancel, Escape, or after 30 s without a key press; the page behind is inert meanwhile;
 * - physical keyboards work too (digits, Backspace, Enter).
 *
 * Pairing keypad ([data-pair-keypad], /pair): fills the hidden `code` field of a native POST form and
 * submits it at data-length digits; data-retry-after (a 429 or a failure that started a wait) locks
 * the keys behind a friendly countdown. A USB keyboard works anywhere on the page (digits,
 * Backspace, Enter) with no <input> focused, so no OS keyboard appears.
 *
 * On both, Enter or Space on a focused keypad key (focused by a tap) never re-presses that key:
 * Enter means ✓. Ctrl/Alt/Meta combinations are left alone.
 *
 * Both auto-initialise once per page. CodeEntry, formatWait and keyFromEvent are pure (tests).
 */

export const PIN_IDLE_MS = 30000;
export const ERROR_HOLD_MS = 700;
export const MIN_PIN = 4;

/** The path of `value` when it is a URL on this page's own origin, else null ("//host/x" and
 * "https://elsewhere/" are refused, so a redirect can never leave the site). */
export function sameOriginPath(value, base = globalThis.location) {
  if (typeof value !== 'string' || !value || !base?.href) return null;
  try {
    const here = new URL(base.href);
    const url = new URL(value, here);
    return url.origin === here.origin ? `${url.pathname}${url.search}${url.hash}` : null;
  } catch {
    return null;
  }
}

/** Seconds → "m:ss". */
export function formatWait(seconds) {
  const total = Math.max(0, Math.ceil(Number(seconds) || 0));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
}

/** Digit entry with a fixed length (auto-complete) and a minimum for explicit submit. */
export class CodeEntry {
  constructor(length = 6, { min = length } = {}) {
    this.length = Math.max(1, length);
    this.min = Math.min(this.length, Math.max(1, min));
    this.digits = '';
  }

  /** Apply a key ("0"-"9", "del", "ok"): returns "changed" | "complete" | "submit" | "none". */
  press(key) {
    if (key === 'del') {
      if (!this.digits) return 'none';
      this.digits = this.digits.slice(0, -1);
      return 'changed';
    }
    if (key === 'ok') return this.digits.length >= this.min ? 'submit' : 'none';
    if (!/^[0-9]$/.test(key) || this.digits.length >= this.length) return 'none';
    this.digits += key;
    return this.digits.length === this.length ? 'complete' : 'changed';
  }

  clear() {
    this.digits = '';
  }
}

/** The message shown after a refused PIN ({status, body} from the server). */
export function pinRefusal(status, body = {}) {
  const retryAfter = Number(body.retry_after) > 0 ? Math.ceil(Number(body.retry_after)) : 0;
  if (status === 429 || retryAfter > 0) {
    return { text: `Too many tries. Try again in ${formatWait(retryAfter)}.`, retryAfter, wrong: status !== 429 };
  }
  if (status === 401) {
    const remaining = Number.isInteger(body.remaining) ? body.remaining : null;
    const extra = remaining !== null && remaining <= 2 ? ` · ${remaining} ${remaining === 1 ? 'try' : 'tries'} left` : '';
    return { text: `Incorrect PIN${extra}`, retryAfter: 0, wrong: true };
  }
  return { text: typeof body.message === 'string' && body.message ? body.message : 'Something went wrong. Try again.', retryAfter: 0, wrong: false };
}

/** The keypad key ("0"-"9", "del", "ok") for a physical keydown, or null. Calls preventDefault
 * when the key is handled here, and for Enter/Space on a focused keypad key, which would otherwise
 * click (re-press) it. Enter/Space on any other focused button stay that button's own click. */
export function keyFromEvent(e) {
  if (e.ctrlKey || e.altKey || e.metaKey) return null;
  const button = e.target?.closest?.('button');
  if (button && (e.key === 'Enter' || e.key === ' ')) {
    if (!button.matches?.('[data-key]')) return null;
    e.preventDefault?.();
  }
  let key = null;
  if (/^[0-9]$/.test(e.key)) key = e.key;
  else if (e.key === 'Backspace') key = 'del';
  else if (e.key === 'Enter') key = 'ok';
  if (key !== null) e.preventDefault?.();
  return key;
}

function defaultTimers() {
  return {
    now: () => Date.now(),
    setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (id) => globalThis.clearTimeout(id),
    setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
    clearInterval: (id) => globalThis.clearInterval(id),
  };
}

function setKeysLocked(root, locked) {
  for (const key of root.querySelectorAll('[data-key]')) {
    if (locked) key.setAttribute('aria-disabled', 'true');
    else if (key.dataset.key !== 'ok') key.removeAttribute('aria-disabled');
  }
}

function flash(key) {
  if (!key) return;
  key.classList.add('is-down');
  globalThis.setTimeout(() => key.classList.remove('is-down'), 120);
}

// ------------------------------------------------------------------ PIN sheet
export class PinSheet {
  constructor(el, { fetch: fetchFn, location, timers, doc } = {}) {
    this.el = el;
    this.doc = doc ?? el.ownerDocument;
    this.fetch = fetchFn ?? ((...args) => globalThis.fetch(...args));
    this.location = location ?? globalThis.location;
    this.timers = timers ?? defaultTimers();
    this.url = el.dataset.url;
    this.entry = new CodeEntry(Number(el.dataset.length) || 6, { min: MIN_PIN });
    this.dots = el.querySelector('[data-pin-dots]');
    this.msg = el.querySelector('[data-pin-msg]');
    this.count = el.querySelector('[data-pin-count]');
    this.okKey = el.querySelector('[data-key="ok"]');
    this.busy = false;
    this.errorShown = false;
    this.lockedUntil = 0;
    this.idleTimer = null;
    this.lockTimer = null;
    this.errorTimer = null;
    this.returnFocus = null;
    el.addEventListener('click', (e) => {
      const key = e.target?.closest?.('[data-key]');
      if (key && key.getAttribute('aria-disabled') !== 'true') this.press(key.dataset.key);
      if (e.target?.closest?.('[data-pin-cancel]')) this.close();
    });
    el.addEventListener('keydown', (e) => this.#onKey(e));
  }

  get isOpen() {
    return !this.el.hidden;
  }

  open() {
    if (this.isOpen) return;
    this.returnFocus = this.doc.activeElement ?? null;
    this.entry.clear();
    this.#message('');
    this.dots?.classList.remove('is-error', 'shake');
    this.el.hidden = false;
    this.#setInert(true);
    this.#render();
    this.#armIdle();
    this.el.focus?.({ preventScroll: true });
  }

  close() {
    if (!this.isOpen) return;
    this.el.hidden = true;
    this.#setInert(false);
    this.entry.clear();
    for (const timer of ['idleTimer', 'errorTimer']) {
      if (this[timer] !== null) this.timers.clearTimeout(this[timer]);
      this[timer] = null;
    }
    this.returnFocus?.focus?.({ preventScroll: true });
  }

  press(key) {
    if (!this.isOpen) return;
    this.#armIdle();
    if (this.busy || this.errorShown || this.timers.now() < this.lockedUntil) return;
    const result = this.entry.press(key);
    if (result === 'none') return;
    if (result !== 'submit') this.#message('');
    this.#render();
    if (result === 'complete' || result === 'submit') this.submit();
  }

  async submit() {
    if (this.busy || this.entry.digits.length < MIN_PIN) return;
    this.busy = true;
    this.el.setAttribute('aria-busy', 'true');
    const pin = this.entry.digits;
    let status = 0;
    let body = {};
    try {
      const response = await this.fetch(this.url, {
        method: 'POST',
        credentials: 'same-origin',
        redirect: 'error',
        headers: { 'HX-Request': 'true', 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({ pin }).toString(),
      });
      status = response.status;
      try {
        body = await response.json();
      } catch {
        body = {};
      }
    } catch {
      status = 0;
      body = { message: 'Could not reach the control server. Try again.' };
    } finally {
      this.busy = false;
      this.el.removeAttribute('aria-busy');
    }
    if (status === 200 && body.ok) {
      this.location.assign(sameOriginPath(body.redirect, this.location) ?? this.location.href);
      return;
    }
    this.#refused(status, body);
  }

  // ---------------------------------------------------------------- internals
  #refused(status, body) {
    const refusal = pinRefusal(status, body);
    this.#message(refusal.text, true);
    if (refusal.wrong) {
      this.errorShown = true;
      this.#render();
      this.dots?.classList.add('is-error');
      this.dots?.classList.remove('shake');
      void this.dots?.offsetWidth;
      this.dots?.classList.add('shake');
      this.errorTimer = this.timers.setTimeout(() => {
        this.errorTimer = null;
        this.errorShown = false;
        this.entry.clear();
        this.dots?.classList.remove('is-error', 'shake');
        this.#render();
      }, ERROR_HOLD_MS);
    } else {
      this.entry.clear();
      this.#render();
    }
    if (refusal.retryAfter > 0) this.#lock(refusal.retryAfter);
  }

  #lock(seconds) {
    this.lockedUntil = this.timers.now() + seconds * 1000;
    setKeysLocked(this.el, true);
    this.el.classList.add('is-locked');
    if (this.lockTimer !== null) this.timers.clearInterval(this.lockTimer);
    const tick = () => {
      const left = (this.lockedUntil - this.timers.now()) / 1000;
      if (left <= 0) {
        this.timers.clearInterval(this.lockTimer);
        this.lockTimer = null;
        this.lockedUntil = 0;
        setKeysLocked(this.el, false);
        this.el.classList.remove('is-locked');
        this.#message('');
        this.#render();
        return;
      }
      this.#message(`Too many tries. Try again in ${formatWait(left)}.`, true, false);
    };
    this.lockTimer = this.timers.setInterval(tick, 1000);
  }

  #message(text, error = false, announce = true) {
    if (!this.msg) return;
    this.msg.textContent = text;
    this.msg.classList.toggle('is-error', Boolean(text) && error);
    if (!announce) this.msg.setAttribute('aria-live', 'off');
    else this.msg.setAttribute('aria-live', 'assertive');
  }

  #render() {
    const n = this.entry.digits.length;
    const dots = this.dots ? [...this.dots.children] : [];
    dots.forEach((dot, i) => dot.classList.toggle('on', i < n));
    const blocked = n < MIN_PIN || this.errorShown || this.busy || this.timers.now() < this.lockedUntil;
    if (this.okKey) this.okKey.setAttribute('aria-disabled', String(blocked));
    if (this.count) this.count.textContent = n ? `${n} of ${this.entry.length} digits entered` : '';
  }

  #armIdle() {
    if (this.idleTimer !== null) this.timers.clearTimeout(this.idleTimer);
    this.idleTimer = this.timers.setTimeout(() => {
      this.idleTimer = null;
      this.close();
    }, PIN_IDLE_MS);
  }

  #setInert(on) {
    const shell = this.doc.querySelector?.('.kiosk-shell');
    if (shell) shell.inert = on;
  }

  #onKey(e) {
    if (!this.isOpen) return;
    if (e.key === 'Escape') {
      this.close();
      return;
    }
    const key = keyFromEvent(e);
    if (key === null) return;
    if (key !== 'del' && key !== 'ok') flash(this.el.querySelector(`[data-key="${key}"]`));
    this.press(key);
  }
}

// ------------------------------------------------------------------ pairing keypad
export class PairPad {
  constructor(root, { timers } = {}) {
    this.root = root;
    this.timers = timers ?? defaultTimers();
    this.entry = new CodeEntry(Number(root.dataset.length) || 6);
    this.form = root.querySelector('[data-pair-form]');
    this.input = root.querySelector('[data-pair-code]');
    this.boxes = [...root.querySelectorAll('[data-pair-digit]')];
    this.count = root.querySelector('[data-pair-count]');
    this.okKey = root.querySelector('[data-key="ok"]');
    root.querySelector('[data-pair-fallback]')?.remove(); // the keypad works: drop the no-JS field
    this.submitting = false;
    this.lockedUntil = 0;
    this.lockTimer = null;
    root.addEventListener('click', (e) => {
      const key = e.target?.closest?.('[data-key]');
      if (key) this.press(key.dataset.key);
    });
    const wait = Number(root.dataset.retryAfter);
    if (wait > 0) this.lock(wait);
    this.render();
  }

  /** A physical keydown anywhere on the page. */
  onKey(e) {
    const key = keyFromEvent(e);
    if (key === null) return;
    if (key !== 'del' && key !== 'ok') flash(this.root.querySelector(`[data-key="${key}"]`));
    this.press(key);
  }

  press(key) {
    if (this.submitting || this.timers.now() < this.lockedUntil) return;
    const result = this.entry.press(key);
    if (result === 'none') return;
    this.render();
    if (result === 'complete' || result === 'submit') this.submit();
  }

  submit() {
    if (this.submitting || this.entry.digits.length !== this.entry.length || !this.form) return;
    this.submitting = true;
    this.root.classList.add('is-busy');
    setKeysLocked(this.root, true);
    if (this.input) this.input.value = this.entry.digits;
    if (typeof this.form.requestSubmit === 'function') this.form.requestSubmit();
    else this.form.submit();
  }

  lock(seconds) {
    this.lockedUntil = this.timers.now() + seconds * 1000;
    setKeysLocked(this.root, true);
    this.root.classList.add('is-locked');
    const waitEl = this.root.querySelector('[data-pair-wait]');
    const tick = () => {
      const left = (this.lockedUntil - this.timers.now()) / 1000;
      if (left <= 0) {
        this.timers.clearInterval(this.lockTimer);
        this.lockTimer = null;
        this.lockedUntil = 0;
        setKeysLocked(this.root, false);
        this.root.classList.remove('is-locked');
        this.root.querySelector('[data-pair-wait-line]')?.remove();
        this.render();
        return;
      }
      if (waitEl) waitEl.textContent = formatWait(left);
    };
    this.lockTimer = this.timers.setInterval(tick, 1000);
  }

  render() {
    const digits = this.entry.digits;
    this.boxes.forEach((box, i) => {
      box.textContent = digits[i] ?? '';
      box.classList.toggle('is-filled', i < digits.length);
      box.classList.toggle('is-next', i === digits.length);
    });
    if (this.okKey) this.okKey.setAttribute('aria-disabled', String(digits.length !== this.entry.length));
    if (this.count) this.count.textContent = digits ? `${digits.length} of ${this.entry.length} digits entered` : '';
  }
}

// ------------------------------------------------------------------ auto-init (browsers only)
/** Bind the page's keypads (idempotent). Returns {sheet, pair}. */
export function initKeypads(doc = document) {
  const found = { sheet: null, pair: null };
  const sheetEl = doc.querySelector('[data-pin-sheet]');
  if (sheetEl && !sheetEl.__pinSheet) {
    const sheet = new PinSheet(sheetEl);
    sheetEl.__pinSheet = sheet;
    doc.addEventListener('click', (e) => {
      const gear = e.target?.closest?.('[data-kiosk-action="gear"]');
      if (!gear) return;
      const skip = sameOriginPath(sheetEl.dataset.skipUrl);
      if (skip) globalThis.location.assign(skip);
      else sheet.open();
    });
    doc.addEventListener('keydown', (e) => {
      if (sheet.isOpen && !sheetEl.contains(e.target)) {
        const { key, ctrlKey, altKey, metaKey } = e;
        sheetEl.dispatchEvent(new KeyboardEvent('keydown', { key, ctrlKey, altKey, metaKey }));
      }
    });
    doc.addEventListener('kiosk:idle', () => sheet.close());
  }
  found.sheet = sheetEl?.__pinSheet ?? null;
  const pairEl = doc.querySelector('[data-pair-keypad]');
  if (pairEl && !pairEl.__pairPad) {
    const pad = new PairPad(pairEl);
    pairEl.__pairPad = pad;
    doc.addEventListener('keydown', (e) => pad.onKey(e));
  }
  found.pair = pairEl?.__pairPad ?? null;
  return found;
}

const AUTO = Symbol.for('automation_server.keypad.auto');
if (typeof document !== 'undefined' && !globalThis[AUTO]) {
  globalThis[AUTO] = true;
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => initKeypads(document), { once: true });
  else initKeypads(document);
}
