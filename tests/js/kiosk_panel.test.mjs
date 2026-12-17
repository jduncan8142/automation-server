// Tests for static/js/panel.js (state application, optimistic commands and reverts) and
// static/js/idle.js (dim/sleep, return, activity, burn-in).

import assert from 'node:assert/strict';
import { test } from 'node:test';

import { BURN_OFFSETS, IdleController } from '../../src/automation_server/static/js/idle.js';
import { guardTap } from '../../src/automation_server/static/js/guard.js';
import { PanelApp, capHealth, commandsGoOut, deviceWarning, isFresh, mmss, spokenDuration, worstHealth } from '../../src/automation_server/static/js/panel.js';
import { TileGroup } from '../../src/automation_server/static/js/tiles.js';
import { Clock, FakeDocument, h, keyEvent, pointer } from './kiosk_fakes.mjs';

// ------------------------------------------------------------------ pure helpers
test('group chips show the worst live health', () => {
  assert.equal(worstHealth(['online', 'degraded']), 'degraded');
  assert.equal(worstHealth(['online', 'offline', 'degraded']), 'offline');
  assert.equal(worstHealth(['online', 'disabled']), 'online'); // disabled devices do not count
  assert.equal(worstHealth(['disabled']), 'disabled');
  assert.equal(worstHealth([]), 'unknown');
});

test('device warnings, seq freshness and countdown text', () => {
  assert.equal(deviceWarning('Console', 'offline'), 'Console is offline');
  assert.equal(deviceWarning('Console', 'online'), null);
  assert.equal(
    deviceWarning('QLC+ read-back', 'offline', true),
    "QLC+ read-back is offline — commands still go out, but the state shown can't be confirmed",
  );
  assert.equal(deviceWarning('QLC+ read-back', 'error', true), 'QLC+ read-back needs attention');
  assert.equal(commandsGoOut(['osc'], { osc: 'degraded' }), true);
  assert.equal(commandsGoOut(['osc'], {}), true); // still connecting: commands are sent
  for (const down of ['offline', 'error', 'disabled']) assert.equal(commandsGoOut(['osc'], { osc: down }), false);
  assert.equal(commandsGoOut(['osc', 'dmx'], { osc: 'offline', dmx: 'online' }), true);
  assert.equal(commandsGoOut([], {}), false);
  assert.equal(commandsGoOut(undefined, {}), false);
  assert.equal(isFresh({ seq: 5 }, 4), false);
  assert.equal(isFresh({ seq: 5 }, 5), true);
  assert.equal(isFresh(undefined, 1), true);
  assert.equal(mmss(102), '1:42');
});

// ------------------------------------------------------------------ PanelApp
const MODEL = {
  slug: 'main',
  name: 'Main Room',
  section: 'main',
  build: 'b1',
  now: Date.now(),
  urls: {
    ws: '/ws/panel/main', main: '/panel/main', advanced: '/panel/main/advanced', kiosk: '/kiosk', lock: '/panel/main/lock',
    resync: '/panel/main/resync',
  },
  settings: { dim_after_s: 120, idle_return_s: 300 },
  elevation: { active: false, expires_in: null },
  controls: {
    'room.lights': { kind: 'scene_group', label: 'Lights', offline: 'Lights offline', broken: false,
      options: [{ key: 'full', label: 'Full' }, { key: 'off', label: 'Off', confirm: 'hold' }] },
    'room.volume': { kind: 'level', label: 'Volume', display: 'x32_db', broken: false },
    'room.mute': { kind: 'mute', label: 'Mute', broken: false },
  },
  placements: [{ control: 'room.lights', label: 'Lights' }, { control: 'room.volume', label: 'Volume', cap: 0.75, mute: 'room.mute' }],
  devices: { lights: { name: 'Lighting', group: 'Lights' }, audio: { name: 'Console', group: 'Sound' } },
  state: {
    'room.lights': { value: null, status: 'unknown', available: true, seq: 10 },
    'room.volume': { value: 0.5, status: 'confirmed', available: true, seq: 10 },
    'room.mute': { value: false, status: 'confirmed', available: true, seq: 10 },
  },
  health: { lights: 'online', audio: 'online' },
  presentation: {
    online: { icon: 'check-circle', word: 'Online' },
    offline: { icon: 'wifi-off', word: 'Offline' },
    degraded: { icon: 'alert-triangle', word: 'Degraded' },
    unknown: { icon: 'circle-dashed', word: 'Connecting' },
  },
  sprite: '/static/icons/sprite.svg',
};

