// Tests for static/js/slider.js. Run: node --test tests/js/   (pytest runs them too when node exists)

import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import {
  MINUS_INFINITY_DISPLAY,
  Slider,
  Throttle,
  applyCap,
  displayText,
  formatDb,
  formatLevel,
  formatPercent,
  splitReadout,
  x32FloatToDb,
  x32Quantize,
  x32Step,
} from '../../src/automation_server/static/js/slider.js';
import { FakeTimers, key, makeSlider, pointer, record } from './fakes.mjs';

const VECTORS = JSON.parse(readFileSync(new URL('../fixtures/x32_db_vectors.json', import.meta.url), 'utf8'));

// ------------------------------------------------------------------ display law == core/mapping.py
test('fader float -> dB readout matches the shared vectors', () => {
  for (const c of VECTORS.fader_float_to_db) {
    assert.equal(formatLevel(c.float, 'x32_db'), c.display, `step ${c.step}`);
    if (c.db === null) assert.equal(x32FloatToDb(c.float), -Infinity);
    else assert.ok(Math.abs(x32FloatToDb(c.float) - c.db) < 1e-5, `step ${c.step}`);
  }
});

test('dB formatting matches the shared vectors', () => {
  for (const c of VECTORS.display_db) {
    assert.equal(formatDb(c.db === null ? -Infinity : c.db), c.text, String(c.db));
  }
  assert.equal(formatDb(-Infinity), MINUS_INFINITY_DISPLAY);
  assert.throws(() => formatDb(Number.NaN), RangeError);
});

test('percent formatting matches the shared vectors', () => {
  for (const c of VECTORS.display_percent) assert.equal(formatPercent(c.level), c.text, String(c.level));
  assert.equal(formatLevel(0.62, 'percent'), '62%');
  assert.equal(formatPercent(Number.NaN), '0%');
});

test('float32 values land on the same fader step', () => {
  for (const c of VECTORS.float32_same_step) {
    assert.equal(x32Step(c.double), c.step);
    assert.equal(x32Step(c.float32), c.step);
  }
  assert.equal(x32Quantize(0.75), 767 / 1023);
});

test('cap rule: never raise above max(cap, current)', () => {
  assert.equal(applyCap(0.9, 0.75, 0.5), 0.75);
  assert.equal(applyCap(0.9, 0.75, 0.875), 0.875);
  assert.equal(applyCap(0.6, 0.75, 0.875), 0.6);
  assert.equal(applyCap(0.9, 0.75, null), 0.75);
});

test('readouts use a real minus sign, in the shared law too', () => {
  assert.equal(displayText('-6.0 dB'), '\u22126.0 dB');
  assert.equal(displayText('+10.0 dB'), '+10.0 dB');
  assert.equal(displayText(MINUS_INFINITY_DISPLAY), MINUS_INFINITY_DISPLAY);
  assert.equal(displayText('62%'), '62%');
  assert.equal(formatDb(-6), '\u22126.0 dB'); // core/mapping.py and the vectors use U+2212 as well
  assert.equal(displayText(formatDb(-6)), formatDb(-6));
});

test('readouts split into number and unit', () => {
  assert.deepEqual(splitReadout('-6.0 dB'), { value: '-6.0', unit: 'dB' });
  assert.deepEqual(splitReadout(MINUS_INFINITY_DISPLAY), { value: '−∞', unit: 'dB' });
  assert.deepEqual(splitReadout('62%'), { value: '62', unit: '%' });
});

// ------------------------------------------------------------------ throttle
test('throttle sends at most every 50 ms and always delivers the last value', () => {
  const timers = new FakeTimers();
  const sent = [];
  const throttle = new Throttle((v) => sent.push([timers.now(), v]), 50, timers);
  throttle.push(1); // leading
  timers.advance(10);
  throttle.push(2);
  timers.advance(10);
  throttle.push(3); // replaces 2
  timers.advance(40); // trailing at t=50
  assert.deepEqual(sent, [
    [0, 1],
    [50, 3],
  ]);
  throttle.push(4);
  throttle.flush();
  assert.deepEqual(sent.at(-1), [60, 4]);
  throttle.push(5);
  throttle.cancel();
  timers.advance(100);
  assert.equal(sent.length, 3);
});

// ------------------------------------------------------------------ the slider
function setup(dataset = {}, options = {}) {
  const timers = new FakeTimers();
  const parts = makeSlider({ dataset: { value: '0.5', display: 'percent', ...dataset }, ...options });
  const slider = new Slider(parts.el, { timers });
  return { ...parts, slider, timers, events: record(parts.el) };
}

