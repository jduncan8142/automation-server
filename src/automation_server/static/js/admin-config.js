/**
 * Admin configuration pages (Panels, Controls, Devices): small progressive enhancements on top of
 * the server-rendered, htmx-driven pages (web/pages/admin/{panels,controls,devices}.py). Loaded as
 * a deferred module by those pages only. Everything works through delegated listeners, so content
 * swapped in by htmx needs no re-binding.
 *
 * The styled confirm dialog and the toasts for failed htmx requests are shared by every admin page
 * (admin.js).
 *
 * - Pair a kiosk: content swapped into <dialog id="pair-dialog"> opens it as a modal and runs the
 *   10-minute countdown ([data-countdown] data-seconds/data-total). When the code expires the
 *   kiosk-list poller is replaced by a plain notice (so polling stops); the server ends it the same
 *   way (286 + #pair-status[data-pair-ended]) when the code was burned or used. Closing the dialog
 *   before a kiosk paired cancels the unused code (POST to the body's data-cancel-url). A page opened
 *   with ?pair=1 (the "Pair" links of the panel list and the dashboard) issues a code on load; the
 *   parameter is dropped from the address so a reload does not issue another.
 * - Edits in flight: editor forms ([data-dirty-track]) are swapped whole by every edit operation. A
 *   Save, operation, picker or radio change triggered while one is in flight would belong to the old,
 *   detached form and htmx would drop it silently; it is held instead (htmx:confirm, cancelled in the
 *   capture phase so admin.js asks nothing) and replayed on the new form, and text typed meanwhile is
 *   carried over. The form has aria-busy="true" while a request runs.
 * - Unsaved changes: forms with [data-dirty-track] get .is-dirty on the first edit (the save bar
 *   shows "Unsaved changes") and leaving the page asks first, unless the server redirects us.
 * - Icon picker: [data-icon-open="<input id>"] opens <dialog id="icon-dialog">; picking an icon
 *   fills the hidden input and its preview. The grid can be filtered.
 * - Copy buttons ([data-copy]), with a fallback for plain-HTTP LANs (no async clipboard there).
 * - Slug suggestion: [data-slug-source="#target"] fills the target from the typed name until the
 *   target is edited by hand.
 *
 * CSP: no inline code; styles change only through classes and style.setProperty.
 */

const BOUND = Symbol.for('automation_server.admin_config.bound');

function toast(message, kind = 'info') {
  document.dispatchEvent(new CustomEvent('toast', { detail: { message, kind } }));
}

// ------------------------------------------------------------------ edits in flight
const busy = new Map(); // form id -> { kind: 'op' | 'save', pending: [actions], typed: Map(field id -> value) }
const requests = new WeakMap(); // xhr -> form id
const replays = new Map(); // form id -> state, between the swap and its settle

function trackedForm(elt) {
  return elt instanceof Element ? elt.closest('form[data-dirty-track][id]') : null;
}

/** The editor form a request swaps (null for requests aimed elsewhere: datalists, hints…). */
function swappedForm(detail) {
  const form = trackedForm(detail?.elt);
  return form && detail.target === form ? form : null;
}

export function actionFor(elt, form) {
  if (elt === form) return { type: 'submit' };
  if (elt.matches('select, input[type="radio"], input[type="checkbox"]')) {
    return { type: 'change', id: elt.id, value: elt.value, checked: elt.checked };
  }
  return { type: 'click', id: elt.id };
}

/** htmx:confirm while the form's previous request runs: hold the action for the new form. */
function holdWhileBusy(event) {
  const form = swappedForm(event.detail);
  const state = form && busy.get(form.id);
  if (!state) return false;
  const action = actionFor(event.detail.elt, form);
  if (action.type !== 'submit' && !action.id) return false; // cannot be found again: htmx handles it
  const saving = action.type === 'submit' || event.detail.elt.classList.contains('js-save');
  if (!(saving && state.kind === 'save')) state.pending.push(action); // a second Save during a save is moot
  event.preventDefault();
  return true;
}

