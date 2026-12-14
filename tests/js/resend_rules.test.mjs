// When a scene group's Re-send is disabled: panel.js and admin.js agree with the shared table that
// tests/web/test_resend_rules.py checks the Python rules against (controls.resend_disabled and
// live.scene_resend_disabled). Run: node --test tests/js/*.test.mjs

import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import { resendDisabled as adminResendDisabled } from '../../src/automation_server/static/js/admin.js';
import { resendDisabled as panelResendDisabled } from '../../src/automation_server/static/js/panel.js';

const CASES = JSON.parse(readFileSync(new URL('../fixtures/resend_rules.json', import.meta.url), 'utf8'));

test('panel.js resendDisabled matches the shared table (mirrors controls.resend_disabled)', () => {
  assert.ok(CASES.panel.length > 0);
  for (const c of CASES.panel) {
    assert.equal(panelResendDisabled(c.keys, c.state, { broken: c.broken, reapply: c.reapply }), c.disabled, c.name);
  }
});

test('panel.js keeps Re-send disabled while one is waiting for its ack', () => {
  const state = { value: 'full', status: 'assumed', available: true, other: false };
  assert.equal(panelResendDisabled(['full'], state), false);
  assert.equal(panelResendDisabled(['full'], state, { busy: true }), true);
});

test('admin.js resendDisabled matches the shared table (mirrors live.scene_resend_disabled)', () => {
  assert.ok(CASES.admin.length > 0);
  for (const c of CASES.admin) {
    const options = { usable: c.usable, sceneGroup: true, reapply: c.reapply };
    assert.equal(adminResendDisabled(c.state, options), c.disabled, c.name);
  }
});

test('admin.js: a confirmed level or mute can always be re-sent', () => {
  assert.equal(adminResendDisabled({ value: 0.5, status: 'confirmed' }, { usable: true }), false);
  assert.equal(adminResendDisabled({ value: null, status: 'unknown' }, { usable: true }), true);
});
