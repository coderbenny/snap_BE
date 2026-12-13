import hashlib
import hmac
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import current_app
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models.coupon import Coupon, CouponUse
from app.models.payment_reference import PaymentReference
from app.models.subscription import Subscription
from app.models.user import User
from app.services.sse_manager import sse_manager
from app.utils.time import utcnow

logger = logging.getLogger(__name__)

_PAYSTACK_BASE = 'https://api.paystack.co'

# Days added to now when expires_at is set from charge.success (before
# subscription.create fires with the exact next_payment_date).
_PROVISIONAL_EXPIRY_DAYS = 35

# The reference is put into a Paystack URL that carries the secret key.
_REFERENCE_RE = re.compile(r'[A-Za-z0-9_\-]{6,64}')


# Paystack's replay window for Paystack-Signature, in seconds. Retries are
# signed again with a new timestamp.
_SIGNATURE_TOLERANCE_SECONDS = 300


def _hmac_sha512(secret: str, message: bytes) -> bytes:
    return hmac.new(secret.encode(), message, hashlib.sha512).hexdigest().encode()


def _signed_header_matches(raw_body: bytes, header: str, secret: str) -> bool:
    """Check `t=<unix>,v1=<key id>:<hex>[,v1=...]`.

    There are two v1 entries while a secret is being rotated.
    """
    fields = [part.strip().partition('=') for part in header.split(',')]
    timestamp = next((value for name, _, value in fields if name == 't'), '')
    if not re.fullmatch(r'[0-9]{1,12}', timestamp):
        return False
    if abs(time.time() - int(timestamp)) > _SIGNATURE_TOLERANCE_SECONDS:
        return False

    expected = _hmac_sha512(secret, timestamp.encode() + b'.' + raw_body)
    return any(
        hmac.compare_digest(expected, value.partition(':')[2].encode())
        for name, _, value in fields
        if name == 'v1'
    )


