/**
 * Admin console live layer (architecture §11.5; ticket F2a). Loaded as an ES module by every admin
 * page (web/pages/admin/_shell.py page_tail); without the dashboard markup it only keeps the LIVE pill
 * and the sidebar's Devices badge current, plus the behaviour every admin page shares:
 *
 * - Styled confirm: elements with hx-confirm get the page's <dialog id="confirm-dialog">
 *   (_shell.ConfirmDialog) instead of window.confirm(); data-confirm-title, data-confirm-ok and
 *   data-confirm-no name its title and two buttons, data-confirm-tone="primary" makes OK a primary
 *   instead of a danger button (_common.confirm_attrs). A page script may hold the request first by
 *   cancelling htmx:confirm in the capture phase (admin-config.js does while an edit is in flight).
 * - Failed htmx requests that brought no toast of their own (no HX-Trigger) show one (403, 404, 413,
 *   429, 5xx, network); a lost session never gets here: the server answers it with HX-Redirect.
 *
 * The dashboard's live layer:
 *
 * - One LiveSocket (./live.js, shared with the kiosk) to /ws/admin, `terminalRedirect: "/login"`
 *   (4401/4403 or an `error` frame: the session is gone). `hello` after every (re)connect is answered
 *   with a `snapshot` (all control states, device health with detail) and `presence`.
 * - LIVE pill: "LIVE" while the socket is open, "OFFLINE" after it drops (until it is open again).
 *   While offline, at most one "not connected" toast per outage; after 1.5 s (when admin.css shows
 *   the offline banner and dims the cards) the live controls go `inert` until the socket is back.
 * - Health cards: status pill, detail line, the current recent-health segment (worst status seen in
 *   the slot) and a new segment every `slotSeconds` of server time; the Simulate switch follows the
 *   simulated device; the sidebar Devices badge counts devices that need attention.
 * - Live controls: scene pickers, horizontal sliders (static/js/slider.js; `slider:input` sends
 *   `set`, server updates arrive as `slider:update`) and Mute buttons, all sent as `cmd` messages.
 *   A scene option the wall panel asks to hold (its button has `data-confirm`, e.g. "Off") is
 *   confirmed in the dialog first, so one stray click cannot black out the room.
 *   Commands are never queued: when the socket is not open the click is refused with a toast. Failed
 *   and no-op acks (selecting the scene that is already active) re-render the control from the last
 *   server state, so no optimistic mark is ever left behind.
 * - A level whose value is unknown (slider.js refuses blind relative drags) is set by clicking its
 *   track (or Home / End): an explicit absolute `set` at that point, after which it drags normally.
 * - Presence and audit messages fire `dash:presence` / `dash:audit` on <body>; the panels, activity
 *   and integrity cards re-render themselves through htmx (`hx-trigger="dash:… from:body"`). After a
 *   reconnect `dash:resync` also re-renders the live controls card (controls may have changed).
 * - Narrow screens: the sidebar is a scrolling strip; the current page is scrolled into view and the
 *   strip's edges fade where more links are hidden.
 *
 * CSP: no inline code; styles only through classes (slider.js owns its custom properties).
 */
import { LiveSocket } from './live.js';

const SVG_NS = 'http://www.w3.org/2000/svg';
const DEFAULT_HEALTH = Object.freeze({
  online: { tone: 'ok', icon: 'check-circle', word: 'Online' },
  degraded: { tone: 'warn', icon: 'alert-triangle', word: 'Degraded' },
  offline: { tone: 'danger', icon: 'wifi-off', word: 'Offline' },
  error: { tone: 'danger', icon: 'x-circle', word: 'Error' },
  unknown: { tone: 'off', icon: 'circle-dashed', word: 'Connecting' },
  disabled: { tone: 'off', icon: 'circle-dashed', word: 'Disabled' },
});
const BAR_CLASS = Object.freeze({
  online: 'ok', degraded: 'warn', offline: 'bad', error: 'bad', unknown: 'off', disabled: 'off',
});
const BAR_RANK = Object.freeze({ none: 0, ok: 1, off: 2, warn: 3, bad: 4 });
const ACK_TIMEOUT_MS = 6000;
const OFFLINE_INERT_MS = 1500;
export const UNKNOWN_LEVEL_NOTE = 'No value yet · click the track to set it';

