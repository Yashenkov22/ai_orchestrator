from datetime import datetime, timezone
from typing import Literal

from fastapi import (APIRouter,
                     HTTPException,
                     status)

from sqlalchemy import delete, func, select, exists, and_
from sqlalchemy.orm import  aliased, selectinload

from db.queries import (execute_and_catch_db_error,
                        get_account_by_username)

from db.base import (Thread,
                     Account,
                     AdminBrand,
                     Brand,
                     CoffeeScenarioPhoto)

from utils.schemas import (BrandProfilesSchema,
                           CreateCoffeeHomePhotoSchema, CreateCoffeeScenarioPhotoSchema, DetailCofeeScenarioPhotoSchema, PatchAccountSchema,
                           NewAccountSchema, PatchHiddenMarkAccountSchema,
                           PatchInformationAccountSchema,
                           PatchPhotoAccountSchema, PatchUtcZoneAccountSchema, PatchViewNameAccountSchema,
                           UpdateProfileDataSchema,
                           CreateAccountSchema,
                           DetailSocialMediaLinksSchema,
                           EditSocialMediaLinksSchema)
from utils.dependencies import (admin_dependency,
                                arq_dependency,
                                session_dependency)
from utils.scenarios import normalize_social_links
from websocket.redis_listener import publish_admin_rights_changed
from utils.enums import ScenarioPhotoPurposeEnum

from utils.encrypt import encrypt_password
from utils.base import (generate_valid_media_url,
                        utc_timezones)


account_router = APIRouter(tags=['Accounts'],
                           prefix='/account')


# @user_router.post("/new_account")
@account_router.post("/create")
async def create_account(data: CreateAccountSchema,
                         admin: admin_dependency,
                         redis_pool: arq_dependency,
                         session: session_dependency):
    admin_id, is_main_admin = admin

    if not is_main_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    # Ник проверяется в пределах площадки: один и тот же ник в инстаграме и
    # фейсбуке — обычное дело, и схема его теперь разрешает.
    check_account = await get_account_by_username(data.username,
                                                  session,
                                                  platform=data.platform)

    if check_account:
        raise HTTPException(status_code=400,
                            detail='Такая запись уже есть в БД')

    brand = await session.get(Brand, data.brand_id)

    if not brand:
        raise HTTPException(status_code=400,
                            detail='Brand not found')

    insert_data = {
        'username': data.username,
        'password': encrypt_password(data.password),
        'brand_id': data.brand_id,
        'platform': data.platform,
        'created_at': datetime.now(tz=timezone.utc),
        'updated_at': datetime.now(tz=timezone.utc),
    }
    new_account = Account(**insert_data)

    session.add(new_account)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    # У тех, кому выдан этот бренд, прибавился ящик. Их открытые соединения
    # про него ещё не знают: account_ids читаются при подключении, и без
    # этого события события нового ящика до них не дошли бы до
    # переподключения.
    brand_admin_ids = (await execute_and_catch_db_error(
        session.execute(
            select(AdminBrand.admin_id)
            .where(AdminBrand.brand_id == data.brand_id)
        ),
        session
    )).scalars().all()

    for brand_admin_id in brand_admin_ids:
        await publish_admin_rights_changed(redis_pool, brand_admin_id)

    return {
        "id": str(new_account.id),
        "username": new_account.username,
        "insta_id": new_account.insta_id,
        'is_active': new_account.is_active,
        'brand_id': new_account.brand_id,
        'platform': new_account.platform,
    }


