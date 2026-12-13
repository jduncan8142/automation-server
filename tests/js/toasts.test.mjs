// Tests for static/js/toasts.js: the visible cap and repeat folding. Run: node --test tests/js/*.test.mjs

import assert from 'node:assert/strict';
import { afterEach, mock, test } from 'node:test';

import { MAX_VISIBLE, showToast } from '../../src/automation_server/static/js/toasts.js';
import { FakeDocument, FakeElement } from './fakes.mjs';

/** FakeElement plus the tree edits toasts.js uses (parent links, remove, after). */
class TreeElement extends FakeElement {
  append(...children) {
    for (const child of children) child.parent = this;
    super.append(...children);
  }

  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }

  after(node) {
    const siblings = this.parent.children;
    node.parent = this.parent;
    siblings.splice(siblings.indexOf(this) + 1, 0, node);
  }
}

class TreeDocument extends FakeDocument {
  createElement() {
    return new TreeElement(this);
  }

  createElementNS() {
    return new TreeElement(this);
  }
}

/** Fake timers for the module's global setTimeout; returns false where node lacks mock.timers. */
function useFakeTimers() {
  try {
    mock.timers.enable({ apis: ['setTimeout'] });
    return true;
  } catch {
    return false;
  }
}

afterEach(() => {
  try {
    mock.timers.reset();
  } catch {
    /* not enabled */
  }
});

function region() {
  const doc = new TreeDocument();
  const host = new TreeElement(doc, { id: 'toasts', dataset: { sprite: '/static/icons/sprite.svg' } });
  return { doc, host };
}

function shown(host) {
  return host.children.filter((el) => !el.classList.contains('is-leaving'));
}

test('at most three toasts show at once; the oldest leaves first', (t) => {
  if (!useFakeTimers()) return t.skip('mock.timers needs Node 20.4+');
  const { doc, host } = region();
  const first = showToast('Mixer offline', 'error', { doc });
  for (const message of ['Lights offline', 'Projector offline']) showToast(message, 'error', { doc });
  assert.equal(shown(host).length, MAX_VISIBLE);
  showToast('Amp offline', 'error', { doc });
  assert.equal(shown(host).length, MAX_VISIBLE);
  assert.ok(first.classList.contains('is-leaving'));
  mock.timers.tick(200);
  assert.ok(!host.children.includes(first));
});

test('a repeat of a visible toast is counted and restarts its timer', (t) => {
  if (!useFakeTimers()) return t.skip('mock.timers needs Node 20.4+');
  const { doc, host } = region();
  const el = showToast('Mixer offline', 'error', { doc });
  mock.timers.tick(8000);
  assert.equal(showToast('Mixer offline', 'error', { doc }), el);
  assert.equal(showToast('Mixer offline', 'error', { doc }), el);
  assert.equal(host.children.length, 1);
  assert.equal(el.querySelector('.toast-count').textContent, '×3');
  mock.timers.tick(8000); // 16 s after the first: the timer restarted on the repeat
  assert.ok(!el.classList.contains('is-leaving'));
  mock.timers.tick(1000);
  assert.ok(el.classList.contains('is-leaving'));
  // A different kind with the same text is a different toast.
  showToast('Mixer offline', 'info', { doc });
  assert.equal(shown(host).length, 1);
});