// ------------------------------------------------------------------ shared by every admin page
/** The toast text for a failed htmx request (status 0 = network error). */
export function errorMessage(status) {
  if (status === 0) return 'The server could not be reached. Check the connection and try again.';
  if (status === 401 || status === 303) return 'Your session ended. Sign in again.';
  if (status === 403) return "You don't have permission to do that.";
  if (status === 404) return 'That item no longer exists. Reload the page.';
  if (status === 413) return 'That is too large to upload.';
  if (status === 429) return 'Too many attempts. Wait a moment and try again.';
  if (status >= 500) return `Something went wrong on the server (${status}). Try again.`;
  return `The request failed (${status}).`;
}

function emitToast(doc, message, kind = 'error') {
  doc.dispatchEvent(new CustomEvent('toast', { detail: { message, kind } }));
}

/**
 * Ask in the page's confirm dialog; resolves true for OK. `options` is the trigger's dataset
 * (confirmTitle, confirmOk, confirmNo, confirmTone). Falls back to window.confirm() without the dialog.
 */
export function askConfirm(doc, question, options = {}) {
  const dialog = doc.getElementById('confirm-dialog');
  if (!dialog || typeof dialog.showModal !== 'function') {
    return Promise.resolve(Boolean(doc.defaultView?.confirm?.(question)));
  }
  const tone = options.confirmTone === 'primary' ? 'primary' : 'danger';
  const title = dialog.querySelector('[data-confirm-title]');
  const text = dialog.querySelector('[data-confirm-text]');
  const ok = dialog.querySelector('[data-confirm-ok]');
  const cancel = dialog.querySelector('[data-confirm-cancel]');
  if (title) title.textContent = options.confirmTitle || 'Are you sure?';
  if (text) text.textContent = question;
  if (cancel) cancel.textContent = options.confirmNo || 'Cancel';
  if (ok) {
    ok.textContent = options.confirmOk || 'Confirm';
    ok.classList.toggle('btn-danger', tone !== 'primary');
    ok.classList.toggle('btn-primary', tone === 'primary');
  }
  dialog.classList.toggle('is-primary', tone === 'primary');
  return new Promise((resolve) => {
    let answered = false;
    const finish = (value) => {
      if (answered) return;
      answered = true;
      ok?.removeEventListener('click', onOk);
      cancel?.removeEventListener('click', onCancel);
      dialog.removeEventListener('close', onClose);
      if (dialog.open) dialog.close();
      resolve(value);
    };
    const onOk = () => finish(true);
    const onCancel = () => finish(false);
    const onClose = () => finish(false);
    ok?.addEventListener('click', onOk);
    cancel?.addEventListener('click', onCancel);
    dialog.addEventListener('close', onClose);
    dialog.showModal();
    (tone === 'primary' ? ok : cancel)?.focus();
  });
}

/** htmx:confirm (bubble phase): the styled dialog instead of window.confirm(). */
export function onHtmxConfirm(event) {
  const detail = event?.detail ?? {};
  if (event.defaultPrevented || !detail.question) return; // held by a page script, or nothing to ask
  event.preventDefault();
  const elt = detail.elt;
  const trigger = elt && typeof elt.closest === 'function' ? elt.closest('[hx-confirm]') ?? elt : null;
  askConfirm(trigger?.ownerDocument ?? document, detail.question, trigger?.dataset ?? {}).then((yes) => {
    if (yes) detail.issueRequest(true);
  });
}

/** htmx:responseError: a toast unless the server sent its own (HX-Trigger). */
export function onHtmxError(event, doc = document) {
  const xhr = event?.detail?.xhr;
  if (xhr?.getResponseHeader?.('HX-Trigger')) return;
  emitToast(doc, errorMessage(xhr?.status ?? 0));
}

const SHARED_BOUND = Symbol.for('automation_server.admin.shared_bound');
if (typeof document !== 'undefined' && !globalThis[SHARED_BOUND]) {
  globalThis[SHARED_BOUND] = true;
  document.addEventListener('htmx:confirm', onHtmxConfirm);
  document.addEventListener('htmx:responseError', (event) => onHtmxError(event));
  document.addEventListener('htmx:sendError', () => emitToast(document, errorMessage(0)));
}

