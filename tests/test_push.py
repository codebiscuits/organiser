"""
Tests for push notification delivery (app/services/push.py,
app/services/scheduler.py, app/routers/push.py) and per-task notifications
(app/models/task_notification.py + the /tasks router integration).
"""
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from pywebpush import WebPushException

from app.models.push_subscription import PushSubscription
from app.models.task import Task
from app.models.task_notification import TaskNotification
from app.services import push as push_service
from app.services import scheduler as scheduler_service


def _fake_response(status_code):
    resp = MagicMock()
    resp.status_code = status_code
    return resp


def _sub(endpoint="https://push.example/abc"):
    return PushSubscription(endpoint=endpoint, p256dh="p256dh-key", auth="auth-key")


APPOINTMENT = {
    "type": "appointment",
    "title": "Doctor",
    "importance": 3,
    "scheduled_at": "2099-06-01T10:00:00",
    "estimated_duration": 60,
}


# ---------------------------------------------------------------------------
# send_push result mapping
# ---------------------------------------------------------------------------

class TestSendPush:
    def test_ok_on_success(self, monkeypatch):
        monkeypatch.setattr(push_service.settings, "vapid_private_key", "key")
        with patch.object(push_service, "webpush", return_value=None):
            result = push_service.send_push(_sub(), "Title", "Body")
        assert result == "ok"

    def test_sent_as_urgent_and_kept_for_an_hour(self, monkeypatch):
        """A sleeping phone must still get the reminder."""
        monkeypatch.setattr(push_service.settings, "vapid_private_key", "key")
        with patch.object(push_service, "webpush", return_value=None) as webpush:
            push_service.send_push(_sub(), "Title", "Body")
        assert webpush.call_args.kwargs["headers"] == {"Urgency": "high"}
        assert webpush.call_args.kwargs["ttl"] == 3600

    def test_gone_on_410(self, monkeypatch):
        monkeypatch.setattr(push_service.settings, "vapid_private_key", "key")
        with patch.object(
            push_service, "webpush",
            side_effect=WebPushException("gone", response=_fake_response(410)),
        ):
            result = push_service.send_push(_sub(), "Title", "Body")
        assert result == "gone"

    def test_gone_on_404(self, monkeypatch):
        monkeypatch.setattr(push_service.settings, "vapid_private_key", "key")
        with patch.object(
            push_service, "webpush",
            side_effect=WebPushException("missing", response=_fake_response(404)),
        ):
            result = push_service.send_push(_sub(), "Title", "Body")
        assert result == "gone"

    def test_failed_on_other_webpush_status(self, monkeypatch):
        monkeypatch.setattr(push_service.settings, "vapid_private_key", "key")
        with patch.object(
            push_service, "webpush",
            side_effect=WebPushException("bad request", response=_fake_response(400)),
        ):
            result = push_service.send_push(_sub(), "Title", "Body")
        assert result == "failed"

    def test_failed_on_generic_exception(self, monkeypatch):
        monkeypatch.setattr(push_service.settings, "vapid_private_key", "key")
        with patch.object(push_service, "webpush", side_effect=RuntimeError("network down")):
            result = push_service.send_push(_sub(), "Title", "Body")
        assert result == "failed"

    def test_failed_when_vapid_not_configured(self, monkeypatch):
        monkeypatch.setattr(push_service.settings, "vapid_private_key", "")
        result = push_service.send_push(_sub(), "Title", "Body")
        assert result == "failed"


# ---------------------------------------------------------------------------
# Scheduler: appointment reminders
# ---------------------------------------------------------------------------

def _make_appointment(db, **overrides):
    now = datetime.now()
    defaults = dict(
        type="appointment",
        title="Doctor",
        importance=3,
        status="pending",
        scheduled_at=now + timedelta(minutes=5),
        prep_duration=30,  # lead=30 => notify_at = now-25min => already due
    )
    defaults.update(overrides)
    task = Task(**defaults)
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