test('a tap never changes the value', () => {
  const { el, slider, events } = setup();
  el.dispatchEvent(pointer('pointerdown', { y: 200 }));
  el.dispatchEvent(pointer('pointermove', { y: 197 })); // inside the dead zone
  el.dispatchEvent(pointer('pointerup', { y: 197 }));
  assert.equal(slider.value, 0.5);
  assert.deepEqual(events, []);
});

test('drag is relative to where the finger lands, re-anchored after the dead zone', () => {
  const { el, slider, events, timers } = setup();
  el.dispatchEvent(pointer('pointerdown', { y: 280 })); // near the bottom: no jump to 0
  el.dispatchEvent(pointer('pointermove', { y: 275 })); // crosses the dead zone: re-anchor only
  assert.equal(slider.value, 0.5);
  el.dispatchEvent(pointer('pointermove', { y: 245 })); // 30 px up on a 300 px track
  assert.ok(Math.abs(slider.value - 0.6) < 1e-9);
  assert.equal(el.getAttribute('aria-valuetext'), '60%');
  assert.equal(el.style.getPropertyValue('--pos'), '0.6');
  timers.advance(10);
  el.dispatchEvent(pointer('pointermove', { y: 215 })); // throttled
  assert.equal(events.length, 1);
  el.dispatchEvent(pointer('pointerup', { y: 215 }));
  assert.deepEqual(
    events.map(([type, v]) => [type, Math.round(v * 100)]),
    [
      ['input', 60],
      ['input', 70], // the stream ends with the final value
      ['change', 70],
    ],
  );
  assert.ok(!el.classList.contains('is-dragging'));
});

test('a second finger does not hijack the drag', () => {
  const { el, slider } = setup();
  el.dispatchEvent(pointer('pointerdown', { y: 200, id: 1 }));
  el.dispatchEvent(pointer('pointerdown', { y: 100, id: 2 }));
  el.dispatchEvent(pointer('pointermove', { y: 0, id: 2 }));
  assert.equal(slider.value, 0.5);
});

test('capped sliders stop at the cap and flash the lock zone', () => {
  const { el, slider, timers } = setup({ value: '0.7', cap: '0.75' });
  el.dispatchEvent(pointer('pointerdown', { y: 200 }));
  el.dispatchEvent(pointer('pointermove', { y: 190 }));
  el.dispatchEvent(pointer('pointermove', { y: 0 }));
  assert.equal(slider.value, 0.75);
  assert.ok(el.classList.contains('hit-cap'));
  timers.advance(700);
  assert.ok(!el.classList.contains('hit-cap'));
  assert.ok(el.querySelector('.slider-lock'), 'a lock zone is created for the cap');
});

test('a level above the cap can be lowered but never raised again', () => {
  const { el, slider } = setup({ value: '0.9', cap: '0.75' });
  el.dispatchEvent(pointer('pointerdown', { y: 200 }));
  el.dispatchEvent(pointer('pointermove', { y: 210 })); // re-anchor
  el.dispatchEvent(pointer('pointermove', { y: 225 })); // down 15 px -> 0.85
  assert.ok(Math.abs(slider.value - 0.85) < 1e-9);
  el.dispatchEvent(pointer('pointermove', { y: 150 })); // back up: ceiling is now 0.85
  assert.ok(Math.abs(slider.value - 0.85) < 1e-9);
  assert.ok(el.classList.contains('is-above-cap'));
});

test('keyboard: arrows, page keys, Home and End (the ceiling); key up ends the gesture', () => {
  const { el, slider, events } = setup({ value: '0.5', cap: '0.8', step: '0.05' });
  el.dispatchEvent(key('keydown', 'ArrowUp'));
  assert.ok(Math.abs(slider.value - 0.55) < 1e-9);
  el.dispatchEvent(key('keydown', 'PageUp'));
  assert.equal(slider.value, 0.8); // 0.55 + 0.5 capped at 0.8
  el.dispatchEvent(key('keydown', 'Home'));
  assert.equal(slider.value, 0);
  el.dispatchEvent(key('keydown', 'End'));
  assert.equal(slider.value, 0.8);
  el.dispatchEvent(key('keyup', 'End'));
  assert.deepEqual(events.at(-1), ['change', 0.8]);
  const ignored = key('keydown', 'a');
  el.dispatchEvent(ignored);
  assert.equal(ignored.defaultPrevented, false);
});