# new
# @user_router.get("/accounts")
@account_router.get("/list")
async def get_accounts(admin: admin_dependency,
                       session: session_dependency):
    thread_alias = aliased(Thread)

    admin_id, is_main_admin = admin

    query = (
        select(
            Account,
            func.count(Thread.id),
            exists()
            .where(
                and_(
                    thread_alias.account_id == Account.id,
                    thread_alias.is_unread == True,
                )
            ),
        )
        .outerjoin(Thread, Thread.account_id == Account.id)\
        .group_by(Account.id)
    )

    if admin.account_ids is not None:
        query = query.where(
            Account.id.in_(admin.account_ids),
        )

    result = await execute_and_catch_db_error(session.execute(query),
                                              session)

    users = result.fetchall()
    accounts = []

    accounts = [
        {
            "id": u.id,
            "username": u.view_name or u.username,
            "insta_id": u.insta_id,
            'has_error': -(u.has_error),
            'created_at': u.created_at,
            'updated_at': u.updated_at,
            'is_active': u.is_active,
            'thread_count': thread_count,
            'has_unread': has_unread,
            'brand_id': u.brand_id,
            'brand_name': u.brand.name,
            'platform': u.platform,
            'brand_is_active': u.brand.is_active,
            # Считаем «и» на бэкенде, чтобы фронт не разошёлся с поллингом:
            # тумблер рисуется по is_active, а «работает или молчит» — по
            # effective_active.
            'effective_active': bool(u.is_active and u.brand.is_active),
        }
        for u, thread_count, has_unread in users
    ]
    
    return accounts



@account_router.get("/get_coffee_scenario_photo_list",
                    response_model=list[DetailCofeeScenarioPhotoSchema])
async def create_coffee_scenario_photo(account_id: int,
                                       marker: ScenarioPhotoPurposeEnum,
                                       admin: admin_dependency,
                                       session: session_dependency):
    """Фото аккаунта одного purpose.

    marker — не Literal из двух значений, а то же перечисление, которым
    purpose пишется при создании: список обязан отдавать всё, что ручка
    создания принимает, иначе загруженные фото нельзя увидеть
    (`links` и `after` раньше отдавали 422).
    """
    admin_id, is_main_admin = admin

    if not admin.can_see_account(account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(Account)
        .options(
            selectinload(Account.brand).selectinload(Brand.coffee_photos)
        )
        .where(
            Account.id == account_id,
        )
    )

    res = await execute_and_catch_db_error(
        session.execute(query),
        session
    )

    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')

    photo_list = []
    for photo in account.brand.coffee_photos:
        if photo.purpose == marker:
            photo.media_url = generate_valid_media_url(photo.media_url)
            photo_list.append(photo)

    return photo_list


@account_router.get("/get_social_media_links",
                    response_model=DetailSocialMediaLinksSchema)
async def get_social_media_links(account_id: int,
                                 admin: admin_dependency,
                                 session: session_dependency):
    """Ссылки на соцсети аккаунта — для редактора в админке.

    Форма ответа совпадает с PATCH /set_social_media_links, так что окно
    редактора разбирает оба ответа одним кодом.

    Список отдаётся нормализованным (без пробелов, пустых строк и повторов) —
    ровно в том виде и порядке, в каком он уйдёт собеседнику в подписи.

    Маршрут объявлен выше GET /{account_id}: FastAPI проверяет пути в порядке
    регистрации, и динамический маршрут перехватил бы этот путь, отдав 422.
    """
    admin_id, is_main_admin = admin

    if not admin.can_see_account(account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)

    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')

    return {
        'account_id': account_id,
        'social_media_links': normalize_social_links(account.brand.social_media_links),
    }


# new
# @user_router.get("/accounts/{account_id}",
#                  response_model=NewAccountSchema,
#                  response_model_by_alias=False)
@account_router.get("/brand_profiles",
                    response_model=BrandProfilesSchema,
                    response_model_by_alias=False)