class TestSchedulerAppointmentNotifications:
    def test_attempts_all_subscriptions_no_short_circuit(self, db):
        db.add_all([_sub("https://a"), _sub("https://b")])
        task = _make_appointment(db)
        db.commit()

        calls = []

        def fake_send(sub, title, body):
            calls.append(sub.endpoint)
            return "ok" if sub.endpoint == "https://b" else "failed"

        with patch.object(scheduler_service, "send_push", side_effect=fake_send):
            scheduler_service._check_appointment_notifications(db)

        assert set(calls) == {"https://a", "https://b"}
        db.refresh(task)
        assert task.push_notified_at is not None

    def test_not_stamped_and_retried_when_all_fail(self, db):
        db.add(_sub("https://a"))
        task = _make_appointment(db)
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="failed"):
            scheduler_service._check_appointment_notifications(db)
        db.refresh(task)
        assert task.push_notified_at is None

        with patch.object(scheduler_service, "send_push", return_value="ok") as mock_send:
            scheduler_service._check_appointment_notifications(db)
        db.refresh(task)
        assert task.push_notified_at is not None
        assert mock_send.call_count == 1  # retried on the next tick

    def test_gone_subscription_is_pruned(self, db):
        db.add(_sub("https://gone"))
        _make_appointment(db)
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="gone"):
            scheduler_service._check_appointment_notifications(db)

        assert db.query(PushSubscription).filter_by(endpoint="https://gone").first() is None

    def test_no_subscriptions_is_a_noop(self, db):
        _make_appointment(db)
        db.commit()
        with patch.object(scheduler_service, "send_push") as mock_send:
            scheduler_service._check_appointment_notifications(db)
        mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# Per-task notifications: model + router
# ---------------------------------------------------------------------------

class TestPerTaskNotificationsCreate:
    def test_create_with_offsets_creates_deduped_rows(self, client, db):
        payload = {**APPOINTMENT, "notification_offsets": [0, 30, 30]}
        resp = client.post("/tasks/", json=payload)
        assert resp.status_code == 200, resp.text
        task_id = resp.json()["id"]

        rows = db.query(TaskNotification).filter_by(task_id=task_id).all()
        assert sorted(r.offset_minutes for r in rows) == [0, 30]
        assert resp.json()["notification_offsets"] == [0, 30]

    def test_no_offsets_creates_no_rows(self, client, db):
        resp = client.post("/tasks/", json=APPOINTMENT)
        task_id = resp.json()["id"]
        rows = db.query(TaskNotification).filter_by(task_id=task_id).all()
        assert rows == []

    def test_negative_offset_rejected(self, client, db):
        payload = {**APPOINTMENT, "notification_offsets": [-5]}
        resp = client.post("/tasks/", json=payload)
        assert resp.status_code == 422

    def test_past_time_guard_stamps_sent_at_immediately(self, client, db):
        past = datetime.now() - timedelta(minutes=10)
        payload = {
            "type": "appointment",
            "title": "Already due",
            "importance": 3,
            "scheduled_at": past.isoformat(),
            "notification_offsets": [0],
        }
        resp = client.post("/tasks/", json=payload)
        task_id = resp.json()["id"]
        row = db.query(TaskNotification).filter_by(task_id=task_id).first()
        assert row.sent_at is not None

    def test_future_offset_not_stamped(self, client, db):
        payload = {**APPOINTMENT, "notification_offsets": [0]}
        resp = client.post("/tasks/", json=payload)
        task_id = resp.json()["id"]
        row = db.query(TaskNotification).filter_by(task_id=task_id).first()
        assert row.sent_at is None


