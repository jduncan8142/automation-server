// Tests for static/js/keypad.js (PIN sheet and pairing keypad).

import assert from 'node:assert/strict';
import { test } from 'node:test';

import { CodeEntry, PIN_IDLE_MS, PairPad, PinSheet, formatWait, keyFromEvent, pinRefusal, sameOriginPath } from '../../src/automation_server/static/js/keypad.js';
import { Clock, FakeDocument, h } from './kiosk_fakes.mjs';

const KEYS = ['1', '2', '3', '4', '5', '6', '7', '8', '9', 'del', '0', 'ok'];

function keypad(doc) {
  return h(doc, 'div', { class: 'keypad' }, ...KEYS.map((k) => h(doc, 'button', { class: 'key', 'data-key': k, ...(k === 'ok' ? { 'aria-disabled': 'true' } : {}) }, k)));
}

/** A keydown dispatched on `target` (the focused element, or the page root for "nothing focused"). */
function keydown(target, key, mods = {}) {
  const event = Object.assign(new Event('keydown', { bubbles: true, cancelable: true }), { key, ...mods });
  target.dispatchEvent(event);
  return event;
}

function makeSheet({ responses = [], length = 6 } = {}) {
  const doc = new FakeDocument();
  const shell = h(doc, 'div', { class: 'kiosk-shell' });
  const dots = h(doc, 'div', { class: 'pin-dots', 'data-pin-dots': true }, ...Array.from({ length }, () => h(doc, 'span', { class: 'pin-dot' })));
  const sheet = h(doc, 'div', { 'data-pin-sheet': true, hidden: true, 'data-url': '/panel/main/pin', 'data-length': String(length) },
    dots,
    h(doc, 'p', { class: 'pin-msg', 'data-pin-msg': true }),
    h(doc, 'span', { 'data-pin-count': true }),
    keypad(doc),
    h(doc, 'button', { 'data-pin-cancel': true }, 'Cancel'));
  doc.body.append(shell, sheet);
  const calls = [];
  const fetch = async (url, init) => {
    calls.push({ url, init });
    const next = responses.shift() ?? { status: 401, body: { ok: false, message: 'Incorrect PIN' } };
    return { status: next.status, json: async () => next.body };
  };
  const location = { href: 'http://x/panel/main', assigned: null, assign(url) { this.assigned = url; } };
  const timers = new Clock();
  const pin = new PinSheet(sheet, { fetch, location, timers, doc });
  return { doc, shell, sheet, dots, pin, calls, location, timers, msg: sheet.querySelector('[data-pin-msg]') };
}

const press = (pin, digits) => [...digits].forEach((d) => pin.press(d));
const flush = () => new Promise((r) => setImmediate(r));

test('CodeEntry: fixed length auto-completes, ✓ needs the minimum', () => {
  const entry = new CodeEntry(6, { min: 4 });
  assert.equal(entry.press('1'), 'changed');
  assert.equal(entry.press('ok'), 'none');
  ['2', '3', '4'].forEach((d) => entry.press(d));
  assert.equal(entry.press('ok'), 'submit');
  assert.equal(entry.press('5'), 'changed');
  assert.equal(entry.press('6'), 'complete');
  assert.equal(entry.press('7'), 'none');
  assert.equal(entry.press('del'), 'changed');
  assert.equal(entry.digits, '12345');
  assert.equal(entry.press('x'), 'none');
});

test('formatWait and refusal messages', () => {
  assert.equal(formatWait(42), '0:42');
  assert.equal(formatWait(75.2), '1:16');
  assert.equal(pinRefusal(401, { message: 'Incorrect PIN', remaining: 4 }).text, 'Incorrect PIN');
  assert.equal(pinRefusal(401, { message: 'Incorrect PIN', remaining: 1 }).text, 'Incorrect PIN · 1 try left');
  const locked = pinRefusal(429, { retry_after: 30 });
  assert.deepEqual([locked.retryAfter, locked.wrong], [30, false]);
  assert.match(locked.text, /0:30/);
  const startedWait = pinRefusal(401, { retry_after: 30 });
  assert.deepEqual([startedWait.retryAfter, startedWait.wrong], [30, true]);
  assert.equal(pinRefusal(409, { message: 'No PIN has been set yet.' }).text, 'No PIN has been set yet.');
});

test('PIN sheet opens inert over the page, shows dots, never digits', () => {
  const { pin, sheet, shell, dots } = makeSheet();
  pin.open();
  assert.equal(sheet.hidden, false);
  assert.equal(shell.inert, true);
  press(pin, '12');
  assert.deepEqual(dots.children.map((d) => d.classList.contains('on')), [true, true, false, false, false, false]);
  assert.equal(dots.textContent, ''); // dots only: the digits are never echoed
  assert.equal(sheet.querySelector('[data-pin-msg]').textContent, '');
  assert.equal(sheet.querySelector('[data-pin-count]').textContent, '2 of 6 digits entered');
  pin.close();
  assert.equal(sheet.hidden, true);
  assert.equal(shell.inert, false);
});

