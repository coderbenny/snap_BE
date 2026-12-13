"""Paystack signs webhooks two ways; both must be accepted.

`Paystack-Signature` (t=<unix>,v1=<key id>:<hex>) is keyed with the dashboard's
whsec_ signing secret. The older `x-paystack-signature` is keyed with the API
secret key.
"""
import hashlib
import hmac
import json
import time

import pytest

URL = '/snap/webhooks/paystack'
SIGNING_SECRET = 'whsec_test_signing_secret'
API_KEY = 'sk_test_api_key'
BODY = json.dumps({'event': 'ping.test', 'data': {}}).encode()


@pytest.fixture(autouse=True)
def secrets(app, monkeypatch):
    monkeypatch.setitem(app.config, 'PAYSTACK_WEBHOOK_SECRET', SIGNING_SECRET)
    monkeypatch.setitem(app.config, 'PAYSTACK_SECRET_KEY', API_KEY)


def _hex(key: str, message: bytes) -> str:
    return hmac.new(key.encode(), message, hashlib.sha512).hexdigest()


def _signed(t=None, secret=SIGNING_SECRET, body=BODY) -> str:
    t = int(time.time()) if t is None else t
    return f't={t},v1=whk_1:{_hex(secret, f"{t}.".encode() + body)}'


def _post(client, body=BODY, **headers):
    named = {name.replace('_', '-'): value for name, value in headers.items()}
    return client.post(URL, data=body, content_type='application/json', headers=named)


def test_accepts_the_signing_secret_header(client):
    assert _post(client, Paystack_Signature=_signed()).status_code == 200


def test_accepts_either_signature_during_secret_rotation(client):
    t = int(time.time())
    old = _hex('whsec_old', f'{t}.'.encode() + BODY)
    new = _hex(SIGNING_SECRET, f'{t}.'.encode() + BODY)
    header = f't={t},v1=whk_old:{old},v1=whk_new:{new},v2=ignored'
    assert _post(client, Paystack_Signature=header).status_code == 200


def test_accepts_the_legacy_header_signed_with_the_api_key(client):
    assert _post(client, x_paystack_signature=_hex(API_KEY, BODY)).status_code == 200


def test_accepts_the_legacy_header_when_both_are_sent(client):
    res = _post(
        client,
        Paystack_Signature=_signed(secret='whsec_wrong'),
        x_paystack_signature=_hex(API_KEY, BODY),
    )
    assert res.status_code == 200


@pytest.mark.parametrize('offset', [-301, 301])
def test_rejects_a_timestamp_outside_the_window(client, offset):
    header = _signed(t=int(time.time()) + offset)
    assert _post(client, Paystack_Signature=header).status_code == 400


def test_rejects_a_changed_body(client):
    res = _post(client, body=BODY + b' ', Paystack_Signature=_signed())
    assert res.status_code == 400


@pytest.mark.parametrize('header', [
    '',
    'garbage',
    't=abc,v1=whk_1:00',
    'v1=whk_1:00',
    f't={10 ** 30},v1=whk_1:00',
    't=1,t=2',
])
def test_rejects_malformed_headers(client, header):
    assert _post(client, Paystack_Signature=header).status_code == 400


def test_rejects_everything_when_nothing_is_configured(client, app, monkeypatch):
    monkeypatch.setitem(app.config, 'PAYSTACK_WEBHOOK_SECRET', '')
    monkeypatch.setitem(app.config, 'PAYSTACK_SECRET_KEY', '')
    res = _post(
        client,
        Paystack_Signature=_signed(secret=''),
        x_paystack_signature=_hex('', BODY),
    )
    assert res.status_code == 400
