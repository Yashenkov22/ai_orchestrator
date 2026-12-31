from datetime import datetime, timezone

from typing import Optional, Literal

# from enum import Enum

from pydantic import BaseModel, Field, ConfigDict, model_validator

from fastapi import HTTPException

from pydantic.alias_generators import to_camel

from utils.enums import (CoffeeStatusEnum, MessageStatusEnum, MessageTypeEnum, ThreadColorEnum,
                         AIModelEnum, LanguageEnum, ScenarioEvaluationType, CoffeeStepLogSchema,
                         LinkStatusEnum, ScenarioKindEnum,
                         ScenarioPhotoPurposeEnum, PlatformEnum,
                         ScenarioSwitchStatusEnum)

from config import LINK_MESSAGES_UNTIL_ACTION_LIMIT, SOCIAL_LINKS_LIMIT



# class MessageTypeEnum(str, Enum):
#     TEXT = "text"
#     VIDEO = "video"
#     PHOTO = "photo"
#     AUDIO = "audio"
#     AUDIOMESSAGE = "audiomessage"
#     VIDEOMESSAGE = "videomessage"


# class MessageStatusEnum(str, Enum):
#     SENT = "sent"
#     DELIVERED = "delivered"
#     READ = "read"


class PhotoSchema(BaseModel):
    url: str


class BaseUserSchema(BaseModel):
    name: str
    age: int | None = Field(default=None)
    city: str | None = Field(default=None)
    country: str | None = Field(default=None)
    about: str | None = Field(default=None)
    photos: list[PhotoSchema] | None = Field(default=None)
    main_photo: PhotoSchema | None = Field(default=None)

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class UpdateUserSchema(BaseModel):
    name: Optional[str] = None
    age: Optional[int] = None
    city: Optional[str] = None
    country: Optional[str] = None
    about: Optional[str] = None
    # photos: list[PhotoSchema] | None = Field(default=None)
    # main_photo: PhotoSchema | None = Field(default=None)

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
    )


class NotificationsSchema(BaseModel):
    message_notifications: bool = Field(alias='newMessages')

    model_config = ConfigDict(
        populate_by_name=True,
        serialize_by_alias=True
    )


class DetailUserSchema(BaseUserSchema):
    id: int
    # test
    is_online: bool| None = Field(default=None)
    is_premium: bool| None = Field(default=None)
    is_vip: bool| None = Field(default=None)
    #
    is_new: bool | None = Field(default=None)
    telegram_username: str | None = Field(default=None)
    notifications: NotificationsSchema | None = Field(default=None)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BaseChatSchema(BaseModel):
    id: int
    # participants: list[DetailUserSchema] = Field(validation_alias='users')
    # participants: list[int]
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


class BaseParticipantSchema(BaseModel):
    id: int
    name: str
    photo: str | None = Field(default=None)
    is_online: bool = Field(default=True)

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


class DetailViewChatSchema(BaseChatSchema):
    participants: list[int]


class ListVeiwChatSchema(BaseChatSchema):
    participant: Optional[BaseParticipantSchema] | None = Field(default=None)


class BaseMessageSchema(BaseModel):
    text: str
    type: MessageTypeEnum = Field(default=MessageTypeEnum.TEXT)
    reply_to_id: int | None = Field(default=None)

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


class AddMessageSchema(BaseMessageSchema):
    pass


class FirstScenarioStepSchema(BaseModel):
    last_send_time: datetime | None = Field(default=None)
    photo_list: list | None = Field(default=None)


class CoffeeLogStepSchema(BaseModel):
    status: str = Field(default=CoffeeStepLogSchema.WAITING)
    result: str | None = Field(default=None)
    # photo_data: FirstScenarioStepSchema | None = Field(default=None)


class PreparingDataSchema(BaseModel):
    photo_list: list[int] = Field(default_factory=list)
    last_send_time: datetime | None = None


class CoffeeStateSchema(BaseModel):
    status: CoffeeStatusEnum
    current_step: int
    is_scenario_step: bool
    preparing_data: PreparingDataSchema = Field(default_factory=PreparingDataSchema)
    logs: dict[str, CoffeeLogStepSchema] # key - step_1/2/3/4 or preparing_data


