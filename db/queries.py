from datetime import datetime, timezone

from fastapi import HTTPException

from sqlalchemy import (select,
                        update,
                        insert,
                        and_,
                        exists,
                        func,
                        or_)
from sqlalchemy.engine.result import Result
from sqlalchemy.orm import selectinload, joinedload
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import SQLAlchemyError

from arq import ArqRedis

from db.base import (Account, Admin, Brand, CommentNotification, Message,
                     Thread, InstaUser, Attachment, CoffeeScenarioPhoto)

# from utils.ai import (ai_extract_user_info,
#                       generate_thread_context,
#                       generate_new_message_to_thread,
#                       ai_translate_message)
# from utils.base import RATIO_LEN_LIMIT, RATIO_LIMIT, generate_valid_media_url, moscow_tz, russian_ratio, try_translate_text, get_raw_messages_log_and_new_last_message_id, try_update_thread_memory
from utils.exc import DB_ERROR_EXCEPTION, ChatNotFound, NotAccessToChat
from utils.enums import (MessageStatusEnum, ThreadColorEnum, AIModelEnum,
                         MessageTypeEnum, PlatformEnum)
# from utils.tasks import get_raw_messages_log_and_new_last_message_id, try_update_thread_memory
# from websocket.redis_listener import publish_event
# from websocket.base import manager

from config import LIMIT_FOR_RAW_LOG_MESSAGES


async def execute_and_catch_db_error(coro,
                                     _session: AsyncSession,
                                     with_rollback: bool = False) -> Result | None:
    try:
        return await coro
    
    except SQLAlchemyError as ex:
        print(ex)

        if with_rollback:
            await _session.rollback()

        raise DB_ERROR_EXCEPTION
    
    except Exception as ex:
        print('NOT SQLALCHEMY ERROR❌❌❌', ex)
        raise DB_ERROR_EXCEPTION



# async def get_user_by_id(user_id: int,
#                          _session: AsyncSession,
#                          check_exists: bool = False) -> UAccountser | None:
#     if check_exists:
#         query = select(1)
#     else:
#         query = select(Account).options(selectinload(User.photos))

#     query = query.where(User.id == user_id)

#     result = await execute_and_catch_db_error(_session.execute(query),
#                                               _session)

#     return result.scalar_one_or_none()


# async def get_user_by_email(email: str,
#                    _session: AsyncSession,
#                    check_exists: bool = False) -> User | None:
#     if check_exists:
#         query = select(1)
#     else:
#         query = select(User).options(selectinload(User.photos))

#     query = query\
#         .where(
#             User.email == email
#         )
#     # try:
#     #     res = await _session.execute(query)
#     #     user = res.scalar_one_or_none()
#     # except SQLAlchemyError as ex:
#     #     print(ex)
#     #     raise DB_ERROR_EXCEPTION
#     user = await execute_and_catch_db_error(_session.execute(query),
#                                             _session)
    
#     return user.scalar_one_or_none()


async def get_admin_by_username(username: str,
                   _session: AsyncSession) -> Admin | None:
    # if check_exists:
    #     query = select(1)
    # else:
    query = select(Admin)

    query = query\
        .where(
            Admin.username == username
        )
    # try:
    #     res = await _session.execute(query)
    #     user = res.scalar_one_or_none()
    # except SQLAlchemyError as ex:
    #     print(ex)
    #     raise DB_ERROR_EXCEPTION
    admin = await execute_and_catch_db_error(_session.execute(query),
                                            _session)
    
    return admin.scalar_one_or_none()


async def get_admin_by_id(_id: str,
                   _session: AsyncSession) -> Admin | None:
    # if check_exists:
    #     query = select(1)
    # else:
    query = select(Admin)

    query = query\
        .where(
            Admin.id == _id
        )
    # try:
    #     res = await _session.execute(query)
    #     user = res.scalar_one_or_none()
    # except SQLAlchemyError as ex:
    #     print(ex)
    #     raise DB_ERROR_EXCEPTION
    admin = await execute_and_catch_db_error(_session.execute(query),
                                            _session)
    
    return admin.scalar_one_or_none()