class BillingService:

    PLANS = [
        {
            'tier': 'pro',
            'name': 'Pro',
            'price_usd_cents': 500,
            'interval': 'monthly',
            'features': [
                'Unlimited sync across all devices',
                'Cross-device clipboard history',
                '30-day history retention',
                'Up to 5 devices',
                'File transfer between devices',
            ],
        },
        {
            'tier': 'pro_ai',
            'name': 'Pro + AI',
            'price_usd_cents': 900,
            'interval': 'monthly',
            'features': [
                'Everything in Pro',
                'File transfer between devices',
                'OCR text extraction from images',
                'AI-powered clipboard actions',
                'Smart categorisation',
            ],
        },
        {
            'tier': 'team',
            'name': 'Team',
            'price_usd_cents': 800,
            'interval': 'monthly',
            'features': [
                'Everything in Pro',
                'File transfer between devices',
                'Shared snippet libraries',
                'Team management dashboard',
                'Per-seat billing',
            ],
        },
    ]

    # Default price — override with ADDON_FILE_TRANSFER_PRICE_CENTS in Flask config / env.
    ADDON_FILE_TRANSFER_PRICE_CENTS = 200

    ADDONS = [
        {
            'id': 'file_transfer',
            'name': 'File Transfer',
            'description': (
                'Drag & drop files between your devices instantly. '
                'Server-relayed, nothing stored on disk.'
            ),
            'type': 'one_time',
            # price_usd_cents is injected at request time from config — see get_addon_prices()
        },
    ]

    @staticmethod
    def get_addon_prices() -> list[dict]:
        """Return ADDONS with live price_usd_cents resolved from config."""
        price_map = {
            'file_transfer': current_app.config.get(
                'ADDON_FILE_TRANSFER_PRICE_CENTS',
                BillingService.ADDON_FILE_TRANSFER_PRICE_CENTS,
            ),
        }
        return [
            {**addon, 'price_usd_cents': price_map.get(addon['id'], 0)}
            for addon in BillingService.ADDONS
        ]

    @staticmethod
    def initialize_addon_transaction(user: User, addon: str, callback_url: str | None) -> dict:
        """Initialize a one-time Paystack charge for an addon.

        Unlike plan subscriptions, addons are one-time payments (no `plan`
        field).  The metadata `addon` key is used by the webhook and verify
        handlers to route the activation.
        """
        if addon != 'file_transfer':
            raise ValueError(f"Unknown addon '{addon}'")

        sub = db.session.execute(
            select(Subscription).where(Subscription.user_id == user.id)
        ).scalar_one_or_none()
        # File transfer is now bundled into every paid tier — nothing to purchase.
        if sub and sub.status == 'active':
            raise ValueError('File transfer is already included in your plan')
        if not sub or sub.status != 'active':
            raise ValueError('An active subscription is required to purchase addons')

        prices = {a['id']: a['price_usd_cents'] for a in BillingService.get_addon_prices()}
        amount = prices.get(addon, 0)
        payload: dict = {
            'email': user.email,
            'amount': amount,
            'metadata': {'user_id': user.id, 'addon': addon},
        }
        if callback_url:
            payload['callback_url'] = callback_url

        body = _paystack_post('/transaction/initialize', payload)
        d = body['data']
        return {
            'authorization_url': d['authorization_url'],
            'access_code': d['access_code'],
            'reference': d['reference'],
        }

    @staticmethod
    def verify_addon_transaction(user: User, reference: str) -> dict:
        """Verify a one-time addon payment and activate the addon."""
        d = BillingService._fetch_own_transaction(user, reference)

        if d.get('status') != 'success':
            raise ValueError(f"Transaction not successful: {d.get('status')}")

        addon = (d.get('metadata') or {}).get('addon')
        if addon != 'file_transfer':
            raise ValueError('Reference is not for a file-transfer addon purchase')

        sub = db.session.execute(
            select(Subscription).where(Subscription.user_id == user.id)
        ).scalar_one_or_none()
        if not sub:
            raise ValueError('No subscription found')

        if not sub.file_transfer_addon:
            sub.file_transfer_addon = True
            db.session.commit()
            logger.info('File transfer addon activated via verify: user=%s', user.id)

        return {'status': 'success', 'addon': 'file_transfer', 'reference': reference}

    @staticmethod
    def initialize_transaction(
        user: User,
        tier: str,
        callback_url: str | None,
        coupon_code: str | None = None,
    ) -> dict:
        """Initialize a Paystack transaction.

        Returns a dict with authorization_url, access_code, and reference so
        the frontend can choose between inline popup (access_code) or redirect
        (authorization_url).

        When coupon_code is provided it is re-validated server-side (never
        trust the frontend alone), the discounted amount is passed to Paystack
        so the first charge reflects the discount, and the coupon id is stored
        in metadata so verify_transaction can record the use.
        """
        plan_code = current_app.config.get('PAYSTACK_PLANS', {}).get(tier)
        if not plan_code:
            raise ValueError(f"No Paystack plan configured for tier '{tier}'")

        plan = next((p for p in BillingService.PLANS if p['tier'] == tier), None)
        original_amount = plan['price_usd_cents'] if plan else 0

        coupon = None
        discounted_amount = original_amount

        if coupon_code:
            coupon = BillingService._validate_coupon_for_tier(
                coupon_code.strip().upper(), tier, user.id
            )
            if coupon.discount_type == 'percentage':
                discount = int(original_amount * coupon.discount_value / 100)
            else:
                discount = min(coupon.discount_value, original_amount)
            discounted_amount = max(0, original_amount - discount)

        # 100% coupon — activate directly, no payment needed.
        if coupon and discounted_amount == 0:
            BillingService._activate_free_coupon_subscription(user, tier, coupon)
            return {'free': True, 'tier': tier}

        metadata: dict = {'user_id': user.id, 'tier': tier}
        if coupon:
            metadata['coupon_id'] = coupon.id

        payload: dict = {
            'email': user.email,
            'amount': discounted_amount,
            'plan': plan_code,
            'metadata': metadata,
        }
        if callback_url:
            payload['callback_url'] = callback_url

        body = _paystack_post('/transaction/initialize', payload)
        d = body['data']
        return {
            'authorization_url': d['authorization_url'],
            'access_code': d['access_code'],
            'reference': d['reference'],
        }

    @staticmethod
    def _activate_free_coupon_subscription(user: User, tier: str, coupon: 'Coupon') -> None:
        """Activate a subscription directly for a 100% coupon — no Paystack involved.

        The subscription expires after one billing period (30 days for monthly
        plans). When it lapses the user's plan falls back to free and they must
        go through the normal Paystack flow to continue, which maintains full
        billing consistency: no $0 Paystack transactions, no orphaned
        subscriptions, and no risk of the free access persisting indefinitely.
        """
        now = utcnow()
        expires = now + timedelta(days=30)

        sub = db.session.execute(
            select(Subscription).where(Subscription.user_id == user.id)
        ).scalar_one_or_none()

        # Never replace a live Paystack subscription: Paystack would keep
        # charging while our record no longer matches its webhooks.
        if (
            sub
            and sub.paystack_sub_code
            and sub.status in ('active', 'past_due', 'trialing')
        ):
            raise ValueError(
                'You already have an active subscription. '
                'Cancel it before redeeming a free coupon.'
            )

        # Everything below commits once, or not at all.
        try:
            # Atomic slot claim: the limit is enforced by the UPDATE itself,
            # not by a possibly stale read done earlier.
            claimed = db.session.execute(
                update(Coupon)
                .where(
                    Coupon.id == coupon.id,
                    or_(Coupon.max_uses.is_(None), Coupon.current_uses < Coupon.max_uses),
                )
                .values(current_uses=Coupon.current_uses + 1)
            ).rowcount
            if claimed != 1:
                raise ValueError('This coupon has reached its usage limit')

            db.session.add(CouponUse(coupon_id=coupon.id, user_id=user.id, tier=tier))

            if sub:
                sub.tier = tier
                sub.status = 'active'
                sub.expires_at = expires
                sub.paystack_sub_code = None
            else:
                db.session.add(Subscription(
                    user_id=user.id, tier=tier, status='active', expires_at=expires,
                ))
            user.plan_tier = tier
            db.session.commit()
        except IntegrityError:
            db.session.rollback()  # UNIQUE(coupon_id, user_id): concurrent repeat
            raise ValueError('You have already used this coupon')
        except Exception:
            db.session.rollback()
            raise

        sse_manager.publish(user.id, 'plan_changed', {'plan': tier})
        logger.info(
            'Free-coupon subscription activated: user=%s tier=%s expires=%s',
            user.id, tier, expires.isoformat(),
        )

        try:
            from app.services.email_service import EmailService
            EmailService.send_subscription_confirmed(user.email, tier)
        except Exception:
            logger.exception('Failed to send subscription email to %s', user.email)

    @staticmethod
    def _validate_coupon_for_tier(code: str, tier: str, user_id: str | None = None) -> 'Coupon':
        """Validate a coupon server-side and return it. Raises ValueError on any failure."""
        coupon = db.session.execute(
            select(Coupon).where(Coupon.code == code)
        ).scalar_one_or_none()

        if not coupon or not coupon.is_active:
            raise ValueError('Invalid or inactive coupon code')

        now = utcnow()
        if coupon.valid_from and coupon.valid_from > now:
            raise ValueError('This coupon is not yet valid')
        if coupon.valid_until and coupon.valid_until < now:
            raise ValueError('This coupon has expired')
        if coupon.max_uses is not None and coupon.current_uses >= coupon.max_uses:
            raise ValueError('This coupon has reached its usage limit')
        if coupon.tier_restriction and coupon.tier_restriction != tier:
            raise ValueError(f'This coupon is only valid for the {coupon.tier_restriction} plan')
        if user_id and db.session.execute(
            select(CouponUse.id).where(
                CouponUse.coupon_id == coupon.id, CouponUse.user_id == user_id
            )
        ).first():
            raise ValueError('You have already used this coupon')

        return coupon

    @staticmethod
    def verify_transaction(user: User, reference: str) -> dict:
        """Verify a Paystack transaction and activate the plan in the DB.

        This is the authoritative activation path for dev/staging where
        Paystack webhooks cannot reach localhost.  The webhook handler runs
        the same logic; whichever claims the reference first activates it, so
        each payment activates a plan once.
        """
        d = BillingService._fetch_own_transaction(user, reference)

        if d.get('status') != 'success':
            raise ValueError(f"Transaction not successful: {d.get('status')}")

        # Paystack returns `plan` as a plain string (the plan code) in the
        # verify response, NOT as a nested object.  Calling .get() on a str
        # raises AttributeError — guard with isinstance before using it.
        raw_plan = d.get('plan') or ''
        if isinstance(raw_plan, dict):
            plan_code = raw_plan.get('plan_code', '')
        else:
            plan_code = raw_plan  # already the plan code string

        # plan_object carries the canonical plan details; use as fallback.
        if not plan_code:
            plan_code = (d.get('plan_object') or {}).get('plan_code', '')

        tier = BillingService._tier_from_plan_code(plan_code) if plan_code else None

        # Activate the plan in the DB so the UI reflects immediately, even
        # when the Paystack webhook hasn't arrived yet (e.g. on localhost).
        if tier:
            now = utcnow()
            # The period runs from the payment, not from this call, so an old
            # reference (including one paid before references were recorded)
            # cannot buy new time.
            expires = BillingService._paid_at(d, now) + timedelta(days=_PROVISIONAL_EXPIRY_DAYS)
            if expires <= now:
                raise ValueError('This payment is too old to activate a plan')

            if BillingService._claim_reference(d.get('reference') or reference, user.id):
                customer_code = (d.get('customer') or {}).get('customer_code')
                sub = db.session.execute(
                    select(Subscription).where(Subscription.user_id == user.id)
                ).scalar_one_or_none()

                if sub:
                    sub.tier = tier
                    sub.status = 'active'
                    sub.expires_at = max(sub.expires_at, expires)
                    if customer_code:
                        sub.paystack_customer_code = customer_code
                else:
                    db.session.add(Subscription(
                        user_id=user.id,
                        tier=tier,
                        status='active',
                        paystack_customer_code=customer_code,
                        expires_at=expires,
                    ))

                user.plan_tier = tier
                db.session.commit()
                logger.info('Plan activated via verify: user=%s tier=%s', user.id, tier)
            else:
                db.session.rollback()  # already activated once; reload the user

        # Record coupon use if one was applied (idempotent — skip if already recorded)
        coupon_id = (d.get('metadata') or {}).get('coupon_id')
        if coupon_id and tier:
            try:
                BillingService._record_coupon_use(coupon_id, user.id, tier)
            except Exception:
                # The plan is already active; the webhook retries the record.
                logger.exception('Failed to record coupon use: coupon=%s', coupon_id)

        return {'status': d['status'], 'tier': user.plan_tier, 'reference': reference}

    @staticmethod
    def get_portal_link(user: User) -> str:
        """Return the Paystack subscription management link for the user."""
        sub = db.session.execute(
            select(Subscription).where(Subscription.user_id == user.id)
        ).scalar_one_or_none()

        if not sub or not sub.paystack_sub_code:
            raise LookupError('No active subscription found')

        data = _paystack_get(f'/subscription/{sub.paystack_sub_code}/manage/link')
        return data['data']['link']

    @staticmethod
    def verify_webhook_signature(
        raw_body: bytes, signed_header: str, legacy_signature: str
    ) -> bool:
        """Accept either of Paystack's two webhook signatures.

        `Paystack-Signature` is keyed with the dashboard's whsec_ signing secret;
        the older `x-paystack-signature` with the API secret key.
        """
        webhook_secret = current_app.config.get('PAYSTACK_WEBHOOK_SECRET', '')
        api_key = current_app.config.get('PAYSTACK_SECRET_KEY', '')
        if not webhook_secret and not api_key:
            logger.error('No Paystack secret is set — rejecting all webhooks')
            return False

        if webhook_secret and _signed_header_matches(raw_body, signed_header, webhook_secret):
            return True
        # PAYSTACK_WEBHOOK_SECRET is tried too: older setups put the API key there.
        return any(
            hmac.compare_digest(_hmac_sha512(secret, raw_body), legacy_signature.encode())
            for secret in (api_key, webhook_secret)
            if secret
        )

    @staticmethod
    def handle_event(event_type: str, data: dict) -> None:
        handlers = {
            'charge.success': BillingService._on_charge_success,
            'subscription.create': BillingService._on_subscription_create,
            'subscription.disable': BillingService._on_subscription_disable,
            'invoice.payment_failed': BillingService._on_invoice_payment_failed,
        }
        handler = handlers.get(event_type)
        if handler:
            handler(data)  # errors propagate so the delivery is retried

    # ── Event handlers ────────────────────────────────────────────────────────

    @staticmethod
    def _on_charge_success(data: dict) -> None:
        metadata = data.get('metadata') or {}
        addon = metadata.get('addon')
        if addon == 'file_transfer':
            BillingService._on_addon_charge_success(data, addon)
            return

        plan_code = (data.get('plan') or {}).get('plan_code')
        if not plan_code:
            return  # one-time charge with no recognised addon — ignore

        customer = data.get('customer') or {}
        email = (customer.get('email') or '').lower()
        customer_code = customer.get('customer_code')
        tier = BillingService._tier_from_plan_code(plan_code)

        if not tier:
            # Money was taken for a plan we cannot map (usually config). Fail
            # so it is recorded and redelivered instead of silently dropped.
            raise RuntimeError(f'charge.success: unknown plan_code={plan_code}')

        if not email:
            logger.warning('charge.success: no customer email, plan_code=%s', plan_code)
            return

        user = db.session.execute(
            select(User).where(User.email == email)
        ).scalar_one_or_none()
        if not user:
            return

        # Claim and activation commit together. If verify already claimed this
        # payment, do not apply it again (the plan may have ended since).
        reference = data.get('reference')
        if not reference or BillingService._claim_reference(reference, user.id):
            now = utcnow()
            sub = db.session.execute(
                select(Subscription).where(Subscription.user_id == user.id)
            ).scalar_one_or_none()

            if sub:
                sub.tier = tier
                sub.status = 'active'
                sub.expires_at = now + timedelta(days=_PROVISIONAL_EXPIRY_DAYS)
                if customer_code:
                    sub.paystack_customer_code = customer_code
            else:
                db.session.add(Subscription(
                    user_id=user.id,
                    tier=tier,
                    status='active',
                    paystack_customer_code=customer_code,
                    expires_at=now + timedelta(days=_PROVISIONAL_EXPIRY_DAYS),
                ))

            user.plan_tier = tier
            db.session.commit()
            sse_manager.publish(user.id, 'plan_changed', {'plan': tier})
        else:
            db.session.rollback()

        coupon_id = (data.get('metadata') or {}).get('coupon_id')
        if coupon_id:
            BillingService._record_coupon_use(coupon_id, user.id, tier)

        if user.plan_tier != tier:
            return  # a late copy of a payment that no longer applies

        try:
            from app.services.email_service import EmailService
            EmailService.send_subscription_confirmed(user.email, tier)
        except Exception:
            logger.exception('Failed to send subscription email to %s', user.email)

    @staticmethod
    def _on_subscription_create(data: dict) -> None:
        sub_code = data.get('subscription_code')
        customer = data.get('customer') or {}
        email = (customer.get('email') or '').lower()
        customer_code = customer.get('customer_code')
        next_payment_raw = data.get('next_payment_date')

        if not sub_code or not email:
            return

        user = db.session.execute(
            select(User).where(User.email == email)
        ).scalar_one_or_none()
        if not user:
            return

        sub = db.session.execute(
            select(Subscription).where(Subscription.user_id == user.id)
        ).scalar_one_or_none()
        if not sub:
            # Delivered before charge.success was applied. Dropping it would
            # lose the subscription code, so ask for a redelivery.
            raise RuntimeError('subscription.create before activation')

        sub.paystack_sub_code = sub_code
        if customer_code:
            sub.paystack_customer_code = customer_code
        if next_payment_raw:
            try:
                sub.expires_at = (
                    datetime.fromisoformat(next_payment_raw.replace('Z', '+00:00'))
                    .replace(tzinfo=None)
                )
            except (ValueError, AttributeError):
                pass

        db.session.commit()

    @staticmethod
    def _on_subscription_disable(data: dict) -> None:
        sub_code = data.get('subscription_code')
        if not sub_code:
            return

        sub = db.session.execute(
            select(Subscription).where(Subscription.paystack_sub_code == sub_code)
        ).scalar_one_or_none()
        if not sub:
            return

        sub.status = 'cancelled'
        user = sub.user
        user.plan_tier = 'free'
        db.session.commit()
        sse_manager.publish(user.id, 'plan_changed', {'plan': 'free'})

        try:
            from app.services.email_service import EmailService
            EmailService.send_subscription_cancelled(user.email)
        except Exception:
            logger.exception('Failed to send cancellation email for sub=%s', sub_code)

    @staticmethod
    def _on_invoice_payment_failed(data: dict) -> None:
        sub_code = (data.get('subscription') or {}).get('subscription_code')
        if not sub_code:
            return

        sub = db.session.execute(
            select(Subscription).where(Subscription.paystack_sub_code == sub_code)
        ).scalar_one_or_none()
        if sub:
            sub.status = 'past_due'
            db.session.commit()
            try:
                from app.services.email_service import EmailService
                EmailService.send_payment_failed(sub.user.email)
            except Exception:
                logger.exception('Failed to send payment-failed email for sub=%s', sub_code)

    @staticmethod
    def _on_addon_charge_success(data: dict, addon: str) -> None:
        metadata = data.get('metadata') or {}
        user_id = metadata.get('user_id')
        if not user_id:
            return

        user = db.session.get(User, user_id)
        if not user:
            return

        sub = db.session.execute(
            select(Subscription).where(Subscription.user_id == user_id)
        ).scalar_one_or_none()
        if not sub:
            return

        if addon == 'file_transfer' and not sub.file_transfer_addon:
            sub.file_transfer_addon = True
            db.session.commit()
            logger.info('File transfer addon activated via webhook: user=%s', user_id)
            sse_manager.publish(user_id, 'addon_activated', {'addon': addon})

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _fetch_own_transaction(user: User, reference: str) -> dict:
        """Fetch a transaction from Paystack, refusing one that is not the caller's."""
        if not _REFERENCE_RE.fullmatch(reference):
            raise ValueError('Invalid reference')

        d = _paystack_get(f'/transaction/verify/{reference}')['data']

        # metadata.user_id is set by us at initialize, so it decides when
        # present. The customer email is the fallback when it is not.
        metadata = d.get('metadata')
        owner = metadata.get('user_id') if isinstance(metadata, dict) else None
        if owner:
            is_owner = owner == user.id
        else:
            email = (d.get('customer') or {}).get('email') or ''
            is_owner = email.lower() == user.email.lower()
        if not is_owner:
            raise ValueError('Reference does not belong to this account')
        return d

    @staticmethod
    def _claim_reference(reference: str, user_id: str) -> bool:
        """Record a payment as used. False if it already was. Does not commit."""
        try:
            with db.session.begin_nested():
                db.session.add(PaymentReference(reference=reference, user_id=user_id))
        except IntegrityError:
            return False
        return True

    @staticmethod
    def _paid_at(transaction: dict, default: datetime) -> datetime:
        """The payment time as naive UTC, or `default` if Paystack sent none."""
        raw = transaction.get('paid_at') or transaction.get('paidAt')
        if not raw:
            return default
        paid = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if paid.tzinfo:
            paid = paid.astimezone(timezone.utc).replace(tzinfo=None)
        return paid

    @staticmethod
    def _record_coupon_use(coupon_id: str, user_id: str, tier: str) -> None:
        """Write a CouponUse row and bump current_uses. Idempotent.

        Used after a paid checkout (verify and webhook both call it). The
        payment already happened, so the usage limit is not enforced here.
        """
        try:
            with db.session.begin_nested():
                db.session.add(CouponUse(coupon_id=coupon_id, user_id=user_id, tier=tier))
                db.session.flush()  # raises IntegrityError on a repeat
                db.session.execute(
                    update(Coupon)
                    .where(Coupon.id == coupon_id)
                    .values(current_uses=Coupon.current_uses + 1)
                )
            db.session.commit()
            logger.info('Coupon use recorded: coupon=%s user=%s tier=%s', coupon_id, user_id, tier)
        except IntegrityError:
            db.session.rollback()  # already recorded (verify + webhook both fire)
        except Exception:
            db.session.rollback()
            raise

    @staticmethod
    def _tier_from_plan_code(plan_code: str) -> str | None:
        plans = current_app.config.get('PAYSTACK_PLANS', {})
        for tier, code in plans.items():
            if code and code == plan_code:
                return tier
        return None


# ── Private Paystack HTTP helpers ─────────────────────────────────────────────

def _paystack_post(path: str, payload: dict) -> dict:
    resp = requests.post(
        f'{_PAYSTACK_BASE}{path}',
        json=payload,
        headers={'Authorization': f'Bearer {current_app.config["PAYSTACK_SECRET_KEY"]}'},
        timeout=10,
    )
    resp.raise_for_status()
    body = resp.json()
    if not body.get('status'):
        raise RuntimeError(body.get('message', 'Paystack error'))
    return body


def _paystack_get(path: str) -> dict:
    resp = requests.get(
        f'{_PAYSTACK_BASE}{path}',
        headers={'Authorization': f'Bearer {current_app.config["PAYSTACK_SECRET_KEY"]}'},
        timeout=10,
    )
    resp.raise_for_status()
    body = resp.json()
    if not body.get('status'):
        raise RuntimeError(body.get('message', 'Paystack error'))
    return body
