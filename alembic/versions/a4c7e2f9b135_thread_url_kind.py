"""Вид ссылки на переписку: threads.is_e2ee

Мессенджер отдаёт в списке два вида ссылок: личные переписки как
`/messages/e2ee/t/<id>`, групповые как `/messages/t/<id>`. Адреса не
взаимозаменяемы. На боевом ящике личная переписка, открытая без `e2ee`, не
отрисовывалась совсем: список чатов на месте, панель справа пустая, и так
все двенадцать кругов ожидания. Тот же чат с `e2ee` отдавал свои восемь
сообщений. Из-за этого все 399 чатов ящика оказались в базе без единого
сообщения.

Признак неоткуда вывести: он приходит только со строкой списка, поэтому
запоминается на треде.

Умолчание True, и бэкфилл такой же: у фейсбука личных переписок
подавляющее большинство, а групповым разбор перепишет признак первым же
проходом списка (`_sync_thread_url_kind`). Инстаграмным тредам поле
безразлично — их путь строит адрес сам и сюда не смотрит.

Revision ID: a4c7e2f9b135
Revises: b5e1d9c73a08
Create Date: 2026-12-30 17:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a4c7e2f9b135'
down_revision: Union[str, None] = 'b5e1d9c73a08'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'threads',
        sa.Column('is_e2ee', sa.Boolean(),
                  nullable=False,
                  server_default=sa.text('true')),
    )

    conn = op.get_bind()

    facebook_threads = conn.execute(sa.text("""
        SELECT count(*) FROM threads WHERE platform_type = 'facebook'
    """)).scalar_one()

    print(f'[migration] фейсбучных тредов: {facebook_threads} — всем '
          f'проставлено is_e2ee = true; групповым признак поправит '
          f'ближайший проход списка чатов')


def downgrade() -> None:
    op.drop_column('threads', 'is_e2ee')
