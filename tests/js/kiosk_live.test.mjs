// Tests for static/js/live.js (the LiveSocket contract shared by the kiosk and the admin console).

import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  BACKOFF_MAX_MS,
  DEAD_AFTER_MS,
  LiveSocket,
  PING_EVERY_MS,
  backoffDelay,
  socketUrl,
} from '../../src/automation_server/static/js/live.js';
import { Clock } from './kiosk_fakes.mjs';

class FakeWS {
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = [];
    this.closedWith = null;
    FakeWS.all.push(this);
  }
  send(data) {
    this.sent.push(JSON.parse(data));
  }
  close(code) {
    this.closedWith = code ?? 1000;
    this.readyState = 3;
  }
  open() {
    this.readyState = 1;
    this.onopen?.({});
  }
  message(obj) {
    this.onmessage?.({ data: typeof obj === 'string' ? obj : JSON.stringify(obj) });
  }
  serverClose(code) {
    this.readyState = 3;
    this.onclose?.({ code });
  }
}

function setup({ random = () => 0, buildId = 'b1', terminalRedirect } = {}) {
  FakeWS.all = [];
  const timers = new Clock();
  const statuses = [];
  const messages = [];
  const root = { dataset: {} };
  const location = {
    href: 'http://kiosk.local:8000/panel/main',
    replaced: null,
    reloaded: 0,
    replace(url) {
      this.replaced = url;
    },
    reload() {
      this.reloaded += 1;
    },
  };
  let hellos = 0;
  const live = new LiveSocket('/ws/panel/main', {
    hello: () => ({ type: 'hello', build: buildId, section: 'main', n: ++hellos }),
    onMessage: (m) => messages.push(m),
    onStatus: (s) => statuses.push(s),
    buildId,
    ...(terminalRedirect ? { terminalRedirect } : {}),
    WebSocket: FakeWS,
    timers,
    location,
    random,
    root,
  });
  return { live, timers, statuses, messages, root, location, ws: () => FakeWS.all.at(-1), count: () => FakeWS.all.length };
}

test('socketUrl turns a path into ws(s)://', () => {
  assert.equal(socketUrl('/ws/panel/main', { href: 'http://a.local:8000/x' }), 'ws://a.local:8000/ws/panel/main');
  assert.equal(socketUrl('/ws/admin', { href: 'https://a.local/admin' }), 'wss://a.local/ws/admin');
  assert.equal(socketUrl('ws://b/ws', { href: 'http://a/' }), 'ws://b/ws');
});

test('equal-jitter backoff from 0.5 s to 10 s', () => {
  assert.equal(backoffDelay(0, () => 0), 250);
  assert.equal(backoffDelay(0, () => 1), 500);
  assert.equal(backoffDelay(3, () => 0), 2000);
  assert.equal(backoffDelay(30, () => 0), BACKOFF_MAX_MS / 2);
  assert.equal(backoffDelay(30, () => 1), BACKOFF_MAX_MS);
});

test('connects, says hello on open, delivers messages except pong', () => {
  const { live, statuses, messages, root, ws } = setup();
  assert.equal(live.send({ type: 'ping' }), false); // not started
  live.start();
  assert.deepEqual(statuses, ['connecting']);
  assert.equal(root.dataset.conn, 'connecting');
  assert.equal(ws().url, 'ws://kiosk.local:8000/ws/panel/main');
  assert.equal(live.send({ type: 'ping' }), false); // never queues before open
  ws().open();
  assert.deepEqual(statuses, ['connecting', 'open']);
  assert.equal(root.dataset.conn, 'open');
  assert.deepEqual(ws().sent, [{ type: 'hello', build: 'b1', section: 'main', n: 1 }]);
  ws().message({ type: 'pong' });
  ws().message('not json');
  ws().message({ type: 'state', control: 'x', seq: 1 });
  assert.deepEqual(messages, [{ type: 'state', control: 'x', seq: 1 }]);
  assert.equal(live.send({ type: 'cmd', id: 1 }), true);
  live.close();
  assert.equal(live.send({ type: 'cmd', id: 2 }), false);
});

test('pings every 5 s and drops a silent socket after 10 s, reconnecting at once', () => {
  const { live, timers, statuses, ws, count } = setup();
  live.start();
  const first = ws();
  first.open();
  timers.advance(PING_EVERY_MS);
  assert.deepEqual(first.sent.at(-1), { type: 'ping' });
  first.message({ type: 'pong' }); // traffic resets the watchdog
  timers.advance(DEAD_AFTER_MS - 1000);
  assert.equal(count(), 1);
  timers.advance(3000); // > 10 s since the pong
  assert.equal(count(), 2, 'a new socket immediately');
  assert.equal(first.onmessage, null, 'old handlers are detached');
  assert.notEqual(first.closedWith, null);
  assert.equal(statuses.at(-1), 'offline');
  ws().open();
  assert.equal(statuses.at(-1), 'open');
  assert.equal(ws().sent[0].type, 'hello', 'a fresh hello after every reconnect');
  assert.equal(ws().sent[0].n, 2);
});