async def get_account_by_username(username: str,
                                   _session: AsyncSession,
                                   platform: str | None = None) -> Account | None:
    """Ящик по нику. Ник уникален в пределах площадки, не глобально.

    Без platform функция вернёт ошибку, если один и тот же ник заведён и в
    инстаграме, и в фейсбуке (scalar_one_or_none на двух строках падает).
    Поэтому проверка занятости ника всегда зовёт её с площадкой.
    """

    query = select(Account)

    query = query\
        .where(
            Account.username == username
        )

    if platform is not None:
        query = query.where(Account.platform == platform)
    # try:
    #     res = await _session.execute(query)
    #     user = res.scalar_one_or_none()
    # except SQLAlchemyError as ex:
    #     print(ex)
    #     raise DB_ERROR_EXCEPTION
    user = await execute_and_catch_db_error(_session.execute(query),
                                            _session)
    
    return user.scalar_one_or_none()


async def get_account_by_id(_id: int,
                            _session: AsyncSession,
                            check_exists: bool = False) -> Account | None:
    if check_exists:
        query = select(1)
    else:
        query = select(Account)

    query = query\
        .where(
            Account.id == _id
        )
    
    user = await execute_and_catch_db_error(_session.execute(query),
                                            _session)
    
    return user.scalar_one_or_none()


async def get_message_by_id(_id: int,
                            _session: AsyncSession) -> Message | None:

    # query = select(Message)

    # query = query\
    #     .where(
    #         Message.id == _id
    #     )

    query = (
        select(Message)
        .options(selectinload(Message.attachments),
                 selectinload(Message.thread).selectinload(Thread.insta_user))
        .where(Message.id == _id)
    )
    
    message = await execute_and_catch_db_error(_session.execute(query),
                                               _session)
    
    return message.scalar_one_or_none()


async def get_message_only_by_id(_id: int,
                            _session: AsyncSession) -> Message | None:

    query = (
        select(Message)
        .where(Message.id == _id)
    )
    
    message = await execute_and_catch_db_error(_session.execute(query),
                                               _session)
    
    return message.scalar_one_or_none()


async def get_messages_only_by_id(_ids: list[int],
                            _session: AsyncSession) -> Message | None:

    query = (
        select(Message)
        .where(Message.id.in_(_ids))
    )
    
    message = await execute_and_catch_db_error(_session.execute(query),
                                               _session)
    
    return message.scalars().all()


async def get_thread_only_by_id(_id: int,
                            _session: AsyncSession) -> Thread | None:

    query = (
        select(Thread)\
        .where(Thread.id == _id)
    )
    
    thread = await execute_and_catch_db_error(_session.execute(query),
                                               _session)
    
    return thread.scalar_one_or_none()


async def get_threads_by_id(ids: list[int],
                            _session: AsyncSession) -> Message | None:

    query = (
        select(Thread)\
        .options(selectinload(Thread.insta_user),
                 selectinload(Thread.account))
        .where(Thread.id.in_(ids))
    )
    
    message = await execute_and_catch_db_error(_session.execute(query),
                                               _session)
    
    return message.scalars().all()


async def save_refresh_token_for_user(admin: Admin,
                                      refresh_token: str,
                                      _session: AsyncSession):
    # query = update(User)\
    #         .values(refresh_token=refresh_token)\
    #         .where(User.id == user.id)
    admin.refresh_token = refresh_token
    
    await execute_and_catch_db_error(_session.flush(),
                                     _session)
    # try:
    #     await _session.flush()
    #     # await _session.commit()
    # except SQLAlchemyError as ex:
    #     print(ex)
    #     raise DB_ERROR_EXCEPTION


async def add_and_return_new_user(user_data: dict,
                                  _session: AsyncSession) -> Account:
    # try:
        user = Account(**user_data)
        _session.add(user)
        await execute_and_catch_db_error(_session.flush(),
                                          _session)
        # await _session.flush()    
    # except SQLAlchemyError as ex:
    #     print(ex)
    #     raise DB_ERROR_EXCEPTION    
    
        return user


async def update_time_and_return_user(user: Account,
                                      time_update: datetime,
                                      _session: AsyncSession) -> Account:
    user.updated_at = time_update

    # try:
        # await _session.flush()
    await execute_and_catch_db_error(_session.flush(),
                                              _session)
    # except SQLAlchemyError as ex:
    #     print(ex)
    #     raise DB_ERROR_EXCEPTION 
    
    return user


