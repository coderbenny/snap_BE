import os

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app import create_app
from app.config import TestingConfig
from app.extensions import db as _db
from app.models.user import User
from app.utils.time import utcnow

# The suite runs on in-memory SQLite unless TEST_DATABASE_URL names a throwaway
# MySQL database. Production is MySQL, so CI runs both.
TEST_DATABASE_URL = os.environ.get('TEST_DATABASE_URL')
if TEST_DATABASE_URL:
    # The suite drops every table when it ends.
    if 'test' not in (make_url(TEST_DATABASE_URL).database or ''):
        raise RuntimeError('TEST_DATABASE_URL must name a database containing "test"')
    TestingConfig.SQLALCHEMY_DATABASE_URI = TEST_DATABASE_URL
    TestingConfig.SQLALCHEMY_ENGINE_OPTIONS = {'isolation_level': 'READ COMMITTED'}


@pytest.fixture(autouse=True)
def fresh_session(app):
    """Tests share one app context. MySQL, unlike SQLite, needs a new session each."""
    if TEST_DATABASE_URL:
        _db.session.remove()
    yield
    if TEST_DATABASE_URL:
        _db.session.remove()


@pytest.fixture(scope='session')
def app():
    app = create_app('testing')
    with app.app_context():
        _db.create_all()
        yield app
        _db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture(autouse=True)
def clean_db(app):
    yield
    with app.app_context():
        for table in reversed(_db.metadata.sorted_tables):
            _db.session.execute(table.delete())
        _db.session.commit()


# ── Reusable auth helpers ────────────────────────────────────────────────────

VALID_EMAIL = 'test@example.com'
VALID_PASSWORD = 'testpassword123'


@pytest.fixture
def registered_user(client):
    client.post('/snap/auth/register', json={'email': VALID_EMAIL, 'password': VALID_PASSWORD})
    # Auto-verify so login works in tests (no real email delivery in CI).
    # No extra app_context() needed — the session-scoped app fixture keeps one alive.
    user = _db.session.execute(
        select(User).where(User.email == VALID_EMAIL)
    ).scalar_one()
    user.verified_at = utcnow()
    _db.session.commit()
    return {'email': VALID_EMAIL, 'password': VALID_PASSWORD}


@pytest.fixture
def auth_tokens(client, registered_user):
    res = client.post('/snap/auth/login', json=registered_user)
    return res.get_json()


@pytest.fixture
def auth_headers(auth_tokens):
    return {'Authorization': f"Bearer {auth_tokens['access_token']}"}
