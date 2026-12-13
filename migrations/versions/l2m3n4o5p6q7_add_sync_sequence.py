"""number clipboard changes per user (F-05)

Revision ID: l2m3n4o5p6q7
Revises: k1l2m3n4o5p6
Create Date: 2026-12-13

"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = 'l2m3n4o5p6q7'
down_revision = 'k1l2m3n4o5p6'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('sync_seq', sa.BigInteger(), nullable=False, server_default='0'))
    # Nullable: the old server keeps inserting while the deploy runs. Those rows
    # are numbered on the next pull.
    op.add_column('clipboard_items', sa.Column('seq', sa.BigInteger(), nullable=True))
    op.create_index('ix_clipboard_items_user_seq', 'clipboard_items', ['user_id', 'seq'])

    bind = op.get_bind()
    if bind.dialect.name == 'mysql':
        op.alter_column(
            'clipboard_items', 'synced_at',
            existing_type=sa.DateTime(), type_=mysql.DATETIME(fsp=6), existing_nullable=False,
        )

    # Number what is already there, oldest first.
    rows = bind.execute(sa.text(
        'SELECT id, user_id FROM clipboard_items ORDER BY user_id, synced_at, id'
    )).fetchall()
    counts = {}
    numbered = []
    for item_id, user_id in rows:
        counts[user_id] = counts.get(user_id, 0) + 1
        numbered.append({'id': item_id, 'seq': counts[user_id]})
    if numbered:
        bind.execute(sa.text('UPDATE clipboard_items SET seq = :seq WHERE id = :id'), numbered)
        bind.execute(
            sa.text('UPDATE users SET sync_seq = :seq WHERE id = :id'),
            [{'id': user_id, 'seq': seq} for user_id, seq in counts.items()],
        )


def downgrade():
    if op.get_bind().dialect.name == 'mysql':
        op.alter_column(
            'clipboard_items', 'synced_at',
            existing_type=mysql.DATETIME(fsp=6), type_=sa.DateTime(), existing_nullable=False,
        )
    # MySQL uses this index for the user_id foreign key, so keep one in place.
    op.create_index('ix_clipboard_items_user_fk', 'clipboard_items', ['user_id'])
    op.drop_index('ix_clipboard_items_user_seq', table_name='clipboard_items')
    op.drop_column('clipboard_items', 'seq')
    op.drop_column('users', 'sync_seq')
