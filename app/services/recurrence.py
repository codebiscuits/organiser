from datetime import date, datetime, time, timedelta, timezone
from sqlalchemy.orm import Session

from app.models.recurrence import Recurrence, Projection, ProjectionExclusion
from app.models.task import CompletedTask, Task


# Days in one unit of a recurrence interval. Used only to turn a variable
# recurring task's saved interval into a "days until next" default, so a
# month is 30 days and a year 365: the user can still change it.
UNIT_DAYS = {"daily": 1, "weekly": 7, "monthly": 30, "yearly": 365}
FALLBACK_DAYS_UNTIL_NEXT = 7


def _interval_in_days(interval_type: str | None, interval_multiple: int | None) -> int | None:
    if not interval_multiple:
        return None
    return interval_multiple * UNIT_DAYS.get(interval_type or "daily", 1)


def default_days_until_next(recurrence, preset=None) -> int:
    """The default for a variable recurring task's "When next?" box.

    The task's own rule wins, then its preset's, then 7. The unit counts:
    a rule stored as weekly x 2 gives 14, not 2.
    """
    for source in (recurrence, preset):
        if source is None:
            continue
        days = _interval_in_days(source.interval_type, source.interval_multiple)
        if days:
            return days
    return FALLBACK_DAYS_UNTIL_NEXT


def parse_day_list(day_string: str | None) -> list[int]:
    """Parse comma-separated day string into list of integers."""
    if not day_string:
        return []
    return [int(d.strip()) for d in day_string.split(",")]


def generate_projections(
    db: Session,
    recurrence: Recurrence,
    start_date: date,
    end_date: date
) -> list[Projection]:
    """
    Generate projection entries for a recurrence rule between start and end dates.

    Dates recorded in ProjectionExclusion (an occurrence the user deliberately
    removed via "delete today only" / the week-view instance delete) are
    skipped, so regenerating projections never resurrects a deliberate
    deletion. `db` is optional — pure date-math tests call this with db=None
    and get no exclusion filtering, matching prior behaviour.
    """
    projections = []
    current = start_date

    days_of_week = parse_day_list(recurrence.day_of_week)
    days_of_month = parse_day_list(recurrence.day_of_month)
    months_of_year = parse_day_list(recurrence.month_of_year)

    excluded_dates: set[date] = set()
    if db is not None:
        excluded_dates = {
            row.due_date for row in db.query(ProjectionExclusion.due_date)
            .filter(ProjectionExclusion.task_id == recurrence.task_id)
            .all()
        }

    while current <= end_date:
        should_add = False
        
        if recurrence.interval_type == "daily":
            # Check if current date matches the interval
            if recurrence.start_date:
                days_since_start = (current - recurrence.start_date).days
                should_add = days_since_start % recurrence.interval_multiple == 0
            else:
                should_add = True
                
        elif recurrence.interval_type == "weekly":
            # Check if current day of week matches
            # days_of_week uses Sunday=0 convention, Python weekday() uses Monday=0
            # Convert: Sun=0 -> 6, Mon=1 -> 0, Tue=2 -> 1, etc.
            if days_of_week:
                python_weekdays = [(d - 1) % 7 for d in days_of_week]
                should_add = current.weekday() in python_weekdays
            else:
                # Default to same day of week as start
                if recurrence.start_date:
                    weeks_since_start = (current - recurrence.start_date).days // 7
                    should_add = (
                        current.weekday() == recurrence.start_date.weekday() and
                        weeks_since_start % recurrence.interval_multiple == 0
                    )
                    
        elif recurrence.interval_type == "monthly":
            if days_of_month:
                should_add = current.day in days_of_month
            else:
                # Default to same day of month as start
                if recurrence.start_date:
                    should_add = current.day == recurrence.start_date.day
                    
        elif recurrence.interval_type == "yearly":
            if months_of_year and days_of_month:
                should_add = current.month in months_of_year and current.day in days_of_month
            else:
                # Default to same month and day as start
                if recurrence.start_date:
                    should_add = (
                        current.month == recurrence.start_date.month and
                        current.day == recurrence.start_date.day
                    )
        
        if should_add and current not in excluded_dates:
            projection = Projection(task_id=recurrence.task_id, due_date=current)
            projections.append(projection)
        
        current += timedelta(days=1)
    
    return projections


