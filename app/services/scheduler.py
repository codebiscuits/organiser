import logging
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import and_, or_

from app.config import settings
from app.database import SessionLocal
from app.services.push import send_push
from app.services.ring import send_ring

logger = logging.getLogger(__name__)

_scheduler = BackgroundScheduler()


def _send_to_all(db, subscriptions, title, body) -> bool:
    """
    Attempt delivery to every subscription — no short-circuiting, so every
    device gets notified even if an earlier one already succeeded.

    Subscriptions the push service reports as gone (404/410) are deleted
    from the session (not committed here — the caller commits alongside
    its own state change). Every other result is recorded on the
    subscription, for the preferences page.

    Returns True if at least one delivery succeeded.
    """
    sent = False
    for sub in subscriptions:
        result = send_push(sub, title, body)
        if result == "gone":
            db.delete(sub)
            continue
        if result == "ok":
            sent = True
        sub.last_push_at = datetime.now()
        sub.last_push_result = result
    return sent


def _check_appointment_notifications(db):
    from app.models.task import Task
    from app.models.push_subscription import PushSubscription

    subscriptions = db.query(PushSubscription).all()
    if not subscriptions:
        return

    now = datetime.now()
    appointments = (
        db.query(Task)
        .filter(
            Task.type == "appointment",
            Task.status == "pending",
            Task.scheduled_at.isnot(None),
            Task.push_notified_at.is_(None),
        )
        .all()
    )

    for task in appointments:
        lead = task.prep_duration or settings.notification_lead_minutes
        notify_at = task.scheduled_at - timedelta(minutes=lead)

        if notify_at <= now:
            mins_until = max(0, int((task.scheduled_at - now).total_seconds() / 60))
            body = f"In {mins_until} minutes"
            if task.location:
                body += f" — {task.location}"

            sent = _send_to_all(db, subscriptions, task.title, body)
            if sent:
                task.push_notified_at = now
                logger.info("Sent push for appointment: %s", task.title)
            else:
                logger.warning("Push delivery failed for appointment: %s", task.title)
            db.commit()


def _describe_lead(minutes: int) -> str:
    """
    Render a lead time the way a person would say it.

    An offset is stored in minutes, but a two-day reminder reading
    "In 2880 minutes" tells Ross nothing he can act on.
    """
    if minutes < 60:
        return f"In {minutes} minute{'s' if minutes != 1 else ''}"
    if minutes < 1440:
        hours = minutes // 60
        rest = minutes % 60
        text = f"In {hours} hour{'s' if hours != 1 else ''}"
        if rest:
            text += f" {rest} min"
        return text
    days = minutes // 1440
    rest_hours = (minutes % 1440) // 60
    text = f"In {days} day{'s' if days != 1 else ''}"
    if rest_hours:
        text += f" {rest_hours}h"
    return text


def _check_task_notifications(db):
    """
    Fire user-configured per-task notifications (app.models.task_notification).

    Additive to the automatic appointment reminder above — a task can have
    both. Each row fires once, at the task's notification anchor minus
    offset_minutes.

    The anchor is scheduled_at for an appointment and deadline_at for a
    deadline (see Task.notification_anchor). Before 2026-09-16 this only ever
    read scheduled_at, so deadlines could never notify: 14 of Ross's 20 dated
    pending tasks were silently excluded.

    A task with ring set also rings through ntfy. The ordinary notification
    still goes out, so a reminder gets through if either route is down.
    """
    from app.models.task import Task
    from app.models.task_notification import TaskNotification
    from app.models.push_subscription import PushSubscription

    subscriptions = db.query(PushSubscription).all()
    if not subscriptions and not settings.ring_url:
        return

    now = datetime.now()
    notifications = (
        db.query(TaskNotification)
        .join(Task, TaskNotification.task_id == Task.id)
        .filter(
            Task.status == "pending",
            TaskNotification.sent_at.is_(None),
            or_(
                and_(Task.type == "appointment", Task.scheduled_at.isnot(None)),
                and_(Task.type == "deadline", Task.deadline_at.isnot(None)),
            ),
        )
        .all()
    )

    for notification in notifications:
        task = notification.task
        anchor = task.notification_anchor
        if anchor is None:
            continue
        fire_at = anchor - timedelta(minutes=notification.offset_minutes)

        if fire_at <= now:
            if notification.offset_minutes == 0:
                body = "Due now" if task.type == "deadline" else "Now"
            else:
                mins_until = max(0, int((anchor - now).total_seconds() / 60))
                body = _describe_lead(mins_until)
                if task.type == "deadline":
                    body += " (due)"
            if task.location:
                body += f" — {task.location}"

            sent = _send_to_all(db, subscriptions, task.title, body)
            if task.ring:
                # ntfy delivers late if the phone was out of reach, when
                # "In 5 minutes" is wrong, so give the clock time too.
                rang = send_ring(task.title, f"{anchor:%H:%M}. {body}")
                sent = rang or sent
            if sent:
                notification.sent_at = now
                logger.info(
                    "Sent task notification for: %s (offset=%s)",
                    task.title,
                    notification.offset_minutes,
                )
            else:
                logger.warning("Task notification delivery failed for: %s", task.title)
            db.commit()


def run_notification_checks():
    db = SessionLocal()
    try:
        _check_appointment_notifications(db)
        _check_task_notifications(db)
    except Exception:
        logger.exception("Error in notification check")
        db.rollback()
    finally:
        db.close()


def start():
    _scheduler.add_job(
        run_notification_checks,
        "interval",
        minutes=1,
        id="appointment_notifications",
        replace_existing=True,
    )
    _scheduler.start()
    logger.info("Notification scheduler started")


def stop():
    if _scheduler.running:
        _scheduler.shutdown(wait=False)
