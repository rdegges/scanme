"""The Marketo health alert (spec MKT-5 amendment): every 5 minutes the extraction worker, not
the Marketo worker it watches, reads `marketo_sync.health` and posts to ALERT_WEBHOOK_URL.

The message is a Slack-compatible `{"text": ...}` body with counts only: no event name, no lead
name, no email. An unhealthy sync is posted once per DEDUPE_SECONDS; a sync that is healthy
again after an alert gets one resolved message. The dedupe lives in Redis. When the dedupe check
errors, the alert is sent anyway: a duplicate is cheaper than a missed stall.

The webhook URL is a credential. Nothing here logs it, and a failed post is logged by status
code or exception class only, because httpx's messages can carry the URL.

What a sent alert proves: at that time the database showed a failed lead or a lead older than
the max age. What silence proves: nothing, if this worker or Redis is down; extraction stops
too, so users notice.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx

from app.config import Settings, settings
from app.core import marketo_sync
from app.database import SessionLocal

logger = logging.getLogger(__name__)

DEDUPE_SECONDS = 6 * 60 * 60
# Set (with the TTL) when an unhealthy or unreadable alert is posted, to that message's kind:
# the dedupe. A different kind is a different message and is sent.
SENT_KEY = "scanme:alert:marketo:sent"
# Set with no TTL while an unhealthy alert waits for its resolved message.
OPEN_KEY = "scanme:alert:marketo:open"
POST_TIMEOUT_SECONDS = 10

Sender = Callable[[str, dict[str, Any]], Awaitable[None]]


class AlertNotSent(Exception):
    """The webhook did not take the message. Its text is fixed, never the URL."""


def no_alert_target(s: Settings) -> bool:
    """Marketo is live and nothing would send an alert when its sync stalls."""
    return s.marketo_provider == "live" and not s.alert_webhook_url.strip()


def duration(delta: timedelta) -> str:
    minutes = max(int(delta.total_seconds() // 60), 0)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{hours // 24} days"


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def unhealthy_text(h: marketo_sync.Health) -> str:
    """Counts only (no event or lead is named)."""
    limit = duration(h.max_age)
    parts = []
    if h.failed:
        parts.append(f"{_plural(h.failed, 'lead', 'leads')} failed")
    if h.late:
        parts.append(f"{_plural(h.late, 'lead', 'leads')} waiting for Marketo for over {limit}")
    if h.unswept:
        parts.append(
            f"{_plural(h.unswept, 'lead', 'leads')} not picked up by the Marketo worker for "
            f"over {limit}"
        )
    text = "scanme: the Marketo sync needs attention. " + "; ".join(parts) + "."
    if h.oldest is not None:
        text += f" The oldest has waited {duration(h.at - h.oldest)}."
    return text + " Open Marketo sync in the scanme portal."


RESOLVED_TEXT = "scanme: the Marketo sync is healthy again."
UNREADABLE_TEXT = (
    "scanme: the Marketo sync health could not be read from the database. Check the database "
    "and the Marketo worker."
)


async def post(
    url: str, body: dict[str, Any], *, transport: httpx.AsyncBaseTransport | None = None
) -> None:
    """POST the JSON body; any non-2xx answer or transport error raises AlertNotSent."""
    try:
        async with httpx.AsyncClient(
            timeout=POST_TIMEOUT_SECONDS, follow_redirects=False, transport=transport
        ) as client:
            response = await client.post(url, json=body)
    except httpx.HTTPError as exc:
        raise AlertNotSent(type(exc).__name__) from None
    if not 200 <= response.status_code < 300:
        raise AlertNotSent(f"HTTP {response.status_code}")


async def _is_set(redis, key: str) -> bool | None:
    """Whether the key exists; None when Redis could not say."""
    try:
        return bool(await redis.exists(key))
    except Exception as exc:  # noqa: BLE001 — an unknown dedupe must not stop the alert
        logger.warning("marketo alert: dedupe check failed (%s)", type(exc).__name__)
        return None


async def _sent_kind(redis) -> str | None:
    """The kind of the alert posted within DEDUPE_SECONDS; None when there is none, or when
    Redis could not say."""
    try:
        value = await redis.get(SENT_KEY)
    except Exception as exc:  # noqa: BLE001 — an unknown dedupe must not stop the alert
        logger.warning("marketo alert: dedupe check failed (%s)", type(exc).__name__)
        return None
    return value.decode() if isinstance(value, bytes) else value


async def _send(send: Sender, text: str) -> bool:
    try:
        await send(settings.alert_webhook_url.strip(), {"text": text})
    except Exception as exc:  # noqa: BLE001 — logged without the URL; the next run tries again
        reason = str(exc) if isinstance(exc, AlertNotSent) else type(exc).__name__
        logger.error("marketo alert: webhook post failed (%s)", reason)
        return False
    return True


async def run(redis, *, sessions=SessionLocal, send: Sender | None = None) -> str:
    """One check: "alerted", "deduped", "resolved", "healthy", or "not_sent". `send` defaults
    to `post`."""
    send = send or post
    try:
        async with sessions() as db:
            h = await marketo_sync.health(db)
        healthy, kind = h.healthy, "unhealthy"
        text = None if h.healthy else unhealthy_text(h)
    except Exception as exc:  # noqa: BLE001 — cannot evaluate is not healthy
        logger.error("marketo alert: health could not be read (%s)", type(exc).__name__)
        healthy, kind, text = False, "unreadable", UNREADABLE_TEXT
    if healthy:
        if not await _is_set(redis, OPEN_KEY):  # None: nothing known to resolve
            return "healthy"
        if not await _send(send, RESOLVED_TEXT):
            return "not_sent"
        try:
            await redis.delete(OPEN_KEY, SENT_KEY)
        except Exception as exc:  # noqa: BLE001 — the next healthy run resolves again
            logger.warning("marketo alert: dedupe not cleared (%s)", type(exc).__name__)
        logger.info("marketo alert: resolved message sent")
        return "resolved"
    if await _sent_kind(redis) == kind:  # another kind, none, or a failed check: send
        return "deduped"
    if not await _send(send, text):
        return "not_sent"
    try:
        await redis.set(SENT_KEY, kind, ex=DEDUPE_SECONDS)
        await redis.set(OPEN_KEY, "1")
    except Exception as exc:  # noqa: BLE001 — sent; a repeat next run beats a missed alert
        logger.warning("marketo alert: dedupe not recorded (%s)", type(exc).__name__)
    logger.info("marketo alert: %s message sent", kind)
    return "alerted"