test('x32 sliders snap to the 1024-step fader grid and keys move one step the right way', () => {
  const { el, slider } = setup({ value: '0.5', display: 'x32_db', step: '0.0001' });
  el.dispatchEvent(key('keydown', 'ArrowUp')); // 0.5 is off-grid: snaps up to step 512
  assert.equal(slider.value, 512 / 1023);
  el.dispatchEvent(key('keydown', 'ArrowUp')); // a step smaller than the grid still moves one step
  assert.equal(slider.value, 513 / 1023);
  assert.equal(el.getAttribute('aria-valuetext'), displayText(formatLevel(slider.value, 'x32_db')));
  const off = setup({ value: '0.5005', display: 'x32_db', step: '0.0001' });
  off.el.dispatchEvent(key('keydown', 'ArrowUp')); // never snaps backwards
  assert.equal(off.slider.value, 513 / 1023);
  off.el.dispatchEvent(key('keydown', 'ArrowDown'));
  off.el.dispatchEvent(key('keydown', 'ArrowDown'));
  assert.equal(off.slider.value, 511 / 1023);
});

test('server updates wait while touching and for 400 ms after release, then the newest applies', () => {
  const { el, slider, timers } = setup();
  el.dispatchEvent(pointer('pointerdown', { y: 200 }));
  assert.equal(slider.setValue(0.1, { fromServer: true }), false); // touching
  el.dispatchEvent(pointer('pointermove', { y: 190 }));
  el.dispatchEvent(pointer('pointermove', { y: 160 }));
  el.dispatchEvent(pointer('pointerup', { y: 160 }));
  assert.ok(Math.abs(slider.value - 0.6) < 1e-9);
  timers.advance(100);
  assert.equal(slider.setValue(0.62, { fromServer: true }), false); // settling
  assert.ok(Math.abs(slider.value - 0.6) < 1e-9);
  timers.advance(300); // window over: the deferred server value wins
  assert.equal(slider.value, 0.62);
  assert.equal(slider.setValue(0.3, { fromServer: true }), true);
  assert.equal(slider.value, 0.3);
});

// A server update that arrives during a gesture that changes nothing must still land.
test('a server update during a tap is applied on release', () => {
  const { el, slider, events } = setup();
  el.dispatchEvent(pointer('pointerdown', { y: 100 }));
  assert.equal(slider.setValue(0.2, { fromServer: true }), false);
  el.dispatchEvent(pointer('pointermove', { y: 102 })); // a resting finger inside the dead zone
  el.dispatchEvent(pointer('pointerup', { y: 102 }));
  assert.equal(slider.value, 0.2); // no command was sent, so there is nothing to wait for
  assert.equal(slider.deferred, undefined);
  assert.deepEqual(events, []);
});

test('a server update during a no-op key press is applied on key up', () => {
  const { el, slider, events } = setup({ value: '0' });
  el.dispatchEvent(key('keydown', 'Home')); // already at 0
  assert.equal(slider.setValue(0.4, { fromServer: true }), false);
  el.dispatchEvent(key('keyup', 'Home'));
  assert.equal(slider.value, 0.4);
  assert.deepEqual(events, []);
});

test('a server update during a drag pinned at the cap is applied on release', () => {
  const { el, slider, events } = setup({ value: '0.75', cap: '0.75' });
  el.dispatchEvent(pointer('pointerdown', { y: 200 }));
  el.dispatchEvent(pointer('pointermove', { y: 190 }));
  el.dispatchEvent(pointer('pointermove', { y: 100 })); // pushes against the cap: no change
  assert.equal(slider.value, 0.75);
  assert.equal(slider.setValue(0.3, { fromServer: true }), false);
  el.dispatchEvent(pointer('pointerup', { y: 100 }));
  assert.equal(slider.value, 0.3);
  assert.deepEqual(events, []);
});

test('a server update during a cancelled or disabled gesture is applied', () => {
  const a = setup();
  a.el.dispatchEvent(pointer('pointerdown', { y: 100 }));
  a.slider.setValue(0.2, { fromServer: true });
  a.el.dispatchEvent(pointer('pointermove', { y: 98 }));
  a.el.dispatchEvent(pointer('pointercancel', { y: 98 }));
  assert.equal(a.slider.value, 0.2);
  const b = setup();
  b.el.dispatchEvent(pointer('pointerdown', { y: 100 }));
  b.slider.setValue(0.3, { fromServer: true });
  b.slider.setDisabled(true);
  assert.equal(b.slider.value, 0.3);
});

test('a tap inside the settle window keeps the window, then the newest server value lands', () => {
  const { el, slider, timers } = setup();
  el.dispatchEvent(pointer('pointerdown', { y: 200 }));
  el.dispatchEvent(pointer('pointermove', { y: 190 }));
  el.dispatchEvent(pointer('pointermove', { y: 160 })); // 30 px up: 0.6
  el.dispatchEvent(pointer('pointerup', { y: 160 })); // dirty: 400 ms window starts
  timers.advance(100);
  el.dispatchEvent(pointer('pointerdown', { y: 160 })); // a tap during the window
  slider.setValue(0.1, { fromServer: true });
  el.dispatchEvent(pointer('pointerup', { y: 160 }));
  assert.ok(Math.abs(slider.value - 0.6) < 1e-9); // still settling: the echo may lag
  timers.advance(299);
  assert.ok(Math.abs(slider.value - 0.6) < 1e-9);
  timers.advance(1);
  assert.equal(slider.value, 0.1);
});

