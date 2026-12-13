"""F-05: pull must never skip a change, whatever the clock says."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models.clipboard_item import ClipboardItem
from app.models.user import User
from app.services import sync_service
from app.utils.time import to_unix_ms, utcnow
from tests.test_sync import make_item

# Larger than any Unix-ms timestamp, so installed clients see the cursor grow.
LEGACY_CEILING = 10 ** 14


@pytest.fixture
def pro_headers(client, auth_headers):
    user = db.session.execute(select(User)).scalar_one()
    user.plan_tier = 'pro'
    db.session.commit()
    return auth_headers


@pytest.fixture
def clock(monkeypatch):
    """The server's clock, set by the test."""
    class Clock:
        now = utcnow()

    monkeypatch.setattr(sync_service, 'utcnow', lambda: Clock.now)
    return Clock


def push(client, headers, *items):
    res = client.post('/snap/sync/push', json={'items': list(items)}, headers=headers)
    assert res.status_code == 200, res.get_json()


def pull(client, headers, since=None, limit=200):
    query = f'?limit={limit}' + ('' if since is None else f'&since={since}')
    res = client.get(f'/snap/sync{query}', headers=headers)
    assert res.status_code == 200, res.get_json()
    body = res.get_json()
    return [i['id'] for i in body['items']], body['has_more'], body['next_since']


def test_a_write_stamped_before_the_cursor_is_still_delivered(client, pro_headers, clock):
    first, late = make_item(), make_item()
    push(client, pro_headers, first)
    _, _, cursor = pull(client, pro_headers)

    clock.now -= timedelta(seconds=2)  # stamped early, saved after that pull
    push(client, pro_headers, late)

    assert pull(client, pro_headers, cursor)[0] == [late['id']]


def test_pages_are_exact_when_items_share_a_timestamp(client, pro_headers, clock):
    items = [make_item() for _ in range(5)]
    push(client, pro_headers, *items)

    first, more, cursor = pull(client, pro_headers, limit=3)
    second, more_after, _ = pull(client, pro_headers, cursor, limit=3)

    assert (len(first), more, len(second), more_after) == (3, True, 2, False)
    assert sorted(first + second) == sorted(i['id'] for i in items)


def test_updates_and_deletes_move_past_the_cursor(client, pro_headers, clock):
    edited, deleted = make_item(), make_item()
    push(client, pro_headers, edited, deleted)
    _, _, cursor = pull(client, pro_headers)

    push(client, pro_headers, {**edited, 'pinned': True})
    res = client.post('/snap/sync/delete', json={'ids': [deleted['id']]}, headers=pro_headers)
    assert res.get_json() == {'deleted': 1}

    ids, _, later = pull(client, pro_headers, cursor)
    assert ids == [edited['id'], deleted['id']]
    assert pull(client, pro_headers, later) == ([], False, later)


def test_a_cursor_saved_by_an_old_client_still_works(client, pro_headers, clock):
    old, new = make_item(), make_item()
    push(client, pro_headers, old)
    clock.now += timedelta(seconds=10)
    push(client, pro_headers, new)
    legacy = to_unix_ms(clock.now - timedelta(seconds=5))

    ids, _, cursor = pull(client, pro_headers, legacy)

    assert ids == [new['id']]
    assert cursor > LEGACY_CEILING > legacy


def test_an_old_cursor_with_nothing_new_is_replaced(client, pro_headers, clock):
    push(client, pro_headers, make_item())
    legacy = to_unix_ms(clock.now + timedelta(seconds=5))

    ids, _, cursor = pull(client, pro_headers, legacy)

    assert ids == []
    assert cursor > LEGACY_CEILING


def test_rows_written_without_a_number_are_delivered(client, pro_headers):
    """The old server keeps writing while a deploy runs the migration."""
    push(client, pro_headers, make_item())
    _, _, cursor = pull(client, pro_headers)
    user = db.session.execute(select(User)).scalar_one()
    straggler = make_item()
    db.session.add(ClipboardItem(
        id=straggler['id'], user_id=user.id, ciphertext='x', iv=straggler['iv'],
        content_type='text', client_created_at=1,
    ))
    db.session.commit()

    assert pull(client, pro_headers, cursor)[0] == [straggler['id']]
