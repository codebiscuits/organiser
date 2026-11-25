"""The saved "days until next" default for variable recurring tasks.

Found 23 Nov 2026: 9 of 16 live variable recurring tasks had no Recurrence
row, so the "When next?" box always showed 7. The admin form never posts
interval_type for this type, so admin create made no rule and admin edit
deleted one. These tests cover that fix, the unit conversion, the API field
default_days_until_next, and the optional days_until_next on completion.
"""
from datetime import date, timedelta

from app.models.recurrence import Projection, Recurrence
from app.models.task import Task
from app.services.recurrence import default_days_until_next, refresh_projections


def _vrt(db, title="Mow Grass", interval_type=None, interval_multiple=None, due=None):
    task = Task(type="variable_recurring", title=title, importance=2, urgency=2,
                estimated_duration=30, status="pending")
    db.add(task)
    db.flush()
    if interval_type:
        db.add(Recurrence(task_id=task.id, interval_type=interval_type,
                          interval_multiple=interval_multiple, start_date=date.today()))
    if due:
        db.add(Projection(task_id=task.id, due_date=due))
    db.commit()
    db.refresh(task)
    return task


def _admin_vrt_form(**extra):
    data = {"title": "Hoover Upstairs", "type": "variable_recurring",
            "importance": "2", "urgency": "2", "estimated_duration": "20"}
    data.update(extra)
    return data


class TestAdminKeepsTheRule:
    def test_admin_create_saves_rule_and_one_projection(self, client, db):
        resp = client.post("/admin/tasks", data=_admin_vrt_form(interval_multiple="5"),
                           follow_redirects=False)
        assert resp.status_code == 303
        task = db.query(Task).filter(Task.title == "Hoover Upstairs").one()
        rule = db.query(Recurrence).filter(Recurrence.task_id == task.id).one()
        assert (rule.interval_type, rule.interval_multiple) == ("daily", 5)
        projections = db.query(Projection).filter(Projection.task_id == task.id).all()
        assert [p.due_date for p in projections] == [date.today()]

    def test_admin_edit_keeps_existing_rule_and_unit(self, client, db):
        task = _vrt(db, "Check school clubs", "weekly", 2, due=date.today() + timedelta(days=3))
        resp = client.post(f"/admin/tasks/{task.id}",
                           data=_admin_vrt_form(title="Check school clubs", interval_multiple="2"),
                           follow_redirects=False)
        assert resp.status_code == 303
        rule = db.query(Recurrence).filter(Recurrence.task_id == task.id).one()
        assert (rule.interval_type, rule.interval_multiple) == ("weekly", 2)
        assert db.query(Projection).filter(Projection.task_id == task.id).count() == 1

    def test_admin_edit_adds_missing_rule(self, client, db):
        task = _vrt(db, "Clean Toilet")
        client.post(f"/admin/tasks/{task.id}",
                    data=_admin_vrt_form(title="Clean Toilet", interval_multiple="7"),
                    follow_redirects=False)
        rule = db.query(Recurrence).filter(Recurrence.task_id == task.id).one()
        assert (rule.interval_type, rule.interval_multiple) == ("daily", 7)


class TestDefault:
    def test_units_convert_to_days(self, db):
        assert default_days_until_next(Recurrence(interval_type="daily", interval_multiple=30)) == 30
        assert default_days_until_next(Recurrence(interval_type="weekly", interval_multiple=2)) == 14
        assert default_days_until_next(Recurrence(interval_type="monthly", interval_multiple=1)) == 30
        assert default_days_until_next(Recurrence(interval_type="yearly", interval_multiple=1)) == 365

    def test_no_rule_falls_back_to_seven(self, db):
        assert default_days_until_next(None, None) == 7

    def test_completion_box_respects_unit(self, client, db):
        task = _vrt(db, "Check school clubs", "weekly", 2)
        resp = client.get(f"/tasks/{task.id}/complete/variable")
        assert resp.status_code == 200
        assert "daysUntilNext: 14," in resp.text


class TestApiField:
    def test_task_json_has_default(self, client, db):
        task = _vrt(db, "Mow Grass", "daily", 30)
        assert client.get(f"/tasks/{task.id}").json()["default_days_until_next"] == 30
        by_id = {t["id"]: t for t in client.get("/tasks/all").json()}
        assert by_id[task.id]["default_days_until_next"] == 30

    def test_other_types_have_none(self, client, db):
        errand = Task(type="errand", title="Post letter", importance=2, urgency=2,
                      estimated_duration=10, status="pending")
        db.add(errand)
        db.commit()
        assert client.get(f"/tasks/{errand.id}").json()["default_days_until_next"] is None

    def test_today_json_has_default(self, client, db):
        task = _vrt(db, "Mow Grass", "daily", 30, due=date.today())
        body = client.get("/tasks/today").json()
        rows = body["tasks"] + body["capacity"]["overflow"]
        row = next(r for r in rows if r["id"] == task.id)
        assert row["default_days_until_next"] == 30


class TestOptionalDaysUntilNext:
    def test_missing_days_uses_saved_default(self, client, db):
        task = _vrt(db, "Mow Grass", "daily", 30, due=date.today())
        resp = client.post(f"/tasks/{task.id}/complete/variable", data={})
        assert resp.status_code == 200
        dates = [p.due_date for p in db.query(Projection).filter(Projection.task_id == task.id)]
        assert dates == [date.today() + timedelta(days=30)]

    def test_missing_days_without_rule_uses_seven(self, client, db):
        task = _vrt(db, "Descale Kettle", due=date.today())
        resp = client.post(f"/tasks/{task.id}/complete/variable", data={})
        assert resp.status_code == 200
        dates = [p.due_date for p in db.query(Projection).filter(Projection.task_id == task.id)]
        assert dates == [date.today() + timedelta(days=7)]

    def test_given_days_still_win(self, client, db):
        task = _vrt(db, "Mow Grass", "daily", 30, due=date.today())
        client.post(f"/tasks/{task.id}/complete/variable", data={"days_until_next": 3})
        dates = [p.due_date for p in db.query(Projection).filter(Projection.task_id == task.id)]
        assert dates == [date.today() + timedelta(days=3)]

    def test_zero_days_is_rejected(self, client, db):
        task = _vrt(db, "Mow Grass", "daily", 30, due=date.today())
        resp = client.post(f"/tasks/{task.id}/complete/variable", data={"days_until_next": 0})
        assert resp.status_code == 422


class TestRefreshLeavesVariableTasksAlone:
    def test_refresh_does_not_generate_vrt_pattern(self, db):
        task = _vrt(db, "Mow Grass", "daily", 30)
        refresh_projections(db, months_ahead=3)
        assert db.query(Projection).filter(Projection.task_id == task.id).count() == 0

    def test_admin_refresh_keeps_chosen_next_date(self, client, db):
        chosen = date.today() + timedelta(days=12)
        task = _vrt(db, "Mow Grass", "daily", 30, due=chosen)
        assert client.post("/admin/refresh-projections").status_code == 200
        dates = [p.due_date for p in db.query(Projection).filter(Projection.task_id == task.id)]
        assert dates == [chosen]