class TestPerTaskNotificationsUpdate:
    def test_update_replaces_rows(self, client, db):
        resp = client.post("/tasks/", json={**APPOINTMENT, "notification_offsets": [0]})
        task_id = resp.json()["id"]

        resp2 = client.put(f"/tasks/{task_id}", json={"notification_offsets": [15, 45]})
        assert resp2.status_code == 200

        rows = db.query(TaskNotification).filter_by(task_id=task_id).all()
        assert sorted(r.offset_minutes for r in rows) == [15, 45]

    def test_update_without_field_leaves_rows_unchanged(self, client, db):
        resp = client.post("/tasks/", json={**APPOINTMENT, "notification_offsets": [0, 30]})
        task_id = resp.json()["id"]

        resp2 = client.put(f"/tasks/{task_id}", json={"title": "Doctor visit"})
        assert resp2.status_code == 200

        rows = db.query(TaskNotification).filter_by(task_id=task_id).all()
        assert sorted(r.offset_minutes for r in rows) == [0, 30]

    def test_update_with_empty_list_removes_all(self, client, db):
        resp = client.post("/tasks/", json={**APPOINTMENT, "notification_offsets": [0, 30]})
        task_id = resp.json()["id"]

        resp2 = client.put(f"/tasks/{task_id}", json={"notification_offsets": []})
        assert resp2.status_code == 200

        rows = db.query(TaskNotification).filter_by(task_id=task_id).all()
        assert rows == []

    def test_update_reapplies_past_time_guard_against_new_scheduled_at(self, client, db):
        resp = client.post("/tasks/", json={**APPOINTMENT, "notification_offsets": [0]})
        task_id = resp.json()["id"]

        past = (datetime.now() - timedelta(minutes=5)).isoformat()
        resp2 = client.put(
            f"/tasks/{task_id}",
            json={"scheduled_at": past, "notification_offsets": [0]},
        )
        assert resp2.status_code == 200

        row = db.query(TaskNotification).filter_by(task_id=task_id).first()
        assert row.sent_at is not None


class TestPerTaskNotificationsDelete:
    def test_delete_task_cascades_notifications(self, client, db):
        resp = client.post("/tasks/", json={**APPOINTMENT, "notification_offsets": [0, 30]})
        task_id = resp.json()["id"]
        assert db.query(TaskNotification).filter_by(task_id=task_id).count() == 2

        resp2 = client.delete(f"/tasks/{task_id}")
        assert resp2.status_code == 200

        assert db.query(TaskNotification).filter_by(task_id=task_id).count() == 0


# ---------------------------------------------------------------------------
# Scheduler: per-task notifications
# ---------------------------------------------------------------------------

class TestSchedulerTaskNotifications:
    def test_fires_only_due_notifications(self, db):
        now = datetime.now()
        task = Task(
            type="appointment", title="Standup", importance=2, status="pending",
            scheduled_at=now + timedelta(minutes=5),
        )
        db.add(task)
        db.flush()
        not_due = TaskNotification(task_id=task.id, offset_minutes=0)  # fires at scheduled_at (+5m, not yet)
        due = TaskNotification(task_id=task.id, offset_minutes=30)  # scheduled_at - 30m = now-25m, due
        db.add_all([not_due, due])
        db.add(_sub("https://x"))
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="ok") as mock_send:
            scheduler_service._check_task_notifications(db)

        db.refresh(not_due)
        db.refresh(due)
        assert not_due.sent_at is None
        assert due.sent_at is not None
        assert mock_send.call_count == 1

    def test_each_notification_fires_exactly_once(self, db):
        now = datetime.now()
        task = Task(
            type="appointment", title="X", importance=2, status="pending",
            scheduled_at=now - timedelta(minutes=1),
        )
        db.add(task)
        db.flush()
        notif = TaskNotification(task_id=task.id, offset_minutes=0)
        db.add(notif)
        db.add(_sub("https://x"))
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="ok") as mock_send:
            scheduler_service._check_task_notifications(db)
            scheduler_service._check_task_notifications(db)

        assert mock_send.call_count == 1

    def test_not_stamped_when_delivery_fails(self, db):
        now = datetime.now()
        task = Task(
            type="appointment", title="X", importance=2, status="pending",
            scheduled_at=now - timedelta(minutes=1),
        )
        db.add(task)
        db.flush()
        notif = TaskNotification(task_id=task.id, offset_minutes=0)
        db.add(notif)
        db.add(_sub("https://x"))
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="failed"):
            scheduler_service._check_task_notifications(db)

        db.refresh(notif)
        assert notif.sent_at is None

    def test_gone_subscription_pruned_by_task_notification_check(self, db):
        now = datetime.now()
        task = Task(
            type="appointment", title="X", importance=2, status="pending",
            scheduled_at=now - timedelta(minutes=1),
        )
        db.add(task)
        db.flush()
        db.add(TaskNotification(task_id=task.id, offset_minutes=0))
        db.add(_sub("https://gone"))
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="gone"):
            scheduler_service._check_task_notifications(db)

        assert db.query(PushSubscription).filter_by(endpoint="https://gone").first() is None


# ---------------------------------------------------------------------------
# Router: /push/subscribe, /push/unsubscribe, /push/test
# ---------------------------------------------------------------------------

