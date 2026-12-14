"""D00SJV: creating a recurring task must not project past its end date.

Found 27 Nov 2026 on task 22d39bc8: a task ending 19 Dec got projections
to February 2027, because creation always made a 90-day window.
"""
from datetime import date

import pytest

from app.models.recurrence import Projection


TODAY = date(2026, 11, 28)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    class FixedDate(date):
        @classmethod
        def today(cls):
            return TODAY

    for module in ("app.routers.tasks", "app.routers.admin", "app.services.recurrence"):
        monkeypatch.setattr(f"{module}.date", FixedDate)


def create(client, task_type, **rule):
    recurrence = {"interval_type": "daily", "start_date": "2026-11-28", **rule}
    response = client.post("/tasks/", json={
        "type": task_type, "title": "Ends soon", "importance": 2,
        "recurrence": recurrence,
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


def dates(db, task_id):
    return sorted(row.due_date for row in db.query(Projection).filter_by(task_id=task_id))


@pytest.mark.parametrize("task_type", ["recurring", "workout"])
def test_create_stops_projections_at_end_date(client, db, task_type):
    task_id = create(client, task_type, end_date="2026-12-19")
    got = dates(db, task_id)
    assert got, "the task still needs projections up to its end date"
    assert max(got) == date(2026, 12, 19)
    assert len(got) == 22


@pytest.mark.parametrize("task_type", ["recurring", "workout"])
def test_create_without_end_date_keeps_90_day_window(client, db, task_type):
    task_id = create(client, task_type)
    assert max(dates(db, task_id)) == date(2027, 2, 26)


def test_create_variable_recurring_starting_after_end_date_has_no_projection(client, db):
    task_id = create(client, "variable_recurring", start_date="2027-01-10", end_date="2026-12-19")
    assert dates(db, task_id) == []


def test_create_variable_recurring_inside_end_date_keeps_one_projection(client, db):
    task_id = create(client, "variable_recurring", end_date="2026-12-19")
    assert dates(db, task_id) == [TODAY]