async def get_all_users(_session: AsyncSession) -> list[Account]:
    query = select(Account)
    # .options(selectinload(User.photos))

    # if user_id:
    #     query = query.where(
    #         User.id != user_id
    #     )
    #     print('filter!!!✅')
    
    # try:
    result = await execute_and_catch_db_error(_session.execute(query),
                                              _session)
    # res = await _session.execute(query)
    users = result.scalars().all()
    # except SQLAlchemyError as ex:
    #     print(ex)
    #     raise DB_ERROR_EXCEPTION
    
    return users


async def update_and_return_user(user: Account,
                                 update_data: dict,
                                 _session: AsyncSession) -> Account:
    has_update = False
    for key, value in update_data.items():
        if getattr(user, key) != value:
            has_update = True
            break

    if has_update:
        update_data.update({'updated_at': datetime.now(timezone.utc)})
        
        [setattr(user, key, value) for key, value in update_data.items()]
        await execute_and_catch_db_error(_session.commit(),
                                                  _session,
                                                  with_rollback=True)
        # try:
        #     await _session.commit()
        # except SQLAlchemyError as ex:
        #     print(ex)
        #     raise DB_ERROR_EXCEPTION
    else:
        print('nothing')

    return user


async def delete_user_and_return_result(user: Account,
                                        _session: AsyncSession) -> bool:
    try:
        await _session.delete(user)
        await _session.commit()
        has_deleted = True
    except SQLAlchemyError as ex:
        print(ex)
        try:
            await _session.rollback()
        except Exception as ex:
            print(ex)
        has_deleted = False
    
    except Exception as ex:
        print(ex)
        has_deleted = False

    return has_deleted