class TestPushRouter:
    def test_subscribe_creates_row(self, client, db):
        resp = client.post(
            "/push/subscribe",
            json={"endpoint": "https://x", "p256dh": "p", "auth": "a"},
        )
        assert resp.status_code == 204
        assert db.query(PushSubscription).filter_by(endpoint="https://x").count() == 1

    def test_subscribe_upserts_by_endpoint(self, client, db):
        client.post("/push/subscribe", json={"endpoint": "https://x", "p256dh": "p1", "auth": "a1"})
        client.post("/push/subscribe", json={"endpoint": "https://x", "p256dh": "p2", "auth": "a2"})

        rows = db.query(PushSubscription).filter_by(endpoint="https://x").all()
        assert len(rows) == 1
        assert rows[0].p256dh == "p2"
        assert rows[0].auth == "a2"

    def test_unsubscribe_deletes_row(self, client, db):
        client.post("/push/subscribe", json={"endpoint": "https://x", "p256dh": "p", "auth": "a"})
        resp = client.request(
            "DELETE", "/push/unsubscribe",
            json={"endpoint": "https://x", "p256dh": "p", "auth": "a"},
        )
        assert resp.status_code == 204
        assert db.query(PushSubscription).filter_by(endpoint="https://x").count() == 0

    def test_public_key_503_when_unconfigured(self, client, db, monkeypatch):
        from app.routers import push as push_router
        monkeypatch.setattr(push_router.settings, "vapid_public_key", "")
        resp = client.get("/push/public-key")
        assert resp.status_code == 503

    def test_test_endpoint_503_when_vapid_unset(self, client, db, monkeypatch):
        from app.routers import push as push_router
        monkeypatch.setattr(push_router.settings, "vapid_private_key", "")
        resp = client.post("/push/test")
        assert resp.status_code == 503

    def test_test_endpoint_404_when_no_subscriptions(self, client, db, monkeypatch):
        from app.routers import push as push_router
        monkeypatch.setattr(push_router.settings, "vapid_private_key", "key")
        resp = client.post("/push/test")
        assert resp.status_code == 404

    def test_test_endpoint_reports_results_and_prunes_gone(self, client, db, monkeypatch):
        from app.routers import push as push_router
        monkeypatch.setattr(push_router.settings, "vapid_private_key", "key")
        db.add_all([_sub("https://ok"), _sub("https://gone")])
        db.commit()

        def fake_send(sub, title, body):
            return "ok" if sub.endpoint == "https://ok" else "gone"

        with patch.object(push_router, "send_push", side_effect=fake_send):
            resp = client.post("/push/test")

        assert resp.status_code == 200
        results = resp.json()["results"]
        assert len(results) == 2
        assert {r["result"] for r in results} == {"ok", "gone"}
        assert db.query(PushSubscription).filter_by(endpoint="https://gone").count() == 0
        assert db.query(PushSubscription).filter_by(endpoint="https://ok").count() == 1


# ---------------------------------------------------------------------------
# Deadline notifications (added 2026-09-16)
#
# Before this date both scheduler paths filtered on scheduled_at, which only
# appointments have. Deadlines carry deadline_at, so they could never notify:
# 14 of Ross's 20 dated pending tasks were silently excluded. These tests pin
# the anchor behaviour so that cannot regress unnoticed.
# ---------------------------------------------------------------------------

DEADLINE = {
    "type": "deadline",
    "title": "File the tax return",
    "importance": 3,
    "deadline_at": "2099-06-01T10:00:00",
    "estimated_duration": 30,
}


class TestNotificationAnchor:
    def test_appointment_anchors_on_scheduled_at(self):
        when = datetime(2099, 6, 1, 10, 0)
        task = Task(type="appointment", title="A", importance=2, scheduled_at=when)
        assert task.notification_anchor == when

    def test_deadline_anchors_on_deadline_at(self):
        when = datetime(2099, 6, 1, 10, 0)
        task = Task(type="deadline", title="D", importance=2, deadline_at=when)
        assert task.notification_anchor == when

    def test_errand_has_no_anchor_despite_auto_deadline(self):
        # Every errand is given an automatic far-future deadline_at as a
        # scheduling horizon. It is not a date Ross chose, so it must never
        # fire a notification.
        task = Task(
            type="errand", title="E", importance=2,
            deadline_at=datetime(2099, 6, 1, 10, 0),
        )
        assert task.notification_anchor is None

    @pytest.mark.parametrize("task_type", ["recurring", "variable_recurring", "workout"])
    def test_untimed_types_have_no_anchor(self, task_type):
        task = Task(type=task_type, title="R", importance=2)
        assert task.notification_anchor is None


