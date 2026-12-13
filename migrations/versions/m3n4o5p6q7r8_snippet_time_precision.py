"""keep microseconds on shared snippet sync times

Revision ID: m3n4o5p6q7r8
Revises: l2m3n4o5p6q7
Create Date: 2026-12-13

"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = 'm3n4o5p6q7r8'
down_revision = 'l2m3n4o5p6q7'
branch_labels = None
depends_on = None


# Only MySQL drops fractions of a second by default.
def upgrade():
    if op.get_bind().dialect.name == 'mysql':
        op.alter_column(
            'shared_snippets', 'synced_at',
            existing_type=sa.DateTime(), type_=mysql.DATETIME(fsp=6), existing_nullable=False,
        )


def downgrade():
    if op.get_bind().dialect.name == 'mysql':
        op.alter_column(
            'shared_snippets', 'synced_at',
            existing_type=mysql.DATETIME(fsp=6), type_=sa.DateTime(), existing_nullable=False,
        )