async def get_thread_by_id(thread_id: int,
                           session: AsyncSession) -> Thread:
    query = (
        select(Thread)
        .options(
            joinedload(Thread.account),
            joinedload(Thread.insta_user)
        )\
        .where(Thread.id == int(thread_id))
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    
    return result.scalar_one_or_none()


async def check_insta_user(user_id: str,
                           session: AsyncSession,
                           platform: str | None = None):
    """Собеседник по его идентификатору на площадке.

    Уникальность в таблице стоит на паре (platform, insta_id), а не на одном
    insta_id: идентификаторы инстаграма и фейсбука лежат в одной колонке и
    в принципе могут совпасть. Поэтому без platform функция рискует найти
    собеседника с другой площадки, а при совпадении — упасть на
    scalar_one_or_none(). Платформу передавать всегда, когда она известна;
    умолчание оставлено только ради старых вызовов.
    """

    check_user_query = (
        select(
            InstaUser
        )\
        .where(
            InstaUser.insta_id == str(user_id),
        )
    )

    if platform is not None:
        check_user_query = check_user_query.where(InstaUser.platform == platform)

    res = await execute_and_catch_db_error(session.execute(check_user_query),
                                           session)

    user = res.scalar_one_or_none()

    return user


async def try_add_insta_user(insta_user: dict,
                             session: AsyncSession):
    """Заводит собеседника.

    `platform` обязателен по смыслу, хотя формально у колонки есть умолчание:
    без него фейсбучный собеседник записался бы инстаграмным и перестал
    находиться поиском по своей площадке.

    `insta_id` может быть неизвестен. В фейсбуке идентификатор собеседника
    виден только в его сообщениях (`data-message-id`), а строка списка чатов
    его не содержит — поэтому тред заводится раньше, чем становится известен
    id, и колонка дописывается позже. NULL здесь осмысленный, и `str(None)`
    вместо него был бы ложью, которая ещё и найдётся поиском.
    """
    raw_insta_id = (insta_user.get('interop_messaging_user_fbid')
                    or insta_user.get('insta_id'))

    insert_data = {
        'platform': insta_user.get('platform') or PlatformEnum.INSTAGRAM.value,
        'insta_id': str(raw_insta_id) if raw_insta_id is not None else None,
        'username': insta_user.get('username'),
        'full_name': insta_user.get('full_name'),
        'photo_url': insta_user.get('photo_url'),
    }

    new_user = InstaUser(**insert_data)

    session.add(new_user)

    # insert_query = (
    #     insert(
    #         InstaUser
    #     )\
    #     .values(**insert_data)
    # )

    await execute_and_catch_db_error(session.flush(),
                                     session)
    
    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    
    return new_user


async def get_thread_message_ids(thread_id: int,
                                 session: AsyncSession) -> set[str]:
    """Идентификаторы сообщений треда, какими их присвоила площадка.

    Нужно фейсбуку. Инстаграм отсекает уже виденное по времени: список
    сообщений приходит хвостом, и разбор прекращается, дойдя до
    timestamp_last_seen_message. В фейсбуке разметка отдаёт всю видимую
    переписку целиком и каждый раз заново, так что отсекать приходится
    поимённо.
    """
    query = (
        select(Message.message_id)
        .where(Message.thread_id == thread_id,
               Message.message_id.isnot(None))
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)

    return set(res.scalars().all())


async def check_thread_in_db(thread_id: str,
                             account_id: int,
                             session: AsyncSession):

    query = (

        select(Thread)
        .options(
            joinedload(Thread.account),
            joinedload(Thread.insta_user),
        )
        .where(Thread.thread_id == thread_id,
               Thread.account_id == account_id)
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    return res.scalar_one_or_none()

async def get_all_threads_by_account(account_id: int,
                                     session: AsyncSession):
    query = (
        select(
            Thread
        )\
        .where(Thread.account_id == account_id)
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                     session)
    
    return res.scalars().all()


async def try_add_new_thread(thread_data: dict,
                             session: AsyncSession):
    """Создаёт тред.

    `platform_type` берётся из thread_data, а если его там нет — у ящика
    треда. Колонка NOT NULL, и забыть её при добавлении нового места
    создания тредов нельзя: пусть лучше лишний мелкий SELECT, чем падение
    на вставке.
    """
    platform_type = thread_data.get('platform_type')

    if not platform_type and thread_data.get('account_id'):
        platform_type = (await execute_and_catch_db_error(
            session.execute(
                select(Account.platform)
                .where(Account.id == thread_data['account_id'])
            ),
            session
        )).scalar_one_or_none()

    insert_data = {
        'platform_type': platform_type or PlatformEnum.INSTAGRAM.value,
        'thread_id': thread_data.get('thread_id'),
        # Только фейсбучный путь его передаёт, у инстаграмных тредов None.
        'last_preview': thread_data.get('last_preview'),
        'timestamp_last_seen_message': thread_data.get('timestamp_last_seen_message'),
        # 'last_message_id': '',
        'context': '',
        'is_approved': thread_data.get('is_approved'),
        'is_unread':  thread_data.get('is_unread'),
        'color_level': 'grey',
        # 'ai_model': AIModelEnum.CLAUDE_SONNET_5,
        # 'ai_temperature': 0.5,
        'user_information': None,
        'account_id':  thread_data.get('account_id'),
        'insta_user_id':  thread_data.get('insta_user_id'),
    }

    new_thread = Thread(**insert_data)

    session.add(new_thread)


    await execute_and_catch_db_error(session.flush(),
                                     session)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    
    return new_thread


async def update_approve_thread(thread_id: int,
                                is_approved: bool,
                                session: AsyncSession):
    query = (
        update(
            Thread
        )\
        .values(is_approved=is_approved)\
        .where(
            Thread.id == thread_id
        )
    )

    await execute_and_catch_db_error(session.execute(query),
                                     session)
    
    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)


async def update_thread_is_unread_by_id(thread_id: int,
                                        session: AsyncSession):
    query = (
        update(
            Thread
        )\
        .values(is_unread=True)\
        .where(
            Thread.id == thread_id
        )
    )

    await execute_and_catch_db_error(session.execute(query),
                                     session)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)


# async def try_add_messages(message_data: dict,
#                            thread: Thread,
#                            session: AsyncSession,
#                            redis_pool: ArqRedis):
#     thread_id = message_data.get('thread_id')
#     messages = message_data.get('messages')
#     # mark_as_unread = message_data.get('mark_as_unread')
#     insert_messages = []
#     message_ids_for_translate = []

