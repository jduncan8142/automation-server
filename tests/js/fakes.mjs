// Minimal DOM and timer fakes for testing the design-system modules under `node --test`.
// Only what slider.js and theme.js touch is implemented.

export class FakeTimers {
  constructor() {
    this.t = 0;
    this.nextId = 1;
    this.queue = [];
  }

  now() {
    return this.t;
  }

  setTimeout(fn, ms) {
    const id = this.nextId++;
    this.queue.push({ id, at: this.t + Math.max(0, ms), fn });
    return id;
  }

  clearTimeout(id) {
    this.queue = this.queue.filter((task) => task.id !== id);
  }

  /** Move the clock forward, running due timers in order. */
  advance(ms) {
    const target = this.t + ms;
    for (;;) {
      const due = this.queue.filter((task) => task.at <= target).sort((a, b) => a.at - b.at)[0];
      if (!due) break;
      this.queue = this.queue.filter((task) => task !== due);
      this.t = due.at;
      due.fn();
    }
    this.t = target;
  }
}

class FakeClassList {
  constructor() {
    this.names = new Set();
  }
  add(...names) {
    for (const n of names) this.names.add(n);
  }
  remove(...names) {
    for (const n of names) this.names.delete(n);
  }
  toggle(name, force) {
    const on = force === undefined ? !this.names.has(name) : Boolean(force);
    if (on) this.names.add(name);
    else this.names.delete(name);
    return on;
  }
  contains(name) {
    return this.names.has(name);
  }
}

class FakeStyle {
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

export class FakeElement extends EventTarget {
  constructor(doc, { cls = [], dataset = {}, attrs = {}, rect = { width: 30, height: 300 }, id } = {}) {
    super();
    this.ownerDocument = doc;
    this.classList = new FakeClassList();
    this.classList.add(...cls);
    this.dataset = { ...dataset };
    this.attrs = new Map(Object.entries(attrs));
    this.style = new FakeStyle();
    this.children = [];
    this.rect = rect;
    this.textContent = '';
    this.captured = new Set();
    this.hidden = false;
    if (id) {
      this.id = id;
      doc.byId.set(id, this);
    }
  }

  set className(value) {
    this.classList = new FakeClassList();
    this.classList.add(...value.split(/\s+/).filter(Boolean));
  }

  append(...children) {
    this.children.push(...children);
  }

  prepend(child) {
    this.children.unshift(child);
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

  matches(selector) {
    if (selector.startsWith('.')) return this.classList.contains(selector.slice(1));
    const attr = selector.match(/^\[data-([a-z-]+)\]$/);
    if (attr) {
      const key = attr[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      return key in this.dataset;
    }
    return false;
  }

  *descendants() {
    for (const child of this.children) {
      yield child;
      yield* child.descendants();
    }
  }

  querySelector(selector) {
    for (const el of this.descendants()) if (el.matches(selector)) return el;
    return null;
  }

  querySelectorAll(selector) {
    return [...this.descendants()].filter((el) => el.matches(selector));
  }

  getBoundingClientRect() {
    return this.rect;
  }

  setPointerCapture(id) {
    this.captured.add(id);
  }

  focus() {}
}

export class FakeDocument extends EventTarget {
  constructor() {
    super();
    this.byId = new Map();
    this.defaultView = null;
  }

  getElementById(id) {
    return this.byId.get(id) ?? null;
  }

  createElement() {
    return new FakeElement(this);
  }
}

/** Build a slider element shaped like web/components/slider.py renders it. */
export function makeSlider({ dataset = {}, rect, readout = false, muted = false } = {}) {
  const doc = new FakeDocument();
  const el = new FakeElement(doc, { cls: ['slider'], dataset: { slider: '', ...dataset }, attrs: { role: 'slider' } });
  if (muted) el.classList.add('is-muted');
  const track = new FakeElement(doc, { cls: ['slider-track'], rect });
  const clip = new FakeElement(doc, { cls: ['slider-clip'] });
  const line = new FakeElement(doc, { cls: ['slider-line'], dataset: { at: '0.75' } });
  track.append(clip, line);
  el.append(track);
  let out = null;
  if (readout) {
    out = new FakeElement(doc, { cls: ['readout'], id: 'ro' });
    out.append(new FakeElement(doc, { cls: ['readout-value'] }), new FakeElement(doc, { cls: ['readout-unit'] }));
    el.dataset.readout = 'ro';
  }
  return { doc, el, track, out };
}

/** A pointer-like event (node has no PointerEvent). */
export function pointer(type, { x = 0, y = 0, id = 1, kind = 'touch', button = 0 } = {}) {
  return Object.assign(new Event(type), { clientX: x, clientY: y, pointerId: id, pointerType: kind, button });
}

export function key(type, name) {
  return Object.assign(new Event(type, { cancelable: true }), { key: name });
}

/** Collect the values of slider:input / slider:change events on an element. */
export function record(el) {
  const events = [];
  for (const type of ['slider:input', 'slider:change']) {
    el.addEventListener(type, (e) => events.push([type.slice(7), e.detail.value]));
  }
  return events;
}
