"""Превью последнего сообщения на треде: threads.last_preview

Нужно фейсбуку, чтобы по списку чатов понимать, появилось ли в переписке
что-то новое. У инстаграма для этого есть время последнего сообщения прямо
в списке; фейсбучный список отдаёт только относительную подпись («14 минут
назад») и строку превью.

Сравнивать превью с текстом последнего сообщения нельзя: у вложения без
подписи текста нет вовсе, а список показывает локализованное «Ardian
отправил(-а) фото.» — не совпадёт никогда, и чат открывался бы на каждом
опросе. Поэтому строка хранится как есть, а сравнивается выдача списка сама
с собой.

Колонка nullable и без умолчания: у инстаграмных тредов она так и остаётся
пустой, бэкфилл не нужен. Пустое значение у фейсбучного треда означает
«ещё ни разу не сверяли» — такой чат будет разобран на ближайшем опросе,
что для уже существующих тредов и требуется.

Revision ID: b5e1d9c73a08
Revises: c3d8f5a16e42
Create Date: 2026-12-28 16:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b5e1d9c73a08'
down_revision: Union[str, None] = 'c3d8f5a16e42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'threads',
        sa.Column('last_preview', sa.Text(),
                  nullable=True),
    )

    conn = op.get_bind()

    facebook_threads = conn.execute(sa.text("""
        SELECT count(*) FROM threads WHERE platform_type = 'facebook'
    """)).scalar_one()

    print(f'[migration] фейсбучных тредов: {facebook_threads} — '
          f'превью у них пустое, разберутся на ближайшем опросе')


def downgrade() -> None:
    op.drop_column('threads', 'last_preview')
