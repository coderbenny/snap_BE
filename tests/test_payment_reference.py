"""F-02: a Paystack reference must belong to the caller and activate only once."""
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models.subscription import Subscription
from app.models.user import User
from app.utils.time import utcnow
from tests.test_billing import (
    VALID_EMAIL,
    charge_success_payload,
    register_and_login,
    send_webhook,
)

OTHER_EMAIL = 'other@example.com'
REF = 'ref_abc123'


def _user(email=VALID_EMAIL):
    db.session.expire_all()
    return db.session.execute(select(User).where(User.email == email)).scalar_one()


def _sub(email=VALID_EMAIL):
    user = _user(email)
    return db.session.execute(
        select(Subscription).where(Subscription.user_id == user.id)
    ).scalar_one_or_none()


def _paid_at(days_ago):
    return (utcnow() - timedelta(days=days_ago)).strftime('%Y-%m-%dT%H:%M:%S.000Z')


def _transaction(email=VALID_EMAIL, metadata=None, plan='PLN_test_pro', paid_days_ago=0):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {
        'status': True,
        'data': {
            'status': 'success',
            'reference': REF,
            'paid_at': _paid_at(paid_days_ago),
            'plan': plan,
            'customer': {'email': email, 'customer_code': 'CUS_test'},
            'metadata': metadata,
        },
    }
    return resp


def _verify(client, headers, resp, path=f'/snap/billing/verify/{REF}'):
    with patch('app.services.billing_service.requests.get', return_value=resp) as get:
        return client.get(path, headers=headers), get


def _lapse():
    sub = _sub()
    sub.user.plan_tier = 'free'
    sub.status = 'cancelled'
    sub.expires_at = utcnow() - timedelta(days=10)
    db.session.commit()


class TestOwnership:
    def test_someone_elses_reference_is_refused(self, client):
        headers = register_and_login(client)
        register_and_login(client, email=OTHER_EMAIL)

        res, _ = _verify(client, headers, _transaction(email=OTHER_EMAIL))

        assert res.status_code == 400
        assert _user().plan_tier == 'free'

    def test_metadata_user_id_wins_over_email(self, client):
        headers = register_and_login(client)
        resp = _transaction(metadata={'user_id': 'someone-else'})

        res, _ = _verify(client, headers, resp)

        assert res.status_code == 400
        assert _user().plan_tier == 'free'

    def test_matching_metadata_allows_a_different_payer_email(self, client):
        headers = register_and_login(client)
        resp = _transaction(email='accounts@example.com', metadata={'user_id': _user().id})

        res, _ = _verify(client, headers, resp)

        assert res.status_code == 200
        assert _user().plan_tier == 'pro'

    def test_someone_elses_addon_reference_is_refused(self, client):
        headers = register_and_login(client)
        client_resp = _transaction(
            email=OTHER_EMAIL, metadata={'addon': 'file_transfer', 'user_id': 'someone-else'}
        )
        send_webhook(client, charge_success_payload())

        res, _ = _verify(client, headers, client_resp, f'/snap/billing/addon/verify/{REF}')

        assert res.status_code == 400
        assert _sub().file_transfer_addon is False


class TestReferenceFormat:
    @pytest.mark.parametrize('bad', ['..', 'abc', 'ref%3FperPage%3D1', 'a' * 65, 'ref.123456'])
    @pytest.mark.parametrize('path', ['verify', 'addon/verify'])
    def test_bad_reference_never_reaches_paystack(self, client, path, bad):
        headers = register_and_login(client)

        res, get = _verify(client, headers, _transaction(), f'/snap/billing/{path}/{bad}')

        assert res.status_code in (400, 404)
        get.assert_not_called()


class TestSingleUse:
    def test_reference_does_not_reactivate_after_lapse(self, client):
        headers = register_and_login(client)
        _verify(client, headers, _transaction())
        _lapse()
        assert _user().plan_tier == 'free'

        res, _ = _verify(client, headers, _transaction())

        assert res.status_code == 200
        assert res.get_json()['tier'] == 'free'
        assert _user().plan_tier == 'free'

    def test_reference_used_by_webhook_does_not_reactivate(self, client):
        headers = register_and_login(client)
        payload = charge_success_payload()
        payload['data']['reference'] = REF
        send_webhook(client, payload)
        _lapse()

        _verify(client, headers, _transaction())

        assert _user().plan_tier == 'free'

    def test_late_webhook_does_not_reactivate_after_verify(self, client):
        headers = register_and_login(client)
        _verify(client, headers, _transaction())
        _lapse()
        payload = charge_success_payload()
        payload['data']['reference'] = REF

        res = send_webhook(client, payload)

        assert res.status_code == 200
        assert _user().plan_tier == 'free'

    def test_old_unrecorded_payment_does_not_activate(self, client):
        """References paid before this change have no row; age must stop them."""
        headers = register_and_login(client)

        res, _ = _verify(client, headers, _transaction(paid_days_ago=60))

        assert res.status_code == 400
        assert _user().plan_tier == 'free'

    def test_expiry_counts_from_payment_date(self, client):
        headers = register_and_login(client)

        _verify(client, headers, _transaction(paid_days_ago=20))

        assert _sub().expires_at < utcnow() + timedelta(days=16)

    def test_new_payment_while_past_due_extends_the_plan(self, client):
        headers = register_and_login(client)
        payload = charge_success_payload()
        payload['data']['reference'] = 'ref_first_one'
        send_webhook(client, payload)
        sub = _sub()
        sub.status = 'past_due'
        sub.expires_at = utcnow() - timedelta(days=1)
        db.session.commit()

        _verify(client, headers, _transaction())

        assert _sub().status == 'active'
        assert _sub().expires_at > utcnow() + timedelta(days=34)
