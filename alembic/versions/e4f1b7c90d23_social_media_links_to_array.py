"""social_media_links: jsonb -> varchar[]

Было: объект {'instagram': '<link>', ...}. Стало: массив ссылок без названий
соцсетей, порядок задаёт оператор (ARRAY его сохраняет, JSONB сортировал ключи).

Отдельной миграцией, а не правкой c3a81f6e5b20: та уже применена, и менять
применённую ревизию — значит разойтись с состоянием базы, где колонка jsonb.

Revision ID: e4f1b7c90d23
Revises: d5b92a7c4e11
Create Date: 2026-12-10 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'e4f1b7c90d23'
down_revision: Union[str, None] = 'd5b92a7c4e11'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Через временную колонку, а не ALTER ... TYPE ... USING: Postgres
    # запрещает подзапросы в USING ("cannot use subquery in transform
    # expression"), а разобрать jsonb-объект в массив без подзапроса нельзя.
    # В UPDATE подзапросы разрешены, поэтому уже заполненные аккаунты
    # не теряют ссылки:
    #   object -> значения словаря (порядок по ключу: другого в jsonb нет)
    #   array  -> элементы как есть
    #   иное   -> NULL
    op.add_column('accounts',
                  sa.Column('social_media_links_arr', postgresql.ARRAY(sa.String()), nullable=True))

    op.execute(
        """
        UPDATE accounts
        SET social_media_links_arr = CASE jsonb_typeof(social_media_links)
            WHEN 'object' THEN (
                SELECT array_agg(value ORDER BY key)
                FROM jsonb_each_text(social_media_links)
            )
            WHEN 'array' THEN (
                SELECT array_agg(item)
                FROM jsonb_array_elements_text(social_media_links) AS t(item)
            )
            ELSE NULL
        END
        WHERE social_media_links IS NOT NULL
        """
    )

    op.drop_column('accounts', 'social_media_links')

    op.alter_column('accounts',
                    'social_media_links_arr',
                    new_column_name='social_media_links')


def downgrade() -> None:
    # Обратно уедет массив строк, а не исходный объект: названия соцсетей
    # в новом формате не хранятся и восстановить их неоткуда.
    op.execute(
        """
        ALTER TABLE accounts
            ALTER COLUMN social_media_links TYPE JSONB
            USING to_jsonb(social_media_links)
        """
    )
