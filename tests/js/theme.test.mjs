// Tests for static/js/theme.js with a tiny fake document. Run: node --test tests/js/*.test.mjs

import assert from 'node:assert/strict';
import { afterEach, test } from 'node:test';

import {
  APP_THEME_COOKIE,
  applyTheme,
  currentTheme,
  isPageToggle,
  isThemeMode,
  setTheme,
  syncToggles,
  toggleMode,
  writeThemeCookie,
} from '../../src/automation_server/static/js/theme.js';

class Node extends EventTarget {
  constructor(attrs = {}, dataset = {}) {
    super();
    this.attrs = new Map(Object.entries(attrs));
    this.dataset = { ...dataset };
  }
  getAttribute(name) {
    return this.attrs.has(name) ? this.attrs.get(name) : null;
  }
  setAttribute(name, value) {
    this.attrs.set(name, String(value));
  }
  removeAttribute(name) {
    this.attrs.delete(name);
  }
}

/** A [data-theme-toggle] group with Light/System/Dark buttons, `mode` pressed. */
class Toggle extends Node {
  constructor(dataset = {}, mode = null) {
    super({}, { themeToggle: '', ...dataset });
    this.buttons = ['light', 'system', 'dark'].map(
      (m) => new Node({ 'aria-pressed': String(m === mode) }, { themeValue: m }),
    );
  }
  querySelectorAll(sel) {
    return sel === '[data-theme-value]' ? this.buttons : [];
  }
}

function fakeDocument({ theme = 'system', key = 'app', protocol = 'http:', extra = [] } = {}) {
  const meta = new Node({ name: 'color-scheme', content: 'light dark' });
  const toggle = new Toggle({ themeTarget: key }, theme);
  const toggles = [toggle, ...extra];
  const doc = new EventTarget();
  Object.assign(doc, {
    documentElement: { dataset: { theme, themeKey: key } },
    head: { prepend() {} },
    cookie: '',
    baseURI: 'http://panel.local:8000/panel/main/advanced',
    location: { origin: 'http://panel.local:8000', protocol },
    toggle,
    meta,
    querySelector: (sel) => (sel === 'meta[name="color-scheme"]' ? meta : null),
    querySelectorAll: (sel) => (sel === '[data-theme-toggle]' ? toggles : []),
    createElement: () => new Node(),
  });
  return doc;
}

function pressedOn(toggle) {
  return toggle.buttons.filter((b) => b.getAttribute('aria-pressed') === 'true').map((b) => b.dataset.themeValue);
}

function pressed(doc) {
  return pressedOn(doc.toggle);
}

/** A panel theme toggle as Admin -> Panels renders it, showing the panel's stored `mode`. */
function panelToggle(mode = 'light') {
  return new Toggle({ themeTarget: 'panel', postUrl: '/panel/main/theme', panel: 'main' }, mode);
}

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

test('only light, dark and system are modes', () => {
  assert.ok(isThemeMode('dark') && isThemeMode('light') && isThemeMode('system'));
  assert.ok(!isThemeMode('Dark') && !isThemeMode('toString') && !isThemeMode(undefined));
});

test('applyTheme sets data-theme, the color-scheme meta and aria-pressed, and announces it', () => {
  const doc = fakeDocument();
  const seen = [];
  doc.addEventListener('theme:changed', (e) => seen.push(e.detail.mode));
  assert.equal(applyTheme('dark', doc), true);
  assert.equal(doc.documentElement.dataset.theme, 'dark');
  assert.equal(doc.meta.getAttribute('content'), 'dark');
  assert.deepEqual(pressed(doc), ['dark']);
  applyTheme('system', doc);
  assert.equal(doc.meta.getAttribute('content'), 'light dark');
  assert.deepEqual(seen, ['dark', 'system']);
  assert.equal(applyTheme('sepia', doc), false);
  assert.equal(currentTheme(doc), 'system');
});

test('app pages persist the choice in the as_theme_app cookie (Lax, one year)', async () => {
  const doc = fakeDocument();
  const toggle = new Node({}, { themeCookie: APP_THEME_COOKIE });
  assert.equal(await setTheme('light', toggle, doc), true);
  assert.equal(doc.cookie, 'as_theme_app=light; Path=/; Max-Age=31536000; SameSite=Lax');
  const secure = fakeDocument({ protocol: 'https:' });
  writeThemeCookie('dark', { doc: secure });
  assert.match(secure.cookie, /; Secure$/);
  const bad = fakeDocument();
  writeThemeCookie('dark', { name: 'x; Domain=evil', doc: bad });
  assert.equal(bad.cookie, '');
});

test('kiosk toggles POST the mode and never write a cookie', async () => {
  const doc = fakeDocument({ theme: 'dark', key: 'panel' });
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push([url, init.method, init.headers['HX-Request'], String(init.body), init.redirect]);
    return { ok: true, status: 204, type: 'basic', redirected: false };
  };
  const toggle = new Node({}, { postUrl: '/panel/main/theme' });
  assert.equal(await setTheme('light', toggle, doc), true);
  assert.deepEqual(calls, [['/panel/main/theme', 'POST', 'true', 'mode=light', 'manual']]);
  assert.equal(doc.cookie, '');
  assert.equal(doc.documentElement.dataset.theme, 'light');
  assert.equal(toggle.getAttribute('aria-busy'), null);
});