class FakeLive {
  constructor() {
    this.sent = [];
    this.open = true;
  }
  send(msg) {
    if (!this.open) return false;
    this.sent.push(msg);
    return true;
  }
}

function page(section = 'main', { mods = {}, fetch, extra, tweak } = {}) {
  const doc = new FakeDocument();
  const tile = (key) =>
    h(doc, 'button', { class: 'tile', 'data-tile': true, 'data-control': 'room.lights', 'data-option': key },
      h(doc, 'span', { 'data-tile-state': true }));
  const scenes = h(doc, 'section', { 'data-scene-group': 'room.lights' }, h(doc, 'div', { class: 'tiles' }, tile('full'), tile('off')));
  const slider = h(doc, 'div', { 'data-slider': true, 'data-control': 'room.volume', role: 'slider' });
  const mute = h(doc, 'button', { class: 'mute-btn', 'data-mute': true, 'data-control': 'room.mute', 'aria-pressed': 'false' },
    h(doc, 'svg', {}, h(doc, 'use', { href: '/static/icons/sprite.svg?v=1#volume-2' })),
    h(doc, 'span', { class: 'mute-label' }, 'Mute'));
  const assumed = h(doc, 'span', { 'data-assumed': 'room.volume', hidden: true }, 'Assumed');
  const card = h(doc, 'section', { 'data-level-card': true, 'data-control': 'room.volume', 'data-mute': 'room.mute' }, assumed, slider, mute);
  const chip = (devices) => h(doc, 'span', { class: 'chip', 'data-devices': devices, 'data-status': 'online' },
    h(doc, 'svg', {}, h(doc, 'use', { href: 'sprite#check-circle' })), h(doc, 'span', { class: 'chip-state' }, 'Online'));
  const status = h(doc, 'div', { class: 'kiosk-status' }, chip('lights'), chip('audio'));
  const conn = h(doc, 'span', { class: 'kiosk-conn', 'data-conn': 'connecting' }, h(doc, 'span', { class: 'kiosk-conn-label' }, 'Connecting…'));
  doc.body.append(status, scenes, card, conn);
  extra?.(doc);
  const updates = [];
  slider.addEventListener('slider:update', (e) => updates.push(e.detail));
  const toasts = [];
  doc.addEventListener('toast', (e) => toasts.push(e.detail));
  const location = { replaced: null, reloaded: 0, replace(u) { this.replaced = u; }, reload() { this.reloaded += 1; } };
  const model = structuredClone({ ...MODEL, section });
  tweak?.(model);
  const app = new PanelApp(model, { TileGroup, ...mods }, doc, { location, fetch });
  app.live = new FakeLive();
  app.mount();
  return { doc, app, slider, mute, card, assumed, status, conn, updates, toasts, location, tile: (k) => scenes.querySelector(`[data-option="${k}"]`) };
}

test('mount renders the embedded state into tiles, sliders and mutes', () => {
  const { updates, mute, tile } = page();
  assert.deepEqual(updates.filter((u) => 'value' in u).at(-1), { value: 0.5, fromServer: true, disabled: false });
  assert.deepEqual(updates.filter((u) => 'muted' in u).at(-1), { muted: false });
  assert.equal(mute.getAttribute('aria-pressed'), 'false');
  assert.equal(tile('full').getAttribute('aria-pressed'), 'false');
});

test('a tile tap sends select and shows "Sending…" until the server answers', () => {
  const { app, tile } = page();
  tile('full').click();
  assert.deepEqual(app.live.sent, [{ control: 'room.lights', op: 'select', value: 'full', type: 'cmd', id: 1 }]);
  assert.ok(tile('full').classList.contains('is-pending'));
  app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'pending', available: true, seq: 11 });
  app.onMessage({ type: 'ack', id: 1, ok: true, applied: 'full', noop: false });
  app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'confirmed', available: true, seq: 12 });
  assert.ok(tile('full').classList.contains('is-active') && !tile('full').classList.contains('is-pending'));
  app.onMessage({ type: 'state', control: 'room.lights', value: null, status: 'confirmed', available: true, seq: 11 }); // stale
  assert.ok(tile('full').classList.contains('is-active'));
});

