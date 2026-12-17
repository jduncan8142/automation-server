"""What every admin page shares (Wave 4 review): one guard policy, one confirm dialog, one validation.

- The guard answers the same on every page family (dashboard, configuration, access/system): an htmx
  request without a session gets ``401`` + ``HX-Redirect: /login``; a refused htmx action gets ``403``
  with an error toast; a refused page load gets the admin shell with "no access".
- Every admin page carries the one styled confirm dialog (``#confirm-dialog``) and ``admin.js``, and
  every ``hx-confirm`` trigger speaks the same ``data-confirm-*`` vocabulary.
- The Dashboard's "Run validation" and System's "Check stored config" give the same verdict, both
  audited, and the System page then shows the same report as the Dashboard.
- Copy fixes: empty-site summaries, nav-group hints, the brand sample, the audit filter.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.web.test_admin_system_support import audit_rows, hx_post, login, svc_of, toast

from automation_server.core.model import ActorType, SiteConfig

HTMX_POSTS = ("/admin/validate", "/admin/system/validate", "/admin/devices/lights/apply")
"""One mutating route of each admin page family (dashboard, system, configuration)."""
PAGES = (
    "/admin",
    "/admin/panels",
    "/admin/panels/main",
    "/admin/controls",
    "/admin/devices",
    "/admin/users",
    "/admin/security",
    "/admin/audit",
    "/admin/settings",
    "/admin/brand",
    "/admin/system",
)


# --------------------------------------------------------------------------- one guard policy (F22)
@pytest.mark.parametrize("url", HTMX_POSTS)
def test_an_htmx_request_without_a_session_is_sent_to_sign_in_alike(client: TestClient, url: str) -> None:
    response = hx_post(client, url)
    assert response.status_code == 401 and response.headers["hx-redirect"] == "/login"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("url", HTMX_POSTS)
def test_a_refused_htmx_action_gets_the_same_toast(client: TestClient, url: str) -> None:
    login(client, "operator")
    response = hx_post(client, url)
    assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    assert toast(response) == ("You do not have permission to do that.", "error")


def test_a_history_restore_is_a_page_load_not_htmx(client: TestClient) -> None:
    """htmx asks for a whole page on a history restore: never answer it with an htmx redirect."""
    response = client.get(
        "/admin/devices",
        headers={"HX-Request": "true", "HX-History-Restore-Request": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 303 and response.headers["location"] == "/login"


@pytest.mark.parametrize("url", ["/admin/users", "/admin/settings"])
def test_a_refused_page_load_gets_the_admin_shell(client: TestClient, url: str) -> None:
    login(client, "operator")
    response = client.get(url)
    assert response.status_code == 403 and "admin-shell" in response.text
    assert "You don't have access to this page" in response.text and 'id="confirm-dialog"' in response.text


def test_background_refreshes_do_not_count_as_activity(client: TestClient) -> None:
    """The dashboard's socket-triggered partials resolve the session without touching it."""
    login(client)
    svc = svc_of(client)
    session = svc.repo.list_sessions()[0]
    with svc.db.connect() as conn:  # last seen two minutes ago (touches are rate-limited to a minute)
        conn.exec_driver_sql(
            "UPDATE sessions SET last_seen_at = datetime(last_seen_at, '-120 seconds') WHERE sid_hash = ?",
            (session.sid_hash,),
        )
    before = svc.repo.get_session(session.sid_hash).last_seen_at  # type: ignore[union-attr]
    for part in ("panels", "activity", "integrity", "live"):
        assert client.get(f"/admin/dashboard/{part}", headers={"HX-Request": "true"}).status_code == 200
    assert svc.repo.get_session(session.sid_hash).last_seen_at == before  # type: ignore[union-attr]
    client.get("/admin/devices")  # a page the user opened does
    assert svc.repo.get_session(session.sid_hash).last_seen_at > before  # type: ignore[union-attr]


# --------------------------------------------------------------------------- one confirm dialog (F22)
@pytest.mark.parametrize("url", PAGES)
def test_every_admin_page_has_one_confirm_dialog_and_admin_js(client: TestClient, url: str) -> None:
    login(client)
    html = client.get(url).text
    assert html.count('id="confirm-dialog"') == 1, url
    assert re.search(r'<script type="module" src="/static/js/admin\.js\?v=\w+"', html), url
    assert "sys-confirm" not in html and "data-confirm-label" not in html


def test_confirm_triggers_speak_one_vocabulary(client: TestClient) -> None:
    login(client)
    panel = client.get("/admin/panels/main").text
    assert 'data-confirm-title="Delete panel"' in panel and 'data-confirm-ok="Delete panel"' in panel