class LinkStateSchema(BaseModel):
    """Состояние link-сценария (Thread.link_state).

    Сценарий трёхфазный: порог сообщений -> выдержка 4-8 часов -> одно
    сообщение со ссылками. Фазу хранит status: active -> waiting -> completed.
    Отправка в сценарии ровно одна, и лежит она в конце: взятый порог сам по
    себе ничего не шлёт, он только запускает выдержку.

    Чем сработала отправка, в состоянии не хранится: путь к ней один —
    выдержка кончилась. Ни триггеров, ни проверки подходящего момента, ни
    счётчика откладываний у сценария больше нет.

    Абсолютный порог не хранится — он производный, см. target_message_count.
    start_message_count при правке messages_until_action не пересчитывается:
    поле остаётся снимком момента активации.

    Миграции под новые поля не нужно: link_state — это JSONB, а у состояний,
    записанных до появления выдержки, поля просто отсутствуют и подставляются
    дефолтом. Такое состояние лежит в терминальном статусе, то есть до фазы
    выдержки уже не дойдёт.
    """
    status: LinkStatusEnum = Field(default=LinkStatusEnum.ACTIVE)
    start_message_count: int = Field(ge=0)
    messages_until_action: int = Field(ge=1, le=LINK_MESSAGES_UNTIL_ACTION_LIMIT)
    sent_links: list[str] | None = Field(default=None)
    sent_message_id: int | None = Field(default=None)
    completed_at: datetime | None = Field(default=None)
    # ---- фаза выдержки ----
    # Когда порог был взят и началась выдержка. Нужно оператору и для разбора
    # задним числом: по нему видно, сколько выдержка уже длится.
    silence_started_at: datetime | None = Field(default=None)
    # Момент окончания выдержки, абсолютный. Бросается случайно из
    # LINK_SILENCE_MIN/MAX_MINUTES ровно один раз, когда порог взят. Именно дата,
    # а не длительность: будильник ходит раз в 10 минут, и хранись здесь часы,
    # кубик бросался бы на каждом проходе и окно не кончилось бы никогда.
    silence_until: datetime | None = Field(default=None)
    # Домашние фото, отправленные в обычном общении до срабатывания сценария.
    # Та же структура, что у кофе (preparing_data): список уже отправленных
    # фото и время последнего, чтобы соблюсти холд. У старых состояний поля
    # нет — подставляется пустое.
    home_photo_data: PreparingDataSchema = Field(default_factory=PreparingDataSchema)

    @property
    def target_message_count(self) -> int:
        """Сколько текстовых сообщений должно быть в чате для срабатывания."""
        return self.start_message_count + self.messages_until_action

    def silence_is_over(self, now: datetime | None = None) -> bool:
        """Истекла ли выдержка. Отвечает только за статус waiting.

        Пустой silence_until считается истекшим: состояние в waiting без даты
        окончания — это битые данные, и честнее отправить сообщение, чем
        оставить чат молчать навсегда.
        """
        if self.status != LinkStatusEnum.WAITING:
            return False

        if not self.silence_until:
            return True

        now = now or datetime.now(tz=timezone.utc)

        silence_until = self.silence_until

        # Состояние ездит через JSON: туда дата уходит с таймзоной, но
        # наивная дата из старой записи или из ручной правки сравнение бы
        # уронила.
        if silence_until.tzinfo is None:
            silence_until = silence_until.replace(tzinfo=timezone.utc)

        return now >= silence_until


class ActivateScenarioSchema(BaseModel):
    """Тело POST /scenario/activate."""
    thread_id: int
    kind: ScenarioKindEnum
    # обязательно для kind=link: число, подтверждённое оператором в окне настроек.
    # Неявного дефолта на записи нет — иначе оператор увидит одно, а в state ляжет другое.
    messages_until_action: int | None = Field(default=None,
                                              ge=1,
                                              le=LINK_MESSAGES_UNTIL_ACTION_LIMIT)

    @model_validator(mode='after')
    def check_link_payload(self):
        if self.kind == ScenarioKindEnum.LINK and self.messages_until_action is None:
            raise HTTPException(status_code=400,
                                detail='messages_until_action is required for link scenario')
        return self


