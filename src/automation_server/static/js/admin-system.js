/**
 * Admin access & system pages (users, security, audit, settings, brand, system; ticket F2c).
 * Loaded as a deferred module by those pages (web/pages/admin/_system/common.py shell()); binds once.
 *
 * - Form dialog: htmx swaps a form into #sys-dialog-body (hx-target) and this opens #sys-dialog as a
 *   modal; an `HX-Trigger: {"sys:dialog-close": true}` response, a [data-dialog-close] button or
 *   Escape closes it, and its content is cleared once closed.
 * The styled confirm dialog for hx-confirm and the toasts for failed htmx requests are shared by every
 * admin page (admin.js).
 *
 * - Row menus: native popovers (.sys-pop) placed under their [popovertarget] button (position:
 *   fixed, written through element.style), closed after an item is used and on scroll. A closed menu
 *   drops its style attribute again: htmx copies the style of an element it replaces onto the new one
 *   with setAttribute ("settle"), which the page's CSP (style-src 'self') would refuse.
 * - Live duration read-outs: an input with data-duration="<id>" writes formatDuration(value) into
 *   the element with that id ("120" → "2 min").
 * - [data-digits] inputs keep digits only (PIN fields); a file input inside .sys-drop shows the
 *   chosen file name in its [data-file-name] element, and the drop zone accepts dropped files.
 * - Colour samples: [data-fg] / [data-bg] (validated #rrggbb) are applied as colour and background
 *   (CSS attr() does the same where supported).
 *
 * CSP-safe: no inline handlers, no eval; styles are written only through element.style.
 */

const HEX = /^#[0-9a-fA-F]{6}$/;

/** "45 s", "2 min", "2 min 30 s", "1 h 30 min", "3 d 4 h" (mirrors _system/common.py duration_text). */
export function formatDuration(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return '';
  const total = Math.round(value);
  if (total < 60) return `${total} s`;
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (days) return hours ? `${days} d ${hours} h` : `${days} d`;
  if (hours) return minutes ? `${hours} h ${minutes} min` : `${hours} h`;
  return secs ? `${minutes} min ${secs} s` : `${minutes} min`;
}

/** Digits only (PIN fields). */
export function digitsOnly(text) {
  return String(text ?? '').replace(/\D+/g, '');
}

/** Where a menu of size (w, h) goes under an anchor rect, kept inside the viewport (8 px margin). */
export function placeBelow(anchor, w, h, viewW, viewH) {
  const margin = 8;
  let left = anchor.right - w;
  left = Math.max(margin, Math.min(left, viewW - w - margin));
  let top = anchor.bottom + 6;
  if (top + h > viewH - margin) top = Math.max(margin, anchor.top - h - 6);
  return { left, top };
}

// ------------------------------------------------------------------ form dialog
function formDialog() {
  return document.getElementById('sys-dialog');
}

function openDialog() {
  const dialog = formDialog();
  if (!dialog) return;
  if (!dialog.open) dialog.showModal();
  const focus = dialog.querySelector('[autofocus], .field-error ~ *, [aria-invalid="true"], input:not([type="hidden"]), select, textarea, button[type="submit"]');
  const invalid = dialog.querySelector('[aria-invalid="true"]');
  (invalid || focus)?.focus?.();
}

function closeDialog() {
  const dialog = formDialog();
  if (dialog?.open) dialog.close();
}

// ------------------------------------------------------------------ popover menus
function invokerOf(pop) {
  return pop.id ? document.querySelector(`[popovertarget="${CSS.escape(pop.id)}"]`) : null;
}

function placePopover(pop) {
  const invoker = invokerOf(pop);
  if (!invoker) return;
  const rect = invoker.getBoundingClientRect();
  const { left, top } = placeBelow(rect, pop.offsetWidth, pop.offsetHeight, window.innerWidth, window.innerHeight);
  pop.style.left = `${Math.round(left)}px`;
  pop.style.top = `${Math.round(top)}px`;
}

/** Forget a menu's placement (see the header: htmx would copy a style attribute at settle). */
export function resetPopover(pop) {
  if (pop?.hasAttribute?.('style')) pop.removeAttribute('style');
}

/** The popover `toggle` listener: place a menu when it opens, drop the placement when it closes. */
export function onToggle(event) {
  const pop = event?.target;
  if (!pop?.classList?.contains('sys-pop')) return;
  if (event.newState === 'open') placePopover(pop);
  else resetPopover(pop);
}

