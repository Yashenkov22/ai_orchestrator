import json

from copy import deepcopy
from datetime import datetime, timezone

from fastapi import (APIRouter,
                     HTTPException,
                     status)

from sqlalchemy import select, update, and_, func, null, or_
from sqlalchemy.orm import joinedload

from background.base import acquire_task_lock
from db.queries import (count_text_messages_by_thread_id, execute_and_catch_db_error,
                        get_N_last_messages, get_account_scenario_data_by_id)

from db.base import (Message,
                     Thread,
                     Account,
                     Attachment)

from utils.ai import generate_new_message_to_thread
from utils.schemas import (AttachmentListSchema,
                           DetailThreadSchema,
                           EditThreadAIModelSchema,
                           EditThreadAITemperatureSchema,
                           EditThreadColorLevelSchema,
                           EditThreadFullParseSchema, EditThreadLanguageSchema,
                           EditThreadNotesSchema,
                           EditThreadPinMarkSchema,
                           EditThreadUnreadMarkSchema, ListThreadElementSchema,
                           ThreadSchema,
                           ActivateScenarioSchema,
                           EditAccountScenariosSchema,
                           EditScenarioSchema,
                           LinkStateSchema)
from utils.dependencies import (admin_dependency,
                                session_dependency,
                                arq_dependency)
from utils.enums import (CoffeeStatusEnum, LinkStatusEnum, ScenarioKindEnum,
                         ScenarioPhotoPurposeEnum, ScenarioSwitchStatusEnum,
                         LINK_TERMINAL_STATUSES)
from utils.base import (generate_valid_insta_url,
                        generate_valid_media_url, get_raw_messages_log_and_new_last_message_id)
from utils.scenarios import base_coffee_state, normalize_social_links

from config import (ADMIN_URL,
                    LINK_DEFAULT_MESSAGES_UNTIL_ACTION)
from utils.tasks import get_active_scenario, get_coffee_state, get_link_state
from websocket.redis_listener import publish_event, publish_scenario_state_event



thread_router = APIRouter(tags=['Treads'],
                          prefix='/threads')

def link_state_for_api(thread: Thread,
                       current_message_count: int | None = None) -> dict | None:
    """link_state для фронта: состояние плюс вычисляемые поля.

    target_message_count не хранится в state — это start_message_count +
    messages_until_action. Складывает его бэкенд, чтобы арифметика не
    разъехалась между воркером, ручкой и фронтом.
    """
    link_state = get_link_state(thread)

    if not link_state:
        return None

    data = link_state.model_dump(mode="json")
    data['target_message_count'] = link_state.target_message_count

    if current_message_count is not None:
        data['current_message_count'] = current_message_count
        # У завершённого или отменённого сценария остатка нет: иначе фронт
        # нарисует «осталось 5 сообщений» на том, что уже отработало. В фазе
        # выдержки — тоже нет: порог там уже взят, и ноль в этом поле фронт
        # показал бы как «вот-вот сработает», тогда как сценарий ждёт не
        # сообщений, а времени (silence_until).
        data['messages_left'] = (
            None
            if link_state.status in LINK_TERMINAL_STATUSES
               or link_state.status == LinkStatusEnum.WAITING
            else max(link_state.target_message_count - current_message_count, 0)
        )

    return data



# @thread_router.get("/threads")
@thread_router.get("/list",
                   response_model=list[ListThreadElementSchema])
async def get_threads(admin: admin_dependency,
                      session: session_dependency,
                      brand_id: int | None = None):
    """Список чатов.

    `brand_id` — необязательный фильтр: чаты всех ящиков бренда, то есть и
    инстаграма, и фейсбука разом. Без него — все доступные чаты, как было.
    Отдельной ручки под бренд нет намеренно: отличается только отбор, а
    сортировка, права и формат элемента те же.

    Про `is_hidden`. Общий список скрытые ящики не показывает — это способ
    разгрузить главный экран. Но когда бренд выбран явно, скрытие уже
    сказано другими словами, и прятать половину его чатов значит показывать
    пустоту вместо переписок. Поэтому с `brand_id` фильтр по `is_hidden` не
    применяется — ровно как в списке по конкретному ящику
    (`/threads/{account_id}/threads`), который тоже отдаёт всё.
    """
    query = (
        select(Thread)
        .join(Thread.account)
        .options(
            joinedload(Thread.account),
            joinedload(Thread.insta_user)
        )\
        .order_by(
            Thread.is_pinned.desc(),
            Thread.is_unread.desc(),
            Thread.timestamp_last_seen_message.desc(),
        )
    )

    if brand_id is None:
        query = query.where(Account.is_hidden == False)
    else:
        if not admin.can_see_brand(brand_id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail='Dont have permissions')

        query = query.where(Account.brand_id == brand_id)

    if admin.account_ids is not None:
        query = query.where(
            Thread.account_id.in_(admin.account_ids),
        )
         
    result = await session.execute(query)

    threads = result.scalars().all()
    thread_list = []

    for t in threads:
        thread_list.append({
            "id": t.id,
            'account_id': t.account_id,
            "account_name": t.account.view_name or t.account.username,
            'platform_type': t.platform_type,
            "user_name": t.insta_user.username,
            'has_unread': t.is_unread,
            'color_level': t.color_level,
            'is_pinned': t.is_pinned,
            'is_approved': t.is_approved,
            'is_blocked': t.is_blocked,
            'proccess_block': t.proccess_block,
            "last_activity": (
                t.timestamp_last_seen_message.strftime("%Y-%d-%m %H:%M")
                if t.timestamp_last_seen_message else ""
            ),
            'coffee_state': get_coffee_state(t),
            'link_state': link_state_for_api(t),
        })
    return thread_list