test('a refused command reverts and says why', () => {
  const { app, tile, toasts } = page();
  tile('full').click();
  app.onMessage({ type: 'ack', id: 1, ok: false, error: 'Lights offline', code: 'unavailable' });
  assert.ok(!tile('full').classList.contains('is-pending'));
  assert.deepEqual(toasts.at(-1), { message: 'Lights offline', kind: 'error', timeout: 5000 });
});

test('a noop ack restores the shown state (no state message follows)', () => {
  const { app, tile } = page();
  app.select('room.lights', 'full');
  assert.ok(tile('full').classList.contains('is-pending'));
  app.onMessage({ type: 'ack', id: 1, ok: true, applied: 'full', noop: true });
  assert.ok(!tile('full').classList.contains('is-pending'));
});

test('a repeat tap re-applies the look when the model allows it, and an incomplete send warns', () => {
  const plain = page();
  plain.app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'confirmed', available: true, seq: 11 });
  plain.tile('full').click();
  assert.deepEqual(plain.app.live.sent, [], 'no reapply in the model: a repeat tap only nudges');

  const { app, tile, toasts } = page('main', { tweak: (model) => { model.controls['room.lights'].reapply = true; } });
  app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'confirmed', available: true, seq: 11 });
  tile('full').click();
  assert.deepEqual(app.live.sent, [{ control: 'room.lights', op: 'select', value: 'full', type: 'cmd', id: 1 }]);
  app.onMessage({ type: 'ack', id: 1, ok: true, applied: 'full', noop: false, error: 'Look applied, but these could not be stopped: Off' });
  assert.deepEqual(toasts.at(-1), { message: 'Lights: Look applied, but these could not be stopped: Off', kind: 'warning', timeout: 5000 });
});

test('offline taps never fail silently', () => {
  const { app, tile, toasts } = page();
  app.live.open = false;
  tile('full').click();
  assert.equal(toasts.at(-1).kind, 'warning');
  assert.match(toasts.at(-1).message, /Not connected/);
  assert.ok(!tile('full').classList.contains('is-pending'));
});

test('mute sends the opposite of what is shown (never toggle) and dims the paired fader', () => {
  const { app, mute, card, updates } = page();
  mute.click();
  assert.deepEqual(app.live.sent.at(-1), { control: 'room.mute', op: 'set', value: true, type: 'cmd', id: 1 });
  assert.equal(mute.getAttribute('aria-pressed'), 'true');
  assert.equal(mute.querySelector('.mute-label').textContent, 'MUTED');
  assert.ok(mute.querySelector('use').getAttribute('href').endsWith('#volume-x'));
  assert.ok(card.classList.contains('is-muted'));
  assert.deepEqual(updates.at(-1), { muted: true });
  app.onMessage({ type: 'ack', id: 1, ok: false, error: 'Mute offline', code: 'unavailable' });
  assert.equal(mute.getAttribute('aria-pressed'), 'false');
});

test('slider input sends set; a refusal pushes the server value back', () => {
  const { app, doc, slider, updates } = page();
  slider.dispatchEvent(new CustomEvent('slider:input', { bubbles: true, detail: { control: 'room.volume', value: 0.6 } }));
  assert.deepEqual(app.live.sent.at(-1), { control: 'room.volume', op: 'set', value: 0.6, type: 'cmd', id: 1 });
  app.onMessage({ type: 'ack', id: 1, ok: false, error: 'Volume offline', code: 'unavailable' });
  assert.deepEqual(updates.at(-1), { value: 0.5, fromServer: true, disabled: false });
  assert.ok(doc);
});

test('assumed and unavailable states show', () => {
  const { app, assumed, card, updates } = page();
  app.onMessage({ type: 'state', control: 'room.volume', value: 0.4, status: 'assumed', available: true, seq: 20 });
  assert.equal(assumed.hidden, false);
  assert.equal(assumed.textContent, 'Assumed');
  app.onMessage({ type: 'state', control: 'room.volume', value: 0.4, status: 'error', available: false, seq: 21, error: 'Not confirmed' });
  assert.equal(assumed.textContent, 'Not confirmed');
  assert.ok(card.classList.contains('is-unavailable'));
  assert.deepEqual(updates.at(-1), { value: 0.4, fromServer: true, disabled: true });
});

