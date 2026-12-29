"""Keep only private recovery metadata until the deadline returned by RelRAG."""

import sqlalchemy as sa
from alembic import op

revision = '0ba45834a107'
down_revision = 'd4b7f910c2e6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'relrag_file_trash',
        sa.Column('file_id', sa.Text, primary_key=True),
        sa.Column('knowledge_id', sa.Text, nullable=False),
        sa.Column('expires_at', sa.BigInteger, nullable=False),
        sa.Column('snapshot', sa.JSON, nullable=False),
    )
    op.create_index('ix_relrag_file_trash_expiry', 'relrag_file_trash', ['expires_at'])


def downgrade() -> None:
    if op.get_bind().execute(sa.text('SELECT 1 FROM relrag_file_trash LIMIT 1')).first():
        raise RuntimeError('Restore or expire retained files before downgrade')
    op.drop_table('relrag_file_trash')