function perform(form, action) {
  if (action.type === 'submit') {
    form.requestSubmit();
    return;
  }
  const el = document.getElementById(action.id);
  if (!el || !form.contains(el) || el.disabled) return;
  if (action.type === 'click') {
    el.click();
    return;
  }
  if (el.type === 'radio' || el.type === 'checkbox') el.checked = action.checked;
  else el.value = action.value;
  el.dispatchEvent(new Event('change', { bubbles: true }));
}

/** Replay held actions in order; each one that starts a request holds the rest behind it again. */
export function replay(form, actions, isBusy = (f) => busy.has(f.id), hold = (f, rest) => busy.get(f.id).pending.push(...rest)) {
  const queue = [...actions];
  while (queue.length) {
    perform(form, queue.shift());
    if (queue.length && isBusy(form)) {
      hold(form, queue);
      return;
    }
  }
}

function onBeforeRequest(event) {
  const form = swappedForm(event.detail);
  if (!form) return;
  const elt = event.detail.elt;
  const kind = elt === form || elt.classList.contains('js-save') ? 'save' : 'op';
  busy.set(form.id, { kind, pending: [], typed: new Map() });
  if (event.detail.xhr) requests.set(event.detail.xhr, form.id);
  form.setAttribute('aria-busy', 'true');
}

function onAfterRequest(event) {
  const xhr = event.detail?.xhr;
  const id = xhr && requests.get(xhr);
  if (!id) return;
  requests.delete(xhr);
  const state = busy.get(id);
  busy.delete(id);
  document.getElementById(id)?.removeAttribute('aria-busy');
  if (state && event.detail.successful && (state.pending.length || state.typed.size)) replays.set(id, state);
}

function onSettled(event) {
  const form = event.target;
  if (form instanceof HTMLFormElement && form.id && replays.has(form.id)) {
    const state = replays.get(form.id);
    replays.delete(form.id);
    for (const [fieldId, value] of state.typed) {
      const el = document.getElementById(fieldId);
      if (el && form.contains(el) && 'value' in el) el.value = value;
    }
    if (state.typed.size) form.classList.add('is-dirty');
    replay(form, state.pending);
  }
  if (event.target instanceof Element && event.target.id === 'pair-status') onPairStatus(event.target);
}

function rememberTyping(el) {
  const form = trackedForm(el);
  const state = form && busy.get(form.id);
  if (state && el.id && el.matches('input:not([type="radio"]):not([type="checkbox"]):not([type="hidden"]), textarea')) {
    state.typed.set(el.id, el.value);
  }
}

// ------------------------------------------------------------------ pairing dialog + countdown
const timers = new WeakMap();