class EditAccountScenariosSchema(BaseModel):
    """Тело POST /threads/scenario/edit_by_account."""
    account_id: int
    status: ScenarioSwitchStatusEnum


class EditScenarioSchema(BaseModel):
    """Тело POST /scenario/edit."""
    thread_id: int
    kind: ScenarioKindEnum
    marker: Literal['activate', 'pause', 'delete', 'complete', 'edit']
    messages_until_action: int | None = Field(default=None,
                                              ge=1,
                                              le=LINK_MESSAGES_UNTIL_ACTION_LIMIT)

    @model_validator(mode='after')
    def check_edit_payload(self):
        if self.marker == 'edit':
            if self.kind != ScenarioKindEnum.LINK:
                raise HTTPException(status_code=400,
                                    detail='marker "edit" is supported for link scenario only')
            if self.messages_until_action is None:
                raise HTTPException(status_code=400,
                                    detail='messages_until_action is required for marker "edit"')
        return self


class DetailSocialMediaLinksSchema(BaseModel):
    """Ответ ручек чтения и правки Account.social_media_links.

    Одна схема на GET и PATCH: фронт разбирает оба ответа одним кодом.
    """
    account_id: int
    social_media_links: list[str] = Field(default_factory=list)


class SocialMediaLinksBody(BaseModel):
    """Общая часть тел правки ссылок: сам список и его проверка.

    Список ссылок без названий соцсетей: порядок элементов — это порядок строк
    в сообщении, и ARRAY его сохраняет (JSONB бы отсортировал ключи).
    Валидатор заодно нормализует список: обрезает пробелы, выкидывает пустые
    строки и повторы — одна и та же ссылка дважды в директе выглядит ошибкой.
    """
    social_media_links: list[str] = Field(default_factory=list,
                                          max_length=SOCIAL_LINKS_LIMIT)

    @model_validator(mode='after')
    def check_urls(self):
        links = []

        for link in self.social_media_links:
            link = link.strip()

            if not link:
                continue

            # URL проверяем хотя бы по схеме: значение уезжает живому человеку в директ.
            if not link.startswith(('http://', 'https://')):
                raise HTTPException(status_code=400,
                                    detail=f'Wrong url "{link}": expected http(s) link')

            if link not in links:
                links.append(link)

        self.social_media_links = links

        return self


class EditSocialMediaLinksSchema(SocialMediaLinksBody):
    """Тело старой ручки правки ссылок, по ящику.

    Остаётся на переходный период: фронт шлёт account_id, бэкенд сам находит
    бренд. Уйдёт вместе с переездом редактора на карточку бренда.
    """
    account_id: int


class EditBrandSocialMediaLinksSchema(SocialMediaLinksBody):
    """Тело PATCH /brand/set_social_media_links."""
    brand_id: int


class DetailBrandSocialMediaLinksSchema(BaseModel):
    """Ответ ручек чтения и правки ссылок бренда.

    Одна схема на GET и PATCH: фронт разбирает оба ответа одним кодом.
    """
    brand_id: int
    social_media_links: list[str] = Field(default_factory=list)


class CreateBrandSchema(BaseModel):
    """Тело POST /brand/create."""
    name: str = Field(min_length=1, max_length=255)


class PatchBrandActiveStatusSchema(BaseModel):
    """Тело PATCH /brand/update_active_status — рубильник на весь бренд.

    Собственные is_active ящиков не трогаются: выключенные точечно должны
    остаться выключенными и после обратного включения бренда.
    """
    brand_id: int
    is_active: bool


class SetBrandAdminsSchema(BaseModel):
    """Тело PATCH /brand/set_admins — кому выдан бренд.

    Передаётся полный список, а не дельта: так проще и не накапливается
    рассогласование между тем, что показывает фронт, и тем, что в БД.
    Пустой список = отозвать у всех.
    """
    brand_id: int
    admin_ids: list[int] = Field(default_factory=list)