test('PIN sheet auto-submits at the configured length and follows the redirect', async () => {
  const { pin, calls, location } = makeSheet({ responses: [{ status: 200, body: { ok: true, redirect: '/panel/main/advanced' } }] });
  pin.open();
  press(pin, '246810');
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/panel/main/pin');
  assert.equal(calls[0].init.method, 'POST');
  assert.equal(calls[0].init.headers['HX-Request'], 'true');
  assert.equal(calls[0].init.body, 'pin=246810');
  assert.equal(location.assigned, '/panel/main/advanced');
});

test('a wrong PIN shakes, says so, and clears', async () => {
  const { pin, dots, msg, timers, calls } = makeSheet();
  pin.open();
  press(pin, '000000');
  await flush();
  assert.ok(dots.classList.contains('is-error') && dots.classList.contains('shake'));
  assert.equal(msg.textContent, 'Incorrect PIN');
  pin.press('1'); // ignored while the error shows
  timers.advance(800);
  assert.ok(!dots.classList.contains('is-error'));
  assert.equal(dots.children.filter((d) => d.classList.contains('on')).length, 0);
  assert.equal(calls.length, 1);
});

test('a lockout counts down with the keys locked', async () => {
  const { pin, sheet, msg, timers, calls } = makeSheet({ responses: [{ status: 429, body: { ok: false, retry_after: 3 } }] });
  pin.open();
  press(pin, '111111');
  await flush();
  assert.match(msg.textContent, /Try again in 0:03/);
  assert.ok(sheet.classList.contains('is-locked'));
  assert.equal(sheet.querySelector('[data-key="5"]').getAttribute('aria-disabled'), 'true');
  press(pin, '222222');
  assert.equal(calls.length, 1); // locked: nothing is sent
  timers.advance(1000);
  assert.match(msg.textContent, /0:02/);
  timers.advance(2100);
  assert.ok(!sheet.classList.contains('is-locked'));
  assert.equal(msg.textContent, '');
  assert.equal(sheet.querySelector('[data-key="5"]').getAttribute('aria-disabled'), null);
});

test('the PIN sheet closes after 30 s without a key', () => {
  const { pin, sheet, timers } = makeSheet();
  pin.open();
  timers.advance(PIN_IDLE_MS - 1000);
  pin.press('1'); // activity re-arms the timer
  timers.advance(PIN_IDLE_MS - 1000);
  assert.equal(sheet.hidden, false);
  timers.advance(2000);
  assert.equal(sheet.hidden, true);
});

test('cancel and keyboard keys', () => {
  const { pin, sheet, dots } = makeSheet();
  pin.open();
  sheet.querySelector('[data-key="4"]').click();
  assert.equal(dots.children.filter((d) => d.classList.contains('on')).length, 1);
  sheet.querySelector('[data-pin-cancel]').click();
  assert.equal(sheet.hidden, true);
});

function makePair({ retryAfter } = {}) {
  const doc = new FakeDocument();
  const input = h(doc, 'input', { type: 'hidden', name: 'code', 'data-pair-code': true });
  const fallback = h(doc, 'div', { 'data-pair-fallback': true });
  const form = h(doc, 'form', { 'data-pair-form': true }, input, keypad(doc), fallback);
  let submitted = 0;
  form.requestSubmit = () => {
    submitted += 1;
  };
  const root = h(doc, 'div', { 'data-pair-keypad': true, 'data-length': '6', ...(retryAfter ? { 'data-retry-after': String(retryAfter) } : {}) },
    ...Array.from({ length: 6 }, (_, i) => h(doc, 'span', { class: 'pair-digit', 'data-pair-digit': String(i) })),
    h(doc, 'div', { 'data-pair-msg': true }, h(doc, 'span', { 'data-pair-wait-line': true }, h(doc, 'span', { 'data-pair-wait': true }, '0:05'))),
    form);
  doc.body.append(root);
  const timers = new Clock();
  const pad = new PairPad(root, { timers });
  return { root, input, pad, timers, submitted: () => submitted };
}

test('pairing keypad shows the digits and submits the native form at six', () => {
  const { root, input, pad, submitted } = makePair();
  ['1', '2', '3'].forEach((d) => pad.press(d));
  const boxes = root.querySelectorAll('[data-pair-digit]');
  assert.deepEqual(boxes.map((b) => b.textContent), ['1', '2', '3', '', '', '']);
  assert.ok(boxes[3].classList.contains('is-next'));
  pad.press('del');
  ['3', '4', '5', '6'].forEach((d) => pad.press(d));
  assert.equal(submitted(), 1);
  assert.equal(input.value, '123456');
  pad.press('7');
  assert.equal(submitted(), 1); // busy: nothing more
});