#     unread_messages_text = ''

#     if thread_id and messages:
#         for message in reversed(messages):
#             ts = message.get('timestamp')
#             sender = message.get('sender')

#             if ts:
#                 ts = datetime.fromtimestamp(
#                     int(ts) / 1000,
#                     tz=timezone.utc
#                 )
#             msg_data = {
#                 'created_at': ts,
#                 'updated_at': ts,
#                 'text': message.get('text'),
#                 'sender': sender,
#                 'status': 'approved',
#                 'thread_id': thread_id,
#             }

#             new_message = Message(**msg_data,
#                                   attachments=[Attachment(media_type=t, media_url=u) for t, u in message.get("media_files", [])])
#             insert_messages.append(new_message)


#             if new_message.text:
#                 _text = f'{new_message.text} | {new_message.created_at} | {new_message.sender}'
#                 unread_messages_text += _text

#         if insert_messages:
#             session.add_all(insert_messages)

#             await execute_and_catch_db_error(session.flush(),
#                                             session,
#                                             with_rollback=True)

#             # is_unread = sender == 'user'

#             # проверить и если нужно обновить контекст 
#             # и json о юзере, обновить last_message_id в Thread
#             await try_update_thread_memory(thread,
#                                            session)
            
#             # new_context = await ai_generate_text(text=text_for_ai,
#             #                                     for_db=True)

#             # new_user_information = await ai_extract_user_info(text=unread_messages_text,
#             #                                                   existing_info=thread.user_information)
            
#             new_generated_message = None

#             if thread.color_level in (ThreadColorEnum.RED, ThreadColorEnum.GREY) and thread.is_pinned:
#                 # context_from_db = thread.context or ''
#                 messages_for_raw_log = await get_new_thread_messages(thread_id=thread.id,
#                                                                      last_message_id=thread.last_message_id,
#                                                                      session=session)
#                 raw_messages_log, _ = await get_raw_messages_log_and_new_last_message_id(messages_for_raw_log)


#                 generated_text = await generate_new_message_to_thread(account_information=thread.account.information,
#                                                                       thread_context=thread.context,
#                                                                       new_messages=raw_messages_log)
                
#                 insert_data = {
#                     'sender': 'assistant',
#                     'created_at': datetime.now(tz=timezone.utc),
#                     'updated_at': datetime.now(tz=timezone.utc),
#                     'thread_id': thread.id,
#                     'text': generated_text,
#                     'status': MessageStatusEnum.PENDING,
#                 }

#                 new_generated_message = Message(**insert_data)

#                 session.add(new_generated_message)

#             # thread.context = new_context
#             thread.is_unread = sender == 'user'
#             thread.timestamp_last_seen_message = ts
#             # thread.user_information = new_user_information

#             await execute_and_catch_db_error(session.commit(),
#                                              session,
#                                              with_rollback=True)

#             # publish update to redis
#             # thread updated
#             # publish new messages to thread page
#             # new messages(create message [many])
#             payload = {
#                 'account_id': thread.account_id,
#             }

#             thread_payload = {
#                 'id': thread.id,
#                 'context': thread.context,
#                 'has_unread': thread.is_unread,
#                 "last_activity": thread.timestamp_last_seen_message.strftime("%Y-%d-%m %H:%M")\
#                                 if thread.timestamp_last_seen_message else "",
#                 'is_approved': thread.is_approved,
#                 'is_pinned': thread.is_pinned,
#                 'is_blocked': thread.is_blocked,
#                         }

#             message_list = []

#             for message in insert_messages:
#                 # for transtale background task
#                 message_ids_for_translate.append(message.id)
#                 #
#                 attachments = message.attachments
#                 attachment_list = []
#                 content = message.text or ""
#                 translated_content = message.translated_text or ""

#                 for _attachment in attachments:
                    
#                     if _attachment:
#                         _attachment = {
#                             'media_type': _attachment.media_type,
#                             'media_url': generate_valid_media_url(_attachment.media_url),
#                         }
#                         attachment_list.append(_attachment)
                    
