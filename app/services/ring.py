"""
Reminders that ring until dismissed, sent through our own ntfy server.

Web Push can only play the phone's short notification sound. ntfy is a native
Android app: a message at its highest priority keeps ringing until dismissed,
when "Keep alerting for highest priority" is on in the app. Ross tested that
on his phone on 2026-12-29.
"""
import json
import logging
import urllib.request
from urllib.parse import urlsplit

from app.config import settings

logger = logging.getLogger(__name__)

MAX_PRIORITY = 5
TIMEOUT_SECONDS = 10


def send_ring(title: str, body: str) -> bool:
    """
    Ring the phone. True if the ntfy server accepted the message.

    Never raises: the caller sends the ordinary notification as well, so a
    ntfy fault must not stop that one.
    """
    if not settings.ring_url:
        return False
    url = urlsplit(settings.ring_url)
    # JSON to the server root, with the topic in the body. Titles hold any
    # character Ross types, and HTTP headers cannot.
    request = urllib.request.Request(
        f"{url.scheme}://{url.netloc}/",
        data=json.dumps({
            "topic": url.path.strip("/"),
            "title": title,
            "message": body,
            "priority": MAX_PRIORITY,
        }).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status == 200
    except Exception as e:
        logger.error("Ringing reminder failed: %s", e)
        return False