async def get_brand_profiles(account_id: int,
                             admin: admin_dependency,
                             session: session_dependency):
    """Профили, уже привязанные к соседним ящикам того же бренда.

    Нужна кнопке «подсадить существующий профиль» в диалоге привязки: чтобы
    инстаграм и фейсбук одного бренда можно было посадить в один браузер, не
    заводя второй профиль руками.

    Только суперадмин — привязка профиля это управление, как и заведение
    ящика.
    """
    if not admin.is_superadmin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    account = await session.get(Account, account_id)

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found by given account_id')

    siblings = (await execute_and_catch_db_error(
        session.execute(
            select(Account)
            .where(
                Account.brand_id == account.brand_id,
                Account.id != account.id,
                Account.folder_id.isnot(None),
                Account.profile_id.isnot(None),
            )
            .order_by(Account.id)
        ),
        session
    )).scalars().all()

    # Группируем по профилю: на одном профиле может сидеть больше одного
    # соседа, и фронту надо показать всех — оператор должен видеть, к кому
    # именно подсаживается.
    grouped: dict[tuple[str, str], list[Account]] = {}

    for sibling in siblings:
        grouped.setdefault((sibling.folder_id, sibling.profile_id),
                           []).append(sibling)

    profiles = []

    for (folder_id, profile_id), holders in grouped.items():
        same_platform = [h for h in holders if h.platform == account.platform]
        is_current = (folder_id, profile_id) == (account.folder_id,
                                                 account.profile_id)

        if is_current:
            can_share, reason = False, 'Already linked to this account'
        elif same_platform:
            can_share = False
            reason = f'Profile already used by a {account.platform} account'
        else:
            can_share, reason = True, None

        profiles.append({
            'folder_id': folder_id,
            'profile_id': profile_id,
            'accounts': [{
                'id': h.id,
                'username': h.username,
                'view_name': h.view_name,
                'platform': h.platform,
            } for h in holders],
            'is_current': is_current,
            'can_share': can_share,
            'reason': reason,
        })

    current = None

    if account.folder_id and account.profile_id:
        current = {
            'folder_id': account.folder_id,
            'profile_id': account.profile_id,
        }

    return {
        'account_id': account.id,
        'brand_id': account.brand_id,
        'platform': account.platform,
        'current': current,
        'profiles': profiles,
    }


@account_router.get("/{account_id}",
                 response_model=NewAccountSchema,
                 response_model_by_alias=False)
async def get_account_by_id(account_id: int,
                            admin: admin_dependency,
                            session: session_dependency):
    thread_alias = aliased(Thread)

    admin_id, is_main_admin = admin

    if not admin.can_see_account(account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')
    
    query = (
        select(
            Account,
            func.count(Thread.id),
            exists()
            .where(
                and_(
                    thread_alias.account_id == Account.id,
                    thread_alias.is_unread == True,
                )
            ),
        )
        .outerjoin(Thread, Thread.account_id == Account.id)
        .where(
            Account.id == account_id,
        )
        .group_by(Account.id)
    )
    result = await execute_and_catch_db_error(session.execute(query),
                                              session)
    account, thread_count, has_unread = result.one_or_none()

    if account:
        account: Account

        if account.brand.utc:
            utc = {account.brand.utc: utc_timezones.get(account.brand.utc)}
        else:
            utc = None

        account_data =  {
            "id": account.id,
            "username": account.username,
            'view_name': account.view_name,
            "fullname": account.full_name,
            'created_at': account.created_at,
            'utc': utc,
            'updated_at': account.updated_at,
            'photo_url': generate_valid_media_url(account.photo_url),
            'is_active': account.is_active,
            'is_hidden': account.is_hidden,
            'parse_whole_thread_list': account.parse_whole_thread_list,
            'thread_count': thread_count,
            'has_unread': has_unread,
            'has_error': -(account.has_error),
            'information': account.brand.information,
            'folder_id': account.folder_id,
            'profile_id': account.profile_id,
            'brand_id': account.brand_id,
            'brand_name': account.brand.name,
            'platform': account.platform,
            'brand_is_active': account.brand.is_active,
            'effective_active': bool(account.is_active
                                     and account.brand.is_active),
        }

        return account_data
    

# @user_router.patch("/update_profile_data_by_account")
@account_router.patch("/update_profile_data")
async def update_profile_data_by_account(data: UpdateProfileDataSchema,
                                         admin: admin_dependency,
                                         session: session_dependency):
    admin_id, is_main_admin = admin

    if not is_main_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    account_query = (
        select(Account)\
        .where(
            Account.id == data.account_id,
        )
    )

    res = await execute_and_catch_db_error(session.execute(account_query),
                                           session)
    
    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found by given account_id')
    
    # Профиль разрешено делить ящикам одного бренда: инстаграм и фейсбук
    # одной персоны могут жить в одном браузере разными вкладками. Раньше
    # любая занятость профиля запрещала привязку — именно это и мешало.
    #
    # Два ограничения остаются:
    #   1. Чужой бренд — никогда. Это две разные персоны в одной сессии.
    #   2. Та же площадка — никогда. Два инстаграма в одном браузерном
    #      профиле не уживутся: вторая сессия выбьет первую.
    check_query = (
        select(Account)
        .where(
            and_(
                Account.folder_id == data.folder_id,
                Account.profile_id == data.profile_id,
                Account.id != data.account_id,
            )
        )
    )
    holders_res = await execute_and_catch_db_error(session.execute(check_query),
                                                   session)

    holders = holders_res.scalars().all()

    foreign = [h for h in holders if h.brand_id != account.brand_id]

    if foreign:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail='This profile is linked to an account of another brand')

    same_platform = [h for h in holders if h.platform == account.platform]

    if same_platform:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f'This profile is already used by a {account.platform} '
                   f'account of this brand')

    account.folder_id = data.folder_id
    account.profile_id = data.profile_id

    try:
        await execute_and_catch_db_error(session.commit(),
                                        session,
                                        with_rollback=True)
        
        return {
            'status': 'success',
            'detail': 'Profile successfully linked',
        }

    except Exception as ex:
        print(ex)
        raise


