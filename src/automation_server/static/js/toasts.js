/**
 * Toasts (web/components/toasts.py). Loaded as a deferred module by every page shell, which also
 * renders the single region <div id="toasts" data-toast-region data-sprite="...">.
 *
 * Three ways a toast appears, all dismissed the same way (timeout by kind, or the close button):
 * - htmx responses with `HX-Trigger: {"toast": {"message": "...", "kind": "success"}}`
 *   (toasts.toast_trigger): htmx fires a bubbling `toast` event, handled here;
 * - htmx out-of-band swaps of server-rendered toasts into #toasts (toasts.Toast), picked up by a
 *   MutationObserver;
 * - other scripts: document.dispatchEvent(new CustomEvent('toast', {detail: {message, kind}})),
 *   or showToast(message, kind) when importing this module.
 *
 * A flapping device must not bury the controls: at most MAX_VISIBLE toasts show at once (the
 * oldest leaves first), and a repeat of a visible toast (same kind and text) restarts its timer
 * and shows a count ("×3") instead of stacking another.
 */

export const TOAST_KINDS = Object.freeze(['info', 'success', 'warning', 'error']);
const ICONS = Object.freeze({ info: 'info', success: 'check-circle', warning: 'alert-triangle', error: 'x-circle' });
const TIMEOUTS = Object.freeze({ info: 5000, success: 4000, warning: 7000, error: 9000 });
const LEAVE_MS = 200;
export const MAX_VISIBLE = 3;
const timers = new WeakMap();
const SVG_NS = 'http://www.w3.org/2000/svg';

function region(doc = document) {
  return doc.getElementById('toasts');
}

function icon(doc, sprite, name, cls) {
  const svg = doc.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', cls);
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  const use = doc.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', `${sprite}#${name}`);
  svg.append(use);
  return svg;
}

function kindOf(el) {
  return TOAST_KINDS.find((kind) => el.classList.contains(`toast-${kind}`)) ?? 'info';
}

/** Fade a toast out and remove it. */
export function dismissToast(el) {
  if (!el || el.classList.contains('is-leaving')) return;
  clearTimeout(timers.get(el));
  el.classList.add('is-leaving');
  setTimeout(() => el.remove(), LEAVE_MS);
}

function schedule(el, timeout, restart = false) {
  if (el.dataset.toastScheduled && !restart) return;
  el.dataset.toastScheduled = '1';
  clearTimeout(timers.get(el));
  const ms = Number(timeout ?? el.dataset.timeout) || TIMEOUTS[kindOf(el)];
  timers.set(el, setTimeout(() => dismissToast(el), ms));
}

/** Toasts in the region that are not already leaving, oldest first. */
function visible(host) {
  return [...host.querySelectorAll('.toast')].filter((el) => !el.classList.contains('is-leaving'));
}

/** Dismiss the oldest toasts beyond MAX_VISIBLE. */
function trim(host) {
  const shown = visible(host);
  for (const el of shown.slice(0, Math.max(0, shown.length - MAX_VISIBLE))) dismissToast(el);
}

/** A visible toast with the same kind and text, or null. */
function findRepeat(host, kind, message) {
  return visible(host).find((el) => kindOf(el) === kind && el.querySelector('.toast-msg')?.textContent === message) ?? null;
}

/** Count a repeat on an existing toast ("×2", "×3", ...) and restart its timer. */
function bump(doc, el, timeout) {
  const count = (Number(el.dataset.count) || 1) + 1;
  el.dataset.count = String(count);
  let badge = el.querySelector('.toast-count');
  if (!badge) {
    badge = doc.createElement('span');
    badge.className = 'toast-count';
    el.querySelector('.toast-msg')?.after(badge);
  }
  badge.textContent = `\u00d7${count}`;
  schedule(el, timeout, true);
}

/** Show a toast. Returns the element, or null when the page has no toast region. */
export function showToast(message, kind = 'info', { timeout, doc = document } = {}) {
  const host = region(doc);
  if (!host || typeof message !== 'string' || message === '') return null;
  const safeKind = TOAST_KINDS.includes(kind) ? kind : 'info';
  const repeat = findRepeat(host, safeKind, message);
  if (repeat) {
    bump(doc, repeat, timeout);
    return repeat;
  }
  const sprite = host.dataset.sprite || '/static/icons/sprite.svg';
  const el = doc.createElement('div');
  el.className = `toast toast-${safeKind}`;
  el.dataset.toast = '';
  if (safeKind === 'error') el.setAttribute('role', 'alert');
  el.append(icon(doc, sprite, ICONS[safeKind], 'icon'));
  const text = doc.createElement('span');
  text.className = 'toast-msg';
  text.textContent = message;
  el.append(text);
  const close = doc.createElement('button');
  close.type = 'button';
  close.className = 'toast-close';
  close.setAttribute('aria-label', 'Dismiss');
  close.append(icon(doc, sprite, 'x', 'icon'));
  el.append(close);
  schedule(el, timeout);
  host.append(el);
  trim(host);
  return el;
}

function onToastEvent(event) {
  const detail = event.detail ?? {};
  const message = typeof detail.message === 'string' ? detail.message : typeof detail.value === 'string' ? detail.value : null;
  if (message) showToast(message, detail.kind, { timeout: detail.timeout });
}

function onClick(event) {
  const button = event.target instanceof Element ? event.target.closest('.toast-close') : null;
  if (button) dismissToast(button.closest('.toast'));
}

function watch(host) {
  for (const el of host.querySelectorAll('.toast')) schedule(el);
  trim(host);
  new MutationObserver((records) => {
    let added = false;
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.classList.contains('toast')) schedule(node);
        for (const el of node.querySelectorAll('.toast')) schedule(el);
        added = true;
      }
    }
    if (added) trim(host); // server-rendered (out-of-band) toasts obey the cap too
  }).observe(host, { childList: true, subtree: true });
}

const BOUND = Symbol.for('automation_server.toasts.bound');
if (typeof document !== 'undefined' && !globalThis[BOUND]) {
  globalThis[BOUND] = true;
  document.addEventListener('toast', onToastEvent);
  document.addEventListener('click', onClick);
  const start = () => {
    const host = region();
    if (host) watch(host);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
}