function closePopovers() {
  for (const pop of document.querySelectorAll('.sys-pop:popover-open')) pop.hidePopover?.();
}

/** Before htmx swaps: no menu inside the swapped part keeps a style attribute. */
export function onBeforeSwap(event) {
  const target = event?.detail?.target;
  if (!target?.querySelectorAll) return;
  if (target.classList?.contains('sys-pop')) resetPopover(target);
  for (const pop of target.querySelectorAll('.sys-pop[style]')) resetPopover(pop);
}

// ------------------------------------------------------------------ small enhancements
function applySwatches(root) {
  if (!(root instanceof Element || root instanceof Document)) return;
  for (const el of root.querySelectorAll('[data-fg], [data-bg]')) {
    const fg = el.dataset.fg;
    const bg = el.dataset.bg;
    if (fg && HEX.test(fg)) el.style.color = fg;
    if (bg && HEX.test(bg)) el.style.backgroundColor = bg;
  }
}

function onInput(event) {
  const el = event.target;
  if (!(el instanceof HTMLInputElement)) return;
  if (el.dataset.duration) {
    const out = document.getElementById(el.dataset.duration);
    if (out) out.textContent = el.value === '' ? '' : formatDuration(el.value);
  }
  if ('digits' in el.dataset) {
    const clean = digitsOnly(el.value);
    if (clean !== el.value) el.value = clean;
  }
}

function showFileName(input) {
  const label = input.closest('.sys-drop')?.querySelector('[data-file-name]');
  if (!label) return;
  if (!label.dataset.empty) label.dataset.empty = label.textContent ?? '';
  const file = input.files?.[0];
  label.textContent = file ? `${file.name} · ${Math.max(1, Math.round(file.size / 1024))} KB` : label.dataset.empty;
  input.closest('.sys-drop')?.classList.toggle('has-file', Boolean(file));
}

function onChange(event) {
  const el = event.target;
  if (el instanceof HTMLInputElement && el.type === 'file' && el.closest('.sys-drop')) showFileName(el);
}

function onDrag(event) {
  const zone = event.target instanceof Element ? event.target.closest('.sys-drop') : null;
  if (!zone) return;
  event.preventDefault();
  zone.classList.toggle('is-over', event.type === 'dragover' || event.type === 'dragenter');
  if (event.type !== 'drop') return;
  const input = zone.querySelector('input[type="file"]');
  if (input && event.dataTransfer?.files?.length) {
    input.files = event.dataTransfer.files;
    showFileName(input);
  }
}

function onClick(event) {
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  if (target.closest('[data-dialog-close]')) {
    event.preventDefault();
    closeDialog();
    return;
  }
  const item = target.closest('.sys-pop [data-menu-item]');
  if (item) {
    const pop = item.closest('.sys-pop');
    resetPopover(pop);
    pop?.hidePopover?.();
  }
}

function onAfterSwap(event) {
  const target = event.detail?.target;
  if (target instanceof Element && target.id === 'sys-dialog-body') {
    if (target.childElementCount) openDialog();
    else closeDialog();
  }
}

const BOUND = Symbol.for('automation_server.admin_system.bound');
if (typeof document !== 'undefined' && !globalThis[BOUND]) {
  globalThis[BOUND] = true;
  document.addEventListener('htmx:beforeSwap', onBeforeSwap);
  document.addEventListener('htmx:afterSwap', onAfterSwap);
  document.addEventListener('htmx:load', (event) => applySwatches(event.target));
  document.addEventListener('sys:dialog-close', closeDialog);
  document.addEventListener('toggle', onToggle, true);
  document.addEventListener('click', onClick);
  document.addEventListener('input', onInput);
  document.addEventListener('change', onChange);
  for (const type of ['dragenter', 'dragover', 'dragleave', 'drop']) document.addEventListener(type, onDrag);
  window.addEventListener('scroll', closePopovers, { passive: true, capture: true });
  window.addEventListener('resize', closePopovers, { passive: true });
  const start = () => {
    applySwatches(document);
    formDialog()?.addEventListener('close', () => {
      const body = document.getElementById('sys-dialog-body');
      if (body) body.replaceChildren();
    });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
}
