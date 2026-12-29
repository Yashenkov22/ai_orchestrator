"""Бренды и площадки: персона отделяется от ящика

Было: Account — одновременно логин площадки (username, password, профиль
Vision) и персона (information, utc, social_media_links, фотобиблиотека).
Пока площадка одна, это не мешает; с появлением фейсбука персону пришлось бы
дублировать на каждый ящик.

Стало: brands — персона, accounts — ящик с brand_id и platform. У бренда может
быть несколько ящиков, в том числе несколько на одной площадке.

threads не затронута: тред по-прежнему принадлежит ящику, и это правильный
владелец.

Временная колонка brands.src_account_id нужна только внутри этой ревизии:
без неё шаг «проставить каждому ящику его бренд» пришлось бы делать циклом
с RETURNING по строке вместо обычного UPDATE ... FROM.

Необратимо по данным: downgrade восстановит структуру и вернёт значения
брендов в каждый их ящик, но если к тому моменту у бренда будет несколько
ящиков, значения размножатся по всем — исходное состояние «одна персона на
один ящик» не восстановится.

Больше того, downgrade вообще не пройдёт, если к тому моменту один и тот же
ник заведён на двух площадках: он возвращает глобальный UNIQUE(username), а
две такие строки под него не лезут. Проверено — Postgres откатывает всю
ревизию целиком, база остаётся мигрированной. Чтобы откатиться, такие ящики
придётся сначала удалить вручную.

Revision ID: f7a2c4e81b60
Revises: e4f1b7c90d23
Create Date: 2026-12-24 16:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'f7a2c4e81b60'
down_revision: Union[str, None] = 'e4f1b7c90d23'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ---- 1. таблица брендов ----
    op.create_table(
        'brands',
        sa.Column('id', sa.BigInteger(), nullable=False),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('information', sa.Text(), nullable=True),
        sa.Column('utc', sa.String(), nullable=True),
        sa.Column('social_media_links',
                  postgresql.ARRAY(sa.String()),
                  nullable=True),
        sa.Column('ai_model_id', sa.Integer(), nullable=True),
        # Именно 'true': с 'false' все бренды погасли бы в момент миграции и
        # поллинг встал бы целиком.
        sa.Column('is_active', sa.Boolean(), nullable=False,
                  server_default=sa.text('true')),
        sa.Column('created_at', sa.TIMESTAMP(timezone=True), nullable=True),
        # Служебная колонка только для этой ревизии, снимается на шаге 4.
        sa.Column('src_account_id', sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(['ai_model_id'], ['ai_models.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_brands_id'), 'brands', ['id'], unique=False)

    # ---- 2. по бренду на каждый существующий ящик ----
    op.execute("""
        INSERT INTO brands (name,
                            information,
                            utc,
                            social_media_links,
                            ai_model_id,
                            is_active,
                            created_at,
                            src_account_id)
        SELECT COALESCE(NULLIF(view_name, ''), username),
               information,
               utc,
               social_media_links,
               ai_model_id,
               true,
               created_at,
               id
        FROM accounts
        ORDER BY id
    """)

    # ---- 3. ящик получает бренд и площадку ----
    op.add_column('accounts',
                  sa.Column('brand_id', sa.BigInteger(), nullable=True))
    op.add_column('accounts',
                  sa.Column('platform', sa.String(), nullable=False,
                            server_default='instagram'))

    op.execute("""
        UPDATE accounts
        SET brand_id = brands.id
        FROM brands
        WHERE brands.src_account_id = accounts.id
    """)

    op.alter_column('accounts', 'brand_id', nullable=False)
    op.create_index(op.f('ix_accounts_brand_id'),
                    'accounts', ['brand_id'], unique=False)
    op.create_foreign_key('accounts_brand_id_fkey',
                          'accounts', 'brands',
                          ['brand_id'], ['id'],
                          ondelete='CASCADE')

    # ---- 4. фотобиблиотека переезжает на бренд ----
    op.add_column('coffee_scenario_photos',
                  sa.Column('brand_id', sa.BigInteger(), nullable=True))

    op.execute("""
        UPDATE coffee_scenario_photos p
        SET brand_id = a.brand_id
        FROM accounts a
        WHERE a.id = p.account_id
    """)

    # Фото без владельца показать всё равно негде: если такие остались
    # (account_id был nullable), они удаляются, иначе NOT NULL не встанет.
    op.execute('DELETE FROM coffee_scenario_photos WHERE brand_id IS NULL')

    op.alter_column('coffee_scenario_photos', 'brand_id', nullable=False)
    op.create_index(op.f('ix_coffee_scenario_photos_brand_id'),
                    'coffee_scenario_photos', ['brand_id'], unique=False)
    op.create_foreign_key('coffee_scenario_photos_brand_id_fkey',
                          'coffee_scenario_photos', 'brands',
                          ['brand_id'], ['id'],
                          ondelete='CASCADE')
    op.drop_constraint('coffee_scenario_photos_account_id_fkey',
                       'coffee_scenario_photos',
                       type_='foreignkey')
    op.drop_column('coffee_scenario_photos', 'account_id')

    # Служебная колонка больше не нужна.
    op.drop_column('brands', 'src_account_id')

    # ---- 5. у ящика остаётся только то, что про ящик ----
    op.drop_column('accounts', 'information')
    op.drop_column('accounts', 'utc')
    op.drop_column('accounts', 'social_media_links')
    op.drop_column('accounts', 'ai_model_id')  # FK снимется вместе с колонкой

    # ---- 6. ник уникален в пределах площадки ----
    op.drop_constraint('accounts_username_key', 'accounts', type_='unique')
    op.create_unique_constraint('uq_accounts_platform_username',
                                'accounts',
                                ['platform', 'username'])

    # Уникальность аватарки ничего не защищает, а мешать начнёт сразу.
    op.drop_constraint('accounts_photo_url_key', 'accounts', type_='unique')
    op.drop_constraint('users_photo_url_key', 'users', type_='unique')

    # ---- 7. собеседник тоже принадлежит площадке ----
    # Идентификаторы фейсбучного и инстаграмного собеседника иначе легли бы
    # в одну колонку insta_id, и поиск находил бы чужого.
    op.add_column('users',
                  sa.Column('platform', sa.String(), nullable=False,
                            server_default='instagram'))
    op.create_unique_constraint('uq_users_platform_insta_id',
                                'users',
                                ['platform', 'insta_id'])


def downgrade() -> None:
    op.drop_constraint('uq_users_platform_insta_id', 'users', type_='unique')
    op.drop_column('users', 'platform')

    op.create_unique_constraint('users_photo_url_key', 'users', ['photo_url'])
    op.create_unique_constraint('accounts_photo_url_key',
                                'accounts', ['photo_url'])

    op.drop_constraint('uq_accounts_platform_username',
                       'accounts', type_='unique')
    op.create_unique_constraint('accounts_username_key',
                                'accounts', ['username'])

    op.add_column('accounts',
                  sa.Column('information', sa.Text(), nullable=True))
    op.add_column('accounts',
                  sa.Column('utc', sa.String(), nullable=True))
    op.add_column('accounts',
                  sa.Column('social_media_links',
                            postgresql.ARRAY(sa.String()),
                            nullable=True))
    op.add_column('accounts',
                  sa.Column('ai_model_id', sa.Integer(), nullable=True))
    op.create_foreign_key('accounts_ai_model_id_fkey',
                          'accounts', 'ai_models',
                          ['ai_model_id'], ['id'])

    # Значения возвращаются каждому ящику бренда. Если у бренда их несколько,
    # персона размножится по всем — точного обратного состояния нет.
    op.execute("""
        UPDATE accounts a
        SET information = b.information,
            utc = b.utc,
            social_media_links = b.social_media_links,
            ai_model_id = b.ai_model_id
        FROM brands b
        WHERE b.id = a.brand_id
    """)

    op.add_column('coffee_scenario_photos',
                  sa.Column('account_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key('coffee_scenario_photos_account_id_fkey',
                          'coffee_scenario_photos', 'accounts',
                          ['account_id'], ['id'],
                          ondelete='SET NULL')
    # Берётся ящик бренда с наименьшим id: какому именно принадлежало фото
    # до миграции, уже не известно.
    op.execute("""
        UPDATE coffee_scenario_photos p
        SET account_id = sub.account_id
        FROM (
            SELECT brand_id, MIN(id) AS account_id
            FROM accounts
            GROUP BY brand_id
        ) sub
        WHERE sub.brand_id = p.brand_id
    """)
    op.drop_constraint('coffee_scenario_photos_brand_id_fkey',
                       'coffee_scenario_photos',
                       type_='foreignkey')
    op.drop_index(op.f('ix_coffee_scenario_photos_brand_id'),
                  table_name='coffee_scenario_photos')
    op.drop_column('coffee_scenario_photos', 'brand_id')

    op.drop_constraint('accounts_brand_id_fkey', 'accounts',
                       type_='foreignkey')
    op.drop_index(op.f('ix_accounts_brand_id'), table_name='accounts')
    op.drop_column('accounts', 'platform')
    op.drop_column('accounts', 'brand_id')

    op.drop_index(op.f('ix_brands_id'), table_name='brands')
    op.drop_table('brands')
