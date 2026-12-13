// Tests for static/js/guard.js (kiosk input hardening).

import assert from 'node:assert/strict';
import { test } from 'node:test';

import { DOUBLE_TAP_MS, guardTap, installGuards } from '../../src/automation_server/static/js/guard.js';
import { FakeDocument, h } from './kiosk_fakes.mjs';

test('guardTap allows one activation per element per 600 ms', () => {
  const a = {};
  assert.equal(guardTap(a, { now: 1000 }), true);
  assert.equal(guardTap(a, { now: 1000 + DOUBLE_TAP_MS - 1 }), false);
  assert.equal(guardTap({}, { now: 1001 }), true);
  assert.equal(guardTap(a, { now: 1000 + DOUBLE_TAP_MS }), true);
});

test('installGuards blocks the context menu, drags, pinch and ctrl+wheel zoom', () => {
  const doc = new FakeDocument();
  const tile = h(doc, 'button', { class: 'tile' });
  const field = h(doc, 'input', {});
  doc.body.append(tile, field);
  const uninstall = installGuards(doc);
  assert.equal(installGuards(doc), uninstall, 'idempotent');
  const fire = (target, type, extra = {}) => {
    const event = Object.assign(new Event(type, { bubbles: true, cancelable: true }), extra);
    target.dispatchEvent(event);
    return event.defaultPrevented;
  };
  assert.equal(fire(tile, 'contextmenu'), true);
  assert.equal(fire(tile, 'dragstart'), true);
  assert.equal(fire(tile, 'selectstart'), true);
  assert.equal(fire(field, 'selectstart'), false);
  assert.equal(fire(tile, 'touchmove', { touches: [{}, {}] }), true);
  assert.equal(fire(tile, 'touchmove', { touches: [{}] }), false);
  assert.equal(fire(tile, 'wheel', { ctrlKey: true }), true);
  assert.equal(fire(tile, 'wheel', { ctrlKey: false }), false);
  assert.equal(fire(tile, 'keydown', { ctrlKey: true, key: '+' }), true);
  uninstall();
  assert.equal(fire(tile, 'contextmenu'), false);
});