# --------------------------------------------------------------------------- one validation (F19)
def test_dashboard_and_system_checks_agree_on_a_device_that_failed_to_start(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    svc.devices._errors["audio"] = "start failed: [Errno 98] address already in use"
    dashboard = hx_post(client, "/admin/validate")
    system = hx_post(client, "/admin/system/validate")
    assert toast(dashboard) == toast(system) == ("Validation found 1 error.", "error")
    assert "address already in use" in dashboard.text and "address already in use" in system.text
    assert [r.detail for r in audit_rows(client, action="validation_run")] == [
        {"errors": 1, "warnings": 0},
        {"errors": 1, "warnings": 0},
    ]
    assert "address already in use" in client.get("/admin/system").text  # the same report stays


def test_system_check_reports_an_unloadable_configuration(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    with svc.db.connect() as conn:  # structurally invalid: the site cannot be loaded at all
        conn.exec_driver_sql("UPDATE bindings SET address = '' WHERE address = '/dca/1/fader'")
    response = hx_post(client, "/admin/system/validate")
    assert response.status_code == 200 and "Load failed" in response.text
    assert toast(response) == (
        "The saved configuration cannot be loaded; the running configuration is unchanged.",
        "error",
    )
    assert isinstance(svc.controls.site, SiteConfig) and not svc.controls.broken()  # still running


# --------------------------------------------------------------------------- copy (F42, F45, F58)
def test_an_empty_site_says_none_yet(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    svc.repo.replace_site(SiteConfig())
    client.portal.call(svc.controls.reload)
    assert "0 devices · none yet" in client.get("/admin/devices").text
    assert "0 controls · none yet" in client.get("/admin/controls").text
    dashboard = client.get("/admin").text
    assert "Configure →" not in dashboard and "under Configure" not in dashboard
    assert "Operate → " in dashboard and 'href="/admin/controls"' in dashboard


def test_one_panel_override_reads_overrides(client: TestClient) -> None:
    from automation_server.core.model import PanelAuthMode

    login(client)
    svc = svc_of(client)
    panel = svc.repo.get_panel("main")
    assert panel is not None
    svc.repo.upsert_panel(panel.model_copy(update={"auth_mode": PanelAuthMode.ALLOWLIST}))
    page = client.get("/admin/security").text
    assert "1 panel overrides the default." in page and "1 panel override the default" not in page


def test_the_brand_sample_uses_neutral_words(client: TestClient) -> None:
    login(client)
    page = client.get("/admin/brand").text
    assert "Half room" in page and "court" not in page.lower()


def test_the_audit_filter_offers_only_actors_v1_records(client: TestClient) -> None:
    """API calls are audited as their signed-in user (architecture §6.5): no empty "Api" filter."""
    login(client)
    options = re.findall(r'<option value="(\w*)"', client.get("/admin/audit").text)
    assert {ActorType.USER.value, ActorType.PANEL.value, ActorType.SYSTEM.value} <= set(options)
    assert ActorType.DEVICE.value in options  # device status changes (Wave 4 F09)
    assert ActorType.API.value not in options
    asked = client.get("/admin/audit?actor=api").text  # a URL may still ask for one
    assert re.search(r'<option value="api" selected', asked)


# --------------------------------------------------------------------------- admin.js (under Node)
NODE = shutil.which("node")
ADMIN_JS = Path(__file__).resolve().parents[2] / "src/automation_server/static/js/admin.js"
SHARED_TEST = """
import assert from 'node:assert/strict';
const { askConfirm, controlNote, onHtmxConfirm, onHtmxError } = await import(process.argv[2]);

// the live controls' status line mirrors dashboard._note(): a sent-but-incomplete warning shows too
const warned = { value: 'full', status: 'pending', available: true, error: 'Not sent to Audio' };
assert.deepEqual(controlNote(warned, false, 'scene_group'), ['Not sent to Audio', 'warn']);
const settled = { ...warned, error: null };
assert.deepEqual(controlNote({ ...settled, status: 'error' }), ['Not confirmed by the device', 'warn']);
assert.deepEqual(controlNote({ ...settled, status: 'assumed' }), ['Assumed · no read-back', 'muted']);
assert.deepEqual(controlNote(warned, true), ['Needs setup', 'warn']);

function el(attrs = {}) {
  const listeners = {};
  const classes = new Set(attrs.classes ?? []);
  return {
    textContent: '', open: false, dataset: attrs.dataset ?? {},
    classList: {
      toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
      contains: (c) => classes.has(c),
    },
    addEventListener: (type, fn) => { (listeners[type] ??= []).push(fn); },
    removeEventListener: (type, fn) => { listeners[type] = (listeners[type] ?? []).filter((f) => f !== fn); },
    fire(type) { for (const fn of [...(listeners[type] ?? [])]) fn(); },
    focus() { this.focused = true; },
  };
}
const parts = {
  '[data-confirm-title]': el(), '[data-confirm-text]': el(),
  '[data-confirm-ok]': el({ classes: ['btn-danger'] }), '[data-confirm-cancel]': el(),
};
const dialog = el();
dialog.querySelector = (s) => parts[s];
dialog.showModal = () => { dialog.open = true; };
dialog.close = () => { dialog.open = false; dialog.fire('close'); };
const toasts = [];
const doc = {
  getElementById: (id) => (id === 'confirm-dialog' ? dialog : null),
  dispatchEvent: (e) => toasts.push(e.detail),
};
globalThis.document = doc;

// the dialog is filled from the trigger's data-confirm-* and resolves with the answer
const labels = { confirmTitle: 'Delete', confirmOk: 'Delete', confirmNo: 'Keep' };
let answer = askConfirm(doc, 'Delete it?', labels);
assert.equal(dialog.open, true);
assert.equal(parts['[data-confirm-title]'].textContent, 'Delete');
assert.equal(parts['[data-confirm-text]'].textContent, 'Delete it?');
assert.equal(parts['[data-confirm-ok]'].textContent, 'Delete');
assert.equal(parts['[data-confirm-cancel]'].textContent, 'Keep');
assert.equal(parts['[data-confirm-cancel]'].focused, true); // danger: Cancel has the focus
parts['[data-confirm-ok]'].fire('click');
assert.equal(await answer, true);
assert.equal(dialog.open, false);
answer = askConfirm(doc, 'Send?', { confirmTone: 'primary' });
assert.equal(parts['[data-confirm-ok]'].classList.contains('btn-primary'), true);
dialog.close(); // Escape
assert.equal(await answer, false);

// htmx:confirm: held requests (cancelled in the capture phase) and plain requests ask nothing
let issued = 0;
const trigger = { closest: () => null, dataset: {}, ownerDocument: doc };
const issue = () => issued++;
onHtmxConfirm({ defaultPrevented: true, detail: { question: 'x', elt: trigger, issueRequest: issue } });
const plain = { defaultPrevented: false, preventDefault() {}, detail: { elt: trigger, issueRequest: issue } };
onHtmxConfirm(plain);
assert.equal(dialog.open, false);
let prevented = false;
onHtmxConfirm({
  defaultPrevented: false, preventDefault() { prevented = true; },
  detail: { question: 'Sure?', elt: trigger, issueRequest: () => issued++ },
});
assert.equal(prevented, true);
assert.equal(dialog.open, true);
parts['[data-confirm-ok]'].fire('click');
await new Promise((r) => setTimeout(r, 0));
assert.equal(issued, 1);

// failed requests toast once: never over the server's own toast
const xhr = (status, sent) => ({ status, getResponseHeader: (h) => (h === 'HX-Trigger' ? sent : null) });
onHtmxError({ detail: { xhr: xhr(403, '{"toast":{}}') } }, doc);
assert.equal(toasts.length, 0);
onHtmxError({ detail: { xhr: xhr(404, null) } }, doc);
onHtmxError({ detail: {} }, doc);
assert.deepEqual(toasts.map((t) => t.kind), ['error', 'error']);
assert.match(toasts[0].message, /no longer exists/);
assert.match(toasts[1].message, /could not be reached/);
console.log('ok');
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is needed")
def test_admin_js_confirm_and_error_toasts(tmp_path: Path) -> None:
    script = tmp_path / "shared.mjs"
    script.write_text(SHARED_TEST)
    result = subprocess.run(  # noqa: S603
        [str(NODE), str(script), ADMIN_JS.as_uri()], capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr


def test_the_sample_sites_scene_names_are_on_the_denylist() -> None:
    """F45: the sample site's gym vocabulary ("Half Court") is caught by the white-label guardrail (the
    denylist holds SHA-256 digests of normalised terms)."""
    denylist = (Path(__file__).resolve().parents[1] / "brand_denylist.txt").read_text("utf-8")
    digests = {line.strip() for line in denylist.splitlines() if line.strip() and not line.startswith("#")}
    assert hashlib.sha256(b"half court").hexdigest() in digests