#                 message_dict = {
#                     "id": str(message.id),
#                     "role": message.sender,
#                     "content": content,
#                     "translated_content": translated_content,
#                     "ts": (
#                         message.created_at.strftime("%Y-%d-%m %H:%M")
#                         if message.created_at else ""
#                     ),
#                     "modStatus": message.status,  # pending / approved / moderated
#                     'attachments': attachment_list
#                 }
#                 message_list.append(message_dict)
            
#             job = await redis_pool.enqueue_job(
#                 'try_translate_message_text',
#                 message_ids_for_translate,
#                 _queue_name='arq:translate',
#             )

#             thread_payload['messages'] = message_list

#             payload['thread'] = thread_payload
            
#             await publish_event(redis_pool,
#                     type='Thread detail updated',
#                     payload=payload)

#             # publish update to redis
#             # new message generated
#             # publish new message to thread page
#             # new message(ai generate)
#             if new_generated_message:
#                 payload = {
#                     'thread_id': new_generated_message.thread_id,
#                 }
#                 message_payload = {
#                     'id': str(new_generated_message.id),
#                     'role': new_generated_message.sender,
#                     'content': new_generated_message.text,
#                     'translated_content': new_generated_message.translated_text or '',
#                     'ts': new_generated_message.created_at.strftime("%Y-%d-%m %H:%M") if new_generated_message.created_at else "",
#                     "modStatus": new_generated_message.status,
#                     'attachment': None,

#                 }
#                 payload['message'] = message_payload

#                 await publish_event(redis_pool,
#                         type='message created',
#                         payload=payload)

#             return True
    

async def check_new_messages_in_thread(message: Message,
                                       session: AsyncSession):
    query = select(
                exists()\
                .where(
                    Message.thread_id == message.thread_id,
                    Message.created_at > message.created_at,
                )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)

    has_new_messages = res.scalar()

    return has_new_messages


