/**
 * Theme toggle (architecture §10.2). Loaded as a deferred module by every page shell.
 *
 * The server already rendered <html data-theme> and <meta name="color-scheme"> (web/beforeware.py),
 * so nothing here runs before first paint. This module only handles changes:
 *
 * - **Page toggles** are the [data-theme-toggle] groups (web/components/toggles.py ThemeToggle)
 *   whose data-theme-target matches the page surface (<html data-theme-key>: "app" or "panel").
 *   A click on one of their [data-theme-value] buttons applies the mode at once: data-theme, the
 *   color-scheme meta and aria-pressed on every page toggle.
 * - App pages (<html data-theme-key="app">) persist it in the non-HttpOnly `as_theme_app` cookie
 *   (SameSite=Lax, one year; the name comes from the toggle's data-theme-cookie).
 * - Kiosk pages (data-theme-key="panel") never write a cookie: when the toggle carries
 *   data-post-url (the advanced page), the mode is POSTed there as the form field `mode`
 *   (same-origin fetch with HX-Request / X-Requested-With headers); on failure the previous
 *   theme comes back and a `theme:error` event fires.
 * - **Remote toggles** (a data-theme-target="panel" toggle on an app page, e.g. Admin -> Panels)
 *   set another surface's theme: they POST to their data-post-url and update only their own
 *   aria-pressed. The page theme, its cookie and the other toggles are never touched; the click is
 *   compared with the toggle's own pressed button, and a failure reverts only that toggle.
 * - The POST counts as saved only for a 2xx answer **without a redirect** (a 303 to a sign-in or
 *   panel page means the theme was not stored).
 * - Other scripts apply a theme pushed by the server (live `theme` message) without importing this
 *   file: document.dispatchEvent(new CustomEvent('theme:apply', {detail: {mode}})).
 * - Every applied change fires `theme:changed` ({mode}) on document.
 */

export const THEME_MODES = Object.freeze(['light', 'system', 'dark']);
export const APP_THEME_COOKIE = 'as_theme_app';
const SCHEMES = Object.freeze({ light: 'light', dark: 'dark', system: 'light dark' });
const COOKIE_MAX_AGE = 31536000; // one year, under the 400-day cookie cap

/** True for "light", "dark" and "system". */
export function isThemeMode(mode) {
  return typeof mode === 'string' && Object.prototype.hasOwnProperty.call(SCHEMES, mode);
}

/** The mode currently on <html> ("system" when missing or invalid). */
export function currentTheme(doc = document) {
  const mode = doc.documentElement.dataset.theme;
  return isThemeMode(mode) ? mode : 'system';
}

/** The page surface: "panel" on kiosk pages, else "app". */
export function pageSurface(doc = document) {
  return doc.documentElement.dataset.themeKey === 'panel' ? 'panel' : 'app';
}

/** True when `toggle` controls this page's own theme (its target is the page surface). */
export function isPageToggle(toggle, doc = document) {
  const target = toggle?.dataset?.themeTarget;
  return !target || target === pageSurface(doc);
}

/** The mode a toggle shows as pressed (null when none is). */
export function toggleMode(toggle) {
  for (const button of toggle.querySelectorAll('[data-theme-value]')) {
    if (button.getAttribute('aria-pressed') === 'true') return button.dataset.themeValue;
  }
  return null;
}

/** Set aria-pressed on one toggle's buttons to match `mode`. */
export function setToggleMode(toggle, mode) {
  for (const button of toggle.querySelectorAll('[data-theme-value]')) {
    button.setAttribute('aria-pressed', String(button.dataset.themeValue === mode));
  }
}

/** Set aria-pressed on every page toggle to match `mode` (remote toggles keep their own state). */
export function syncToggles(mode, doc = document) {
  for (const toggle of doc.querySelectorAll('[data-theme-toggle]')) {
    if (isPageToggle(toggle, doc)) setToggleMode(toggle, mode);
  }
}

/** Apply a mode to the page (no persistence). Returns false for an unknown mode. */
export function applyTheme(mode, doc = document) {
  if (!isThemeMode(mode)) return false;
  doc.documentElement.dataset.theme = mode;
  let meta = doc.querySelector('meta[name="color-scheme"]');
  if (!meta) {
    meta = doc.createElement('meta');
    meta.setAttribute('name', 'color-scheme');
    doc.head.prepend(meta);
  }
  meta.setAttribute('content', SCHEMES[mode]);
  syncToggles(mode, doc);
  doc.dispatchEvent(new CustomEvent('theme:changed', { detail: { mode } }));
  return true;
}

