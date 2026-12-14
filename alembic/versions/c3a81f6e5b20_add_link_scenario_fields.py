"""add link scenario fields: threads.link_state, accounts.social_media_links

Revision ID: c3a81f6e5b20
Revises: f997a873bb47
Create Date: 2026-12-10 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'c3a81f6e5b20'
down_revision: Union[str, None] = 'f997a873bb47'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('threads',
                  sa.Column('link_state', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column('accounts',
                  sa.Column('social_media_links', postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column('accounts', 'social_media_links')
    op.drop_column('threads', 'link_state')
