"""add index on messages.thread_id

Индекса по messages.thread_id не было, хотя по нему фильтруют запросы
пагинации, последних N сообщений и подсчёта новых. Link-сценарий добавляет
к ним COUNT(*) на каждое входящее сообщение.

Revision ID: d5b92a7c4e11
Revises: c3a81f6e5b20
Create Date: 2026-12-10 12:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'd5b92a7c4e11'
down_revision: Union[str, None] = 'c3a81f6e5b20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index('ix_messages_thread_id', 'messages', ['thread_id'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_messages_thread_id', table_name='messages')