export function formatRemaining(seconds) {
  const s = Math.max(0, Math.ceil(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

function stopCountdown(dialog) {
  clearInterval(timers.get(dialog));
  timers.delete(dialog);
}

function startCountdown(dialog) {
  stopCountdown(dialog);
  dialog.classList.remove('is-expired');
  const box = dialog.querySelector('[data-countdown]');
  if (!box) return;
  const seconds = Number(box.dataset.seconds) || 0;
  const total = Number(box.dataset.total) || seconds || 1;
  const text = box.querySelector('[data-countdown-text]');
  const bar = box.querySelector('[data-countdown-bar]');
  const started = performance.now();
  const tick = () => {
    const left = seconds - (performance.now() - started) / 1000;
    if (text && left > 0) text.textContent = formatRemaining(left);
    if (bar) bar.style.setProperty('--left', String(Math.max(0, Math.min(1, left / total))));
    box.classList.toggle('is-low', left > 0 && left <= 60);
    if (left <= 0) {
      stopCountdown(dialog);
      dialog.classList.add('is-expired');
      endTimer(dialog, 'Expired');
      const status = dialog.querySelector('#pair-status:not([data-pair-ended])');
      if (status) {
        // a fresh element without hx-get: removing the poller from the page is what stops it
        const ended = document.createElement('div');
        ended.id = 'pair-status';
        ended.className = 'pair-status is-ended';
        ended.setAttribute('role', 'status');
        ended.dataset.pairEnded = 'expired';
        ended.textContent = 'This code has expired. Press “New code” to issue another.';
        status.replaceWith(ended);
      }
    }
  };
  tick();
  timers.set(dialog, setInterval(tick, 500));
}

/** Replace "Expires in m:ss" with a final word. */
function endTimer(dialog, word) {
  const line = dialog.querySelector('[data-countdown-text]')?.parentElement;
  if (line) line.textContent = word;
}

/** The server ended the code (#pair-status swapped in out of band): paired, or burned/expired. */
function onPairStatus(status) {
  const dialog = status.closest('dialog');
  if (!dialog || !status.dataset.pairEnded) return;
  stopCountdown(dialog);
  const paired = status.dataset.pairEnded === 'paired';
  dialog.classList.toggle('is-expired', !paired);
  dialog.classList.toggle('is-paired', paired);
  endTimer(dialog, paired ? 'Code used' : 'No longer valid');
}

function cancelUnusedCode(dialog) {
  const url = dialog.querySelector('[data-cancel-url]')?.dataset.cancelUrl;
  if (!url || dialog.querySelector('#pair-status[data-pair-ended]')) return;
  fetch(url, { method: 'POST', headers: { 'HX-Request': 'true' }, credentials: 'same-origin', keepalive: true }).catch(
    () => {}, // best effort: the code expires by itself
  );
}

function onAfterSwap(event) {
  const target = event.detail?.target;
  if (!(target instanceof HTMLDialogElement) || !target.querySelector('[data-autoshow]')) return;
  if (!target.open) target.showModal();
  target.classList.remove('is-expired', 'is-paired');
  startCountdown(target);
  if (!target.dataset.boundClose) {
    target.dataset.boundClose = '1';
    target.addEventListener('close', () => {
      stopCountdown(target);
      cancelUnusedCode(target);
      target.classList.remove('is-expired', 'is-paired');
      target.replaceChildren(); // removes the poller too
    });
  }
}

// ------------------------------------------------------------------ unsaved changes
let leaving = false;

function onEdit(event) {
  const form = event.target instanceof Element ? event.target.closest('form[data-dirty-track]') : null;
  if (form && !form.classList.contains('is-dirty')) form.classList.add('is-dirty');
}

function onBeforeOnLoad(event) {
  if (event.detail?.xhr?.getResponseHeader('HX-Redirect')) leaving = true;
}

function onBeforeUnload(event) {
  if (leaving || !document.querySelector('form[data-dirty-track].is-dirty')) return;
  event.preventDefault();
  event.returnValue = '';
}

// ------------------------------------------------------------------ icon picker
let iconTarget = null;

function iconDialog() {
  return document.getElementById('icon-dialog');
}

function openIconPicker(button) {
  const dialog = iconDialog();
  const input = document.getElementById(button.dataset.iconOpen);
  if (!dialog || !input || typeof dialog.showModal !== 'function') return;
  iconTarget = { input, button };
  for (const choice of dialog.querySelectorAll('[data-icon-value]')) {
    const current = choice.dataset.iconValue === input.value;
    choice.classList.toggle('is-current', current);
    choice.setAttribute('aria-pressed', current ? 'true' : 'false');
    choice.hidden = false;
  }
  const filter = dialog.querySelector('[data-icon-filter]');
  if (filter) filter.value = '';
  dialog.showModal();
  (dialog.querySelector('.icon-choice.is-current') || filter)?.focus();
}

function pickIcon(choice) {
  const dialog = iconDialog();
  if (!iconTarget || !dialog) return;
  const name = choice.dataset.iconValue || '';
  const { input, button } = iconTarget;
  input.value = name;
  const sprite = dialog.dataset.sprite || '/static/icons/sprite.svg';
  const use = button.querySelector('[data-icon-preview] use');
  if (use) use.setAttribute('href', `${sprite}#${name || 'circle-dashed'}`);
  const label = button.querySelector('[data-icon-name]');
  if (label) label.textContent = name || 'No icon';
  input.dispatchEvent(new Event('change', { bubbles: true }));
  dialog.close();
  button.focus();
  iconTarget = null;
}

function filterIcons(field) {
  const query = field.value.trim().toLowerCase();
  for (const choice of iconDialog()?.querySelectorAll('[data-icon-value]') ?? []) {
    choice.hidden = query !== '' && !choice.dataset.iconValue.includes(query);
  }
}

// ------------------------------------------------------------------ copy
async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.className = 'sr-only';
  document.body.append(area);
  area.select();
  try {
    document.execCommand('copy');
  } finally {
    area.remove();
  }
}

async function onCopy(button) {
  try {
    await copyText(button.dataset.copy);
    button.classList.add('is-copied');
    setTimeout(() => button.classList.remove('is-copied'), 1500);
    toast(`Copied ${button.dataset.copy}`, 'success');
  } catch {
    toast('Could not copy: select the text instead', 'warning');
  }
}

// ------------------------------------------------------------------ slug suggestion
export function slugify(text) {
  return text
    .normalize('NFKD')
    .replace(/[̀-ͯ]/g, '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 63)
    .replace(/-+$/g, '');
}

function onSlugSource(field) {
  const target = document.querySelector(field.dataset.slugSource);
  if (!target || target.readOnly || target.dataset.touched === '1') return;
  target.value = slugify(field.value);
}

// ------------------------------------------------------------------ pair on load (?pair=1)
/** Drop ?pair=1 from the address once the page has used it (a reload must not issue another code). */
export function withoutPairParam(href) {
  const url = new URL(href);
  if (!url.searchParams.has('pair')) return null;
  url.searchParams.delete('pair');
  return url.pathname + url.search + url.hash;
}

function forgetPairParam() {
  if (!document.querySelector('[data-pair-auto]')) return;
  const next = withoutPairParam(location.href);
  if (next !== null) history.replaceState(history.state, '', next);
}

// ------------------------------------------------------------------ wiring
function onClick(event) {
  const el = event.target instanceof Element ? event.target : null;
  if (!el) return;
  const opener = el.closest('[data-icon-open]');
  if (opener) {
    event.preventDefault();
    openIconPicker(opener);
    return;
  }
  const choice = el.closest('[data-icon-value]');
  if (choice && choice.closest('#icon-dialog')) {
    event.preventDefault();
    pickIcon(choice);
    return;
  }
  const copy = el.closest('[data-copy]');
  if (copy) {
    event.preventDefault();
    onCopy(copy);
  }
}

function onInput(event) {
  onEdit(event);
  const el = event.target;
  if (!(el instanceof HTMLElement)) return;
  rememberTyping(el);
  if (el.matches('[data-icon-filter]')) filterIcons(el);
  if (el.matches('[data-slug-source]')) onSlugSource(el);
  if (el.id && document.querySelector(`[data-slug-source="#${CSS.escape(el.id)}"]`)) el.dataset.touched = '1';
}

if (typeof document !== 'undefined' && !globalThis[BOUND]) {
  globalThis[BOUND] = true;
  // capture phase: runs before admin.js's styled confirm (bubble phase), which skips held requests
  document.addEventListener('htmx:confirm', holdWhileBusy, true);
  document.addEventListener('htmx:beforeRequest', onBeforeRequest);
  document.addEventListener('htmx:afterRequest', onAfterRequest);
  document.addEventListener('htmx:afterSettle', onSettled);
  document.addEventListener('htmx:afterSwap', onAfterSwap);
  document.addEventListener('htmx:beforeOnLoad', onBeforeOnLoad);
  document.addEventListener('click', onClick);
  document.addEventListener('input', onInput);
  document.addEventListener('change', onEdit);
  window.addEventListener('beforeunload', onBeforeUnload);
  forgetPairParam();
}