class PatchBrandInformationSchema(BaseModel):
    brand_id: int
    information: str


class PatchBrandUtcZoneSchema(BaseModel):
    brand_id: int
    utc: str


class CreateBrandCoffeePhotoSchema(BaseModel):
    """Тело POST /brand/create_coffee_scenario_photo."""
    brand_id: int
    media_url: str
    # 'links' — фото для link-сценария: таблица фото общая для сценариев
    purpose: Literal['before', 'after', 'links']
    name: str | None = Field(default=None)
    description: str | None = Field(default=None)


class CreateBrandCoffeeHomePhotoSchema(BaseModel):
    """Тело POST /brand/create_coffee_home_photo."""
    brand_id: int
    media_url: str
    purpose: Literal['home_photo']
    name: str | None = Field(default=None)
    description: str | None = Field(default=None)


class BrandAccountSchema(BaseModel):
    """Ящик внутри карточки бренда в списке."""
    id: int
    platform: str
    username: str
    view_name: str | None = Field(default=None)
    is_active: bool
    # is_active ящика И is_active бренда: состояние «работает или молчит».
    effective_active: bool
    has_error: bool
    thread_count: int
    has_unread: bool


class BrandListItemSchema(BaseModel):
    """Элемент GET /brand/list.

    Ящики вложены, чтобы дерево «бренд → ящики» рисовалось одним запросом.
    """
    id: int
    name: str
    is_active: bool
    account_count: int
    thread_count: int
    has_unread: bool
    accounts: list[BrandAccountSchema] = Field(default_factory=list)


class DetailBrandSchema(BaseModel):
    """Ответ GET /brand/{brand_id} — всё, что правится на карточке бренда."""
    id: int
    name: str
    is_active: bool
    information: str | None = Field(default=None)
    # Словарь из одного ключа, как в GET /account/{account_id}: редактор
    # часового пояса разбирает оба ответа одним кодом.
    utc: dict | None = Field(default=None)
    social_media_links: list[str] = Field(default_factory=list)
    ai_model_id: int | None = Field(default=None)
    created_at: datetime | None = Field(default=None)
    account_count: int
    # Кому бренд выдан — чтобы диалог выдачи доступов открывался заполненным.
    # Суперадминов здесь нет: у них права на всё и без записи.
    admin_ids: list[int] = Field(default_factory=list)


class DetailMessageSchema(BaseMessageSchema):
    id: int
    chat_id: int
    sender_id: int
    created_at: datetime
    updated_at: datetime
    reactions: str | None = Field(default=None)
    is_read: bool = Field(default=False)
    status: MessageStatusEnum = Field(default=MessageStatusEnum.APPROVED)




class CreateAccountSchema(BaseModel):
    """Тело POST /account/create.

    brand_id обязателен: ящик без бренда завести нельзя, персона и
    фотобиблиотека лежат на бренде. platform выбирает драйвер.
    """
    username: str
    password: str
    brand_id: int
    platform: PlatformEnum = Field(default=PlatformEnum.INSTAGRAM)



class CreateMessageSchema(BaseModel):
    message_type: Literal['text', 'photo', 'video', 'audio']
    account_id: int
    text: str
    thread_id: str
    attachment: Optional[dict]


class AccountThread(BaseModel):
    id: str
    thread_id: str
    guest_id: int
    guest_username: str
    last_activity: str
    pending_msgs: int


class AccountSchema(BaseModel):
    id: str
    username: str
    insta_id: str
    is_active: str
    created_at: datetime
    updated_at: datetime
    threads: list[AccountThread]


class NewAccountSchema(BaseModel):
    id: int
    username: str
    view_name: str | None
    fullname: str | None = Field(default=None)
    utc: dict | None = Field(default=None)
    # insta_id: str
    created_at: datetime
    updated_at: datetime
    photo_url: str | None = Field(default=None)
    is_active: bool
    is_hidden: bool
    parse_whole_thread_list: bool
    thread_count: int
    has_unread: bool
    has_error: bool
    information: str | None = Field(default=None)
    folder_id: str | None
    profile_id: str | None
    brand_id: int
    brand_name: str
    platform: str
    brand_is_active: bool
    # is_active ящика И is_active бренда. Считается на бэкенде, чтобы фронт
    # не расходился с поллингом: тумблер рисуется по is_active, а состояние
    # «работает или молчит» — по этому полю.
    effective_active: bool