test('pairing keypad removes the no-JS fallback field when it starts', () => {
  const { root } = makePair();
  assert.equal(root.querySelector('[data-pair-fallback]'), null);
});

test('pairing keypad stays locked during the countdown', () => {
  const { root, pad, timers, submitted } = makePair({ retryAfter: 5 });
  assert.ok(root.classList.contains('is-locked'));
  [...'123456'].forEach((d) => pad.press(d));
  assert.equal(submitted(), 0);
  timers.advance(2000);
  assert.equal(root.querySelector('[data-pair-wait]').textContent, '0:03');
  timers.advance(3100);
  assert.ok(!root.classList.contains('is-locked'));
  assert.equal(root.querySelector('[data-pair-wait-line]'), null);
  [...'123456'].forEach((d) => pad.press(d));
  assert.equal(submitted(), 1);
});

test('pairing keypad takes a physical keyboard: digits, Backspace, Enter', () => {
  const { root, input, pad, submitted } = makePair();
  root.addEventListener('keydown', (e) => pad.onKey(e));
  for (const d of '1239') assert.ok(keydown(root, d).defaultPrevented);
  keydown(root, 'Backspace');
  keydown(root, 'Enter'); // only 3 digits: ✓ does nothing
  keydown(root, 'a');
  keydown(root, '0', { ctrlKey: true }); // Ctrl+0 is the zoom guard's, not a digit
  const boxes = root.querySelectorAll('[data-pair-digit]');
  assert.deepEqual(boxes.map((b) => b.textContent), ['1', '2', '3', '', '', '']);
  for (const d of '456') keydown(root, d);
  assert.equal(submitted(), 1);
  assert.equal(input.value, '123456');
});

test('Enter on a tapped (focused) pairing key means ✓, never that key again', () => {
  const { root, input, pad, submitted } = makePair();
  root.addEventListener('keydown', (e) => pad.onKey(e));
  const nine = root.querySelector('[data-key="9"]');
  nine.click(); // a tap leaves the key focused
  keydown(nine, 'Backspace');
  for (const d of '12345') keydown(nine, d);
  const enter = keydown(nine, 'Enter');
  assert.ok(enter.defaultPrevented); // the browser does not click the focused 9
  const space = keydown(nine, ' ');
  assert.ok(space.defaultPrevented);
  assert.deepEqual(root.querySelectorAll('[data-pair-digit]').map((b) => b.textContent), ['1', '2', '3', '4', '5', '']);
  assert.equal(submitted(), 0);
  keydown(nine, '6');
  assert.equal(input.value, '123456');
});

test('keyFromEvent leaves Enter on other buttons to their own click', () => {
  const doc = new FakeDocument();
  const cancel = h(doc, 'button', { 'data-pin-cancel': true }, 'Cancel');
  doc.body.append(cancel);
  const enter = Object.assign(new Event('keydown', { cancelable: true }), { key: 'Enter' });
  Object.defineProperty(enter, 'target', { value: cancel });
  assert.equal(keyFromEvent(enter), null);
  assert.equal(enter.defaultPrevented, false);
  assert.equal(keyFromEvent({ key: '7', altKey: true }), null);
  assert.equal(keyFromEvent({ key: '7' }), '7');
});

test('Enter on a tapped PIN key submits instead of re-pressing it', async () => {
  const { pin, sheet, calls } = makeSheet({ responses: [{ status: 401, body: { ok: false } }] });
  pin.open();
  const two = sheet.querySelector('[data-key="2"]');
  two.click();
  for (const d of '345') keydown(two, d);
  assert.ok(keydown(two, 'Enter').defaultPrevented);
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(new URLSearchParams(calls[0].init.body).get('pin'), '2345');
});

test('redirects never leave the site', () => {
  const base = { href: 'http://kiosk.local:8000/panel/main' };
  assert.equal(sameOriginPath('/panel/main/advanced', base), '/panel/main/advanced');
  assert.equal(sameOriginPath('http://kiosk.local:8000/panel/x?y=1', base), '/panel/x?y=1');
  assert.equal(sameOriginPath('//evil.example/x', base), null); // protocol-relative
  assert.equal(sameOriginPath('https://evil.example/', base), null);
  assert.equal(sameOriginPath('javascript:alert(1)', base), null);
  assert.equal(sameOriginPath('', base), null);
  assert.equal(sameOriginPath(undefined, base), null);
});
