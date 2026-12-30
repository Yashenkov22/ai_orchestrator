import enum

from sqlalchemy import (Column,
                        Integer,
                        String,
                        DATETIME,
                        ForeignKey,
                        Text,
                        Float,
                        DateTime,
                        TIMESTAMP,
                        BLOB,
                        JSON,
                        BigInteger,
                        Table,
                        Boolean,
                        Index,
                        Enum,
                        UniqueConstraint)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.automap import automap_base
from sqlalchemy.ext.asyncio import (create_async_engine,
                                    AsyncSession,
                                    async_sessionmaker)
from sqlalchemy.orm import relationship, declarative_base
from sqlalchemy import select, func
from sqlalchemy.orm import column_property

from utils.enums import (AIModelEnum,
                         LanguageEnum,
                         MessageStatusEnum,
                         MessageTypeEnum,
                         SessionStatusEnum,
                         ThreadColorEnum,
                         ScenarioStatus,
                         ScenarioEvaluationType,
                         PlatformEnum)

from config import db_url


Base = declarative_base()
# Base = automap_base()


class InstaUser(Base):
    # Имя класса историческое: таблица общая для собеседников всех площадок,
    # площадку различает колонка platform.
    __tablename__ = 'users'
    __table_args__ = (
        UniqueConstraint(
            'platform',
            'insta_id',
            name='uq_users_platform_insta_id',
        ),
    )
    
    id = Column(BigInteger,
                primary_key=True,
                index=True)
    platform = Column(String,
                      nullable=False,
                      default=PlatformEnum.INSTAGRAM,
                      server_default=PlatformEnum.INSTAGRAM.value)
    insta_id = Column(String,
                      nullable=True,
                      default=None)
    username = Column(String,
                      nullable=True,
                      default=None)
    full_name = Column(String,
                      nullable=True,
                      default=None)
    photo_url =Column(String(2048),
                      nullable=True,
                      default=None)
    
    threads = relationship(
        "Thread",
        back_populates="insta_user"
    )


class Brand(Base):
    """Персона, от имени которой ведётся переписка.

    Бренд — это человек: текст для промпта, таймзона, ссылки на соцсети,
    библиотека фото для сценариев. Ящики (Account) — это логины площадок,
    через которые он пишет. У одного бренда их может быть несколько, в том
    числе несколько на одной площадке: основной и региональный инстаграм,
    замена после бана.

    Всё, что лежит здесь, иначе пришлось бы дублировать на каждый ящик:
    заново писать персону и заново заливать те же файлы.
    """

    __tablename__ = 'brands'

    id = Column(BigInteger,
                primary_key=True,
                index=True)
    name = Column(String,
                  nullable=False)
    information = Column(Text)
    utc = Column(String,
                 nullable=True,
                 default=None)
    social_media_links = Column(ARRAY(String),  # ['<link>', '<link>'] — только ссылки
                                nullable=True,
                                default=None)
    ai_model_id = Column(Integer,
                         ForeignKey('ai_models.id'),
                         nullable=True,
                         default=None)
    # Рубильник на весь бренд. Собственный is_active ящиков он не трогает:
    # ящик работает, когда включены оба, а выключенные точечно так и остаются
    # выключенными после обратного включения бренда.
    #
    # server_default именно 'true': с 'false' миграция погасила бы все бренды
    # разом и поллинг встал бы целиком.
    is_active = Column(Boolean,
                       nullable=False,
                       default=True,
                       server_default='true')
    created_at = Column(TIMESTAMP(timezone=True),
                        nullable=True,
                        default=None)

    ai_model = relationship('AIModel',
                            back_populates='brands')

    accounts = relationship(
        "Account",
        back_populates="brand",
        cascade="all, delete-orphan"
    )

    coffee_photos = relationship(
        "CoffeeScenarioPhoto",
        back_populates="brand",
        cascade="all, delete-orphan"
    )