class TestSchedulerDeadlineNotifications:
    def test_deadline_notification_fires(self, db):
        now = datetime.now()
        task = Task(
            type="deadline", title="Book wrap-around", importance=3, status="pending",
            deadline_at=now + timedelta(minutes=5),
        )
        db.add(task)
        db.flush()
        due = TaskNotification(task_id=task.id, offset_minutes=30)
        db.add(due)
        db.add(_sub("https://x"))
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="ok") as mock_send:
            scheduler_service._check_task_notifications(db)

        db.refresh(due)
        assert due.sent_at is not None
        assert mock_send.call_count == 1

    def test_deadline_notification_not_due_yet_does_not_fire(self, db):
        now = datetime.now()
        task = Task(
            type="deadline", title="Later", importance=3, status="pending",
            deadline_at=now + timedelta(days=5),
        )
        db.add(task)
        db.flush()
        not_due = TaskNotification(task_id=task.id, offset_minutes=60)
        db.add(not_due)
        db.add(_sub("https://x"))
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="ok") as mock_send:
            scheduler_service._check_task_notifications(db)

        db.refresh(not_due)
        assert not_due.sent_at is None
        assert mock_send.call_count == 0

    def test_errand_with_deadline_at_never_fires(self, db):
        now = datetime.now()
        task = Task(
            type="errand", title="Buy milk", importance=2, status="pending",
            deadline_at=now - timedelta(days=1),
        )
        db.add(task)
        db.flush()
        row = TaskNotification(task_id=task.id, offset_minutes=0)
        db.add(row)
        db.add(_sub("https://x"))
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="ok") as mock_send:
            scheduler_service._check_task_notifications(db)

        db.refresh(row)
        assert row.sent_at is None
        assert mock_send.call_count == 0

    def test_deadline_body_says_due(self, db):
        now = datetime.now()
        task = Task(
            type="deadline", title="Tax return", importance=3, status="pending",
            deadline_at=now + timedelta(hours=2),
        )
        db.add(task)
        db.flush()
        db.add(TaskNotification(task_id=task.id, offset_minutes=180))
        db.add(_sub("https://x"))
        db.commit()

        with patch.object(scheduler_service, "send_push", return_value="ok") as mock_send:
            scheduler_service._check_task_notifications(db)

        body = mock_send.call_args[0][2]
        assert "due" in body.lower()