# @user_router.patch("/accounts")
@account_router.patch("/update_active_status")
async def get_account_by_id(data: PatchAccountSchema,
                            admin: admin_dependency,
                            session: session_dependency):
    admin_id, is_main_admin = admin

    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')
    
    has_edit = False

    if account.is_active != data.is_active:
        account.is_active = data.is_active
        has_edit = True

    if not has_edit:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail='Nothing change')
    else:
        await execute_and_catch_db_error(session.commit(),
                                         session,
                                         with_rollback=True)
        return {
            'status': 'success',
        }

# @user_router.patch("/set_account_information")
@account_router.patch("/set_information")
async def set_account_information(data: PatchInformationAccountSchema,
                                  admin: admin_dependency,
                                  session: session_dependency):
    admin_id, is_main_admin = admin

    if not is_main_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')
    
    has_edit = False

    if account.brand.information != data.information:
        account.brand.information = data.information
        has_edit = True

    if not has_edit:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail='Nothing change')
    else:
        await execute_and_catch_db_error(session.commit(),
                                         session,
                                         with_rollback=True)
        return {
            'status': 'success',
        }
    
# @user_router.patch("/set_account_photo")
@account_router.patch("/set_photo")
async def set_photo_information(data: PatchPhotoAccountSchema,
                                admin: admin_dependency,
                                session: session_dependency):
    admin_id, is_main_admin = admin

    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')
    
    account.photo_url = data.media_url

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    return {
        'status': 'success',
    }


@account_router.patch("/set_view_name")
async def set_view_name(data: PatchViewNameAccountSchema,
                        admin: admin_dependency,
                        session: session_dependency):
    admin_id, is_main_admin = admin

    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')
    
    account.view_name = data.view_name

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    return {
        'status': 'success',
    }


@account_router.patch("/set_utc_timezone")
async def set_view_name(data: PatchUtcZoneAccountSchema,
                        admin: admin_dependency,
                        session: session_dependency):
    admin_id, is_main_admin = admin

    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')

    # utc = utc_timezones.get(data.utc)
    
    account.brand.utc = data.utc

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    return {
        'account_id': data.account_id,
        'utc': account.brand.utc,
    }


@account_router.patch("/edit_hidden_mark")
async def edit_hidden_mark_by_account_id(data: PatchHiddenMarkAccountSchema,
                        admin: admin_dependency,
                        session: session_dependency):
    admin_id, is_main_admin = admin

    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')
    
    account.is_hidden = not account.is_hidden

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    return {
        'account_id': account.id,
        'is_hidden': account.is_hidden,
    }