test('reconnects with backoff and stays "offline" (no flicker) until a socket opens', () => {
  const { live, timers, statuses, ws, count } = setup({ random: () => 0 });
  live.start();
  ws().open();
  ws().serverClose(1012); // server restart
  assert.equal(statuses.at(-1), 'offline');
  assert.equal(count(), 1);
  timers.advance(249);
  assert.equal(count(), 1);
  timers.advance(1);
  assert.equal(count(), 2);
  ws().serverClose(1006); // still down
  timers.advance(500);
  assert.equal(count(), 3);
  assert.deepEqual(statuses, ['connecting', 'open', 'offline']);
  ws().open();
  assert.deepEqual(statuses, ['connecting', 'open', 'offline', 'open']);
});

test('4401 and 4403 are terminal', () => {
  for (const code of [4401, 4403]) {
    const { live, timers, location, ws, count } = setup();
    live.start();
    ws().open();
    ws().serverClose(code);
    assert.equal(location.replaced, '/kiosk');
    timers.advance(60000);
    assert.equal(count(), 1, 'no retries');
  }
  const admin = setup({ terminalRedirect: '/login' });
  admin.live.start();
  admin.ws().serverClose(4401);
  assert.equal(admin.location.replaced, '/login');
});

test('terminal error frames redirect; others do not', () => {
  const a = setup();
  a.live.start();
  a.ws().open();
  a.ws().message({ type: 'error', code: 'rate' });
  assert.equal(a.location.replaced, null);
  a.ws().message({ type: 'error', code: 'revoked' });
  assert.equal(a.location.replaced, '/kiosk');
  assert.equal(a.messages.at(-1).code, 'revoked', 'the frame is still delivered');
  a.timers.advance(60000);
  assert.equal(a.count(), 1);
});

test('a snapshot from another build reloads the page', () => {
  const { live, location, ws, messages } = setup({ buildId: 'b1' });
  live.start();
  ws().open();
  ws().message({ type: 'snapshot', build: 'b1', state: {} });
  assert.equal(location.reloaded, 0);
  assert.equal(messages.length, 1);
  ws().message({ type: 'snapshot', build: 'b2', state: {} });
  assert.equal(location.reloaded, 1);
});

test('accept-then-refuse (overload 1013) backs off ever more slowly', () => {
  const { live, timers, ws, count } = setup({ random: () => 0.5 });
  live.start();
  const delays = [];
  for (let i = 0; i < 7; i += 1) {
    ws().open(); // accepted …
    ws().message({ type: 'error', code: 'overload' }); // … then refused
    ws().serverClose(1013);
    const before = count();
    const start = timers.now();
    while (count() === before) timers.advance(25);
    delays.push(timers.now() - start);
  }
  for (let i = 1; i < delays.length; i += 1) assert.ok(delays[i] >= delays[i - 1], `delays grow: ${delays}`);
  assert.ok(delays.at(-1) >= 7000, `reaches the 10 s ceiling range: ${delays}`);
});

test('the backoff starts over once the server has answered', () => {
  const { live, timers, ws, count } = setup({ random: () => 0 });
  live.start();
  for (let i = 0; i < 4; i += 1) {
    ws().serverClose(1006); // never opened
    timers.advance(BACKOFF_MAX_MS);
  }
  ws().open();
  ws().message({ type: 'snapshot', build: 'b1', state: {} }); // healthy now
  ws().serverClose(1012);
  const before = count();
  timers.advance(249);
  assert.equal(count(), before);
  timers.advance(1);
  assert.equal(count(), before + 1, 'back to the 0.5 s floor');
});

test('a socket stuck connecting is abandoned after 10 s and retried', () => {
  const { live, timers, ws, count, statuses } = setup({ random: () => 0 });
  live.start();
  const stuck = ws();
  timers.advance(DEAD_AFTER_MS - 1);
  assert.equal(count(), 1);
  timers.advance(1);
  assert.notEqual(stuck.closedWith, null, 'given up');
  assert.equal(stuck.onclose, null, 'its handlers are detached');
  assert.equal(statuses.at(-1), 'offline');
  timers.advance(250);
  assert.equal(count(), 2, 'retried with backoff');
  ws().open();
  timers.advance(DEAD_AFTER_MS - 1000); // an open socket is not "stuck"
  assert.equal(count(), 2);
});