test('a kiosk page without a post URL applies locally only', async () => {
  const doc = fakeDocument({ key: 'panel' });
  assert.equal(await setTheme('dark', new Node(), doc), true);
  assert.equal(doc.cookie, '');
});

test('a failed POST restores the previous theme and reports the error', async () => {
  const doc = fakeDocument({ theme: 'dark', key: 'panel' });
  const errors = [];
  doc.addEventListener('theme:error', (e) => errors.push(e.detail.mode));
  globalThis.fetch = async () => ({ ok: false, status: 403 });
  assert.equal(await setTheme('light', new Node({}, { postUrl: '/panel/main/theme' }), doc), false);
  assert.equal(doc.documentElement.dataset.theme, 'dark');
  assert.deepEqual(pressed(doc), ['dark']);
  assert.deepEqual(errors, ['light']);
});

test('a cross-origin post URL is refused without a request', async () => {
  const doc = fakeDocument({ theme: 'dark', key: 'panel' });
  globalThis.fetch = async () => assert.fail('must not fetch');
  assert.equal(await setTheme('light', new Node({}, { postUrl: 'http://evil.example/x' }), doc), false);
  assert.equal(doc.documentElement.dataset.theme, 'dark');
});

test('a redirected POST (expired elevation -> 303) is a failure, not a save', async () => {
  for (const response of [
    { ok: false, status: 0, type: 'opaqueredirect', redirected: false },
    { ok: true, status: 200, type: 'basic', redirected: true },
  ]) {
    const doc = fakeDocument({ theme: 'dark', key: 'panel' });
    const errors = [];
    doc.addEventListener('theme:error', (e) => errors.push(e.detail.error));
    globalThis.fetch = async () => response;
    assert.equal(await setTheme('light', new Node({}, { postUrl: '/panel/main/theme' }), doc), false);
    assert.equal(doc.documentElement.dataset.theme, 'dark');
    assert.deepEqual(errors, ['Error: redirected']);
  }
});

// ------------------------------------------------------------------ panel toggles on app pages
test('a panel toggle on an app page is remote; page toggles follow the page surface', () => {
  const remote = panelToggle('light');
  const doc = fakeDocument({ theme: 'system', key: 'app', extra: [remote] });
  assert.equal(isPageToggle(doc.toggle, doc), true);
  assert.equal(isPageToggle(remote, doc), false);
  assert.equal(isPageToggle(new Node(), doc), true); // no target: the page's own toggle
  const kiosk = fakeDocument({ key: 'panel' });
  assert.equal(isPageToggle(panelToggle(), kiosk), true); // the advanced page's own toggle
  // Page theme changes (load-time sync, theme:apply) never rewrite the panel's stored state.
  syncToggles('dark', doc);
  applyTheme('dark', doc);
  assert.deepEqual(pressed(doc), ['dark']);
  assert.deepEqual(pressedOn(remote), ['light']);
  assert.equal(toggleMode(remote), 'light');
});

test('a panel toggle on an app page POSTs and updates only itself', async () => {
  const remote = panelToggle('light');
  const doc = fakeDocument({ theme: 'dark', key: 'app', extra: [remote] });
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push([url, String(init.body)]);
    return { ok: true, status: 204, type: 'basic', redirected: false };
  };
  const changed = [];
  doc.addEventListener('theme:changed', (e) => changed.push(e.detail.mode));
  // The admin page is dark; setting the (light) panel to dark must still POST.
  assert.equal(await setTheme('dark', remote, doc), true);
  assert.deepEqual(calls, [['/panel/main/theme', 'mode=dark']]);
  assert.deepEqual(pressedOn(remote), ['dark']);
  assert.equal(remote.getAttribute('aria-busy'), null);
  // ...and choosing light for the panel leaves the admin page dark, with no cookie.
  assert.equal(await setTheme('light', remote, doc), true);
  assert.equal(doc.documentElement.dataset.theme, 'dark');
  assert.equal(doc.meta.getAttribute('content'), 'light dark'); // untouched
  assert.deepEqual(pressed(doc), ['dark']);
  assert.deepEqual(pressedOn(remote), ['light']);
  assert.equal(doc.cookie, '');
  assert.deepEqual(changed, []);
});

test('a failed remote POST reverts only that toggle', async () => {
  const remote = panelToggle('light');
  const doc = fakeDocument({ theme: 'system', key: 'app', extra: [remote] });
  const errors = [];
  doc.addEventListener('theme:error', (e) => errors.push(e.detail.mode));
  globalThis.fetch = async () => ({ ok: false, status: 403, type: 'basic', redirected: false });
  assert.equal(await setTheme('dark', remote, doc), false);
  assert.deepEqual(pressedOn(remote), ['light']);
  assert.deepEqual(pressed(doc), ['system']);
  assert.equal(doc.documentElement.dataset.theme, 'system');
  assert.deepEqual(errors, ['dark']);
  // A remote toggle without a same-origin post URL does nothing.
  globalThis.fetch = async () => assert.fail('must not fetch');
  const foreign = new Toggle({ themeTarget: 'panel', postUrl: 'http://evil.example/x' }, 'light');
  assert.equal(await setTheme('dark', foreign, doc), false);
  assert.deepEqual(pressedOn(foreign), ['light']);
});