class PatchAccountSchema(BaseModel):
    account_id: int
    is_active: bool


class PatchInformationAccountSchema(BaseModel):
    account_id: int
    information: str


class PatchPhotoAccountSchema(BaseModel):
    account_id: int
    media_url: str

class CreateCoffeeScenarioPhotoSchema(PatchPhotoAccountSchema):
    media_url: str
    # 'links' — фото для link-сценария: таблица фото общая для сценариев
    purpose: Literal['before', 'after', 'links']
    name: str | None = Field(default=None)
    description: str | None = Field(default=None)

class CreateCoffeeHomePhotoSchema(PatchPhotoAccountSchema):
    # media_url: str
    purpose: Literal['home_photo']
    name: str | None = Field(default=None)
    description: str | None = Field(default=None)


class PatchViewNameAccountSchema(BaseModel):
    account_id: int
    view_name: str


class PatchUtcZoneAccountSchema(BaseModel):
    account_id: int
    utc: str


class PatchHiddenMarkAccountSchema(BaseModel):
    account_id: int


class ThreadSchema(BaseModel):
    id: int
    account_id: int | None
    account_name: str
    # Площадка чата: 'instagram' | 'facebook'. Берётся с самого треда, а не
    # с ящика — тред может ящик пережить (account_id nullable).
    platform_type: str
    user_name: str
    has_unread: bool
    last_activity: str
    color_level: str
    is_pinned: bool
    is_approved: bool
    is_blocked: bool
    proccess_block: bool


class EditThreadColorLevelSchema(BaseModel):
    thread_id: int
    color_level: ThreadColorEnum


class EditThreadUnreadMarkSchema(BaseModel):
    thread_id: int


class EditThreadPinMarkSchema(BaseModel):
    thread_id: int


class EditThreadAIModelSchema(BaseModel):
    thread_id: int
    ai_model: AIModelEnum


class EditThreadAITemperatureSchema(BaseModel):
    thread_id: int
    ai_temperature: float


class EditThreadFullParseSchema(BaseModel):
    thread_id: int
    marker: Literal['activate', 'pause', 'delete', 'complete']


class EditThreadLanguageSchema(BaseModel):
    thread_id: int
    language: LanguageEnum


class EditThreadNotesSchema(BaseModel):
    thread_id: int
    notes: str | None


class AttachmentSchema(BaseModel):
    media_type: str
    media_url: str


class MessageSchema(BaseModel):
    id: int
    role: str
    content: str
    translated_content: str | None = Field(default=None)
    ts: str
    modStatus: str
    attachments: list[AttachmentSchema] | None




class AccountInformationSchema(BaseModel):
    photo_url: str | None
    information: str | None
    username: str | None = Field(default=None)
    full_name: str | None = Field(default=None)
    account_id: int


class UserInformationSchema(BaseModel):
    photo_url: str | None
    information: dict | str | None
    insta_link: str | None
    username: str | None = Field(default=None)
    full_name: str | None = Field(default=None)


#
class DetailThreadSchema(BaseModel):
    thread_name: str
    is_approved: bool
    message_count: int
    ai_model: str
    ai_temperature: float
    language: str
    # full_parse: bool
    account_information: AccountInformationSchema | None
    user_information: UserInformationSchema | None
    context: str | None
    notes: str | None
    messages: list[MessageSchema]
    oldest_message_id: int | None
    coffee_state: CoffeeStateSchema | None
    # Намеренно dict, а не LinkStateSchema: ручки отдают состояние вместе с
    # вычисляемыми полями (target_message_count — @property, а
    # current_message_count и messages_left добавляет link_state_for_api),
    # и типизированная модель вырезала бы их из ответа.
    link_state: dict | None = Field(default=None)


