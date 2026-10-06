from sqlalchemy import Column, String, Integer, DateTime
from sqlalchemy.sql import func

from app.models import Base


class PushSubscription(Base):
    __tablename__ = "push_subscriptions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    endpoint = Column(String, unique=True, nullable=False)
    p256dh = Column(String, nullable=False)
    auth = Column(String, nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    # Updated every time the device sends its subscription: on first
    # subscribe, on pushsubscriptionchange, and on every app open (app.js).
    # A device that has stopped opening the app, or lost its subscription,
    # stops updating this, so a quiet phone looks different from a working one.
    last_registered_at = Column(DateTime)
    # What the PUSH SERVICE said about the last send: "ok" or "failed".
    # "ok" means the service accepted it, NOT that the phone displayed it.
    # Web Push gives the server no way to know that.
    last_push_at = Column(DateTime)
    last_push_result = Column(String)