class Account(Base):
    __tablename__ = 'accounts'
    __table_args__ = (
        UniqueConstraint(
            'platform',
            'username',
            name='uq_accounts_platform_username',
        ),
    )
    
    id = Column(BigInteger,
                primary_key=True,
                index=True)
    brand_id = Column(
        BigInteger,
        ForeignKey("brands.id",
                   ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    platform = Column(String,
                      nullable=False,
                      default=PlatformEnum.INSTAGRAM,
                      server_default=PlatformEnum.INSTAGRAM.value)
    insta_id = Column(String,
                      nullable=True,
                      default=None)
    full_name = Column(String,
                      nullable=True,
                      default=None)
    photo_url =Column(String(2048),
                      nullable=True,
                      default=None)
    username = Column(String,
                      nullable=False)
    view_name = Column(String,
                      nullable=True,
                      default=None)
    password = Column(String)
    # session = Column(JSONB,
    #                  nullable=True,
    #                  default=None)
    # is_active = Column(String,
    #                    default=SessionStatusEnum.INACTIVE)
    has_error = Column(Boolean,
                      default=False,
                      server_default="false")
    created_at = Column(TIMESTAMP(timezone=True),
                        nullable=True,
                        default=None)
    updated_at = Column(TIMESTAMP(timezone=True), # время последнего polling`а
                        nullable=True,
                        default=None)
    proxy_url = Column(String,
                      nullable=True,
                      default=None)
    is_active = Column(Boolean,
                      default=True,
                      server_default="false")
    is_hidden = Column(Boolean, default=False,
                        server_default='false')
    parse_whole_thread_list = Column(Boolean,
                                     default=False,
                                     nullable=False,
                                     server_default='false')
    last_comment_notification_at = Column(TIMESTAMP(timezone=True),  # время самого свежего обработанного коммента
                                          nullable=True,
                                          default=None)
    folder_id = Column(String,
                      nullable=True,
                      default=None)
    profile_id = Column(String,
                        nullable=True,
                        default=None)
    #
    
    # lazy='selectin': бренд подгружается вместе с ящиком всегда. Иначе любое
    # чтение account.brand.information в воркере падало бы с MissingGreenlet —
    # ленивая загрузка в асинхронной сессии не работает, а таких чтений
    # полсотни. Таблица брендов маленькая, лишний запрос ничего не стоит.
    brand = relationship('Brand',
                         back_populates='accounts',
                         lazy='selectin')
    
    threads = relationship(
        "Thread",
        back_populates="account",
        cascade="all, delete-orphan"
    )

    comment_notifications = relationship(
        "CommentNotification",
        back_populates="account",
        cascade="all, delete-orphan",
    )


class CoffeeScenarioPhoto(Base):
    __tablename__ = "coffee_scenario_photos"

    id = Column(
        BigInteger,
        primary_key=True,
        index=True,
    )

    brand_id = Column(
        BigInteger,
        ForeignKey("brands.id",
                   ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    media_url = Column(
        String(2048),
        nullable=False
    )

    purpose = Column(
        String(50),
        nullable=False
    )

    name = Column(
        String(2048),
        nullable=True,
        default=None,
    )

    description = Column(Text,
                         nullable=True,
                         default=None)

    brand = relationship(
        "Brand",
        back_populates="coffee_photos"
    )


# class CoffeeScenarioSupply(Base):
#     __tablename__ = "coffee_scenario_supplies"

#     id = Column(
#         BigInteger,
#         primary_key=True,
#         index=True
#     )

#     account_id = Column(
#         BigInteger,
#         ForeignKey("accounts.id", ondelete="CASCADE"),
#         nullable=False,
#         unique=True,
#         index=True
#     )

#     account = relationship(
#         "Account",
#         back_populates="coffee_scenario_supply"
#     )

#     photos = relationship(
#         "CoffeeScenarioPhoto",
#         back_populates="supply",
#         cascade="all, delete-orphan"
#     )
# class AccountMedia(Base):
#     __tablename__ = "account_media"

#     id = Column(
#         BigInteger,
#         primary_key=True,
#         index=True,
#     )

#     account_id = Column(
#         BigInteger,
#         ForeignKey("accounts.id", ondelete="CASCADE"),
#         nullable=False,
#         index=True,
#     )

#     # photo / video
#     media_type = Column(
#         String(50),
#         nullable=False,
#     )

#     # Например:
#     # avatar
#     # greeting
#     # scenario
#     # coffee
#     # thank_you
#     # generic
#     marker = Column(
#         String(100),
#         nullable=True,
#         default=None,
#         index=True,
#     ) # возможно Enum

#     # Человеческое название:
#     # "Фото с кофе"
#     # "Видео из кафе"
#     name = Column(
#         String(255),
#         nullable=True,
#         default=None,
#     )

#     # Путь или URL к файлу
#     media_url = Column(
#         String(2048),
#         nullable=False,
#     )

#     account = relationship(
#         "Account",
#         back_populates="media",
#     )


class Admin(Base):
    __tablename__ = 'admins'
    
    id = Column(BigInteger,
                primary_key=True,
                index=True)
    username = Column(String,
                      nullable=False,
                      unique=True)
    password = Column(String)
    refresh_token = Column(String,
                           nullable=True)
    # права админа. Источник истины — БД, а не claims в токене:
    # так отзыв права срабатывает сразу, а не после истечения access-токена.
    is_superadmin = Column(Boolean,
                           nullable=False,
                           default=False,
                           server_default='false')
    scopes = Column(ARRAY(String),
                    nullable=False,
                    default=list,
                    server_default='{}')



class AdminBrand(Base):
    """Какие бренды выданы админу.

    Права хранятся по бренду, а не по ящику: иначе каждый новый фейсбук-ящик
    пришлось бы руками раздавать всем, у кого уже был инстаграм того же
    бренда. Выдан бренд — выданы все его ящики, нынешние и будущие.

    Суперадмина здесь нет и быть не должно: у него прав на всё, и строки для
    него только расходились бы с этим фактом.

    Связей (relationship) намеренно нет: права читаются одним запросом сразу
    в множества id (см. load_admin_scope_ids), а не обходом объектов.
    """

    __tablename__ = 'admin_brands'

    admin_id = Column(
        BigInteger,
        ForeignKey("admins.id",
                   ondelete="CASCADE"),
        primary_key=True,
    )
    brand_id = Column(
        BigInteger,
        ForeignKey("brands.id",
                   ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    created_at = Column(TIMESTAMP(timezone=True),
                        nullable=True,
                        default=None)


class AIModel(Base):
    __tablename__ = 'ai_models'

    id = Column(Integer,
                primary_key=True,
                index=True)
    name = Column(String)

    brands = relationship('Brand',
                          back_populates="ai_model")


class Message(Base):
    __tablename__ = 'messages'
    
    id = Column(BigInteger,
                primary_key=True,
                index=True)
    #
    message_id = Column(String,
                  nullable=True,
                  default=None)
    created_at = Column(TIMESTAMP(timezone=True),
                        nullable=True,
                        default=None)
    updated_at = Column(TIMESTAMP(timezone=True),
                        nullable=True,
                        default=None)
    text = Column(Text,
                  nullable=True,
                  default=None)
    type = Column(String,
                  nullable=False,
                  default=MessageTypeEnum.TEXT,
                  server_default='text')
    sender = Column(String,
                    nullable=False)
    status = Column(String,
                    nullable=False,
                    default=MessageStatusEnum.PENDING)
    translated_text = Column(Text,
                  nullable=True,
                  default=None,
                  server_default=None)
    retry_send_count = Column(Integer,
                              default=0,
                              server_default='0')

    thread_id = Column(
        BigInteger,
        ForeignKey(
            "threads.id",
            ondelete="CASCADE",
        ),
        nullable=False
    )
    thread = relationship(
        "Thread",
        back_populates="messages",
        foreign_keys=[thread_id]
    )

    attachments = relationship(
        "Attachment",
        back_populates="message",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class Attachment(Base):
    __tablename__ = 'attachments'

    # предполагаю только фото и видео (пока)
    
    id = Column(BigInteger,
                primary_key=True,
                index=True)
    media_type = Column(String)
    media_url = Column(String)

    message_id = Column(
        BigInteger,
        ForeignKey("messages.id",
                   ondelete="CASCADE"),
        nullable=False,
    )

    message = relationship(
        "Message",
        back_populates="attachments"
    )


class CommentNotification(Base):
    __tablename__ = 'comment_notifications'
    __table_args__ = (
        UniqueConstraint(
            'account_id',
            'comment_id',
            name='uq_comment_notifications_account_comment',
        ),
    )

    id = Column(BigInteger,
                primary_key=True,
                index=True)
    username = Column(String,
                      nullable=False)
    comment_id = Column(String,
                        nullable=False)
    media_pk = Column(String,
                        nullable=False)
    timestamp = Column(TIMESTAMP(timezone=True),
                       nullable=True,
                       default=None)
    shortcode = Column(String,
                      nullable=True)
    text = Column(String,
                  nullable=False)
    comment_answer = Column(Text,
                            nullable=True,
                            default=None,
                            server_default=None)
    dm_answer = Column(Text,
                       nullable=True,
                       default=None,
                       server_default=None)

    account_id = Column(
        BigInteger,
        ForeignKey(
            "accounts.id",
            ondelete="CASCADE",
        ),
        nullable=False,
        index=True
    )
    account = relationship(
        "Account",
        back_populates="comment_notifications",
        foreign_keys=[account_id]
    )


class Thread(Base):
    __tablename__ = 'threads'

    id = Column(Integer,
                primary_key=True,
                index=True)
    thread_id = Column(Text)
    timestamp_last_seen_message = Column(TIMESTAMP(timezone=True),
                                         nullable=True,
                                         default=None)
    # last_message_id = Column(Text)
    last_message_id = Column(Integer,
                             default=0,
                             server_default='0')
    context = Column(Text)
    account_id = Column(
        BigInteger,
        ForeignKey("accounts.id",
        ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    # Площадка чата. Выводится из account.platform и в этом смысле избыточна,
    # но account_id — nullable с ON DELETE SET NULL: тред переживает свой
    # ящик, и тогда площадку восстановить уже неоткуда. Плюс фильтр по
    # площадке не требует join.
    #
    # Пишется один раз, при создании треда (try_add_new_thread), и дальше не
    # меняется: чат не переезжает с инстаграма на фейсбук.
    platform_type = Column(String,
                           nullable=False,
                           default=PlatformEnum.INSTAGRAM,
                           server_default=PlatformEnum.INSTAGRAM.value)
    # Превью последнего сообщения, как его показал список чатов площадки на
    # момент последнего разбора. Только для фейсбука; у инстаграмных тредов
    # остаётся NULL.
    #
    # Нужно, чтобы понимать, появилось ли в чате что-то новое. У инстаграма
    # для этого есть время последнего сообщения прямо в списке, у фейсбука —
    # только относительная подпись («14 минут назад») и вот эта строка.
    # Сравнивать её с текстом последнего сообщения не выходит: у вложения
    # без подписи текста нет вовсе, а список показывает локализованное
    # «Ardian отправил(-а) фото.». Поэтому храним строку как есть и
    # сравниваем выдачу списка саму с собой — тогда язык интерфейса не
    # важен.
    last_preview = Column(Text,
                          nullable=True,
                          default=None)
    # Каким адресом открывается переписка: с `/e2ee/` в пути или без него.
    #
    # Не косметика. Личные переписки мессенджер отдаёт в списке ссылкой
    # `/messages/e2ee/t/<id>`, групповые — `/messages/t/<id>`, и адреса не
    # взаимозаменяемы: на боевом ящике страница без `e2ee` рисовала список
    # чатов, а саму переписку не открывала вовсе — разбор ждал двенадцать
    # кругов и уходил ни с чем. Так в базе и оказались все 399 чатов ящика
    # пустыми. Вывести признак из чего-то ещё нельзя, поэтому запоминаем
    # его при сборе списка.
    #
    # Только для фейсбука; инстаграмный путь строит адрес сам и поле не
    # смотрит. Умолчание True — у фейсбука личных переписок подавляющее
    # большинство, а групповым разбор перепишет признак первым же проходом
    # списка.
    is_e2ee = Column(Boolean,
                     nullable=False,
                     default=True,
                     server_default='true')
    is_approved = Column(Boolean, default=False)
    is_blocked = Column(Boolean, default=False,
                        server_default='false')
    proccess_block = Column(Boolean, default=False,
                        server_default='false')
    # is_spam = Column(Boolean, default=False)
    insta_user_id = Column(
        BigInteger,
        ForeignKey("users.id",
        ondelete="SET NULL"),
        nullable=True,
        default=None,
    )
    notes = Column(Text)
    is_unread = Column(Boolean,
                       default=True)
    is_pinned = Column(Boolean,
                       default=False,
                       server_default='false')
    user_information = Column(JSONB,
                              nullable=True,
                              default=None)
    original_user_information = Column(JSONB,
                                       nullable=True,
                                       default=None)
    color_level = Column(String,
                         nullable=False,
                         default=ThreadColorEnum.GREY)
    ai_model = Column(String,
                      nullable=False,
                      default=AIModelEnum.CLAUDE_SONNET_5,
                      server_default='anthropic/claude-sonnet-5')
    ai_temperature = Column(Float,
                            default=0.5,
                            server_default='0.5')
    language = Column(String,
                      nullable=False,
                      default=LanguageEnum.ENGLISH,
                      server_default='English')

    coffee_state = Column(JSONB,
                          nullable=True,
                          default=None)
    link_state = Column(JSONB,
                          nullable=True,
                          default=None)

    # link_state = {
    #     'status': 'active',          # LinkStatusEnum
    #     'start_message_count': 134,  # текстовых сообщений на момент активации
    #     'messages_until_action': 22, # через сколько сработать, правится из админки
    #     'silence_started_at': None,  # когда порог взят и началась выдержка
    #     'silence_until': None,       # когда выдержка кончится и уйдёт сообщение
    #     'sent_links': None,          # list[str] — снимок того, что реально ушло
    #     'sent_message_id': None,
    #     'completed_at': None,
    # }
    # Абсолютный порог не хранится: LinkStateSchema.target_message_count.

    # coffee_state = {
    #     'status': '', # возможно Enum, статус задачи/сценария
    #     'logs': {
    #         'step_1': '',
    #         'step_2': '',
    #         'step_3': '',
    #         'step_4': '',
    #     },
    #     'current_step': '',
    # }
    
    account = relationship("Account", back_populates="threads")
    insta_user = relationship("InstaUser", back_populates="threads")

    messages = relationship(
        "Message",
        back_populates="thread",
        cascade="all, delete-orphan"
    )

    # thread_scenarios = relationship(
    #     "ThreadScenario",
    #     back_populates="thread",
    #     cascade="all, delete-orphan",
    #     lazy="selectin",
    # )


# class ScenarioThread(Base):
#     __tablename__ = 'scenario_threads'

#     # steps structure (снимок шагов сценария + состояние прохождения в этом чате):
#     # {
#     #     "1": {
#     #         'action': 'str',   — копируется из Scenario.steps на момент привязки
#     #         'status': 'не выполнено',  ['не выполнено', 'в процессе', 'выполнено']
#     #         'result': ''       — str | {'key': 'value'}
#     #     },
#     #     "2": {...},
#     # }

#     id = Column(BigInteger,
#                 primary_key=True,
#                 index=True)

#     thread_id = Column(
#         Integer,                         # Thread.id у вас Integer
#         ForeignKey("threads.id", ondelete="CASCADE"),
#         nullable=False,
#     )
#     scenario_id = Column(
#         Integer,                         # Scenario.id у вас Integer
#         ForeignKey("scenarios.id", ondelete="CASCADE"),
#         nullable=False,
#     )

#     states = Column(JSONB,                # снимок + состояние; не ссылаемся на шаблон
#                    nullable=False,
#                    server_default='{}')

#     is_active = Column(Boolean,          # включён/выключен в этом чате
#                        default=True,
#                        server_default='true')
#     is_completed = Column(Boolean,       # все обязательные шаги выполнены / достигнут "конец сценария"
#                           default=False,
#                           server_default='false')

#     real_time = Column(Boolean,          # снимок Scenario.real_time на момент привязки (опц.)
#                        default=False,
#                        server_default='false')

#     completed_at = Column(TIMESTAMP(timezone=True),
#                           nullable=True,
#                           default=None)
#     created_at = Column(TIMESTAMP(timezone=True),
#                         nullable=True,
#                         default=None)
#     updated_at = Column(TIMESTAMP(timezone=True),
#                         nullable=True,
#                         default=None)

#     thread = relationship("Thread",
#                           back_populates="scenario_threads")
#     scenario = relationship("Scenario",
#                             back_populates="scenario_threads",
#                             lazy="selectin")

#     __table_args__ = (
#         UniqueConstraint("thread_id", "scenario_id",
#                          name="uq_scenario_thread"),
#     )


engine = create_async_engine(
    db_url,
    pool_size=10,          # число постоянных соединений в пуле
    max_overflow=20,       # доп. соединения при пиках нагрузки
    pool_timeout=30,       # таймаут ожидания соединения
    echo=False,            # можно поставить True для логов SQL
)

# Асинхронная сессия
session = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

# Рефлексия схемы (требует отдельного подключения)
# async def init_models():
#     async with engine.begin() as conn:
#         await conn.run_sync(lambda sync_conn: Base.prepare(autoload_with=sync_conn))
#     print("✅ Database schema reflected successfully.")


async def init_models():
    async with engine.begin() as conn:
        # Создаем таблицы
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    print("✅ Database schema created successfully.")


# Пример получения сессии
async def get_session():
    async with session() as _session:
        yield _session