// ------------------------------------------------------------------ helpers
/** Parse the page's JSON data block (never executed), with defaults for other admin pages. */
export function readConfig(doc = document) {
  const fallback = {
    build: '',
    ws: '/ws/admin',
    canOperate: false,
    slotSeconds: 30,
    sprite: doc.getElementById('toasts')?.dataset.sprite ?? '/static/icons/sprite.svg',
    health: DEFAULT_HEALTH,
    attention: ['degraded', 'error', 'offline'],
  };
  const el = doc.getElementById('dash-config');
  if (!el) return fallback;
  try {
    return { ...fallback, ...JSON.parse(el.textContent) };
  } catch {
    return fallback;
  }
}

/** ws:// or wss:// URL for a same-origin path. */
export function socketUrl(path, loc = location) {
  const scheme = loc.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${scheme}//${loc.host}${path}`;
}

/** The more severe of two bar classes. */
export function worseBar(a, b) {
  return (BAR_RANK[b] ?? 0) >= (BAR_RANK[a] ?? 0) ? b : a;
}

/** Status line under a control, mirroring dashboard._note(): [text, tone]. */
export function controlNote(state, broken = false, kind = '') {
  if (broken) return ['Needs setup', 'warn'];
  if (!state) return ['', ''];
  if (!state.available) return ['Device offline', 'warn'];
  if (kind === 'level' && (state.value === null || state.value === undefined)) return [UNKNOWN_LEVEL_NOTE, 'muted'];
  if (state.status === 'error') return [state.error || 'Not confirmed by the device', 'warn'];
  if (state.error) return [state.error, 'warn']; // sent, but not completely
  if (state.status === 'assumed') return ['Assumed · no read-back', 'muted'];
  return ['', ''];
}

/**
 * True when a control's Re-send on the dashboard is disabled (for a scene group this mirrors
 * live.scene_resend_disabled; the panel's advanced page has its own rule): not usable, nothing to
 * re-send yet, or a confirmed scene, which is never re-pulsed (a toggle would turn it off) unless its
 * drivers re-apply a look harmlessly (`reapply`, the item's data-reapply).
 */
export function resendDisabled(state, { usable = false, sceneGroup = false, reapply = false } = {}) {
  const confirmedScene = sceneGroup && state.status === 'confirmed' && !reapply;
  return !usable || state.value === null || confirmedScene;
}