test('a snapshot replaces every baseline, even with lower seqs', () => {
  const { app, updates } = page();
  app.onMessage({ type: 'snapshot', build: 'b1', now: Date.now(), state: {
    'room.volume': { value: 0.2, status: 'confirmed', available: true, seq: 3 },
  }, health: {}, elevation: { active: false } });
  assert.deepEqual(updates.filter((u) => 'value' in u).at(-1), { value: 0.2, fromServer: true, disabled: false });
  app.onMessage({ type: 'state', control: 'room.volume', value: 0.3, status: 'confirmed', available: true, seq: 4 });
  assert.deepEqual(updates.at(-1), { value: 0.3, fromServer: true, disabled: false });
});

test('health messages update the group chips', () => {
  const { app, status } = page();
  app.onMessage({ type: 'health', device: 'audio', status: 'degraded', detail: '' });
  const sound = status.querySelector('[data-devices="audio"]');
  assert.equal(sound.dataset.status, 'degraded');
  assert.equal(sound.querySelector('.chip-state').textContent, 'Degraded');
  assert.ok(sound.querySelector('use').getAttribute('href').endsWith('#alert-triangle'));
});

test('a feedback-only device never makes its group chip say "Offline" (Wave 4 F10)', () => {
  assert.equal(capHealth('offline'), 'degraded');
  assert.equal(capHealth('error'), 'degraded');
  assert.equal(capHealth('online'), 'online');
  assert.equal(capHealth('disabled'), 'disabled');
  const extra = (doc) => {
    const chip = h(doc, 'span', { class: 'chip', 'data-devices': 'qlc_osc qlc_ws', 'data-capped': 'qlc_ws', 'data-status': 'online' },
      h(doc, 'svg', {}, h(doc, 'use', { href: 'sprite#check-circle' })), h(doc, 'span', { class: 'chip-state' }, 'Online'));
    doc.querySelector('.kiosk-status').append(chip);
  };
  const { app, status } = page('main', { extra });
  const lights = status.querySelector('[data-devices="qlc_osc qlc_ws"]');
  app.onMessage({ type: 'health', device: 'qlc_osc', status: 'degraded', detail: '' });
  app.onMessage({ type: 'health', device: 'qlc_ws', status: 'offline', detail: '' });
  assert.equal(lights.dataset.status, 'degraded'); // the read-back is down, commands still go out
  app.onMessage({ type: 'health', device: 'qlc_osc', status: 'offline', detail: '' });
  assert.equal(lights.dataset.status, 'offline'); // the command path itself is down
});

test('advanced page: an offline read-back says "commands still go out" only while its command peer is up (F10)', () => {
  const extra = (doc) => doc.body.append(h(doc, 'div', { class: 'adv-warnings', 'data-device-warnings': true }));
  const { app, doc } = page('advanced', { extra });
  app.model.devices = {
    qlc_osc: { name: 'QLC+ OSC', group: 'Lights', command_peers: [] },
    qlc_ws: { name: 'QLC+ read-back', group: 'Lights', command_peers: ['qlc_osc'] },
  };
  const warning = () => [...doc.querySelectorAll('.adv-warning')].map((el) => el.querySelector('span').textContent);
  app.onMessage({ type: 'health', device: 'qlc_osc', status: 'degraded', detail: '' });
  app.onMessage({ type: 'health', device: 'qlc_ws', status: 'offline', detail: '' });
  assert.deepEqual(warning(), [
    'QLC+ OSC: limited — changes may not be confirmed',
    "QLC+ read-back is offline — commands still go out, but the state shown can't be confirmed",
  ]);
  app.onMessage({ type: 'health', device: 'qlc_osc', status: 'offline', detail: '' }); // the command path is down too
  assert.deepEqual(warning(), ['QLC+ OSC is offline', 'QLC+ read-back is offline']);
  app.onMessage({ type: 'health', device: 'qlc_osc', status: 'disabled', detail: '' });
  assert.deepEqual(warning(), ['QLC+ read-back is offline']);
  app.onMessage({ type: 'health', device: 'qlc_osc', status: 'degraded', detail: '' }); // back: the wording follows live
  assert.match(warning().at(-1), /commands still go out/);
});

