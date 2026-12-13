import hashlib
import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.webhook_event import WebhookEvent
from app.services.billing_service import BillingService
from app.utils.time import utcnow

logger = logging.getLogger(__name__)


class WebhookService:

    @staticmethod
    def process(raw_body: bytes, event_type: str, data: dict) -> None:
        """Record the delivery, then run its handler once.

        Raises if the event could not be recorded or handled, so the route can
        answer 5xx and Paystack redelivers. Handlers must therefore be safe to
        run again after a partial failure.
        """
        event_id = hashlib.sha256(raw_body).hexdigest()
        event = WebhookService._get_or_create(event_id, event_type, raw_body)
        if event.status == 'processed':
            return

        row_id = event.id
        attempts = event.attempts + 1
        try:
            BillingService.handle_event(event_type, data)
        except Exception as exc:
            db.session.rollback()
            WebhookService._finish(row_id, 'failed', attempts, repr(exc)[:2000])
            raise
        WebhookService._finish(row_id, 'processed', attempts, None)

    @staticmethod
    def _get_or_create(event_id: str, event_type: str, raw_body: bytes) -> WebhookEvent:
        query = select(WebhookEvent).where(WebhookEvent.event_id == event_id)
        event = db.session.execute(query).scalar_one_or_none()
        if event:
            return event

        event = WebhookEvent(
            event_id=event_id,
            event_type=event_type[:100],
            payload=raw_body.decode('utf-8', errors='replace'),
        )
        db.session.add(event)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()  # a concurrent delivery inserted it first
            return db.session.execute(query).scalar_one()
        return event

    @staticmethod
    def _finish(row_id: str, status: str, attempts: int, error: str | None) -> None:
        event = db.session.get(WebhookEvent, row_id)
        event.status = status
        event.attempts = attempts
        event.error = error
        event.processed_at = utcnow() if status == 'processed' else None
        db.session.commit()
