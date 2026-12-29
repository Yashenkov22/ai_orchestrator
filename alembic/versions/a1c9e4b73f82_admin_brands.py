"""Права админов по брендам: таблица admin_brands

До этого права резались глобальным списком ID_LIST_FOR_PERMISSION из
переменной окружения — одним и тем же для всех не-суперадминов. Теперь у
каждого админа свой набор брендов.

По бренду, а не по ящику, намеренно: иначе каждый новый фейсбук-ящик
пришлось бы руками раздавать всем, у кого уже был инстаграм того же бренда.

Бэкфилл воспроизводит сегодняшнее поведение один в один: каждому
не-суперадмину выдаются бренды тех ящиков, что перечислены в
ID_LIST_FOR_PERMISSION на момент применения. После этого переменную можно
убирать из окружения — код её больше не читает.

Если переменная пуста или не задана, строк не появится, и не-суперадмины
перестанут видеть что-либо, пока бренды не выдадут явно. Это строго лучше
сегодняшнего поведения: сейчас при пустой переменной ручки падают с 500
(`account_id not in None`).

Revision ID: a1c9e4b73f82
Revises: f7a2c4e81b60
Create Date: 2026-12-26 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a1c9e4b73f82'
down_revision: Union[str, None] = 'f7a2c4e81b60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'admin_brands',
        sa.Column('admin_id', sa.BigInteger(), nullable=False),
        sa.Column('brand_id', sa.BigInteger(), nullable=False),
        sa.Column('created_at', sa.TIMESTAMP(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['admin_id'], ['admins.id'],
                                ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['brand_id'], ['brands.id'],
                                ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('admin_id', 'brand_id'),
    )
    op.create_index(op.f('ix_admin_brands_brand_id'),
                    'admin_brands', ['brand_id'], unique=False)

    # Бэкфилл из переменной окружения. Читается здесь, а не параметром
    # ревизии: другого источника истины о сегодняшних правах нет.
    from config import ID_LIST_FOR_PERMISSION

    account_ids = list(ID_LIST_FOR_PERMISSION or ())

    if not account_ids:
        print('[migration] ID_LIST_FOR_PERMISSION пуст — '
              'бренды придётся выдать вручную')
        return

    conn = op.get_bind()

    result = conn.execute(
        sa.text("""
            INSERT INTO admin_brands (admin_id, brand_id, created_at)
            SELECT a.id, acc.brand_id, now()
            FROM admins a
            CROSS JOIN (
                SELECT DISTINCT brand_id
                FROM accounts
                WHERE id = ANY(:account_ids)
            ) acc
            WHERE a.is_superadmin IS FALSE
            ON CONFLICT DO NOTHING
        """),
        {'account_ids': account_ids},
    )

    print(f'[migration] выдано пар админ-бренд: {result.rowcount}')


def downgrade() -> None:
    op.drop_index(op.f('ix_admin_brands_brand_id'),
                  table_name='admin_brands')
    op.drop_table('admin_brands')
