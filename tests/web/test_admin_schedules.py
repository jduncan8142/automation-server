"""``/admin/schedules``: ``status.view`` lists, ``config.edit`` changes (audited ``schedule_changed``,
scheduler reloaded), ``controls.operate`` runs now; validation errors re-render the dialog."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
from tests.web.test_admin_system_support import (
    assert_csp_safe,
    audit_rows,
    hx_get,
    hx_post,
    login,
    svc_of,
    toast,
)

PAGE = "/admin/schedules"


def form(**changes: Any) -> dict[str, Any]:
    return {
        "name": "Sunday lights",
        "action": "room.lights=full",
        "repeat": "weekly",
        "at_time": "08:30",
        "days": ["6"],
        "enabled": "on",
    } | changes


def test_permissions(client: TestClient) -> None:
    assert client.get(PAGE, follow_redirects=False).status_code == 303
    login(client, "operator")
    page = client.get(PAGE)
    assert page.status_code == 200 and "Add schedule" not in page.text
    assert hx_get(client, f"{PAGE}/new").status_code == 403
    assert hx_post(client, PAGE, form()).status_code == 403


def test_create_list_edit_disable_delete(client: TestClient) -> None:
    login(client)
    svc = svc_of(client)
    page = client.get(PAGE)
    assert page.status_code == 200 and "Add schedule" in page.text and "No schedules yet" in page.text
    assert 'href="/admin/schedules"' in page.text  # in the sidebar
    assert_csp_safe(page.text)

    dialog = hx_get(client, f"{PAGE}/new")
    assert dialog.status_code == 200 and 'value="room.lights=full"' in dialog.text
    assert 'value="room.mute=mute:on"' in dialog.text and "room.volume" not in dialog.text

    created = hx_post(client, PAGE, form())
    assert created.status_code == 200 and toast(created) == ("Created “Sunday lights”.", "success")
    assert "Sunday lights" in created.text and "Sun 08:30" in created.text
    (schedule,) = svc.repo.list_schedules()
    assert svc.scheduler is not None and [s.id for s in svc.scheduler.schedules] == [schedule.id]
    assert svc.scheduler.next_run(svc.scheduler.schedules[0]) is not None

    edit = hx_get(client, f"{PAGE}/{schedule.id}/edit")
    assert 'value="Sunday lights"' in edit.text and 'value="08:30"' in edit.text
    saved = hx_post(client, f"{PAGE}/{schedule.id}", form(name="Tree on", action="room.lights=off"))
    assert toast(saved) == ("Saved “Tree on”.", "success")
    updated = svc.repo.get_schedule(schedule.id)
    assert updated is not None and (updated.name, updated.value) == ("Tree on", "off")

    off = hx_post(client, f"{PAGE}/{schedule.id}/disable")
    assert toast(off) == ("Disabled “Tree on”.", "success")
    assert svc.scheduler.schedules[0].enabled is False
    on = hx_post(client, f"{PAGE}/{schedule.id}/enable")
    assert toast(on) == ("Enabled “Tree on”.", "success")

    gone = hx_post(client, f"{PAGE}/{schedule.id}/delete")
    assert toast(gone) == ("Deleted “Tree on”.", "success") and svc.repo.list_schedules() == []
    assert svc.scheduler.schedules == ()
    again = hx_post(client, f"{PAGE}/{schedule.id}/delete")
    assert toast(again) == ("That schedule no longer exists.", "error")

    changes = [r.detail["change"] for r in audit_rows(client, action="schedule_changed")]
    assert sorted(changes) == sorted(["created", "updated", "disabled", "enabled", "deleted"])


def test_validation_rerenders_the_dialog(client: TestClient) -> None:
    login(client)
    response = hx_post(client, PAGE, form(name="", days=[], action="nope"))
    assert response.status_code == 200 and toast(response) is None
    text = response.text
    assert "Give the schedule a name." in text and "Tick at least one day." in text
    assert "Choose what to do." in text
    assert svc_of(client).repo.list_schedules() == []


def test_run_now(client: TestClient) -> None:
    login(client)
    hx_post(client, PAGE, form())
    (schedule,) = svc_of(client).repo.list_schedules()
    login(client, "operator")
    response = hx_post(client, f"{PAGE}/{schedule.id}/run")
    assert response.status_code == 200
    message = toast(response)
    assert message is not None and message[1] == "success"
    rows = audit_rows(client, action="control_command")
    assert any(r.target == "room.lights" and r.actor_id == "operator1" for r in rows)
