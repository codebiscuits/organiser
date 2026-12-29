"""Reminders that ring until dismissed (app/services/ring.py, Task.ring)."""
import json
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from app.models.push_subscription import PushSubscription
from app.models.task import Task
from app.models.task_notification import TaskNotification
from app.services import ring as ring_service
from app.services import scheduler as scheduler_service

APPOINTMENT = {
    "type": "appointment", "title": "Call Ben", "importance": 3,
    "scheduled_at": "2099-06-01T10:00:00", "estimated_duration": 15,
}
DEADLINE = {
    "type": "deadline", "title": "Tax return", "importance": 3,
    "deadline_at": "2099-06-01T10:00:00",
}


@pytest.fixture
def ntfy(monkeypatch):
    """A real HTTP server standing in for ntfy; yields the messages it got."""
    got = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.append((self.path, json.loads(body)))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(ring_service.settings, "ring_url",
                        f"http://127.0.0.1:{server.server_port}/reminders")
    yield got
    server.shutdown()


def _due(db, ring=True, **kw):
    at = datetime.now() + timedelta(minutes=4)
    fields = dict(type="appointment", title="Call Ben", importance=3,
                  status="pending", scheduled_at=at, ring=ring)
    task = Task(**{**fields, **kw})
    db.add(task)
    db.flush()
    row = TaskNotification(task_id=task.id, offset_minutes=5)
    db.add(row)
    db.commit()
    return task, row


class TestSending:
    def test_sent_at_top_priority_with_any_title(self, ntfy):
        assert ring_service.send_ring("Café — £5 🎂\nline", "Now")
        path, message = ntfy[0]
        assert path == "/"
        assert message == {"topic": "reminders", "title": "Café — £5 🎂\nline",
                           "message": "Now", "priority": 5}

    def test_unreachable_server_returns_false(self, monkeypatch):
        monkeypatch.setattr(ring_service.settings, "ring_url", "http://127.0.0.1:1/reminders")
        assert ring_service.send_ring("T", "B") is False

    def test_off_when_not_configured(self, monkeypatch):
        monkeypatch.setattr(ring_service.settings, "ring_url", "")
        assert ring_service.send_ring("T", "B") is False


class TestScheduler:
    def test_rings_once_without_any_web_push_device(self, db, ntfy):
        task, row = _due(db)
        scheduler_service._check_task_notifications(db)
        scheduler_service._check_task_notifications(db)
        assert len(ntfy) == 1
        assert ntfy[0][1]["message"].startswith(f"{task.scheduled_at:%H:%M}. In ")
        db.refresh(row)
        assert row.sent_at is not None

    def test_unticked_task_never_rings(self, db, ntfy):
        db.add(PushSubscription(endpoint="https://a", p256dh="k", auth="a"))
        _due(db, ring=False)
        with patch.object(scheduler_service, "send_push", return_value="ok") as push:
            scheduler_service._check_task_notifications(db)
        assert push.call_count == 1
        assert ntfy == []

    def test_quiet_push_still_sent_when_ringing_fails(self, db, monkeypatch):
        monkeypatch.setattr(ring_service.settings, "ring_url", "http://127.0.0.1:1/reminders")
        db.add(PushSubscription(endpoint="https://a", p256dh="k", auth="a"))
        _, row = _due(db)
        with patch.object(scheduler_service, "send_push", return_value="ok") as push:
            scheduler_service._check_task_notifications(db)
        assert push.call_count == 1
        db.refresh(row)
        assert row.sent_at is not None

    def test_retried_when_both_routes_fail(self, db, monkeypatch):
        monkeypatch.setattr(ring_service.settings, "ring_url", "http://127.0.0.1:1/reminders")
        _, row = _due(db)
        scheduler_service._check_task_notifications(db)
        db.refresh(row)
        assert row.sent_at is None

    def test_automatic_appointment_reminder_stays_quiet(self, db, ntfy):
        db.add(PushSubscription(endpoint="https://a", p256dh="k", auth="a"))
        db.add(Task(type="appointment", title="X", importance=3, status="pending", ring=True,
                    scheduled_at=datetime.now() + timedelta(minutes=20)))
        db.commit()
        with patch.object(scheduler_service, "send_push", return_value="ok") as push:
            scheduler_service._check_appointment_notifications(db)
        assert push.call_count == 1
        assert ntfy == []


class TestApi:
    @pytest.mark.parametrize("payload", [APPOINTMENT, DEADLINE])
    def test_ring_without_a_reminder_gets_one(self, client, payload):
        made = client.post("/tasks/", json={**payload, "ring": True}).json()
        assert made["ring"] is True
        assert made["notification_offsets"] == [5]

    def test_own_reminders_are_kept(self, client):
        made = client.post("/tasks/", json={**APPOINTMENT, "ring": True,
                                            "notification_offsets": [60]}).json()
        assert made["notification_offsets"] == [60]

    def test_default_is_quiet(self, client):
        made = client.post("/tasks/", json=APPOINTMENT).json()
        assert made["ring"] is False
        assert made["notification_offsets"] == []

    def test_away_appointment_rings_before_leaving(self, client, db):
        made = client.post("/tasks/", json={**APPOINTMENT, "ring": True,
                                            "at_home": False, "travel_minutes": 30}).json()
        assert made["ring"] is False
        travel = db.query(Task).filter(Task.title == "Travel to: Call Ben").one()
        assert travel.ring is True
        assert travel.notification_offsets == [5]

    def test_other_types_cannot_ring(self, client):
        made = client.post("/tasks/", json={"type": "errand", "title": "Shop", "importance": 1,
                                            "urgency": 1, "ring": True}).json()
        assert made["ring"] is False
        assert made["notification_offsets"] == []

    def test_edit_turns_it_on_and_off(self, client):
        task_id = client.post("/tasks/", json=APPOINTMENT).json()["id"]
        on = client.put(f"/tasks/{task_id}", json={"ring": True}).json()
        assert (on["ring"], on["notification_offsets"]) == (True, [5])
        same = client.put(f"/tasks/{task_id}", json={"title": "New"}).json()
        assert same["ring"] is True
        off = client.put(f"/tasks/{task_id}", json={"ring": False}).json()
        assert off["ring"] is False

    def test_moved_task_rings_again(self, client, db):
        task_id = client.post("/tasks/", json={**APPOINTMENT, "ring": True}).json()["id"]
        row = db.query(TaskNotification).filter_by(task_id=task_id).one()
        row.sent_at = datetime.now()
        db.commit()
        client.put(f"/tasks/{task_id}", json={"scheduled_at": "2099-06-02T10:00:00"})
        db.expire_all()
        row = db.query(TaskNotification).filter_by(task_id=task_id).one()
        assert (row.offset_minutes, row.sent_at) == (5, None)

    def test_type_change_keeps_the_ring(self, client):
        task_id = client.post("/tasks/", json={**APPOINTMENT, "ring": True}).json()["id"]
        new = client.put(f"/tasks/{task_id}", json={"type": "deadline",
                                                    "deadline_at": "2099-06-01T10:00:00"}).json()
        assert (new["ring"], new["notification_offsets"]) == (True, [5])