test('connection status drives the footer; offline drops pending commands', () => {
  const { app, conn, tile } = page();
  app.onStatus('open');
  assert.equal(conn.dataset.conn, 'connected');
  assert.equal(conn.querySelector('.kiosk-conn-label').textContent, 'Connected');
  tile('full').click();
  app.onStatus('offline');
  assert.equal(conn.dataset.conn, 'offline');
  assert.ok(!tile('full').classList.contains('is-pending'));
  app.onStatus('open');
});

test('advanced page: elevation end goes back to the main page; theme and reload', () => {
  const { app, location, doc } = page('advanced');
  const applied = [];
  doc.addEventListener('theme:apply', (e) => applied.push(e.detail.mode));
  app.onMessage({ type: 'theme', mode: 'light' });
  assert.deepEqual(applied, ['light']);
  app.onMessage({ type: 'elevation', active: false });
  assert.equal(location.replaced, '/panel/main');
  app.onMessage({ type: 'reload' });
  assert.equal(location.reloaded, 1);
});

test('main page ignores elevation ends', () => {
  const { app, location } = page('main');
  app.onMessage({ type: 'elevation', active: false });
  assert.equal(location.replaced, null);
});

test('countdown is spoken with correct plurals', () => {
  assert.equal(spokenDuration(117), '1 minute 57 seconds');
  assert.equal(spokenDuration(121), '2 minutes 1 second');
  assert.equal(spokenDuration(120), '2 minutes');
  assert.equal(spokenDuration(45), '45 seconds');
  assert.equal(spokenDuration(0), '0 seconds');
});

test('a double tap on Mute sends one command', () => {
  const { app, mute } = page('main', { mods: { guardTap } });
  mute.click();
  mute.click(); // the second tap lands within 600 ms
  assert.equal(app.live.sent.length, 1);
  assert.deepEqual(app.live.sent[0], { control: 'room.mute', op: 'set', value: true, type: 'cmd', id: 1 });
});

test('Re-send sends one force_select per tap and stays disabled until its ack', () => {
  const extra = (doc) => {
    doc.body.append(h(doc, 'button', { class: 'btn btn-resend', 'data-resend': 'room.lights' }, 'Re-send'));
  };
  const { app, doc, toasts } = page('advanced', { extra });
  const btn = doc.querySelector('[data-resend]');
  app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'confirmed', available: true, seq: 10 });
  assert.equal(btn.disabled, true, 'a confirmed look is never re-pulsed (a second pulse toggles it off)');
  app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'assumed', available: true, seq: 11 });
  assert.equal(btn.disabled, false);
  btn.click();
  assert.deepEqual(app.live.sent.at(-1), { control: 'room.lights', op: 'force_select', value: 'full', type: 'cmd', id: 1 });
  assert.equal(btn.disabled, true, 'disabled while its pulse is in flight');
  btn.disabled = false; // even a forced second tap does not pulse again before the ack
  btn.click();
  assert.equal(app.live.sent.length, 1);
  app.onMessage({ type: 'ack', id: 1, ok: true, applied: 'full', noop: false });
  assert.equal(btn.disabled, false);
  assert.equal(toasts.at(-1).kind, 'success');
  btn.click(); // the server refuses a look it already confirms: an info toast, not "Re-sent"
  app.onMessage({ type: 'ack', id: 2, ok: true, applied: 'full', noop: true, error: 'Already active (confirmed by the device)' });
  assert.equal(toasts.at(-1).kind, 'info');
  assert.match(toasts.at(-1).message ?? toasts.at(-1).text ?? '', /already on/);
});

test('Re-send stays disabled while a look this placement does not show is active', () => {
  const extra = (doc) => {
    doc.body.append(h(doc, 'button', { class: 'btn btn-resend', 'data-resend': 'room.lights' }, 'Re-send'));
  };
  const { app, doc } = page('advanced', { extra });
  const btn = doc.querySelector('[data-resend]');
  app.onMessage({ type: 'state', control: 'room.lights', value: 'half', status: 'assumed', available: true, seq: 11 });
  assert.equal(btn.disabled, true, 'the server would refuse it (forbidden)');
  app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'assumed', available: true, seq: 12 });
  assert.equal(btn.disabled, false);
});

