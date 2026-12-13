"""F-09: a failed webhook must be retried by Paystack, recorded, and
processed exactly once."""
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.extensions import db
from app.services.billing_service import BillingService
from tests.test_billing import (
    charge_success_payload,
    get_subscription,
    get_user_tier,
    register_and_login,
    send_webhook,
    subscription_create_payload,
)


def _events():
    from app.models.webhook_event import WebhookEvent
    db.session.expire_all()
    return db.session.execute(select(WebhookEvent)).scalars().all()


def _db_down(*args, **kwargs):
    raise OperationalError('UPDATE', {}, Exception('server has gone away'))


@pytest.fixture(autouse=True)
def quiet(app):
    with patch('app.services.billing_service.sse_manager'), \
         patch('app.services.email_service.EmailService.send_subscription_confirmed'):
        yield


class TestFailureIsRetried:
    def test_handler_failure_returns_5xx_and_is_recorded(self, app, client):
        register_and_login(client)
        with patch.object(BillingService, '_on_charge_success', side_effect=_db_down):
            res = send_webhook(client, charge_success_payload())
        assert res.status_code == 500
        [event] = _events()
        assert event.status == 'failed'
        assert event.event_type == 'charge.success'
        assert event.attempts == 1
        assert 'gone away' in event.error
        assert 'ref_test123' in event.payload

    def test_retry_after_failure_activates(self, app, client):
        register_and_login(client)
        with patch.object(BillingService, '_on_charge_success', side_effect=_db_down):
            send_webhook(client, charge_success_payload())
        res = send_webhook(client, charge_success_payload())
        assert res.status_code == 200
        assert get_user_tier(app) == 'pro'
        [event] = _events()
        assert event.status == 'processed'
        assert event.attempts == 2
        assert event.error is None

    def test_coupon_record_failure_is_retried(self, app, client):
        register_and_login(client)
        payload = charge_success_payload()
        payload['data']['metadata'] = {'coupon_id': 'c1'}
        with patch.object(BillingService, '_record_coupon_use', side_effect=_db_down):
            res = send_webhook(client, payload)
        assert res.status_code == 500

    def test_subscription_create_before_charge_success_is_retried(self, app, client):
        register_and_login(client)
        res = send_webhook(client, subscription_create_payload(sub_code='SUB_early'))
        assert res.status_code == 500
        send_webhook(client, charge_success_payload())
        res = send_webhook(client, subscription_create_payload(sub_code='SUB_early'))
        assert res.status_code == 200
        assert get_subscription(app)['paystack_sub_code'] == 'SUB_early'


class TestDedup:
    def test_processed_event_is_not_run_again(self, app, client):
        register_and_login(client)
        send_webhook(client, charge_success_payload())
        with patch.object(BillingService, '_on_charge_success') as handler:
            res = send_webhook(client, charge_success_payload())
        assert res.status_code == 200
        handler.assert_not_called()
        assert len(_events()) == 1


class TestUnresolvedPlan:
    def test_unknown_plan_code_is_not_marked_processed(self, app, client):
        """A misconfigured plan code must not silently drop a paid charge."""
        register_and_login(client)
        res = send_webhook(client, charge_success_payload(plan_code='PLN_unknown'))
        assert res.status_code == 500
        [event] = _events()
        assert event.status == 'failed'