@account_router.patch("/edit_full_parse_by_account_id")
async def edit_hidden_mark_by_account_id(data: PatchHiddenMarkAccountSchema,
                        admin: admin_dependency,
                        session: session_dependency):
    admin_id, is_main_admin = admin

    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')
    
    account.parse_whole_thread_list = not account.parse_whole_thread_list

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    return {
        'account_id': account.id,
        'parse_whole_thread_list': account.parse_whole_thread_list,
    }


@account_router.post("/create_coffee_scenario_photo")
async def create_coffee_scenario_photo(data: CreateCoffeeScenarioPhotoSchema,
                                       admin: admin_dependency,
                                       session: session_dependency):
    admin_id, is_main_admin = admin

    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')
    
    # account.photo_url = data.media_url
    insert_data = {
        # Фото принадлежит бренду: одна библиотека на все площадки персоны.
        # В теле запроса по-прежнему account_id — фронт не переписываем.
        'brand_id': account.brand_id,
        'media_url': data.media_url,
        'purpose': data.purpose,
        'name': data.name,
        'description': data.description,
    }

    scenario_photo = CoffeeScenarioPhoto(**insert_data)

    session.add(scenario_photo)

    await execute_and_catch_db_error(session.flush(),
                                     session,
                                     with_rollback=True)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    return {
        'id': scenario_photo.id,
        'purpose': scenario_photo.purpose,
        'media_url': generate_valid_media_url(scenario_photo.media_url),
    }


@account_router.post("/create_coffee_home_photo")
async def create_coffee_home_photo(data: CreateCoffeeHomePhotoSchema,
                                       admin: admin_dependency,
                                       session: session_dependency):
    admin_id, is_main_admin = admin

    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)
    
    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')
    
    # account.photo_url = data.media_url
    insert_data = {
        # Фото принадлежит бренду: одна библиотека на все площадки персоны.
        # В теле запроса по-прежнему account_id — фронт не переписываем.
        'brand_id': account.brand_id,
        'media_url': data.media_url,
        'purpose': data.purpose,
        'name': data.name,
        'description': data.description,
    }

    scenario_photo = CoffeeScenarioPhoto(**insert_data)

    session.add(scenario_photo)

    await execute_and_catch_db_error(session.flush(),
                                     session,
                                     with_rollback=True)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)
    return {
        'id': scenario_photo.id,
        'purpose': scenario_photo.purpose,
        'media_url': generate_valid_media_url(scenario_photo.media_url),
        'name': scenario_photo.name,
        'description': scenario_photo.description,
    }



@account_router.delete("/delete_coffee_scenario_photo")
async def delete_coffee_scenario_photo(photo_id: int,
                                     admin: admin_dependency,
                                     session: session_dependency):
    admin_id, is_main_admin = admin
    
    delete_query = (
        delete(
            CoffeeScenarioPhoto
        )\
        .where(
            CoffeeScenarioPhoto.id == photo_id
        )
    )

    await execute_and_catch_db_error(session.execute(delete_query),
                                     session)
    
    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)


@account_router.patch("/set_social_media_links",
                      response_model=DetailSocialMediaLinksSchema)
async def set_social_media_links(data: EditSocialMediaLinksSchema,
                                 admin: admin_dependency,
                                 session: session_dependency):
    """Ссылки на соцсети аккаунта — источник для подписи link-сценария.

    Список ссылок без названий соцсетей. Порядок элементов важен: в каком
    порядке пришли — в таком уйдут в сообщение. Схему http(s) проверяет
    схема запроса: битая ссылка уходит живому человеку в директ.
    Полная замена списка, а не дополнение: пустой список стирает ссылки.
    """
    admin_id, is_main_admin = admin

    if not admin.can_see_account(data.account_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    query = (
        select(
            Account
        )\
        .where(
            Account.id == data.account_id
        )
    )

    res = await execute_and_catch_db_error(session.execute(query),
                                           session)

    account: Account = res.scalar_one_or_none()

    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Account not found')

    account.brand.social_media_links = data.social_media_links

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {
        'account_id': data.account_id,
        'social_media_links': account.brand.social_media_links,
    }