function sel(value) {
  return globalThis.CSS?.escape ? CSS.escape(value) : String(value).replace(/["\\]/g, '\\$&');
}

/**
 * The level (0..1) under a pointer on a horizontal slider: the track spans `--pad`..width-`--pad`
 * (components.css .slider-h), snapped to `data-grid` (x32: 1023 steps) and never above `data-cap`.
 */
export function levelAt(slider, clientX) {
  const track = slider.querySelector('.slider-track') ?? slider;
  const rect = track.getBoundingClientRect();
  const view = slider.ownerDocument?.defaultView;
  const pad = view ? parseFloat(view.getComputedStyle(slider).getPropertyValue('--pad')) || 0 : 0;
  const span = rect.width - 2 * pad;
  if (!(span > 0)) return null;
  let v = Math.min(1, Math.max(0, (clientX - rect.left - pad) / span));
  const grid = Number(slider.dataset.grid) || (slider.dataset.display === 'x32_db' ? 1023 : 0);
  if (grid > 0) v = Math.floor(v * grid + 0.5) / grid;
  const cap = slider.dataset.cap ? Number(slider.dataset.cap) : 1;
  if (Number.isFinite(cap) && v > cap) v = grid > 0 ? Math.floor(cap * grid + 1e-6) / grid : cap;
  return v;
}

class AdminLive {
  constructor(doc = document) {
    this.doc = doc;
    this.config = readConfig(doc);
    this.health = new Map();
    this.states = new Map();
    this.pending = new Map();
    this.nextId = 1;
    this.snapshots = 0;
    this.offset = 0;
    this.socket = null;
    this.ticker = null;
    this.offlineTimer = null;
    this.warnedOffline = false;
  }

  // ---------------------------------------------------------------- lifecycle
  start() {
    this.socket = new LiveSocket(socketUrl(this.config.ws), {
      hello: () => ({ type: 'hello', build: this.config.build }),
      onMessage: (msg) => this.onMessage(msg),
      onStatus: (status) => this.onStatus(status),
      buildId: this.config.build || undefined,
      terminalRedirect: '/login',
    });
    this.bind();
    this.revealNav();
    this.socket.start();
    this.ticker = setInterval(() => this.tick(), 1000);
  }

  /** Narrow screens: keep the current page visible in the scrolling nav strip; fade hidden edges. */
  revealNav() {
    const nav = this.doc.querySelector('.sidebar-nav');
    if (!nav) return;
    const edges = () => {
      const more = nav.scrollWidth - nav.clientWidth > 2;
      nav.classList.toggle('has-more-start', more && nav.scrollLeft > 2);
      nav.classList.toggle('has-more-end', more && nav.scrollLeft < nav.scrollWidth - nav.clientWidth - 2);
    };
    const current = nav.querySelector('.nav-link[aria-current="page"]');
    if (current && nav.scrollWidth > nav.clientWidth) {
      const left = current.getBoundingClientRect().left - nav.getBoundingClientRect().left + nav.scrollLeft;
      nav.scrollLeft = Math.max(0, left - (nav.clientWidth - current.offsetWidth) / 2);
    }
    edges();
    nav.addEventListener('scroll', edges, { passive: true });
    this.doc.defaultView?.addEventListener('resize', edges, { passive: true });
  }

  bind() {
    const doc = this.doc;
    doc.addEventListener('slider:input', (e) => {
      const slider = e.target;
      const control = e.detail?.control ?? slider?.dataset?.control;
      if (!control || !slider.closest?.('.lc')) return;
      this.send(control, 'set', Number(e.detail.value), null);
    });
    // Unknown levels: an explicit click (or Home/End) sets an absolute value. Capture phase, before
    // slider.js (which ignores input while unknown); once known, the same press drags normally.
    doc.addEventListener('pointerdown', (e) => {
      const slider = e.target instanceof Element ? e.target.closest('.lc [data-slider].is-unknown') : null;
      if (!slider || slider.getAttribute('aria-disabled') === 'true') return;
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      const value = levelAt(slider, e.clientX);
      if (value !== null) this.setBlind(slider, value);
    }, true);
    doc.addEventListener('keydown', (e) => {
      const slider = e.target instanceof Element ? e.target.closest('.lc [data-slider].is-unknown') : null;
      if (!slider || slider.getAttribute('aria-disabled') === 'true' || (e.key !== 'Home' && e.key !== 'End')) return;
      e.preventDefault();
      const cap = slider.dataset.cap ? Number(slider.dataset.cap) : 1;
      this.setBlind(slider, e.key === 'Home' ? 0 : Number.isFinite(cap) ? cap : 1);
    }, true);
    doc.addEventListener('click', (e) => {
      const target = e.target instanceof Element ? e.target : null;
      const seg = target?.closest('.lc-seg .seg-btn');
      if (seg && !seg.disabled) {
        const item = seg.closest('.lc-item');
        if (item?.dataset.control && seg.dataset.option) {
          // Re-selecting the active scene is a no-op on the server: no optimistic pending mark.
          const already = seg.getAttribute('aria-pressed') === 'true' && !seg.classList.contains('is-pending');
          if (seg.dataset.confirm && !already) {
            // the wall panel holds this option to confirm it: ask first here
            askConfirm(this.doc, seg.dataset.confirm, seg.dataset).then((yes) => {
              if (yes && !seg.disabled && seg.isConnected) this.select(item.dataset.control, seg, false);
            });
          } else {
            this.select(item.dataset.control, seg, already);
          }
        }
        return;
      }
      const mute = target?.closest('.lc [data-mute]');
      if (mute && !mute.disabled && mute.dataset.control) {
        this.send(mute.dataset.control, 'set', mute.getAttribute('aria-pressed') !== 'true', mute);
      }
    });
  }

  /** Send a scene selection and mark the option pending (not when it is the active one already). */
  select(control, seg, already) {
    if (this.send(control, 'select', seg.dataset.option, seg) && !already) {
      for (const b of seg.parentElement.querySelectorAll('.seg-btn')) b.classList.toggle('is-pending', b === seg);
    }
  }

  /** Send an absolute level for a slider whose value is unknown, and show it at once. */
  setBlind(slider, value) {
    const control = slider.dataset.control;
    if (!control || !this.send(control, 'set', value, null)) return;
    slider.dispatchEvent(new CustomEvent('slider:update', { detail: { value, fromServer: false } }));
    const note = slider.closest('.lc-item')?.querySelector('.lc-note');
    if (note && note.textContent === UNKNOWN_LEVEL_NOTE) {
      note.textContent = '';
      note.className = 'lc-note';
    }
  }

  /** "connecting" changes nothing: retries must not make the pill flicker between states. */
  onStatus(status) {
    if (status === 'open') {
      this.setLive(true);
      this.setOffline(false);
    } else if (status === 'offline') {
      this.setLive(false);
      this.failPending();
      this.setOffline(true);
    }
  }

  /**
   * Offline from the first drop until the socket is open again — retries ("connecting") included, so
   * the banner never flickers — as `<html data-admin-live="off">` (admin.css shows the banner and dims
   * the cards after 1.5 s). The live controls stop taking input at the same moment.
   */
  setOffline(offline) {
    clearTimeout(this.offlineTimer);
    this.offlineTimer = null;
    this.doc.documentElement.dataset.adminLive = offline ? 'off' : 'on';
    const cards = () => [...this.doc.querySelectorAll('.lc')];
    if (offline) {
      this.offlineTimer = setTimeout(() => {
        for (const el of cards()) el.inert = true;
      }, OFFLINE_INERT_MS);
    } else {
      this.warnedOffline = false;
      for (const el of cards()) el.inert = false;
    }
  }

  setLive(on) {
    for (const pill of this.doc.querySelectorAll('.live-pill')) {
      pill.dataset.live = on ? 'on' : 'off';
      const label = pill.querySelector('.live-pill-label');
      if (label) label.textContent = on ? 'LIVE' : 'OFFLINE';
      pill.title = on ? 'Receiving live updates' : 'Live updates are not connected; reconnecting';
    }
  }

  toast(message, kind = 'info') {
    this.doc.dispatchEvent(new CustomEvent('toast', { detail: { message, kind } }));
  }

  // ---------------------------------------------------------------- messages
  onMessage(msg) {
    switch (msg?.type) {
      case 'snapshot':
        this.onSnapshot(msg);
        break;
      case 'state':
        this.applyState(msg.control, msg);
        break;
      case 'health':
        this.applyHealth(msg.device, msg.status, msg.detail ?? '');
        this.renderDevicesBadge();
        break;
      case 'ack':
        this.onAck(msg);
        break;
      case 'presence':
        this.doc.body?.dispatchEvent(new CustomEvent('dash:presence'));
        break;
      case 'audit':
        this.doc.body?.dispatchEvent(new CustomEvent('dash:audit'));
        break;
      default:
        break;
    }
  }

  onSnapshot(msg) {
    if (typeof msg.now === 'number') this.offset = msg.now - Date.now();
    this.states.clear(); // a snapshot replaces every seq baseline (live/protocol.py)
    for (const [id, st] of Object.entries(msg.state ?? {})) this.applyState(id, st, true);
    for (const [id, h] of Object.entries(msg.health ?? {})) this.applyHealth(id, h.status, h.detail ?? '');
    this.renderDevicesBadge();
    this.snapshots += 1;
    if (this.snapshots > 1) {
      // reconnected: the cards may have missed presence/audit/configuration changes while away
      this.doc.body?.dispatchEvent(new CustomEvent('dash:presence'));
      this.doc.body?.dispatchEvent(new CustomEvent('dash:audit'));
      this.doc.body?.dispatchEvent(new CustomEvent('dash:resync'));
    }
  }

  // ---------------------------------------------------------------- commands
  send(control, op, value, el) {
    if (!this.config.canOperate) return false;
    const id = this.nextId++;
    const sent = this.socket?.send({ type: 'cmd', id, control, op, value }) ?? false;
    if (!sent) {
      if (!this.warnedOffline) this.toast('Not connected to the server: nothing was sent.', 'warning');
      this.warnedOffline = true; // one toast per outage, not one per click or slider step
      this.restore(control);
      return false;
    }
    if (el) {
      el.setAttribute('aria-busy', 'true');
      const timer = setTimeout(() => this.settle(id), ACK_TIMEOUT_MS);
      this.pending.set(id, { control, el, timer });
    } else {
      this.pending.set(id, { control, el: null, timer: setTimeout(() => this.pending.delete(id), ACK_TIMEOUT_MS) });
    }
    return true;
  }

  settle(id) {
    const entry = this.pending.get(id);
    if (!entry) return null;
    this.pending.delete(id);
    clearTimeout(entry.timer);
    entry.el?.removeAttribute('aria-busy');
    return entry;
  }

  failPending() {
    for (const id of [...this.pending.keys()]) {
      const entry = this.settle(id);
      if (entry) this.restore(entry.control);
    }
  }

  onAck(msg) {
    const entry = this.settle(msg.id);
    if (msg.ok) {
      // A no-op (the scene was already active) publishes no state: undo any optimistic mark here.
      if (entry && msg.noop) this.restore(entry.control);
      // Sent, but not completely (a look that could not be stopped, a device that missed it).
      else if (msg.error) this.toast(msg.error, 'warning');
      return;
    }
    if (msg.code !== 'rate') this.toast(msg.error || 'The command was not carried out.', 'error');
    if (entry) this.restore(entry.control);
  }

  /** Re-render a control from the last server state (undo an optimistic mark). */
  restore(control) {
    const st = this.states.get(control);
    if (st) this.applyState(control, st, true);
    else for (const b of this.doc.querySelectorAll(`.lc-item[data-control="${sel(control)}"] .seg-btn.is-pending`)) b.classList.remove('is-pending');
  }

  // ---------------------------------------------------------------- control state
  applyState(id, st, force = false) {
    if (!id || !st) return;
    const prev = this.states.get(id);
    if (!force && prev && typeof st.seq === 'number' && st.seq < prev.seq) return; // stale
    const state = {
      value: st.value ?? null,
      status: st.status ?? 'unknown',
      available: st.available !== false,
      error: st.error ?? null,
      seq: st.seq ?? 0,
    };
    this.states.set(id, state);
    const key = sel(id);
    for (const item of this.doc.querySelectorAll(`.lc-item[data-control="${key}"]`)) this.renderItem(item, state);
    for (const btn of this.doc.querySelectorAll(`.lc [data-mute][data-control="${key}"]`)) this.renderMute(btn, state);
    for (const item of this.doc.querySelectorAll(`.lc-item[data-mute-control="${key}"]`)) {
      const muted = state.value === true;
      item.classList.toggle('is-muted', muted);
      item.querySelector('[data-slider]')?.dispatchEvent(new CustomEvent('slider:update', { detail: { muted } }));
    }
  }

  canUse(state, item) {
    return this.config.canOperate && state.available && !item?.dataset.broken;
  }

  renderItem(item, state) {
    item.dataset.status = state.status;
    const usable = this.canUse(state, item);
    const kind = item.dataset.kind;
    if (kind === 'scene_group') {
      for (const btn of item.querySelectorAll('.lc-seg .seg-btn')) {
        const active = btn.dataset.option === state.value;
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        btn.classList.toggle('is-pending', active && state.status === 'pending');
        btn.classList.toggle('is-assumed', active && state.status === 'assumed');
        btn.disabled = !usable;
      }
    } else if (kind === 'level') {
      const value = typeof state.value === 'number' ? state.value : null;
      item.querySelector('[data-slider]')?.dispatchEvent(
        new CustomEvent('slider:update', { detail: { value, fromServer: true, disabled: !usable } }),
      );
    }
    const resend = item.querySelector('.lc-resend');
    if (resend) {
      resend.disabled = resendDisabled(state, {
        usable: Boolean(usable),
        sceneGroup: kind === 'scene_group',
        reapply: item.dataset.reapply === 'true',
      });
    }
    const note = item.querySelector('.lc-note');
    if (note) {
      const [text, tone] = controlNote(state, Boolean(item.dataset.broken), kind);
      note.textContent = text;
      note.className = tone ? `lc-note is-${tone}` : 'lc-note';
    }
  }

  renderMute(btn, state) {
    const muted = state.value === true;
    btn.setAttribute('aria-pressed', muted ? 'true' : 'false');
    btn.classList.toggle('is-muted', muted);
    const label = btn.querySelector('.mute-label');
    if (label) label.textContent = muted ? 'MUTED' : 'Mute';
    const use = btn.querySelector('svg use');
    if (use) use.setAttribute('href', `${this.config.sprite}#${muted ? 'volume-x' : 'volume-2'}`);
    btn.disabled = !(this.config.canOperate && state.available);
  }

  // ---------------------------------------------------------------- device health
  icon(name, cls = 'icon') {
    const svg = this.doc.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', cls);
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const use = this.doc.createElementNS(SVG_NS, 'use');
    use.setAttribute('href', `${this.config.sprite}#${name}`);
    svg.append(use);
    return svg;
  }

  pill(status) {
    const shown = this.config.health[status] ?? this.config.health.unknown ?? DEFAULT_HEALTH.unknown;
    const span = this.doc.createElement('span');
    span.className = `pill pill-${shown.tone}`;
    span.dataset.status = status;
    if (shown.tone === 'ok') {
      const dot = this.doc.createElement('span');
      dot.className = 'dot';
      dot.setAttribute('aria-hidden', 'true');
      span.append(dot);
    } else {
      span.append(this.icon(shown.icon));
    }
    span.append(shown.word);
    return span;
  }

  applyHealth(device, status, detail) {
    if (!device || !status) return;
    this.health.set(device, status);
    const card = this.doc.querySelector(`.dash-hc[data-device="${sel(device)}"]`);
    if (!card) return;
    if (card.dataset.status !== status) {
      card.dataset.status = status;
      card.querySelector('.dash-hc-top .pill')?.replaceWith(this.pill(status));
      const name = card.querySelector('.dash-hc-name')?.textContent ?? device;
      const word = (this.config.health[status] ?? DEFAULT_HEALTH.unknown).word;
      card.setAttribute('aria-label', `${name}: ${word}`);
    }
    const line = card.querySelector('.dash-hc-detail');
    if (line) {
      line.classList.toggle('is-warn', Boolean(detail) && status !== 'online' && status !== 'unknown');
      const text = line.querySelector('.dash-detail-text');
      if (text) text.textContent = detail || line.dataset.idle || '';
    }
    const last = card.querySelector('.dash-upbar i:last-child');
    if (last) {
      const current = (last.className.match(/is-(\w+)/) ?? [])[1] ?? 'none';
      last.className = `is-${worseBar(current, BAR_CLASS[status] ?? 'off')}`;
    }
    const sw = card.querySelector('input[data-sim-online]');
    if (sw) sw.checked = !(status === 'offline' && /simulated/i.test(detail));
  }

  /** Advance every recent-health bar to the current server slot. */
  tick() {
    const slotMs = (this.config.slotSeconds || 30) * 1000;
    const slot = Math.floor((Date.now() + this.offset) / slotMs);
    for (const bar of this.doc.querySelectorAll('.dash-upbar[data-slot]')) {
      const shown = Number(bar.dataset.slot);
      if (!Number.isFinite(shown) || slot <= shown) continue;
      const device = bar.closest('.dash-hc')?.dataset.device;
      const status = device ? this.health.get(device) : undefined;
      const cls = status ? BAR_CLASS[status] ?? 'off' : 'none';
      for (let i = 0; i < Math.min(slot - shown, bar.children.length); i += 1) {
        bar.firstElementChild?.remove();
        const seg = this.doc.createElement('i');
        seg.className = `is-${cls}`;
        bar.append(seg);
      }
      bar.dataset.slot = String(slot);
    }
  }

  renderDevicesBadge() {
    const link = this.doc.querySelector('.nav-link[href="/admin/devices"]');
    if (!link || this.health.size === 0) return;
    const statuses = [...this.health.values()];
    const attention = statuses.filter((s) => this.config.attention.includes(s)).length;
    const severe = statuses.some((s) => s === 'offline' || s === 'error');
    const old = link.querySelector('.nav-count, .nav-flag');
    const badge = this.doc.createElement('span');
    if (attention) {
      const noun = attention === 1 ? 'device needs' : 'devices need';
      badge.className = severe ? 'nav-flag is-danger' : 'nav-flag';
      badge.title = `${attention} ${noun} attention`;
      const value = this.doc.createElement('span');
      value.setAttribute('aria-hidden', 'true');
      value.textContent = String(attention);
      const sr = this.doc.createElement('span');
      sr.className = 'sr-only';
      sr.textContent = ` (${badge.title})`;
      badge.append(this.icon('alert-triangle'), value, sr);
    } else {
      badge.className = 'nav-count';
      badge.textContent = String(statuses.length);
    }
    if (old) old.replaceWith(badge);
    else link.append(badge);
  }
}

if (typeof document !== 'undefined' && document.querySelector('.admin-shell')) {
  const live = new AdminLive(document);
  const boot = () => live.start();
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot, { once: true });
  else boot();
}
