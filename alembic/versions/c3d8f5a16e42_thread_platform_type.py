"""Площадка на треде: threads.platform_type

Выводится из accounts.platform и в этом смысле избыточна. Держим её на треде
по двум причинам: account_id — nullable с ON DELETE SET NULL, то есть тред
переживает свой ящик и площадку потом восстановить неоткуда; и фильтр по
площадке не требует join к accounts.

Бэкфилл берёт значение у ящика треда. Треды без ящика (account_id IS NULL)
остаются на server_default 'instagram': до появления фейсбука других и быть
не могло.

Revision ID: c3d8f5a16e42
Revises: a1c9e4b73f82
Create Date: 2026-12-26 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c3d8f5a16e42'
down_revision: Union[str, None] = 'a1c9e4b73f82'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'threads',
        sa.Column('platform_type', sa.String(),
                  nullable=True,
                  server_default='instagram'),
    )

    conn = op.get_bind()

    result = conn.execute(sa.text("""
        UPDATE threads
        SET platform_type = accounts.platform
        FROM accounts
        WHERE accounts.id = threads.account_id
    """))

    print(f'[migration] тредов размечено по ящику: {result.rowcount}')

    orphans = conn.execute(sa.text("""
        SELECT count(*) FROM threads WHERE account_id IS NULL
    """)).scalar_one()

    if orphans:
        print(f'[migration] тредов без ящика осталось на instagram: {orphans}')

    op.alter_column('threads', 'platform_type', nullable=False)


def downgrade() -> None:
    op.drop_column('threads', 'platform_type')
