// Tests for static/js/tiles.js (scene tiles). Run: node --test tests/js/*.test.mjs

import assert from 'node:assert/strict';
import { test } from 'node:test';

import { HOLD_MS, TAP_GUARD_MS, TapGuard, TileGroup, isRepeatTap, otherLookActive, tileView } from '../../src/automation_server/static/js/tiles.js';
import { Clock, FakeDocument, h, keyEvent, pointer } from './kiosk_fakes.mjs';

function makeGroup({ hold = false, timers = new Clock() } = {}) {
  const doc = new FakeDocument();
  const tile = (key, label, extra = {}) =>
    h(doc, 'button', { class: 'tile', 'data-tile': true, 'data-control': 'room.lights', 'data-option': key, 'aria-pressed': 'false', ...extra },
      h(doc, 'span', { class: 'tile-label' }, label),
      h(doc, 'span', { class: 'tile-state', 'data-tile-state': true }));
  const root = h(doc, 'div', { class: 'tiles' }, tile('full', 'Full'), tile('half', 'Half'), tile('off', 'Off', hold ? { 'data-hold': '800' } : {}));
  doc.body.append(root);
  const selected = [];
  const group = new TileGroup(root, { onSelect: (key) => selected.push(key), timers, offlineText: 'Lights offline' });
  return { doc, root, group, selected, timers, el: (key) => group.tile(key) };
}

test('tileView mirrors the server-side tile states', () => {
  const up = { available: true };
  assert.deepEqual(tileView('full', { ...up, value: 'full', status: 'confirmed' }).classes, ['is-active']);
  assert.deepEqual(tileView('full', { ...up, value: 'full', status: 'assumed' }).classes, ['is-active', 'is-assumed']);
  assert.equal(tileView('full', { ...up, value: 'full', status: 'pending' }).text, 'Sending…');
  assert.equal(tileView('full', { ...up, value: 'full', status: 'error' }).text, 'Not confirmed');
  assert.equal(tileView('half', { ...up, value: 'full', status: 'confirmed' }).text, '');
  assert.equal(tileView('off', { ...up, value: null }, { hold: true }).text, 'Press and hold');
  const offline = tileView('full', { value: 'full', status: 'confirmed', available: false }, { offlineText: 'Lights offline' });
  assert.deepEqual([offline.classes, offline.text, offline.disabled], [['is-unavailable'], 'Lights offline', true]);
  assert.equal(tileView('full', { ...up, value: null }, { broken: true }).text, 'Needs setup');
});

test('repeat taps are recognised for active, pending and assumed tiles only', () => {
  assert.equal(isRepeatTap('full', { value: 'full', status: 'confirmed' }), true);
  assert.equal(isRepeatTap('full', { value: 'full', status: 'pending' }), true);
  assert.equal(isRepeatTap('full', { value: 'full', status: 'assumed' }), true);
  assert.equal(isRepeatTap('full', { value: 'full', status: 'error' }), false); // may try again
  assert.equal(isRepeatTap('half', { value: 'full', status: 'confirmed' }), false);
});

test('a tap selects; a second tap within 600 ms never sends twice', () => {
  const { el, selected, timers } = makeGroup();
  el('full').click();
  el('full').click();
  assert.deepEqual(selected, ['full']);
  timers.advance(TAP_GUARD_MS);
  el('half').click();
  assert.deepEqual(selected, ['full', 'half']);
});

test('tapping the active tile sends nothing and nudges', () => {
  const { group, el, selected, timers } = makeGroup();
  group.render({ value: 'full', status: 'confirmed', available: true });
  el('full').click();
  assert.deepEqual(selected, []);
  assert.ok(el('full').classList.contains('nudge'));
  timers.advance(400);
  assert.ok(!el('full').classList.contains('nudge'));
});

test('render paints classes, aria-pressed and the state line', () => {
  const { group, el } = makeGroup();
  group.render({ value: 'full', status: 'pending', available: true });
  assert.ok(el('full').classList.contains('is-pending'));
  assert.equal(el('full').getAttribute('aria-pressed'), 'true');
  assert.equal(el('full').querySelector('[data-tile-state]').textContent, 'Sending…');
  group.render({ status: 'confirmed' });
  assert.ok(el('full').classList.contains('is-active') && !el('full').classList.contains('is-pending'));
  assert.equal(el('full').querySelector('[data-tile-state]').textContent, 'Active');
  group.render({ available: false });
  for (const key of ['full', 'half', 'off']) {
    assert.ok(el(key).classList.contains('is-unavailable'));
    assert.equal(el(key).getAttribute('aria-disabled'), 'true');
    assert.equal(el(key).querySelector('[data-tile-state]').textContent, 'Lights offline');
  }
});

