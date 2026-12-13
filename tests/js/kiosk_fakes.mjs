// A small DOM + timer fake for the kiosk modules under `node --test` (tiles, keypad, live, idle,
// panel). Supports what those modules touch: attributes with a live `dataset`, classList, style
// custom properties, hidden, events with capture/target/bubble phases (event.target stays the
// original element), closest(), and querySelector(All) with compound selectors (tag, .class,
// [attr], [attr="value"]) joined by descendant combinators.

const kebab = (prop) => prop.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`);

class FakeTarget {
  constructor() {
    this._listeners = new Map();
  }

  addEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : Boolean(opts?.capture);
    const list = this._listeners.get(type) ?? [];
    list.push({ fn, capture, once: Boolean(opts?.once) });
    this._listeners.set(type, list);
  }

  removeEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : Boolean(opts?.capture);
    this._listeners.set(type, (this._listeners.get(type) ?? []).filter((l) => l.fn !== fn || l.capture !== capture));
  }

  _path() {
    const path = [];
    for (let n = this; n; n = n.parentElement ?? (n.ownerDocument && n === n.ownerDocument.documentElement ? n.ownerDocument : null)) {
      path.push(n);
      if (n instanceof FakeDocument) break;
    }
    return path;
  }

  _call(event, phase) {
    for (const l of [...(this._listeners.get(event.type) ?? [])]) {
      if (phase === 'capture' && !l.capture) continue;
      if (phase === 'bubble' && l.capture) continue;
      if (l.once) this.removeEventListener(event.type, l.fn, { capture: l.capture });
      Object.defineProperty(event, 'currentTarget', { value: this, configurable: true });
      l.fn.call(this, event);
    }
  }

  dispatchEvent(event) {
    Object.defineProperty(event, 'target', { value: this, configurable: true });
    let stopped = false;
    const stop = event.stopPropagation.bind(event);
    event.stopPropagation = () => {
      stopped = true;
      stop();
    };
    const path = this._path();
    for (let i = path.length - 1; i > 0 && !stopped; i--) path[i]._call(event, 'capture');
    if (!stopped) this._call(event, 'target');
    if (event.bubbles) for (let i = 1; i < path.length && !stopped; i++) path[i]._call(event, 'bubble');
    return !event.defaultPrevented;
  }
}

class ClassList {
  constructor(el) {
    this.el = el;
  }
  #names() {
    return new Set((this.el.getAttribute('class') ?? '').split(/\s+/).filter(Boolean));
  }
  #write(names) {
    this.el.setAttribute('class', [...names].join(' '));
  }
  add(...names) {
    const set = this.#names();
    names.forEach((n) => set.add(n));
    this.#write(set);
  }
  remove(...names) {
    const set = this.#names();
    names.forEach((n) => set.delete(n));
    this.#write(set);
  }
  toggle(name, force) {
    const set = this.#names();
    const on = force === undefined ? !set.has(name) : Boolean(force);
    if (on) set.add(name);
    else set.delete(name);
    this.#write(set);
    return on;
  }
  contains(name) {
    return this.#names().has(name);
  }
}

class Style {
  constructor() {
    this.props = new Map();
  }
  setProperty(name, value) {
    this.props.set(name, String(value));
  }
  getPropertyValue(name) {
    return this.props.get(name) ?? '';
  }
}

function parseCompound(text) {
  const parts = { tag: null, classes: [], attrs: [] };
  const re = /^([a-zA-Z][\w-]*)|\.([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]/g;
  let m;
  while ((m = re.exec(text))) {
    if (m[1]) parts.tag = m[1].toUpperCase();
    else if (m[2]) parts.classes.push(m[2]);
    else parts.attrs.push([m[3], m[4]]);
  }
  return parts;
}

function splitSelector(selector) {
  const out = [];
  let depth = 0;
  let quoted = false;
  let cur = '';
  for (const ch of selector.trim()) {
    if (ch === '"') quoted = !quoted;
    if (!quoted && ch === '[') depth++;
    if (!quoted && ch === ']') depth--;
    if (ch === ' ' && depth === 0 && !quoted) {
      if (cur) out.push(cur);
      cur = '';
    } else cur += ch;
  }
  if (cur) out.push(cur);
  return out.map(parseCompound);
}

function matchesCompound(el, c) {
  if (!(el instanceof FakeElement)) return false;
  if (c.tag && el.tagName !== c.tag) return false;
  for (const cls of c.classes) if (!el.classList.contains(cls)) return false;
  for (const [name, value] of c.attrs) {
    if (!el.hasAttribute(name)) return false;
    if (value !== undefined && el.getAttribute(name) !== value) return false;
  }
  return true;
}

export class FakeElement extends FakeTarget {
  constructor(doc, tag = 'div') {
    super();
    this.ownerDocument = doc;
    this.tagName = tag.toUpperCase();
    this.attributes = new Map();
    this.children = [];
    this.parentElement = null;
    this.classList = new ClassList(this);
    this.style = new Style();
    this._text = '';
    this.value = '';
    this.inert = false;
    this.dataset = new Proxy(
      {},
      {
        get: (_, prop) => (typeof prop === 'string' ? (this.getAttribute(`data-${kebab(prop)}`) ?? undefined) : undefined),
        set: (_, prop, value) => {
          this.setAttribute(`data-${kebab(prop)}`, value);
          return true;
        },
        deleteProperty: (_, prop) => {
          this.removeAttribute(`data-${kebab(prop)}`);
          return true;
        },
        has: (_, prop) => this.hasAttribute(`data-${kebab(prop)}`),
      },
    );
  }

  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join('');
  }
  set textContent(value) {
    this._text = String(value);
    this.children = [];
  }
  get hidden() {
    return this.hasAttribute('hidden');
  }
  set hidden(on) {
    if (on) this.setAttribute('hidden', '');
    else this.removeAttribute('hidden');
  }
  get disabled() {
    return this.hasAttribute('disabled');
  }
  set disabled(on) {
    if (on) this.setAttribute('disabled', '');
    else this.removeAttribute('disabled');
  }
  get className() {
    return this.getAttribute('class') ?? '';
  }
  set className(value) {
    this.setAttribute('class', value);
  }
  get offsetWidth() {
    return 100;
  }
  get tabIndex() {
    return Number(this.getAttribute('tabindex') ?? 0);
  }
  set tabIndex(v) {
    this.setAttribute('tabindex', String(v));
  }

  getAttribute(name) {
    return this.attributes.has(name) ? this.attributes.get(name) : null;
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  removeAttribute(name) {
    this.attributes.delete(name);
  }
  hasAttribute(name) {
    return this.attributes.has(name);
  }

  append(...nodes) {
    for (const n of nodes) {
      n.parentElement = this;
      this.children.push(n);
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._text = '';
    this.append(...nodes);
  }
  remove() {
    if (this.parentElement) this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
    this.parentElement = null;
  }
  contains(other) {
    for (let n = other; n; n = n.parentElement) if (n === this) return true;
    return false;
  }

  *descendants() {
    for (const child of this.children) {
      yield child;
      yield* child.descendants();
    }
  }

  matches(selector) {
    if (selector.includes(',')) return selector.split(',').some((part) => this.matches(part.trim()));
    const chain = splitSelector(selector);
    if (!matchesCompound(this, chain[chain.length - 1])) return false;
    let node = this.parentElement;
    for (let i = chain.length - 2; i >= 0; i--) {
      while (node && !matchesCompound(node, chain[i])) node = node.parentElement;
      if (!node) return false;
      node = node.parentElement;
    }
    return true;
  }
  closest(selector) {
    for (let n = this; n; n = n.parentElement) if (n.matches(selector)) return n;
    return null;
  }
  querySelector(selector) {
    for (const el of this.descendants()) if (el.matches(selector)) return el;
    return null;
  }
  querySelectorAll(selector) {
    return [...this.descendants()].filter((el) => el.matches(selector));
  }
  getBoundingClientRect() {
    return { width: 100, height: 300 };
  }
  setPointerCapture() {}
  focus() {
    this.ownerDocument.activeElement = this;
  }
  click() {
    this.dispatchEvent(new Event('click', { bubbles: true, cancelable: true }));
  }
}

export class FakeDocument extends FakeTarget {
  constructor() {
    super();
    this.documentElement = new FakeElement(this, 'html');
    this.body = new FakeElement(this, 'body');
    this.documentElement.append(this.body);
    this.activeElement = null;
  }
  createElement(tag) {
    return new FakeElement(this, tag);
  }
  createElementNS(_ns, tag) {
    return new FakeElement(this, tag);
  }
  getElementById(id) {
    return this.documentElement.querySelector(`[id="${id}"]`);
  }
  querySelector(selector) {
    return this.documentElement.matches(selector) ? this.documentElement : this.documentElement.querySelector(selector);
  }
  querySelectorAll(selector) {
    return this.documentElement.querySelectorAll(selector);
  }
}

/** h(doc, 'button', {class: 'tile', 'data-option': 'full'}, ...children | 'text') */
export function h(doc, tag, attrs = {}, ...children) {
  const el = doc.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === true) el.setAttribute(name, '');
    else if (value !== false && value !== null && value !== undefined) el.setAttribute(name, value);
  }
  for (const child of children) {
    if (typeof child === 'string') el._text += child;
    else el.append(child);
  }
  return el;
}

/** Timers on a virtual clock (setTimeout/setInterval/raf), advanced explicitly. */
export class Clock {
  constructor(start = 1000) {
    this.t = start;
    this.nextId = 1;
    this.tasks = [];
    this.intervals = new Set();
  }
  now() {
    return this.t;
  }
  setTimeout(fn, ms) {
    const id = this.nextId++;
    this.tasks.push({ id, at: this.t + Math.max(0, ms), fn });
    return id;
  }
  clearTimeout(id) {
    this.tasks = this.tasks.filter((task) => task.id !== id);
  }
  setInterval(fn, ms) {
    const id = this.nextId++;
    this.intervals.add(id);
    const run = () => {
      if (!this.intervals.has(id)) return;
      this.tasks.push({ id, at: this.t + ms, fn: run });
      fn();
    };
    this.tasks.push({ id, at: this.t + ms, fn: run });
    return id;
  }
  clearInterval(id) {
    this.intervals.delete(id);
    this.clearTimeout(id);
  }
  raf(fn) {
    return this.setTimeout(() => fn(this.t), 16);
  }
  caf(id) {
    this.clearTimeout(id);
  }
  advance(ms) {
    const target = this.t + ms;
    for (;;) {
      const due = this.tasks.filter((task) => task.at <= target).sort((a, b) => a.at - b.at)[0];
      if (!due) break;
      this.tasks = this.tasks.filter((task) => task !== due);
      this.t = due.at;
      due.fn();
    }
    this.t = target;
  }
}

export function pointer(type, { id = 1, kind = 'touch', button = 0, buttons = 1 } = {}) {
  return Object.assign(new Event(type, { bubbles: true, cancelable: true }), { pointerId: id, pointerType: kind, button, buttons });
}

export function keyEvent(type, key, { repeat = false } = {}) {
  return Object.assign(new Event(type, { bubbles: true, cancelable: true }), { key, repeat });
}
