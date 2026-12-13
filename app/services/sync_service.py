from sqlalchemy import func, select, update

from app.extensions import db
from app.models.clipboard_item import ClipboardItem
from app.models.device import Device
from app.models.user import User
from app.utils.time import from_unix_ms, utcnow

# Cursors sent to clients are CURSOR_BASE + seq. That keeps them apart from the
# Unix-ms cursors older clients have saved, and larger than them: the desktop
# app expects its cursor to only go up.
CURSOR_BASE = 10 ** 15
_LAST_LEGACY_MS = 4_102_444_800_000  # year 2100


def _lock_sequence(user_id: str) -> int:
    """The user's last change number, with their row locked until commit.

    Writers for one user therefore commit in the order they are numbered, so a
    reader that has seen number N will never later find a new one below it.
    """
    return db.session.execute(
        select(User.sync_seq).where(User.id == user_id).with_for_update()
    ).scalar_one()


def _save_sequence(user_id: str, value: int) -> None:
    db.session.execute(
        update(User).where(User.id == user_id).values(sync_seq=value)
        .execution_options(synchronize_session=False)
    )


def _number_stragglers(user_id: str) -> None:
    """Number rows written without one (by the old server during a deploy)."""
    missing = select(ClipboardItem.id).where(
        ClipboardItem.user_id == user_id, ClipboardItem.seq.is_(None)
    )
    if db.session.execute(missing.limit(1)).first() is None:
        return
    seq = _lock_sequence(user_id)
    for item_id in db.session.execute(
        missing.order_by(ClipboardItem.synced_at, ClipboardItem.id).with_for_update()
    ).scalars().all():
        seq += 1
        db.session.execute(
            update(ClipboardItem).where(ClipboardItem.id == item_id).values(seq=seq)
            .execution_options(synchronize_session=False)
        )
    _save_sequence(user_id, seq)
    db.session.commit()


class SyncService:

    @staticmethod
    def pull(
        user: User,
        since: int | None,
        limit: int,
    ) -> tuple[list[ClipboardItem], bool, int]:
        """Return (items changed since the cursor, has_more, next cursor).

        Includes soft-deleted items (deleted_at set) so clients can reconcile
        local state. `since` is a cursor from an earlier pull, or a Unix ms
        timestamp saved by an older client.
        """
        _number_stragglers(user.id)
        after = SyncService._position(user.id, since)

        items = list(db.session.execute(
            select(ClipboardItem)
            .where(ClipboardItem.user_id == user.id, ClipboardItem.seq > after)
            .order_by(ClipboardItem.seq)
            .limit(limit + 1)
        ).scalars().all())
        page = items[:limit]

        if page:
            after = page[-1].seq
        return page, len(items) > limit, CURSOR_BASE + after if after else 0

    @staticmethod
    def _position(user_id: str, since: int | None) -> int:
        """The change number a client has seen, from the cursor it sent."""
        if not since:
            return 0
        if since >= CURSOR_BASE:
            return since - CURSOR_BASE

        # A legacy timestamp: start at the first change from that time on. Read
        # the counter first, so a push landing in between is not skipped.
        latest = db.session.execute(
            select(User.sync_seq).where(User.id == user_id)
        ).scalar_one()
        first = db.session.execute(
            select(func.min(ClipboardItem.seq)).where(
                ClipboardItem.user_id == user_id,
                ClipboardItem.synced_at >= from_unix_ms(min(since, _LAST_LEGACY_MS)),
            )
        ).scalar()
        return first - 1 if first else latest

    @staticmethod
    def push(user: User, items_data: list[dict]) -> int:
        """Batch upsert clipboard items. Returns count accepted.

        Existing items (same id + user_id) are updated; new items are inserted.
        client_created_at is immutable once set — never overwritten on update.
        """
        seq = _lock_sequence(user.id)
        now = utcnow()
        ids = [item['id'] for item in items_data]

        # Fetch ALL records with matching IDs (no user filter) so we can detect
        # UUID collisions across users and skip them instead of crashing on a
        # primary-key IntegrityError.
        all_existing = {
            record.id: record
            for record in db.session.execute(
                select(ClipboardItem).where(ClipboardItem.id.in_(ids))
            ).scalars().all()
        }

        for item_data in items_data:
            record = all_existing.get(item_data['id'])
            if record:
                if record.user_id != user.id:
                    continue  # ID owned by another user — skip silently
                record.ciphertext = item_data['ciphertext']
                record.iv = item_data['iv']
                record.content_type = item_data['content_type']
                record.tags = item_data.get('tags')
                record.pinned = item_data.get('pinned', False)
                seq += 1
                record.seq = seq
                record.synced_at = now
            else:
                seq += 1
                db.session.add(ClipboardItem(
                    seq=seq,
                    id=item_data['id'],
                    user_id=user.id,
                    device_id=item_data.get('device_id'),
                    ciphertext=item_data['ciphertext'],
                    iv=item_data['iv'],
                    content_type=item_data['content_type'],
                    tags=item_data.get('tags'),
                    pinned=item_data.get('pinned', False),
                    client_created_at=item_data['client_created_at'],
                    synced_at=now,
                ))

        _save_sequence(user.id, seq)
        db.session.commit()
        return len(items_data)

    @staticmethod
    def soft_delete(user: User, ids: list[str]) -> int:
        """Soft-delete items by ID list, numbering each so other devices pick it up.

        Returns count of items actually deleted (already-deleted items are excluded).
        """
        seq = _lock_sequence(user.id)
        now = utcnow()
        found = db.session.execute(
            select(ClipboardItem)
            .where(
                ClipboardItem.id.in_(ids),
                ClipboardItem.user_id == user.id,
                ClipboardItem.deleted_at.is_(None),
            )
            .with_for_update()
        ).scalars().all()
        order = {item_id: position for position, item_id in enumerate(ids)}
        for record in sorted(found, key=lambda r: order[r.id]):
            seq += 1
            record.seq = seq
            record.deleted_at = now
            record.synced_at = now
        _save_sequence(user.id, seq)
        db.session.commit()
        return len(found)

    @staticmethod
    def count_clips(user: User) -> int:
        """Return the number of non-deleted clips for the user."""
        result = db.session.execute(
            select(func.count()).select_from(ClipboardItem).where(
                ClipboardItem.user_id == user.id,
                ClipboardItem.deleted_at.is_(None),
            )
        ).scalar()
        return result or 0

    @staticmethod
    def update_device_last_seen(user: User, device_id: str | None) -> None:
        if not device_id:
            return

        device = db.session.execute(
            select(Device).where(
                Device.id == device_id,
                Device.user_id == user.id,
            )
        ).scalar_one_or_none()

        if device:
            device.last_seen_at = utcnow()
            db.session.commit()