/** Persist an app-page theme in its cookie (never used on kiosk pages). */
export function writeThemeCookie(mode, { name = APP_THEME_COOKIE, doc = document } = {}) {
  if (!isThemeMode(mode) || !/^[A-Za-z0-9_-]+$/.test(name)) return;
  const secure = doc.location?.protocol === 'https:' ? '; Secure' : '';
  doc.cookie = `${name}=${mode}; Path=/; Max-Age=${COOKIE_MAX_AGE}; SameSite=Lax${secure}`;
}

function sameOrigin(url, doc) {
  try {
    return new URL(url, doc.baseURI).origin === doc.location.origin;
  } catch {
    return false;
  }
}

/**
 * POST `mode` to a toggle's data-post-url. Resolves when the server stored it (2xx, no redirect);
 * rejects otherwise.
 */
async function postMode(url, mode) {
  const response = await fetch(url, {
    method: 'POST',
    credentials: 'same-origin',
    redirect: 'manual',
    headers: { 'HX-Request': 'true', 'X-Requested-With': 'fetch' },
    body: new URLSearchParams({ mode }),
  });
  if (response.type === 'opaqueredirect' || response.redirected) throw new Error('redirected');
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
}

function reportFailure(mode, error, doc) {
  doc.dispatchEvent(new CustomEvent('theme:error', { detail: { mode, error: String(error) } }));
  doc.dispatchEvent(new CustomEvent('toast', { detail: { message: 'The theme could not be saved.', kind: 'error' } }));
}

/** A remote toggle: POST, then update only that toggle (never the page). */
async function setRemoteTheme(mode, toggle, doc) {
  const postUrl = toggle.dataset.postUrl;
  if (!postUrl || !sameOrigin(postUrl, doc)) return false;
  const previous = toggleMode(toggle);
  setToggleMode(toggle, mode);
  toggle.setAttribute('aria-busy', 'true');
  try {
    await postMode(postUrl, mode);
    return true;
  } catch (error) {
    setToggleMode(toggle, previous);
    reportFailure(mode, error, doc);
    return false;
  } finally {
    toggle.removeAttribute('aria-busy');
  }
}

/**
 * Apply and persist a mode chosen on `toggle` (the [data-theme-toggle] element, optional).
 * Resolves to true when the change stuck.
 */
export async function setTheme(mode, toggle = null, doc = document) {
  if (!isThemeMode(mode)) return false;
  if (toggle && !isPageToggle(toggle, doc)) return setRemoteTheme(mode, toggle, doc);
  const previous = currentTheme(doc);
  const postUrl = toggle?.dataset.postUrl;
  applyTheme(mode, doc);
  if (postUrl) {
    if (!sameOrigin(postUrl, doc)) {
      applyTheme(previous, doc);
      return false;
    }
    toggle.setAttribute('aria-busy', 'true');
    try {
      await postMode(postUrl, mode);
      return true;
    } catch (error) {
      applyTheme(previous, doc);
      reportFailure(mode, error, doc);
      return false;
    } finally {
      toggle.removeAttribute('aria-busy');
    }
  }
  if (pageSurface(doc) !== 'panel') writeThemeCookie(mode, { name: toggle?.dataset.themeCookie || APP_THEME_COOKIE, doc });
  return true;
}

function onClick(event) {
  const button = event.target instanceof Element ? event.target.closest('[data-theme-value]') : null;
  const toggle = button?.closest('[data-theme-toggle]');
  if (!toggle || toggle.getAttribute('aria-busy') === 'true' || toggle.getAttribute('aria-disabled') === 'true') return;
  const mode = button.dataset.themeValue;
  const shown = isPageToggle(toggle) ? currentTheme() : toggleMode(toggle);
  if (!isThemeMode(mode) || mode === shown) return;
  setTheme(mode, toggle);
}

const BOUND = Symbol.for('automation_server.theme.bound');
if (typeof document !== 'undefined' && !globalThis[BOUND]) {
  globalThis[BOUND] = true;
  document.addEventListener('click', onClick);
  document.addEventListener('theme:apply', (event) => applyTheme(event.detail?.mode));
  syncToggles(currentTheme());
}