test('the hidden-look sentinel keeps Re-send disabled and reaches the tile group', () => {
  const extra = (doc) => {
    doc.body.append(h(doc, 'button', { class: 'btn btn-resend', 'data-resend': 'room.lights' }, 'Re-send'));
  };
  const { app, doc } = page('advanced', { extra });
  const btn = doc.querySelector('[data-resend]');
  app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'assumed', available: true, seq: 11 });
  assert.equal(btn.disabled, false);
  app.onMessage({ type: 'state', control: 'room.lights', value: null, other: true, status: 'assumed', available: true, seq: 12 });
  assert.equal(btn.disabled, true, 'a look this placement hides is live: nothing of ours to re-send');
  assert.equal(app.state.get('room.lights').other, true);
  app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'error', mixed: true, available: true, seq: 13 });
  assert.equal(app.state.get('room.lights').mixed, true);
  assert.equal(app.state.get('room.lights').other, false);
});

test('a no-op select with a reason says why (a running look on a toggle path is never pulsed)', () => {
  const { app, tile, toasts } = page();
  app.onMessage({ type: 'state', control: 'room.lights', value: 'full', status: 'error', mixed: true, available: true, seq: 11 });
  tile('off').click();
  assert.deepEqual(app.live.sent.at(-1), { control: 'room.lights', op: 'select', value: 'off', type: 'cmd', id: 1 });
  app.onMessage({ type: 'ack', id: 1, ok: true, applied: 'off', noop: true, error: 'That look is already on' });
  assert.equal(toasts.at(-1).kind, 'info');
  assert.match(toasts.at(-1).message, /That look is already on/);
  assert.ok(!tile('off').classList.contains('is-pending'), 'its optimistic state is undone');
});

test('server values go only to the fader on screen, never to its hidden twin', () => {
  let twin;
  const twinUpdates = [];
  const extra = (doc) => {
    twin = h(doc, 'div', { 'data-slider': true, 'data-control': 'room.volume', role: 'slider' });
    twin.offsetParent = null; // display:none (the portrait twin in landscape)
    twin.addEventListener('slider:update', (e) => twinUpdates.push(e.detail));
    doc.querySelector('[data-level-card]').append(twin);
  };
  const { app, updates } = page('main', { extra });
  app.onMessage({ type: 'state', control: 'room.volume', value: 0.4, status: 'confirmed', available: true, seq: 20 });
  assert.deepEqual(updates.at(-1), { value: 0.4, fromServer: true, disabled: false });
  assert.ok(twinUpdates.every((u) => !('value' in u) && !('muted' in u)), 'the twin never writes the readout');
  assert.deepEqual(twinUpdates.at(-1), { fromServer: true, disabled: false }); // availability still follows
  delete twin.offsetParent; // rotated: the twin is on screen now and a re-render syncs it
  app.renderAll();
  assert.deepEqual(twinUpdates.filter((u) => 'value' in u).at(-1), { value: 0.4, fromServer: true, disabled: false });
  assert.deepEqual(twinUpdates.at(-1), { muted: false });
});

test('a command-only level starts operable at 0 and says "Not set"', () => {
  let out;
  const extra = (doc) => {
    out = h(doc, 'output', { id: 'ro-room-brightness', class: 'readout' },
      h(doc, 'span', { class: 'readout-value' }, '—'), h(doc, 'span', { class: 'readout-unit' }, ''));
    const slider = h(doc, 'div', { 'data-slider': true, 'data-control': 'room.brightness', 'data-readout': 'ro-room-brightness' });
    doc.body.append(h(doc, 'section', { 'data-level-card': true, 'data-control': 'room.brightness' }, out, slider));
  };
  const doc0 = page('advanced', { extra });
  const { app, doc } = doc0;
  app.model.controls['room.brightness'] = { kind: 'level', label: 'Brightness', display: 'percent', broken: false, feedback: false };
  const seen = [];
  const slider = doc.querySelector('[data-control="room.brightness"][data-slider]');
  slider.addEventListener('slider:update', (e) => seen.push(e.detail));
  app.renderControl('room.brightness');
  assert.deepEqual(seen.at(-1), { value: 0, fromServer: true, disabled: false }); // operable
  assert.equal(out.querySelector('.readout-value').textContent, 'Not set');
  assert.ok(out.classList.contains('is-unset'));
  slider.dispatchEvent(new CustomEvent('slider:input', { bubbles: true, detail: { control: 'room.brightness', value: 0.4 } }));
  assert.ok(!out.classList.contains('is-unset'));
  assert.deepEqual(app.live.sent.at(-1), { control: 'room.brightness', op: 'set', value: 0.4, type: 'cmd', id: 1 });
  app.onMessage({ type: 'state', control: 'room.brightness', value: 0.4, status: 'assumed', available: true, seq: 1 });
  assert.deepEqual(seen.at(-1), { value: 0.4, fromServer: true, disabled: false });
  // a read-back level with no value yet stays unknown (no blind levels)
  app.model.controls['room.volume'].feedback = true;
  app.state.set('room.volume', { value: null, status: 'unknown', available: true, seq: 30 });
  app.renderControl('room.volume');
  assert.deepEqual(doc0.updates.at(-1), { value: null, fromServer: true, disabled: false });
});