# @thread_router.get("/accounts/{account_id}/threads",
#                  response_model=list[ThreadSchema])
@thread_router.get("/{account_id}/threads",
                 response_model=list[ListThreadElementSchema])
async def get_threads_by_account_id(account_id: int,
                                    admin: admin_dependency,
                                    session: session_dependency):
    admin_id, is_main_admin = admin

    if not admin.can_see_account(account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    result = await session.execute(
        select(Thread)
        .options(
            joinedload(Thread.account),
            joinedload(Thread.insta_user)
        )
        .where(
            Thread.account_id == account_id
        )\
        .order_by(
            Thread.is_pinned.desc(),
            Thread.is_unread.desc(),
            Thread.timestamp_last_seen_message.desc(),
            )
    )
    threads = result.scalars().all()
    thread_list = []

    for t in threads:
        thread_list.append(ListThreadElementSchema(**{
            "id": t.id,
            'account_id': t.account_id,
            "account_name": t.account.view_name or t.account.username,
            'platform_type': t.platform_type,
            "user_name": t.insta_user.username,
            'has_unread': t.is_unread,
            'color_level': t.color_level,
            'is_pinned': t.is_pinned,
            'is_approved': t.is_approved,
            'is_blocked': t.is_blocked,
            'proccess_block': t.proccess_block,
            "last_activity": (
                t.timestamp_last_seen_message.strftime("%Y-%d-%m %H:%M")
                if t.timestamp_last_seen_message else ""
            ),
            'coffee_state': get_coffee_state(t),
            'link_state': link_state_for_api(t),
        }))
    return thread_list


# @thread_router.get("/threads/{thread_id}",
#                  response_model=DetailThreadSchema)
@thread_router.get("/{thread_id}",
                 response_model=DetailThreadSchema)
async def get_threads(admin: admin_dependency,
                      session: session_dependency,
                      thread_id: int):
    admin_id, is_main_admin = admin

    message_query = (
        select(Message)
        .options(joinedload(Message.attachments))\
        .where(
            Message.thread_id == thread_id,
        )
        .order_by(Message.created_at.desc())\
        .limit(50)
    )
    
    message_query_result = await execute_and_catch_db_error(session.execute(message_query),
                                                            session)
    
    message_count = (
        select(func.count(Message.id))
        .where(Message.thread_id == Thread.id)
        .correlate(Thread)
        .scalar_subquery()
    )

    thread_query = (
        select(
            Thread,
            message_count.label("message_count"),
        )
        .options(
            joinedload(Thread.account),
            joinedload(Thread.insta_user),
        )
        .where(Thread.id == thread_id)
    )

    thread_context_query_result = await execute_and_catch_db_error(session.execute(thread_query),
                                                                   session)

    messages = message_query_result.unique().scalars().all()

    # thread = thread_context_query_result.scalar_one_or_none()
    thread_data = thread_context_query_result.one_or_none()

    if not thread_data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')

    thread, message_count = thread_data
    
    if not admin.can_see_account(thread.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    message_list = []

    try:
        user_information = json.loads(thread.user_information)
    except Exception as ex:
        print('JSON SERIALIZE ERROR', ex)

        if isinstance(thread.user_information, dict):
            user_information = thread.user_information
        else:
            user_information = thread.original_user_information or None

    thread_info = {
        'thread_name': f'{thread.account.username} - {thread.insta_user.username}',
        'message_count': len(messages),
        'is_approved': thread.is_approved,
        'is_blocked': thread.is_blocked,
        'proccess_block': thread.proccess_block,
        'ai_model': thread.ai_model,
        'ai_temperature': thread.ai_temperature,
        'message_count': message_count,
        'language': thread.language,
        'account_information': {
            'photo_url': generate_valid_media_url(thread.account.photo_url),
            'information': thread.account.brand.information,
            'username': thread.account.view_name or thread.account.username,
            'full_name': thread.account.full_name,
            'account_id': thread.account_id,
        },
        'user_information': {
            'photo_url': generate_valid_media_url(thread.insta_user.photo_url),
            'information': user_information,
            'insta_link': generate_valid_insta_url(thread.insta_user.username),
            'username': thread.insta_user.username,
            'full_name': thread.insta_user.full_name,
        },
        'coffee_state': get_coffee_state(thread),
        # Для окна правки link-сценария нужны и цель, и остаток: без них
        # оператор правит messages_until_action вслепую (start_message_count
        # при правке не пересчитывается, см. docs/link_scenario.md §2).
        'link_state': link_state_for_api(
            thread,
            await count_text_messages_by_thread_id(thread.id, session)
            if thread.link_state else None),
    }
    
    thread_info['context'] = thread.context or ''
    thread_info['notes'] = thread.notes or ''

    # Чат без сообщений — не экзотика: фейсбучный список чатов заводит тред
    # раньше, чем разобраны сообщения, и до первого разбора их ноль. Раньше
    # такого не возникало (инстаграмный путь создаёт тред, только увидев
    # сообщения), поэтому переменная присваивалась внутри ветки и на пустом
    # чате ручка падала с UnboundLocalError.
    oldest_message_id = None

    if messages:

        for message in messages:
            attachments = message.attachments
            attachment_list = []
            content = message.text or ""
            translated_content = message.translated_text or ""

            for _attachment in attachments:
                
                if _attachment:
                    _attachment = {
                        'media_type': _attachment.media_type,
                        'media_url': generate_valid_media_url(_attachment.media_url),
                    }
                    attachment_list.append(_attachment)
                
            message_dict = {
                "id": str(message.id),
                "role": message.sender,
                "content": content,
                "translated_content": translated_content,
                "ts": (
                    message.created_at.strftime("%Y-%d-%m %H:%M")
                    if message.created_at else ""
                ),
                "modStatus": message.status,  # pending / approved / moderated
                'attachments': attachment_list
            }
            message_list.append(message_dict)

        # Выборка отсортирована created_at.desc() с limit 50, так что самое
        # старое сообщение страницы — последнее. Раньше брали `message.id`,
        # утёкшую из цикла переменную: значение то же, но держится оно на
        # том, что цикл непустой и ничего после себя не переопределяет.
        oldest_message_id = messages[-1].id

    thread_info['messages'] = reversed(message_list)
    thread_info['oldest_message_id'] = oldest_message_id

    return thread_info


@thread_router.get("/{thread_id}/attachments",
                   response_model=list[AttachmentListSchema])
async def get_thread_attachments(admin: admin_dependency,
                                 session: session_dependency,
                                 thread_id: int):
    admin_id, is_main_admin = admin

    query = (
        select(
            Attachment,
            Message.created_at,
            Message.sender,
        )
        .join(Message, Attachment.message_id == Message.id)
        .where(Message.thread_id == thread_id)
        .order_by(Message.created_at.asc())
    )

    result = await session.execute(query)

    attachments = result.all()

    if not attachments:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Attachments not found')

    attachment_list = []
        
    for attachment_data in attachments:
        attachment, message_creted_at, message_sender = attachment_data
        data = {
            "ts": (
                message_creted_at.strftime("%Y-%d-%m %H:%M")
                if message_creted_at else ""
            ),
            'sender': message_sender,
        }
        _attachment = {
            'media_type': attachment.media_type,
            'media_url': generate_valid_media_url(attachment.media_url),
        }
        data['attachment'] = _attachment
        attachment_list.append(data)

    return attachment_list


@thread_router.get("/{thread_id}/pagination")
async def get_pagination_messages_by_thread(admin: admin_dependency,
                                            session: session_dependency,
                                            thread_id: int,
                                            oldest_message_id: int):
    admin_id, is_main_admin = admin

    message_query = (
        select(Message)
        .options(joinedload(Message.attachments))\
        .where(
            Message.thread_id == thread_id,
            Message.id < oldest_message_id,
        )
        .order_by(Message.created_at.desc())\
        .limit(50)
    )

    message_query_result = await execute_and_catch_db_error(session.execute(message_query),
                                                            session)

    messages = message_query_result.unique().scalars().all()

    message_list = []

    if messages:
        for message in messages:
            attachments = message.attachments
            attachment_list = []
            content = message.text or ""
            translated_content = message.translated_text or ""

            for _attachment in attachments:
                
                if _attachment:
                    _attachment = {
                        'media_type': _attachment.media_type,
                        'media_url': generate_valid_media_url(_attachment.media_url),
                    }
                    attachment_list.append(_attachment)
                
            message_dict = {
                "id": str(message.id),
                "role": message.sender,
                "content": content,
                "translated_content": translated_content,
                "ts": (
                    message.created_at.strftime("%Y-%d-%m %H:%M")
                    if message.created_at else ""
                ),
                "modStatus": message.status,  # pending / approved / moderated
                'attachments': attachment_list
            }
            message_list.append(message_dict)

        oldest_message_id = message.id

        message_list.reverse()

        return {
            'messages': message_list,
            'oldest_message_id': oldest_message_id,
        }
    else:
        return {
            'messages': None,
            'oldest_message_id': None,
        }


# @thread_router.patch("/threads/edit_color_level")
@thread_router.patch("/edit_color_level")
async def edit_color_level_by_thread_id(data: EditThreadColorLevelSchema,
                                        admin: admin_dependency,
                                        session: session_dependency):
    admin_id, is_main_admin = admin

    query = (
        select(Thread.account_id)
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    
    account_id = result.scalar_one_or_none()

    if not account_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')
    if not admin.can_see_account(account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    
    update_query = (
        update(
            Thread
        )\
        .values(color_level=data.color_level)\
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(update_query),
                                              session,
                                              with_rollback=True)
    
    await session.commit()


@thread_router.patch("/edit_unread_mark")
async def edit_unread_mark_by_thread_id(data: EditThreadUnreadMarkSchema,
                                        admin: admin_dependency,
                                        session: session_dependency):
    admin_id, is_main_admin = admin

    query = (
        select(Thread.account_id)
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    
    account_id = result.scalar_one_or_none()

    if not account_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')
    
    if not admin.can_see_account(account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    
    update_query = (
        update(
            Thread
        )\
        .values(is_unread=False)\
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(update_query),
                                              session,
                                              with_rollback=True)
    
    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    

@thread_router.patch("/edit_pin_mark")
async def edit_pin_mark_by_thread_id(data: EditThreadPinMarkSchema,
                                     admin: admin_dependency,
                                     session: session_dependency):
    admin_id, is_main_admin = admin

    query = (
        select(Thread)
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    
    thread: Thread = result.scalar_one_or_none()

    if not thread:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')

    if not admin.can_see_account(thread.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    thread.is_pinned = not thread.is_pinned
        
    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)


@thread_router.patch("/edit_ai_model")
async def edit_ai_model_by_thread_id(data: EditThreadAIModelSchema,
                                     admin: admin_dependency,
                                     session: session_dependency):
    admin_id, is_main_admin = admin

    query = (
        select(Thread)
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    
    thread: Thread = result.scalar_one_or_none()

    if not thread:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')

    if not admin.can_see_account(thread.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    thread.ai_model = data.ai_model
        
    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)


@thread_router.patch("/edit_ai_temperature")
async def edit_ai_temperature_by_thread_id(data: EditThreadAITemperatureSchema,
                                     admin: admin_dependency,
                                     session: session_dependency):
    admin_id, is_main_admin = admin

    query = (
        select(Thread)
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    
    thread: Thread = result.scalar_one_or_none()

    if not thread:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')

    if not admin.can_see_account(thread.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    thread.ai_temperature = data.ai_temperature
        
    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)


@thread_router.patch("/edit_full_parse_mark_by_thread_id")
async def edit_full_parse_mark_by_thread_id(data: EditThreadFullParseSchema,
                                     admin: admin_dependency,
                                     session: session_dependency):
    admin_id, is_main_admin = admin

    query = (
        select(Thread)
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    
    thread: Thread = result.scalar_one_or_none()

    if not thread:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')

    if not admin.can_see_account(thread.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    thread.full_parse = not thread.full_parse

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {
        'thread_id': data.thread_id,
        'full_parse': thread.full_parse,
    }


@thread_router.patch("/edit_thread_notes")
async def edit_notes_by_thread_id(data: EditThreadNotesSchema,
                                        admin: admin_dependency,
                                        session: session_dependency):
    admin_id, is_main_admin = admin

    query = (
        select(Thread.account_id)
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    
    account_id = result.scalar_one_or_none()

    if not account_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')
    
    if not admin.can_see_account(account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    
    update_query = (
        update(
            Thread
        )\
        .values(notes=data.notes)\
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(update_query),
                                              session,
                                              with_rollback=True)
    
    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)



@thread_router.patch("/edit_language_by_thread_id")
async def edit_language_by_thread_id(data: EditThreadLanguageSchema,
                                     admin: admin_dependency,
                                     session: session_dependency):
    admin_id, is_main_admin = admin

    query = (
        select(Thread)
        .where(
            Thread.id == data.thread_id,
        )
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    
    thread: Thread = result.scalar_one_or_none()

    if not thread:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')

    if not admin.can_see_account(thread.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    thread.language = data.language

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {
        'thread_id': data.thread_id,
        'language': thread.language,
    }


# ---------------------------------------------------------------------------
# Сценарии уровня чата. В чате активен не более одного: либо coffee, либо link.
# ---------------------------------------------------------------------------

# Фото, без которых сценарий упадёт при отправке. Таблица coffee_scenario_photos
# общая для сценариев, поэтому проверять «есть хоть одно фото» нельзя: активация
# прошла бы на чужих фото, а отправка упала бы посреди переписки.
REQUIRED_PHOTO_PURPOSES = {
    ScenarioKindEnum.COFFEE: (ScenarioPhotoPurposeEnum.BEFORE.value,),
    # У «Ссылок» фото необязательно: нет фото — уйдёт текст со ссылками.
    # Обязательны только сами social_media_links, см. ниже.
    ScenarioKindEnum.LINK: (),
}

# Фото, которые сценарий использует, если они есть, но без которых работает.
# Фронту нужны отдельно от обязательных: загрузку показать надо, а блокировать
# активацию из-за них нельзя.
OPTIONAL_PHOTO_PURPOSES = {
    ScenarioKindEnum.LINK: (ScenarioPhotoPurposeEnum.LINKS.value,),
}

# Что вид сценария умеет. Таблицы читаются ручкой /scenario/kinds, поэтому
# новый сценарий — это член ScenarioKindEnum плюс строки здесь: вкладка
# на фронте появится без его релиза.
SCENARIO_KIND_TITLES = {
    ScenarioKindEnum.COFFEE: 'Сценарий кофе',
    ScenarioKindEnum.LINK: 'Ссылки',
}
# Виды с порогом сообщений: только у них есть messages_until_action и marker 'edit'.
SCENARIO_KINDS_WITH_THRESHOLD = (ScenarioKindEnum.LINK,)
# Виды, которым нужны ссылки аккаунта. Остальным social_media_links
# не отдаётся вовсе: на вкладке кофе ссылкам в предпросмотре делать нечего.
SCENARIO_KINDS_WITH_SOCIAL_LINKS = (ScenarioKindEnum.LINK,)


def scenario_response(kind: ScenarioKindEnum,
                      thread_id: int,
                      state: dict | None) -> dict:
    """Ответ ручек сценария: состояние под двумя ключами.

    `state` — фиксированный ключ для общей модалки, `<kind>_state` — прежний,
    на который уже опирается фронт. Один и тот же объект, не копия данных.
    """
    kind_value = getattr(kind, 'value', kind)

    return {
        'thread_id': thread_id,
        'kind': kind_value,
        'state': state,
        f'{kind_value}_state': state,
    }


async def load_thread_for_scenario(thread_id: int,
                                   admin,
                                   session) -> Thread:
    """Тред с аккаунтом плюс проверка прав админа."""
    admin_id, is_main_admin = admin

    query = (
        select(Thread)
        .options(joinedload(Thread.account))
        .where(Thread.id == thread_id)
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)

    thread: Thread = result.scalar_one_or_none()

    if not thread:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Thread not found')

    if not admin.can_see_account(thread.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    return thread


async def check_scenario_readiness(thread: Thread,
                                   kind: ScenarioKindEnum,
                                   session) -> dict:
    """Готов ли чат к активации сценария.

    Возвращает причины отказа, а не бросает исключение: эти же данные нужны
    ручке defaults, чтобы окно настроек показало проблему заранее, а не после
    того, как оператор его заполнил.
    """
    occupied_by = get_active_scenario(thread)

    required_purposes = REQUIRED_PHOTO_PURPOSES[kind]
    optional_purposes = OPTIONAL_PHOTO_PURPOSES.get(kind, ())

    account_photos = await get_account_scenario_data_by_id(thread.account_id,
                                                            session)

    # Считаем и обязательные, и необязательные: фронт показывает этим числом,
    # сколько фото у аккаунта вообще есть для этого сценария.
    counted_purposes = required_purposes + optional_purposes

    photos_available = len([photo for photo in (account_photos or [])
                            if photo.purpose in counted_purposes])

    required_available = len([photo for photo in (account_photos or [])
                              if photo.purpose in required_purposes])

    uses_social_links = kind in SCENARIO_KINDS_WITH_SOCIAL_LINKS

    social_media_links = (normalize_social_links(thread.account.brand.social_media_links)
                          if uses_social_links else None)

    reasons = []

    if occupied_by:
        reasons.append(f'thread is occupied by {occupied_by} scenario')

    # Проверяем только обязательные: у видов без таких фото (например
    # «Ссылки») required_purposes пустой, и блокировать активацию нечем.
    if required_purposes and not required_available:
        reasons.append(f'account has no photos with purpose in {list(required_purposes)}')

    if uses_social_links and not social_media_links:
        reasons.append('account has no social_media_links')

    return {
        'can_activate': not reasons,
        'blocked_by': occupied_by,
        'reasons': reasons,
        'photos_available': photos_available,
        'social_media_links': social_media_links,
    }


@thread_router.get("/scenario/kinds")
async def get_scenario_kinds(admin: admin_dependency):
    """Виды сценариев: из чего строить вкладки модалки. Ничего не читает из БД.

    Список собирается обходом ScenarioKindEnum, а не перечислением вручную:
    забыть здесь новый вид нельзя, он появится сам — максимум без человеческого
    заголовка. photo_purposes и uses_social_links говорят, что нужно аккаунту,
    чтобы вид вообще можно было активировать.
    """
    return [
        {
            'kind': kind.value,
            'title': SCENARIO_KIND_TITLES.get(kind, kind.value),
            'has_threshold': kind in SCENARIO_KINDS_WITH_THRESHOLD,
            'photo_purposes': list(REQUIRED_PHOTO_PURPOSES.get(kind, ())),
            'optional_photo_purposes': list(OPTIONAL_PHOTO_PURPOSES.get(kind, ())),
            'uses_social_links': kind in SCENARIO_KINDS_WITH_SOCIAL_LINKS,
        }
        for kind in ScenarioKindEnum
    ]


@thread_router.get("/scenario/defaults")
async def get_scenario_defaults(thread_id: int,
                                kind: ScenarioKindEnum,
                                admin: admin_dependency,
                                session: session_dependency):
    """Предложение бэкенда для окна настроек. Ничего не пишет.

    Для link отдаёт messages_until_action: константу из конфига (30). Это
    именно предложение — в state попадает то, что пришлёт POST, оператор волен
    поставить своё. Окно правки идущего сценария всё равно должно показывать
    сохранённое значение, а не вызывать эту ручку: у чата оно могло быть
    изменено руками.
    """
    thread = await load_thread_for_scenario(thread_id,
                                             admin,
                                             session)

    readiness = await check_scenario_readiness(thread,
                                                kind,
                                                session)

    response = {
        'thread_id': thread_id,
        'kind': kind,
        **readiness,
    }

    if kind == ScenarioKindEnum.LINK:
        current_message_count = await count_text_messages_by_thread_id(thread_id,
                                                                        session)
        messages_until_action = LINK_DEFAULT_MESSAGES_UNTIL_ACTION

        response.update({
            'current_message_count': current_message_count,
            'messages_until_action': messages_until_action,
            'target_message_count': current_message_count + messages_until_action,
        })

    return response


@thread_router.post("/scenario/activate")
async def activate_scenario(data: ActivateScenarioSchema,
                            redis_pool: arq_dependency,
                            admin: admin_dependency,
                            session: session_dependency):
    """Активация сценария значением, подтверждённым оператором."""
    thread = await load_thread_for_scenario(data.thread_id,
                                             admin,
                                             session)

    readiness = await check_scenario_readiness(thread,
                                                data.kind,
                                                session)

    if not readiness['can_activate']:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail='; '.join(readiness['reasons']))

    if data.kind == ScenarioKindEnum.LINK:
        # start_message_count читается здесь, а не в defaults: между открытием
        # окна и нажатием «активировать» могли прийти сообщения. Дрейф допустим,
        # поэтому ручка возвращает фактически записанное состояние.
        start_message_count = await count_text_messages_by_thread_id(data.thread_id,
                                                                      session)

        link_state = LinkStateSchema(status=LinkStatusEnum.ACTIVE,
                                     start_message_count=start_message_count,
                                     messages_until_action=data.messages_until_action)

        # Словарём, а не json.dumps: в JSONB должен лежать объект, иначе
        # по колонке нельзя фильтровать в SQL.
        thread.link_state = link_state.model_dump(mode="json")

        await execute_and_catch_db_error(session.commit(),
                                         session,
                                         with_rollback=True)

        link_state_payload = link_state_for_api(thread,
                                                 start_message_count)

        # Событие публикуется до постановки задачи, а не после, как у кофе.
        # Задача может завершить сценарий прямо на первом прогоне (собеседник
        # уже просил ссылки), и тогда её «completed» обгонит наш «active»:
        # фронт показал бы активный сценарий поверх завершённого.
        await publish_scenario_state_event(redis_pool,
                                           thread_id=thread.id,
                                           kind=data.kind,
                                           state=link_state_payload,
                                           account_id=thread.account_id,
                                           origin_admin_id=admin.id)

        # Порог сразу после активации недостижим (messages_until_action >= 1),
        # поэтому задача уйдёт в обычную генерацию — как кофе, который на
        # первом прогоне тоже сразу пишет. _job_id тот же, что у диспатчера:
        # если сообщение придёт в ту же секунду, arq отбросит дубль и генерация
        # не уйдёт дважды.
        job = await redis_pool.enqueue_job(
            'background_link_scenario',
            thread.id,
            _queue_name='arq:ai',
            _job_id=f'link_scenario:{thread.id}',
        )

        print(f' -> bg task after creating link scenario - {job.job_id if job else None}...')

        return scenario_response(data.kind,
                                 thread.id,
                                 link_state_payload)

    thread.coffee_state = deepcopy(base_coffee_state)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    job = await redis_pool.enqueue_job(
        'background_coffee_scenario',
        thread.id,
        _queue_name='arq:ai',
    )

    print(f' -> bg task after createing scenario - {job.job_id if job else None}...')

    await publish_scenario_state_event(redis_pool,
                                       thread_id=thread.id,
                                       kind=data.kind,
                                       state=thread.coffee_state,
                                       account_id=thread.account_id,
                                       origin_admin_id=admin.id)

    return scenario_response(data.kind,
                             thread.id,
                             thread.coffee_state)


@thread_router.post("/scenario/edit")
async def edit_scenario(data: EditScenarioSchema,
                        redis_pool: arq_dependency,
                        admin: admin_dependency,
                        session: session_dependency):
    """Пауза, возобновление, завершение, удаление; для link — правка порога."""
    thread = await load_thread_for_scenario(data.thread_id,
                                             admin,
                                             session)

    if data.kind == ScenarioKindEnum.LINK:
        link_state = get_link_state(thread)

        if not link_state:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                                detail='Link scenario not found')

        is_deleted = data.marker == 'delete'

        if is_deleted:
            # null(), а не None: для JSONB None пишется как json 'null',
            # а нужен SQL NULL.
            thread.link_state = null()
        else:
            if data.marker == 'pause':
                link_state.status = LinkStatusEnum.PAUSE
            elif data.marker == 'activate':
                link_state.status = LinkStatusEnum.ACTIVE
            elif data.marker == 'complete':
                link_state.status = LinkStatusEnum.COMPLETED
                link_state.completed_at = datetime.now(tz=timezone.utc)
            elif data.marker == 'edit':
                # start_message_count не пересчитывается: поле остаётся
                # снимком момента активации. Поэтому ручка возвращает цель
                # и остаток — иначе оператор правит число вслепую.
                link_state.messages_until_action = data.messages_until_action

                # home_photo_data намеренно не трогаем: холд и список уже
                # отправленных домашних фото к порогу отношения не имеют.
                # Сброс здесь дал бы фото сразу после правки, да ещё и
                # разрешил бы повтор уже отправленного.

            thread.link_state = link_state.model_dump(mode="json")

        await execute_and_catch_db_error(session.commit(),
                                         session,
                                         with_rollback=True)

        if is_deleted:
            # После null() в поле лежит SQL-конструкция, а не данные:
            # читать его обратно нельзя, да и нечего.
            link_state_payload = None
        else:
            current_message_count = await count_text_messages_by_thread_id(data.thread_id,
                                                                            session)
            link_state_payload = link_state_for_api(thread,
                                                     current_message_count)

        await publish_scenario_state_event(redis_pool,
                                           thread_id=thread.id,
                                           kind=data.kind,
                                           state=link_state_payload,
                                           account_id=thread.account_id,
                                           origin_admin_id=admin.id)

        return scenario_response(data.kind,
                                 thread.id,
                                 link_state_payload)

    coffee_state = get_coffee_state(thread)

    if not coffee_state:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Coffee scenario not found')

    if data.marker == 'delete':
        thread.coffee_state = null()
        coffee_state_payload = None
    else:
        if data.marker == 'pause':
            coffee_state.status = CoffeeStatusEnum.PAUSE
        elif data.marker == 'activate':
            coffee_state.status = CoffeeStatusEnum.ACTIVE
        elif data.marker == 'complete':
            coffee_state.status = CoffeeStatusEnum.COMPLETED

        thread.coffee_state = coffee_state.model_dump(mode="json")
        coffee_state_payload = thread.coffee_state

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    # Кофе-ветка раньше не публиковала событие: соседние вкладки админки
    # узнавали о паузе только после перезагрузки страницы.
    await publish_scenario_state_event(redis_pool,
                                       thread_id=thread.id,
                                       kind=data.kind,
                                       state=coffee_state_payload,
                                       account_id=thread.account_id,
                                       origin_admin_id=admin.id)

    return scenario_response(data.kind,
                             thread.id,
                             coffee_state_payload)


# Статус, из которого переводим, — ровно один на каждый целевой: на
# паузу уходят действующие чаты, возобновляются приостановленные.
#
# Выдержку (link WAITING) и модерацию (coffee MODERATING) не трогаем.
# Это не «активен», а главное — вернуть их было бы некуда: статус в
# состоянии один, и возобновление поставило бы ACTIVE, потеряв фазу.
SCENARIO_SWITCH_SOURCES = {
    ScenarioSwitchStatusEnum.PAUSE: (CoffeeStatusEnum.ACTIVE,
                                     LinkStatusEnum.ACTIVE),
    ScenarioSwitchStatusEnum.ACTIVE: (CoffeeStatusEnum.PAUSE,
                                      LinkStatusEnum.PAUSE),
}


@thread_router.post("/scenario/edit_by_account")
async def edit_scenarios_by_account(data: EditAccountScenariosSchema,
                                    redis_pool: arq_dependency,
                                    admin: admin_dependency,
                                    session: session_dependency):
    """Пауза и возобновление сценариев сразу во всех чатах ящика.

    Нужна там, где по одному не набегаешься: у ящика бывает под сотню
    чатов, и останавливать их поштучно через /scenario/edit оператор
    будет минутами.

    Переводим только из парного статуса: на паузу уходят действующие,
    возобновляются — приостановленные. Чат в выдержке или на модерации
    остаётся как есть и попадает в ответ отдельным счётчиком, чтобы
    оператор видел, что он не охвачен, а не думал, что охвачен.
    """
    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    account = await execute_and_catch_db_error(
        session.execute(select(Account).where(Account.id == data.account_id)),
        session)

    if not account.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')

    coffee_source, link_source = SCENARIO_SWITCH_SOURCES[data.status]

    result = await execute_and_catch_db_error(
        session.execute(
            select(Thread)
            .where(Thread.account_id == data.account_id,
                   or_(Thread.coffee_state.is_not(None),
                       Thread.link_state.is_not(None)))
            .order_by(Thread.id)),
        session)

    changed = []
    untouched = {}

    for thread in result.scalars().all():
        thread: Thread

        kind = get_active_scenario(thread)

        if not kind:
            # Терминальный сценарий чат не занимает, а битое состояние
            # get_active_scenario уже отругал в лог.
            continue

        if kind == ScenarioKindEnum.LINK:
            state = get_link_state(thread)
            source, target = link_source, LinkStatusEnum(data.status.value)
        else:
            state = get_coffee_state(thread)
            source, target = coffee_source, CoffeeStatusEnum(data.status.value)

        if not state:
            continue

        if state.status != source:
            key = getattr(state.status, 'value', state.status)
            untouched[key] = untouched.get(key, 0) + 1
            continue

        state.status = target

        if kind == ScenarioKindEnum.LINK:
            thread.link_state = state.model_dump(mode="json")
        else:
            thread.coffee_state = state.model_dump(mode="json")

        changed.append((thread, kind, state))

    if changed:
        await execute_and_catch_db_error(session.commit(),
                                         session,
                                         with_rollback=True)

    threads_payload = []

    # События шлём после общего commit: пока он не прошёл, ни одно
    # изменение не состоялось, и фронт не должен узнать о них раньше базы.
    for thread, kind, state in changed:
        if kind == ScenarioKindEnum.LINK:
            current_message_count = await count_text_messages_by_thread_id(
                thread.id, session)
            state_payload = link_state_for_api(thread, current_message_count)
        else:
            state_payload = thread.coffee_state

        await publish_scenario_state_event(redis_pool,
                                           thread_id=thread.id,
                                           kind=kind,
                                           state=state_payload,
                                           account_id=thread.account_id,
                                           origin_admin_id=admin.id)

        threads_payload.append({'thread_id': thread.id,
                                'kind': getattr(kind, 'value', kind),
                                'state': state_payload})

    print(f' -> сценарии ящика {data.account_id}: переведено в '
          f'"{data.status.value}" — {len(threads_payload)}, '
          f'не тронуто — {untouched}')

    return {
        'account_id': data.account_id,
        'status': data.status.value,
        'changed': len(threads_payload),
        'threads': threads_payload,
        # Чаты, занятые сценарием, но в другом статусе: сколько и в каком.
        'untouched': untouched,
    }


# --- легаси-URL: оставлены для текущего фронта, логика у них общая ---

@thread_router.post("/activate_coffee_scenario_by_thread_id")
async def create_scenario_thread_by_thread_id(data: EditThreadFullParseSchema,
                                              redis_pool: arq_dependency,
                                              admin: admin_dependency,
                                              session: session_dependency):
    if data.marker != 'activate':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail='Wrong request')

    return await activate_scenario(data=ActivateScenarioSchema(thread_id=data.thread_id,
                                                                kind=ScenarioKindEnum.COFFEE),
                                    redis_pool=redis_pool,
                                    admin=admin,
                                    session=session)


@thread_router.post("/edit_coffee_scenario_by_thread_id")
async def edit_scenario_thread_by_thread_id(data: EditThreadFullParseSchema,
                                            redis_pool: arq_dependency,
                                            admin: admin_dependency,
                                            session: session_dependency):
    return await edit_scenario(data=EditScenarioSchema(thread_id=data.thread_id,
                                                        kind=ScenarioKindEnum.COFFEE,
                                                        marker=data.marker),
                                redis_pool=redis_pool,
                                admin=admin,
                                session=session)
