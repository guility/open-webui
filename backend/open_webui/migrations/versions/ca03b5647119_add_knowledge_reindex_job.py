"""Keep the current admin reindex separate from importable application settings."""

import sqlalchemy as sa
from alembic import op

revision = 'ca03b5647119'
down_revision = '0bd252b206fb'
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = op.create_table(
        'knowledge_reindex_job',
        sa.Column('slot', sa.Integer, primary_key=True),
        sa.Column('owner', sa.String(36)),
        sa.Column('expires_at', sa.BigInteger, nullable=False),
        sa.Column('payload', sa.JSON),
    )
    # Claims are a single conditional UPDATE, including on the first launch.
    op.bulk_insert(table, [{'slot': 1, 'expires_at': 0}])


def downgrade() -> None:
    op.drop_table('knowledge_reindex_job')