class UpdateProfileDataSchema(BaseModel):
    account_id: int
    folder_id: str
    profile_id: str


class ProfileHolderSchema(BaseModel):
    """Ящик, который уже сидит на профиле."""
    id: int
    username: str
    view_name: str | None = Field(default=None)
    platform: str


class BrandProfileSchema(BaseModel):
    """Профиль, уже привязанный к соседнему ящику того же бренда."""
    folder_id: str
    profile_id: str
    accounts: list[ProfileHolderSchema]
    # Профиль, на котором выбранный ящик уже сидит. Подсаживать некуда, но
    # показать его надо: оператор должен видеть, с кем ящик делит браузер.
    is_current: bool = Field(default=False)
    # Можно ли подсадить сюда выбранный ящик. false — когда на профиле уже
    # сидит ящик той же площадки (в одном браузерном профиле два инстаграма
    # не уживутся, вторая сессия выбьет первую) или когда это и есть текущий
    # профиль ящика.
    can_share: bool
    reason: str | None = Field(default=None)


class BrandProfilesSchema(BaseModel):
    account_id: int
    brand_id: int
    platform: str
    # Текущий профиль самого ящика, если привязан.
    current: dict | None = Field(default=None)
    profiles: list[BrandProfileSchema]
# class DetailThreadSchema(BaseModel):
#     thread_name: str
#     message_count: int
#     account_photo_url: str | None
#     user_photo_url: str | None
#     user_information: dict | None
#     user_insta_link: str | None
#     account_information: str | None
#     context: str | None
#     messages: list[MessageSchema]


class AttachmentListSchema(BaseModel):
    ts: str
    sender: str
    attachment: AttachmentSchema


#     # {
#     #     1 | priority: {
#     #         'action' : 'str', описание | действие
#     #         'status': '?', ['не выполнено', 'в процессе', 'выполнено']
#     #         'result': 'str' | {'key': 'value'}
#     #     },
#     #     2 | priority: {
#     #         'action' : 'str', описание | действие
#     #         'status': '?', ['не выполнено', 'в процессе', 'выполнено']
#     #         'result': 'str' | {'key': 'value'}
#     #     },
#     # }

# class ScenarioStepDetailSchema(BaseModel):
#     action: str
#     status: str
#     result: str | dict

# class ScenarioStepSchema(BaseModel):
#     id: int



class CreateScenarioSchema(BaseModel):
    name: str
    description: str | None = Field(default=None)


class CreateScenarioStepSchema(BaseModel):
    scenario_id: int
    order: int
    name: str
    instruction: str


class CreateScenarioEvaluationSchema(BaseModel):
    scenario_id: int
    question: str
    type: ScenarioEvaluationType
    choices: dict | list | None = Field(default=None)



class EvaluationCondition(BaseModel):
    evaluation_id: int
    value: str
    operator: str
    min_probability: float


class AddNewTransitionSchema(BaseModel):
    step_from_id: int
    step_to_id: int | None
    evaluation_conditions: list[EvaluationCondition]


class CoffeeScenarioPhotoSchema(BaseModel):
    account_id: int
    purpose: str
    photo: dict


class DetailCofeeScenarioPhotoSchema(BaseModel):
    """Фото сценария в ответе списка.

    purpose — перечисление, а не Literal из трёх значений: это модель ответа,
    и фото с purpose='links' не прошло бы сериализацию (500 вместо данных),
    даже когда сама ручка такой marker принимает.
    """
    id: int
    media_url: str
    purpose: ScenarioPhotoPurposeEnum
    name: str | None = Field(default=None)
    description: str | None = Field(default=None)



class ListThreadElementSchema(ThreadSchema):
    coffee_state: CoffeeStateSchema | None
    # dict по той же причине, что и в DetailThreadSchema. В списке
    # current_message_count/messages_left не считаются (лишний запрос на
    # каждый тред) — приходит только состояние и target_message_count.
    link_state: dict | None = Field(default=None)


class GeneratedAnswerSchema(BaseModel):
    text: str | None = Field(default=None)
    attachment: dict | None = Field(default=None)
    home_photo_id : int | None = Field(default=None)