async def try_update_message_text(message_id: int,
                                  message_text: str,
                                  session: AsyncSession):
    query = (
        select(
            Message
        )\
        .where(
            Message.id == message_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    message = res.scalar_one_or_none()

    if not message:
        return
    
    if message.text != message_text:
        message.text = message_text

        await execute_and_catch_db_error(session.commit(),
                                         session,
                                         with_rollback=True)
        
    return True


async def get_thread_messages_for_raw_log(thread_id: int,
                                          session: AsyncSession) -> list[Message]:
    query = (
        select(
            Message
        )\
        .where(
            and_(
                Message.thread_id == thread_id,
                Message.text.is_not(None),
                Message.text != '',
            )\
        )\
        .order_by(
            Message.id.desc(),
        )\
        .limit(LIMIT_FOR_RAW_LOG_MESSAGES)\
        # .offset()
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    messages = res.scalars().all()

    if messages:
        messages = reversed(list(messages))

    return messages


async def get_new_thread_messages(thread_id: int,
                                  last_message_id: int,
                                  session: AsyncSession) -> list[Message]:
    query = (
        select(
            Message
        )\
        .where(
                Message.thread_id == thread_id,
                Message.text.is_not(None),
                Message.text != '',
                Message.status == MessageStatusEnum.APPROVED,
        )\
        .order_by(Message.id.asc())
    )

    if last_message_id > 0:
        query = query\
            .where(Message.id > last_message_id)

    query = query.limit(LIMIT_FOR_RAW_LOG_MESSAGES)

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    return res.scalars().all()


async def get_message_count_after_last_message_id(thread_id: int,
                                                  last_message_id: int,
                                                  session: AsyncSession):
    query = (
        select(
            func.count(Message.id)
        )\
        .select_from(Message)\
        .where(
            Message.thread_id == thread_id,
            Message.text.is_not(None),
            Message.text != '',
            Message.id > last_message_id,
            Message.status == MessageStatusEnum.APPROVED,
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)

    return res.scalar_one()


async def get_threads_by_color(color: str,
                               session: AsyncSession):
    query = (
        select(
            Thread
        )\
        .where(
            Thread.color_level == color,
            Thread.is_pinned == True,
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)

    return res.scalars().all()



async def get_all_message_count(session: AsyncSession):
    query = (
        select(
            func.count(Message.id)
        )
    )

    query = select(func.count(Message.id))

    result = await session.execute(query)

    count = result.scalar_one()

    return count


async def get_message_slice(offset: int,
                            limit: int,
                            session: AsyncSession):
    query = (
        select(Message)
        .options(selectinload(Message.attachments))
        .order_by(Message.id.asc())
        .limit(limit)
        .offset(offset)
    )
    
    messages = await execute_and_catch_db_error(session.execute(query),
                                               session)
    
    return messages.scalars().all()


async def get_N_last_messages(message_count: int,
                              thread_id: int,
                              session: AsyncSession):
    # query = (
    #     select(Message)\
    #     .where(
    #         Message.thread_id == thread_id,
    #         Message.status == MessageStatusEnum.APPROVED,
    #         Message.type == MessageTypeEnum.TEXT,
    #     )
    #     .order_by(Message.id.desc())
    #     .limit(message_count)
    # )
    query = (
        select(Message)
        .where(
            Message.thread_id == thread_id,
            Message.status == MessageStatusEnum.APPROVED,
            or_(
                Message.type == MessageTypeEnum.TEXT,
                and_(
                    Message.type == MessageTypeEnum.PHOTO,
                    Message.sender == 'assistant',
                ),
            ),
        )
        .order_by(Message.id.desc())
        .limit(message_count)
    )
    
    messages = await execute_and_catch_db_error(session.execute(query),
                                                session)
    
    return messages.scalars().all()


async def count_text_messages_by_thread_id(thread_id: int,
                                          session: AsyncSession) -> int:
    """Сколько текстовых сообщений в чате — счётчик link-сценария.

    Одна и та же функция используется при активации (start_message_count)
    и при проверке порога, иначе разница между ними ничего не значит.
    Считаются только type='text', с обеих сторон: медиа, system, reaction
    и undefined в счёт не идут, иначе чат «дозревает» на реакциях
    и системных уведомлениях о пропущенных звонках.
    """
    query = (
        select(func.count(Message.id))
        .where(
            Message.thread_id == thread_id,
            Message.type == MessageTypeEnum.TEXT,
        )
    )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)

    return result.scalar() or 0


def active_accounts_query():
    """SELECT ящиков, которые действительно работают.

    Ящик работает, когда включены оба флага: свой и брендовый. Каскадом
    бренд ящики не гасит — выключенные точечно должны остаться выключенными
    после обратного включения бренда, — поэтому «и» считается здесь.

    Вынесено в хелпер не ради трёх строк: фильтров по is_active в проекте
    четыре, и пятый когда-нибудь добавят, забыв про бренд.
    """
    return (
        select(Account)
        .join(Brand,
              Brand.id == Account.brand_id)
        .where(
            Account.is_active.is_(True),
            Brand.is_active.is_(True),
        )
    )


async def get_account_scenario_data_by_id(account_id: int,
                                          session: AsyncSession):
    """Фото сценариев, доступные этому ящику.

    Фото принадлежат бренду, а не ящику: одна библиотека на все площадки
    персоны. Параметром осталась всё же id ящика — у всех вызывающих на руках
    thread.account_id, и заставлять их отдельно доставать бренд незачем.
    """
    query = (
        select(CoffeeScenarioPhoto)\
        .join(Account,
              Account.brand_id == CoffeeScenarioPhoto.brand_id)
        .where(
            Account.id == account_id,
        )
    )
    
    messages = await execute_and_catch_db_error(session.execute(query),
                                                session)
    
    return messages.scalars().all()


async def get_last_non_text_message_by_thread_id(thread_id: int,
                                                 _session: AsyncSession):
    query = (
        select(
            Message,
        )\
        .where(
            Message.thread_id == thread_id
        )\
        .order_by(
            Message.id.desc()
        )\
        .limit(1)
    )

    last_message = await execute_and_catch_db_error(_session.execute(query),
                                                    _session)

    last_message = last_message.scalar_one_or_none()

    return last_message


async def get_comment_notification_by_id(_id: int,
                                         _session: AsyncSession) -> CommentNotification | None:
    query = (
        select(CommentNotification)
        .options(joinedload(CommentNotification.account))
        .where(CommentNotification.id == _id)
    )

    comment = await execute_and_catch_db_error(_session.execute(query),
                                               _session)

    return comment.scalar_one_or_none()