test('an unknown slider ignores input until the first server value', () => {
  const { el, slider, events } = setup({ value: '', cap: '0.75', display: 'x32_db' });
  el.dispatchEvent(pointer('pointerdown', { y: 200 }));
  el.dispatchEvent(pointer('pointermove', { y: 195 }));
  el.dispatchEvent(pointer('pointermove', { y: 170 }));
  el.dispatchEvent(pointer('pointerup', { y: 170 }));
  el.dispatchEvent(key('keydown', 'ArrowUp'));
  el.dispatchEvent(key('keyup', 'ArrowUp'));
  assert.ok(slider.unknown);
  assert.deepEqual(events, []);
  assert.equal(slider.setValue(0.5, { fromServer: true }), true);
  el.dispatchEvent(key('keydown', 'ArrowUp'));
  assert.ok(slider.value > 0.5);
});

test('on-grid caps are reachable exactly, including caps rounded to 4 decimals', () => {
  for (const cap of [897 / 1023, 0.8768, 767 / 1023, 0.75]) {
    const { el, slider } = setup({ value: '0.5', display: 'x32_db', cap: String(cap) });
    el.dispatchEvent(key('keydown', 'End'));
    const step = Math.round(slider.value * 1023);
    assert.equal(slider.value, step / 1023);
    assert.equal(step, cap === 0.75 ? 767 : Math.round(cap * 1023), String(cap));
    assert.ok(!el.classList.contains('is-above-cap'), String(cap));
  }
});

test('data-value, aria-valuenow and data-cap keep full precision', () => {
  const { el, slider } = setup({ value: String(2 / 1023), display: 'x32_db' });
  assert.equal(el.dataset.value, String(2 / 1023));
  assert.equal(el.getAttribute('aria-valuenow'), String(2 / 1023));
  assert.equal(el.getAttribute('aria-valuetext'), '\u221289.1 dB'); // matches the server readout
  slider.setCap(897 / 1023);
  assert.equal(el.dataset.cap, String(897 / 1023));
});

test('local setValue applies immediately and never emits events', () => {
  const { el, slider, events } = setup();
  el.dispatchEvent(pointer('pointerdown', { y: 200 }));
  assert.equal(slider.setValue(0.2), true);
  assert.equal(slider.value, 0.2);
  assert.deepEqual(events, []);
});

test('readout, mute and unknown state are rendered', () => {
  const { slider, out, el } = setup({ display: 'x32_db', value: '0.75' }, { readout: true });
  const [valueEl, unitEl] = out.children;
  assert.equal(valueEl.textContent, '0.0');
  assert.equal(unitEl.textContent, 'dB');
  slider.setMuted(true);
  assert.equal(el.getAttribute('aria-valuetext'), 'Muted, 0.0 dB');
  assert.ok(out.classList.contains('is-muted'));
  slider.setValue(null);
  assert.ok(el.classList.contains('is-unknown'));
  assert.equal(valueEl.textContent, '—');
});

test('slider:update events drive value (from the server), cap, mute and disabled', () => {
  const { el, slider, events } = setup();
  el.dispatchEvent(new CustomEvent('slider:update', { detail: { value: 0.25, cap: 0.5, muted: true } }));
  assert.equal(slider.value, 0.25);
  assert.equal(slider.cap, 0.5);
  assert.equal(el.dataset.cap, '0.5');
  assert.ok(el.classList.contains('is-muted'));
  el.dispatchEvent(new CustomEvent('slider:update', { detail: { disabled: true } }));
  assert.equal(el.getAttribute('aria-disabled'), 'true');
  el.dispatchEvent(pointer('pointerdown', { y: 200 }));
  el.dispatchEvent(pointer('pointermove', { y: 100 }));
  el.dispatchEvent(key('keydown', 'ArrowUp'));
  assert.equal(slider.value, 0.25);
  assert.deepEqual(events, []);
});

test('binding is idempotent and destroy unbinds', () => {
  const { el, slider } = setup();
  assert.equal(new Slider(el), slider);
  assert.equal(Slider.attach(el), slider);
  slider.destroy();
  assert.equal(Slider.from(el), null);
  el.dispatchEvent(key('keydown', 'ArrowUp'));
  assert.equal(slider.value, 0.5);
});

test('marks get their position from data-at as a custom property', () => {
  const { el } = setup({ cap: '0.75' });
  assert.equal(el.querySelector('.slider-line').style.getPropertyValue('--at'), '0.75');
  assert.equal(el.style.getPropertyValue('--cap'), '0.75');
});