test('unavailable tiles ignore taps', () => {
  const { group, el, selected } = makeGroup();
  group.render({ value: null, status: 'unknown', available: false });
  el('half').click();
  assert.deepEqual(selected, []);
});

test('hold-to-confirm: an 800 ms hold selects and fills the ring', () => {
  const { el, selected, timers } = makeGroup({ hold: true });
  const off = el('off');
  off.click(); // a click alone never selects a hold tile
  assert.deepEqual(selected, []);
  off.dispatchEvent(pointer('pointerdown'));
  assert.ok(off.classList.contains('is-holding'));
  assert.equal(off.querySelector('[data-tile-state]').textContent, 'Keep holding…');
  timers.advance(400);
  const halfway = Number(off.style.getPropertyValue('--hold'));
  assert.ok(halfway > 0.3 && halfway < 0.7, String(halfway));
  timers.advance(HOLD_MS);
  assert.deepEqual(selected, ['off']);
  assert.ok(!off.classList.contains('is-holding'));
  assert.equal(off.style.getPropertyValue('--hold'), '0');
});

test('hold-to-confirm: letting go early asks for a longer hold', () => {
  const { el, selected, timers } = makeGroup({ hold: true });
  const off = el('off');
  off.dispatchEvent(pointer('pointerdown'));
  timers.advance(300);
  off.dispatchEvent(pointer('pointerup'));
  assert.deepEqual(selected, []);
  assert.equal(off.querySelector('[data-tile-state]').textContent, 'Hold a moment longer');
  timers.advance(1500);
  assert.equal(off.querySelector('[data-tile-state]').textContent, 'Press and hold');
});

test('hold-to-confirm works from the keyboard', () => {
  const { el, selected, timers } = makeGroup({ hold: true });
  const off = el('off');
  off.dispatchEvent(keyEvent('keydown', 'Enter'));
  off.dispatchEvent(keyEvent('keydown', 'Enter', { repeat: true })); // auto-repeat is ignored
  timers.advance(HOLD_MS + 50);
  assert.deepEqual(selected, ['off']);
});

test('TapGuard allows one activation per element per window', () => {
  let now = 0;
  const guard = new TapGuard(600, () => now);
  const a = {};
  const b = {};
  assert.equal(guard.allow(a), true);
  assert.equal(guard.allow(a), false);
  assert.equal(guard.allow(b), true);
  now = 600;
  assert.equal(guard.allow(a), true);
});

test('otherLookActive: a live look outside the shown tiles (mirrors other_look_active)', () => {
  const keys = ['full', 'off'];
  assert.equal(otherLookActive(keys, { value: 'half', status: 'confirmed', available: true }), true);
  assert.equal(otherLookActive(keys, { value: 'half', status: 'pending', available: true }), true);
  assert.equal(otherLookActive(keys, { value: 'half', status: 'assumed' }), true);
  assert.equal(otherLookActive(keys, { value: 'full', status: 'confirmed', available: true }), false);
  assert.equal(otherLookActive(keys, { value: 'half', status: 'error', available: true }), false);
  assert.equal(otherLookActive(keys, { value: null, status: 'unknown', available: true }), false);
  assert.equal(otherLookActive(keys, { value: 'half', status: 'confirmed', available: false }), false);
  assert.equal(otherLookActive(keys, { value: 'half', status: 'confirmed' }, { broken: true }), false);
});

test('a hidden active look shows the group note, lights no tile, and any tile still selects', () => {
  const doc = new FakeDocument();
  const tile = (key, label) =>
    h(doc, 'button', { class: 'tile', 'data-tile': true, 'data-control': 'room.lights', 'data-option': key, 'aria-pressed': 'false' },
      h(doc, 'span', { class: 'tile-label' }, label),
      h(doc, 'span', { class: 'tile-state', 'data-tile-state': true }));
  const note = h(doc, 'p', { class: 'tiles-note', 'data-other-look': true, hidden: '' }, 'Another look is active');
  const root = h(doc, 'section', { 'data-scene-group': 'room.lights' }, note, h(doc, 'div', { class: 'tiles' }, tile('full', 'Full'), tile('off', 'Off')));
  doc.body.append(root);
  const selected = [];
  const group = new TileGroup(root, { onSelect: (key) => selected.push(key), timers: new Clock() });
  group.render({ value: 'half', status: 'confirmed', available: true });
  assert.equal(note.hidden, false);
  for (const key of ['full', 'off']) {
    assert.equal(group.tile(key).getAttribute('aria-pressed'), 'false');
    assert.ok(!group.tile(key).classList.contains('is-active'));
  }
  group.tile('full').click();
  assert.deepEqual(selected, ['full']);
  group.render({ value: 'full', status: 'pending' });
  assert.equal(note.hidden, true);
  group.render({ value: 'half', status: 'confirmed', available: false });
  assert.equal(note.hidden, true, 'offline: the tiles say so instead');
});