class TestPerTaskNotificationsOnDeadlines:
    def test_create_deadline_with_offsets_creates_rows(self, client, db):
        resp = client.post("/tasks/", json={**DEADLINE, "notification_offsets": [0, 60, 1440]})
        assert resp.status_code == 200
        rows = db.query(TaskNotification).filter(
            TaskNotification.task_id == resp.json()["id"]
        ).all()
        assert sorted(r.offset_minutes for r in rows) == [0, 60, 1440]

    def test_past_time_guard_uses_deadline_at(self, client, db):
        # A deadline two hours away with a "1 day before" reminder is already
        # past its fire time, so the row must be stamped rather than fire at once.
        soon = (datetime.now() + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")
        resp = client.post(
            "/tasks/",
            json={**DEADLINE, "deadline_at": soon, "notification_offsets": [1440, 30]},
        )
        assert resp.status_code == 200
        rows = {
            r.offset_minutes: r
            for r in db.query(TaskNotification).filter(
                TaskNotification.task_id == resp.json()["id"]
            ).all()
        }
        assert rows[1440].sent_at is not None, "past-time reminder should be pre-stamped"
        assert rows[30].sent_at is None, "future reminder should still be pending"


class TestDescribeLead:
    @pytest.mark.parametrize("minutes,expected", [
        (1, "In 1 minute"),
        (15, "In 15 minutes"),
        (59, "In 59 minutes"),
        (60, "In 1 hour"),
        (90, "In 1 hour 30 min"),
        (120, "In 2 hours"),
        (1440, "In 1 day"),
        (2880, "In 2 days"),
        (1500, "In 1 day 1h"),
    ])
    def test_reads_the_way_a_person_would_say_it(self, minutes, expected):
        assert scheduler_service._describe_lead(minutes) == expected


# ---------------------------------------------------------------------------
# Subscription status: so a quiet phone looks different from a working one
# ---------------------------------------------------------------------------

class TestSubscriptionStatus:
    def test_subscribe_stamps_last_registered(self, client, db):
        client.post("/push/subscribe", json={"endpoint": "https://x", "p256dh": "p", "auth": "a"})
        row = db.query(PushSubscription).filter_by(endpoint="https://x").one()
        assert row.last_registered_at is not None

    def test_resubscribe_moves_last_registered_forward(self, client, db):
        client.post("/push/subscribe", json={"endpoint": "https://x", "p256dh": "p", "auth": "a"})
        row = db.query(PushSubscription).filter_by(endpoint="https://x").one()
        row.last_registered_at = datetime.now() - timedelta(days=30)
        db.commit()

        client.post("/push/subscribe", json={"endpoint": "https://x", "p256dh": "p", "auth": "a"})
        db.refresh(row)
        assert datetime.now() - row.last_registered_at < timedelta(minutes=1)

    def test_send_records_ok_and_failed_per_subscription(self, db):
        a, b = _sub("https://a"), _sub("https://b")
        db.add_all([a, b])
        db.commit()

        def fake_send(sub, title, body):
            return "ok" if sub.endpoint == "https://a" else "failed"

        with patch.object(scheduler_service, "send_push", side_effect=fake_send):
            scheduler_service._send_to_all(db, [a, b], "t", "b")
        db.commit()

        assert a.last_push_result == "ok" and a.last_push_at is not None
        assert b.last_push_result == "failed" and b.last_push_at is not None

    def test_test_endpoint_records_result(self, client, db, monkeypatch):
        from app.routers import push as push_router
        monkeypatch.setattr(push_router.settings, "vapid_private_key", "key")
        db.add(_sub("https://a"))
        db.commit()

        with patch.object(push_router, "send_push", return_value="ok"):
            client.post("/push/test")

        row = db.query(PushSubscription).filter_by(endpoint="https://a").one()
        assert row.last_push_result == "ok"

    def test_preferences_page_says_when_no_device_is_registered(self, client, db):
        resp = client.get("/admin/user")
        assert resp.status_code == 200
        assert "No device is registered" in resp.text

    def test_preferences_page_flags_a_quiet_device(self, client, db):
        sub = _sub("https://fcm.googleapis.com/fcm/send/abc")
        sub.last_registered_at = datetime.now() - timedelta(days=10)
        sub.last_push_at = datetime.now() - timedelta(days=10)
        sub.last_push_result = "failed"
        db.add(sub)
        db.commit()

        resp = client.get("/admin/user")
        assert "Chrome or Android" in resp.text
        assert "10 days ago" in resp.text
        assert "May have gone quiet" in resp.text
        assert "FAILED" in resp.text

    def test_preferences_page_shows_a_working_device_without_warning(self, client, db):
        sub = _sub("https://fcm.googleapis.com/fcm/send/abc")
        sub.last_registered_at = datetime.now()
        sub.last_push_at = datetime.now()
        sub.last_push_result = "ok"
        db.add(sub)
        db.commit()

        resp = client.get("/admin/user")
        assert "accepted by the push service today" in resp.text
        assert "May have gone quiet" not in resp.text


class TestDaysAgo:
    """Calendar days, not 24-hour blocks (review fix, 2026-12-15)."""

    def test_late_last_night_is_yesterday_not_today(self, monkeypatch):
        from datetime import datetime
        import app.routers.admin as admin

        class Fixed(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 15, 8, 0)

        monkeypatch.setattr(admin, "datetime", Fixed)
        assert admin._days_ago(datetime(2026, 12, 14, 23, 30)) == "yesterday, 23:30"
        assert admin._days_ago(datetime(2026, 12, 15, 7, 0)) == "today, 07:00"
        assert admin._days_ago(datetime(2026, 12, 12, 9, 0)) == "3 days ago (12 Dec)"
        assert admin._days_ago(None) == "never"
