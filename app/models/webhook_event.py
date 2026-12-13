import uuid

from app.extensions import db
from app.utils.time import utcnow


class WebhookEvent(db.Model):
    """One row per distinct Paystack delivery, used for retries and dedup."""

    __tablename__ = 'webhook_events'

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Paystack sends no event id, so this is the SHA-256 of the signed body:
    # a redelivery of the same event is byte-identical.
    event_id = db.Column(db.String(64), unique=True, nullable=False)
    event_type = db.Column(db.String(100), nullable=False)
    # MEDIUMTEXT on MySQL; plain TEXT caps at 64 KB.
    payload = db.Column(db.Text(16_000_000), nullable=False)
    status = db.Column(
        db.Enum('received', 'processed', 'failed', name='webhook_event_status'),
        nullable=False,
        default='received',
        index=True,
    )
    attempts = db.Column(db.Integer, nullable=False, default=0)
    error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    processed_at = db.Column(db.DateTime, nullable=True)
