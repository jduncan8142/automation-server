/**
 * Kiosk input hardening (architecture §11.2): no context menu on long-press, no drag ghosts, no
 * pinch / gesture / ctrl+wheel zoom. CSS (base.css .kiosk-hardened) already blocks text selection,
 * double-tap zoom (touch-action) and rubber-banding; this covers what CSS cannot.
 *
 * installGuards() runs by itself on kiosk pages (.kiosk-hardened) and kiosk-facing pages that ask
 * for it ([data-kiosk-guard], e.g. /pair). guardTap() is the shared double-tap helper: at most one
 * activation per element per 600 ms.
 */

export const DOUBLE_TAP_MS = 600;
const lastTaps = new WeakMap();

/** True when `el` may act now; false within `ms` of its previous accepted tap. */
export function guardTap(el, { ms = DOUBLE_TAP_MS, now = Date.now() } = {}) {
  const prev = lastTaps.get(el);
  if (prev !== undefined && now - prev < ms) return false;
  lastTaps.set(el, now);
  return true;
}

function prevent(e) {
  e.preventDefault();
}

/** Install the guards on a document (idempotent). Returns an uninstall function. */
export function installGuards(doc = document) {
  if (doc.__kioskGuards) return doc.__kioskGuards;
  const multiTouch = (e) => {
    if (e.touches && e.touches.length > 1) e.preventDefault();
  };
  const ctrlWheel = (e) => {
    if (e.ctrlKey) e.preventDefault();
  };
  const zoomKeys = (e) => {
    if ((e.ctrlKey || e.metaKey) && ['+', '-', '=', '0'].includes(e.key)) e.preventDefault();
  };
  const listeners = [
    ['contextmenu', prevent, { capture: true }],
    ['dragstart', prevent, { capture: true }],
    ['selectstart', (e) => {
      if (!e.target?.closest?.('input, textarea')) e.preventDefault();
    }, { capture: true }],
    ['gesturestart', prevent, { passive: false }],
    ['gesturechange', prevent, { passive: false }],
    ['gestureend', prevent, { passive: false }],
    ['touchmove', multiTouch, { passive: false }],
    ['wheel', ctrlWheel, { passive: false }],
    ['keydown', zoomKeys, { capture: true }],
  ];
  for (const [type, fn, opts] of listeners) doc.addEventListener(type, fn, opts);
  const uninstall = () => {
    for (const [type, fn, opts] of listeners) doc.removeEventListener(type, fn, opts);
    delete doc.__kioskGuards;
  };
  doc.__kioskGuards = uninstall;
  return uninstall;
}

const AUTO = Symbol.for('automation_server.guard.auto');
if (typeof document !== 'undefined' && !globalThis[AUTO]) {
  globalThis[AUTO] = true;
  const start = () => {
    if (document.querySelector('.kiosk-hardened, [data-kiosk-guard]')) installGuards(document);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
}