test('a tap on an unavailable level card says why', () => {
  const { app, card, toasts } = page('main', { mods: { guardTap } });
  app.model.controls['room.volume'].offline = 'Sound offline';
  app.onMessage({ type: 'state', control: 'room.volume', value: 0.4, status: 'confirmed', available: false, seq: 20 });
  card.querySelector('[data-slider]').dispatchEvent(pointer('pointerdown'));
  assert.deepEqual(toasts.at(-1), { message: 'Sound offline — try again when it reconnects', kind: 'warning', timeout: 5000 });
});

test('while the server is unreachable the chips say "Connecting"; a snapshot restores them', async () => {
  const { app, status, doc } = page();
  const sound = status.querySelector('[data-devices="audio"]');
  doc.documentElement.dataset.conn = 'offline'; // (LiveSocket sets it)
  app.onStatus('offline');
  await new Promise((r) => setTimeout(r, 1600));
  assert.equal(sound.dataset.status, 'unknown');
  assert.equal(sound.querySelector('.chip-state').textContent, 'Connecting');
  doc.documentElement.dataset.conn = 'open';
  app.onStatus('open');
  app.onMessage({ type: 'snapshot', build: 'b1', now: Date.now(), state: {}, health: { audio: { status: 'online' } }, elevation: { active: false } });
  assert.equal(sound.dataset.status, 'online');
});

test('advanced page: idle return and the countdown lock before leaving', async () => {
  const posts = [];
  const fetch = async (url, init) => {
    posts.push([url, init.method, init.keepalive, init.headers['HX-Request']]);
    return { status: 303 };
  };
  const { app, location } = page('advanced', { fetch });
  app.exitAdvanced();
  app.exitAdvanced(); // once
  assert.equal(location.replaced, null, 'waits for the lock');
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(posts, [['/panel/main/lock', 'POST', true, 'true']]);
  assert.equal(location.replaced, '/panel/main');
});

test('Re-sync devices posts once per tap, stays busy until the answer and toasts it', async () => {
  const posts = [];
  let answer;
  const fetch = (url, init) => {
    posts.push([url, init.method, init.headers['HX-Request']]);
    return new Promise((resolve) => {
      answer = resolve;
    });
  };
  const extra = (doc) => doc.body.append(h(doc, 'button', { class: 'btn', 'data-action': 'resync' }, 'Re-sync devices'));
  const { app, doc, toasts, location } = page('advanced', { fetch, extra, mods: { guardTap } });
  const btn = doc.querySelector('[data-action="resync"]');
  btn.click();
  assert.deepEqual(posts, [['/panel/main/resync', 'POST', 'true']]);
  assert.equal(btn.disabled, true, 'busy while the request is out');
  assert.equal(btn.getAttribute('aria-busy'), 'true');
  btn.disabled = false; // even a forced second tap sends nothing while the first is out
  app.guardTap = () => true;
  btn.click();
  assert.equal(posts.length, 1);
  answer({ ok: true, status: 200, json: async () => ({ ok: true, devices: ['audio'], message: 'Re-syncing Console…' }) });
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(btn.disabled, false);
  assert.equal(btn.getAttribute('aria-busy'), null);
  assert.deepEqual(toasts.at(-1), { message: 'Re-syncing Console…', kind: 'info' });
  assert.equal(location.reloaded, 0, 'never a page reload');
});