def rebuild_future_projections(db: Session, recurrence: Recurrence, task_type: str) -> None:
    """Replace this rule's projections from today, preserving history and exclusions.

    Leave the commit to the caller so the rule and its projections change
    atomically. Match the initial 90-day window, anchored at the later of
    today and start_date, and respect the rule's end_date. Variable recurring
    tasks retain their single-next-occurrence semantics, not a daily pattern.
    """
    today = date.today()
    db.query(Projection).filter(
        Projection.task_id == recurrence.task_id,
        Projection.due_date >= today,
    ).delete()
    start = max(today, recurrence.start_date) if recurrence.start_date else today
    end = start + timedelta(days=90)
    if recurrence.end_date:
        end = min(end, recurrence.end_date)
    done_today = _completed_today(db, recurrence.task_id, today)
    if task_type == "variable_recurring":
        excluded = db.query(ProjectionExclusion).filter_by(
            task_id=recurrence.task_id, due_date=start,
        ).first()
        if start <= end and not excluded and not (done_today and start == today):
            db.add(Projection(task_id=recurrence.task_id, due_date=start))
    else:
        db.add_all(
            p for p in generate_projections(db, recurrence, start, end)
            if not (done_today and p.due_date == today)
        )


def _completed_today(db: Session, task_id: str, today: date) -> bool:
    """True if the user completed this task today.

    Completing a recurring task deletes today's Projection. A rebuild must not
    put it back, or the finished task reappears on today's list. completed_at
    is stored in UTC by SQLite's now(), so compare against local midnight
    converted to naive UTC. Overdue-sweep completions close past occurrences,
    not today's, so they do not count.
    """
    midnight_utc = (
        datetime.combine(today, time.min).astimezone(timezone.utc).replace(tzinfo=None)
    )
    return db.query(CompletedTask).filter(
        CompletedTask.task_id == task_id,
        CompletedTask.completed_at >= midnight_utc,
        CompletedTask.auto_completed.isnot(True),
    ).first() is not None


def delete_task_children(db: Session, task_id: str) -> None:
    """
    Delete a task's Projection, ProjectionExclusion, and Recurrence rows.

    Shared by every place that tears down a task's recurrence data: hard
    delete (tasks.py delete_task), the type-change replacement path
    (tasks.py _replace_task_for_type_change), and the admin edit path that
    switches a task away from a recurring type (admin.py admin_task_update)
    plus the admin hard-delete route (admin.py admin_task_delete).

    Deliberately includes ProjectionExclusion — a caller that only deleted
    Recurrence + Projection (as admin_task_update's away-from-recurring
    branch used to) leaves orphaned tombstones behind that silently
    suppress dates if the task is ever made recurring again.

    Does not delete the Task row itself or other task-keyed rows
    (TaskTag, TaskNotification) — callers handle those separately since not
    every call site needs them removed.
    """
    db.query(Projection).filter(Projection.task_id == task_id).delete()
    db.query(ProjectionExclusion).filter(ProjectionExclusion.task_id == task_id).delete()
    db.query(Recurrence).filter(Recurrence.task_id == task_id).delete()


def refresh_projections(db: Session, months_ahead: int = 3):
    """
    Refresh the projection table for all recurring tasks.
    Called periodically to ensure future instances are generated.
    """
    today = date.today()
    end_date = today + timedelta(days=months_ahead * 30)
    
    # Get all recurrence rules, except variable recurring ones. A variable
    # recurring task has exactly one projection, set when it is completed.
    # Its rule only holds the default for the next gap, so generating a
    # daily pattern from it would fill the list with copies of the task.
    recurrences = (
        db.query(Recurrence)
        .join(Task, Task.id == Recurrence.task_id)
        .filter(Task.type != "variable_recurring")
        .all()
    )
    
    for recurrence in recurrences:
        # Skip if end_date is in the past
        if recurrence.end_date and recurrence.end_date < today:
            continue
        
        start = max(today, recurrence.start_date) if recurrence.start_date else today
        end = min(end_date, recurrence.end_date) if recurrence.end_date else end_date
        
        # Generate new projections
        new_projections = generate_projections(db, recurrence, start, end)
        
        for projection in new_projections:
            # Check if already exists (unique constraint on task_id + due_date)
            existing = db.query(Projection).filter(
                Projection.task_id == projection.task_id,
                Projection.due_date == projection.due_date
            ).first()
            
            if not existing:
                db.add(projection)
    
    db.commit()
