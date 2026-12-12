"""Durable delivery tasks for authentication email."""

import logging

from app.celery_app import celery_app
from app.mailer import send_account_link

logger = logging.getLogger("inference_engine.auth.mail")


@celery_app.task(
    bind=True,
    name="accounts.send_email",
    ignore_result=True,
    max_retries=5,
)
def send_account_email(self, recipient: str, token: str, purpose: str) -> None:
    try:
        send_account_link(recipient, token, purpose)
    except Exception as exc:
        logger.error("Account email delivery failed (%s); retry %s/%s", type(exc).__name__, self.request.retries + 1, self.max_retries)
        countdown = min(30 * (2 ** self.request.retries), 900)
        raise self.retry(exc=exc, countdown=countdown)