test('Re-sync devices: a refusal or an unreachable server is never silent', async () => {
  const replies = [
    async () => ({ ok: false, status: 429, json: async () => ({ ok: false, message: 'Just re-synced. Try again in 8 s.' }) }),
    async () => ({ ok: true, status: 200, json: async () => ({ ok: false, message: 'Nothing to re-sync' }) }),
    async () => ({ ok: false, status: 500, json: async () => { throw new SyntaxError('not json'); } }),
    () => Promise.reject(new TypeError('offline')),
  ];
  const fetch = () => replies.shift()();
  const { app, toasts } = page('advanced', { fetch });
  for (let i = 0; i < 4; i += 1) await app.resyncDevices();
  assert.deepEqual(
    toasts.map((t) => [t.kind, t.message]),
    [
      ['warning', 'Just re-synced. Try again in 8 s.'],
      ['warning', 'Nothing to re-sync'],
      ['error', 'Could not re-sync the devices. Try again in a moment.'],
      ['warning', 'Not connected to the control server. Try again in a moment.'],
    ],
  );
});

test('advanced page: an unreachable server never keeps the page from leaving', async () => {
  const fetch = () => Promise.reject(new TypeError('offline'));
  const { app, location } = page('advanced', { fetch });
  app.exitAdvanced();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(location.replaced, '/panel/main');
});

// ------------------------------------------------------------------ idle.js
function idle({ section = 'main' } = {}) {
  const doc = new FakeDocument();
  const overlay = h(doc, 'div', { 'data-sleep': true, hidden: true }, h(doc, 'div', { 'data-sleep-drift': true }));
  const target = h(doc, 'button', { class: 'tile' });
  doc.body.append(overlay, target);
  const timers = new Clock(0);
  const calls = { returned: 0, activity: 0 };
  const ctl = new IdleController({
    dimAfterS: 120,
    returnAfterS: 300,
    overlay,
    doc,
    timers,
    onReturn: () => (calls.returned += 1),
    onActivity: section === 'advanced' ? () => (calls.activity += 1) : null,
  });
  ctl.start();
  return { doc, overlay, target, timers, calls, ctl };
}

test('idle: dims after dim_after_s and swallows the waking tap', () => {
  const { doc, overlay, target, timers } = idle();
  let clicks = 0;
  target.addEventListener('click', () => (clicks += 1));
  timers.advance(119000);
  assert.equal(overlay.hidden, true);
  timers.advance(2000);
  assert.equal(overlay.hidden, false);
  assert.equal(doc.documentElement.dataset.idle, 'dim');
  const down = pointer('pointerdown');
  target.dispatchEvent(down);
  target.click(); // the click that follows the waking tap never reaches the control
  assert.equal(clicks, 0);
  assert.equal(overlay.hidden, true);
  timers.advance(600);
  target.click();
  assert.equal(clicks, 1);
});

test('idle: returns after idle_return_s, touches reset the timers', () => {
  const { target, timers, calls } = idle();
  timers.advance(200000);
  target.dispatchEvent(pointer('pointerdown'));
  target.dispatchEvent(pointer('pointerdown')); // wakes from dim (swallowed) and counts as a touch
  timers.advance(250000);
  assert.equal(calls.returned, 0);
  timers.advance(60000);
  assert.equal(calls.returned, 1);
});

test('idle: activity at most every 15 s while touched (advanced page)', () => {
  const { target, timers, calls } = idle({ section: 'advanced' });
  target.dispatchEvent(pointer('pointerdown'));
  target.dispatchEvent(keyEvent('keydown', 'a'));
  assert.equal(calls.activity, 1);
  timers.advance(10000);
  target.dispatchEvent(pointer('pointerdown'));
  assert.equal(calls.activity, 1);
  timers.advance(6000);
  target.dispatchEvent(pointer('pointerdown'));
  assert.equal(calls.activity, 2);
});

test('idle: burn-in shift moves the chrome a pixel or two', () => {
  const { doc, timers } = idle();
  timers.advance(181000);
  const [x, y] = BURN_OFFSETS[1];
  assert.equal(doc.documentElement.style.getPropertyValue('--burn-x'), `${x}px`);
  assert.equal(doc.documentElement.style.getPropertyValue('--burn-y'), `${y}px`);
  for (const [dx, dy] of BURN_OFFSETS) assert.ok(Math.abs(dx) <= 2 && Math.abs(dy) <= 2);
});
