from app.extensions import db
from app.utils.time import utcnow


class PaymentReference(db.Model):
    """One row per Paystack payment that has activated a plan."""

    __tablename__ = 'payment_references'

    reference = db.Column(db.String(100), primary_key=True)
    # No foreign key: the record must outlive a deleted account.
    user_id = db.Column(db.String(36), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
