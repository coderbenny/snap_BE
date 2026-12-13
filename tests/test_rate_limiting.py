"""F-04: rate limits must apply per client and per account, not to 127.0.0.1.

In production nginx connects to gunicorn over loopback and puts the client
address in X-Forwarded-For. The test client's REMOTE_ADDR is 127.0.0.1, so
setting that header reproduces what Flask sees behind nginx.
"""
import pytest

from app import create_app
from app.config import TestingConfig
from app.extensions import db, limiter

LOGIN = '/snap/auth/login'
IP_A = '203.0.113.1'
IP_B = '203.0.113.2'


@pytest.fixture
def limited_client(app, monkeypatch):
    """A second app with rate limiting on (the shared test app has it off)."""
    monkeypatch.setattr(TestingConfig, 'RATELIMIT_ENABLED', True)
    was_enabled = limiter.enabled
    limited = create_app('testing')
    # An in-memory SQLite database belongs to one app; any other database is the
    # suite's own, so its tables must be left alone.
    own_database = limited.config['SQLALCHEMY_DATABASE_URI'] == 'sqlite:///:memory:'
    with limited.app_context():
        if own_database:
            db.create_all()
        limiter.reset()
        yield limited.test_client()
        limiter.reset()
        if own_database:
            db.drop_all()
        db.session.remove()
    limiter.enabled = was_enabled


def _login(client, forwarded_for, email, password='wrong-password'):
    return client.post(
        LOGIN,
        json={'email': email, 'password': password},
        headers={'X-Forwarded-For': forwarded_for},
    )


def test_each_client_ip_has_its_own_bucket(limited_client):
    # Different emails, so only the per-IP limit (10 per minute) is in play.
    statuses = [
        _login(limited_client, IP_A, f'a{i}@example.com').status_code
        for i in range(11)
    ]
    assert statuses == [401] * 10 + [429]

    assert _login(limited_client, IP_B, 'b@example.com').status_code == 401


def test_spoofed_forwarded_for_does_not_give_a_new_bucket(limited_client):
    # Only the last entry comes from our proxy; the rest is whatever was sent.
    statuses = [
        _login(limited_client, f'198.51.100.{i}, {IP_A}', f'a{i}@example.com').status_code
        for i in range(11)
    ]
    assert statuses == [401] * 10 + [429]


def test_login_failures_are_limited_per_account_across_ips(limited_client):
    statuses = [
        _login(limited_client, f'203.0.113.{i}', 'victim@example.com').status_code
        for i in range(5)
    ]
    assert statuses == [401] * 5

    # Same account in another case, from yet another address.
    assert _login(limited_client, '203.0.113.50', 'Victim@Example.com').status_code == 429
    # Another account is unaffected.
    assert _login(limited_client, '203.0.113.50', 'other@example.com').status_code == 401


def test_accented_spelling_shares_the_account_bucket(limited_client):
    for i in range(5):
        _login(limited_client, f'203.0.113.{i}', 'victim@example.com')

    assert _login(limited_client, IP_B, 'vi\u0301ctim@example.com').status_code == 429


def test_successful_logins_do_not_use_up_the_account_limit(limited_client):
    from sqlalchemy import select

    from app.models.user import User
    from app.utils.time import utcnow

    email, password = 'ok@example.com', 'correct-password'
    limited_client.post('/snap/auth/register', json={'email': email, 'password': password})
    user = db.session.execute(select(User).where(User.email == email)).scalar_one()
    user.verified_at = utcnow()
    db.session.commit()

    statuses = [
        _login(limited_client, IP_A, email, password).status_code for _ in range(8)
    ]
    assert statuses == [200] * 8


@pytest.mark.parametrize('body', [[1, 2], 'text', {'email': 123}, {}])
def test_malformed_login_body_is_rejected_not_crashed(limited_client, body):
    res = limited_client.post(LOGIN, json=body)
    assert res.status_code == 422
