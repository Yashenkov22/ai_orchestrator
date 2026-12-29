"""Ручки бренда — персоны, от имени которой ведётся переписка.

Бренд держит то, что не зависит от площадки: текст для промпта, таймзону,
ссылки на соцсети и библиотеку фото для сценариев. Ящики (Account) — это
логины площадок; их ручки остались в accounts.py.

Старые адреса /account/set_information, /account/set_utc_timezone,
/account/*_social_media_links и /account/*coffee*photo* продолжают работать:
они принимают account_id и сами находят бренд. Снимать их можно только после
того, как фронт перейдёт сюда.

Права: бренд либо выдан админу (таблица admin_brands), либо нет. Частичного
доступа не бывает — выдан бренд, выданы все его ящики, нынешние и будущие.
Суперадмин видит всё. Управление — создание бренда, заведение ящика, выдача
доступов — только суперадмин.
"""

from datetime import datetime, timezone

from fastapi import (APIRouter,
                     HTTPException,
                     status)

from sqlalchemy import and_, delete, exists, func, select
from sqlalchemy.orm import aliased, selectinload

from db.base import (Account, Admin, AdminBrand, Brand,
                     CoffeeScenarioPhoto, Thread)
from db.queries import execute_and_catch_db_error

from utils.base import (generate_valid_media_url,
                        utc_timezones)
from utils.dependencies import (admin_dependency,
                                arq_dependency,
                                session_dependency)
from utils.enums import ScenarioPhotoPurposeEnum
from utils.scenarios import normalize_social_links
from utils.schemas import (BrandAccountSchema,
                           BrandListItemSchema,
                           CreateBrandCoffeeHomePhotoSchema,
                           CreateBrandCoffeePhotoSchema,
                           CreateBrandSchema,
                           DetailBrandSchema,
                           DetailBrandSocialMediaLinksSchema,
                           DetailCofeeScenarioPhotoSchema,
                           EditBrandSocialMediaLinksSchema,
                           PatchBrandActiveStatusSchema,
                           PatchBrandInformationSchema,
                           PatchBrandUtcZoneSchema,
                           SetBrandAdminsSchema)

from websocket.redis_listener import publish_admin_rights_changed


brand_router = APIRouter(tags=['Brands'],
                         prefix='/brand')


def _require_superadmin(admin) -> None:
    if not admin.is_superadmin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')


async def _get_brand_or_404(brand_id: int,
                            admin,
                            session) -> Brand:
    """Бренд с проверкой доступа.

    404 раньше 403: отвечать «нет прав» на несуществующий бренд — значит
    подсказывать, какие id существуют.
    """
    brand = await session.get(Brand, brand_id)

    if not brand:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Brand not found')

    if not admin.can_see_brand(brand_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail='Dont have permissions')

    return brand


async def _brand_admin_ids(brand_id: int, session) -> list[int]:
    return (await execute_and_catch_db_error(
        session.execute(
            select(AdminBrand.admin_id)
            .where(AdminBrand.brand_id == brand_id)
            .order_by(AdminBrand.admin_id)
        ),
        session
    )).scalars().all()


# ---- создание ----

@brand_router.post("/create")
async def create_brand(data: CreateBrandSchema,
                       admin: admin_dependency,
                       session: session_dependency):
    """Завести бренд. Только суперадмин."""
    _require_superadmin(admin)

    brand = Brand(name=data.name,
                  is_active=True,
                  created_at=datetime.now(tz=timezone.utc))

    session.add(brand)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {
        'id': brand.id,
        'name': brand.name,
        'is_active': brand.is_active,
    }


# ---- список ----
# Статические маршруты объявлены выше GET /{brand_id}: FastAPI проверяет пути
# в порядке регистрации, и динамический перехватил бы их, отдав 422.

@brand_router.get("/list",
                  response_model=list[BrandListItemSchema])
async def get_brands(admin: admin_dependency,
                     session: session_dependency):
    """Бренды с вложенными ящиками — дерево для экрана аккаунтов.

    Ящики вложены намеренно: иначе фронт рисовал бы дерево запросом на
    каждый бренд.
    """
    brands_query = select(Brand).order_by(Brand.id)

    if admin.brand_ids is not None:
        brands_query = brands_query.where(Brand.id.in_(admin.brand_ids))

    brands = (await execute_and_catch_db_error(session.execute(brands_query),
                                               session)).scalars().all()

    if not brands:
        return []

    thread_alias = aliased(Thread)

    accounts_query = (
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
        .where(Account.brand_id.in_([brand.id for brand in brands]))
        .group_by(Account.id)
        .order_by(Account.id)
    )

    rows = (await execute_and_catch_db_error(session.execute(accounts_query),
                                             session)).fetchall()

    by_brand: dict[int, list[BrandAccountSchema]] = {}
    threads_by_brand: dict[int, int] = {}
    unread_by_brand: dict[int, bool] = {}

    for account, thread_count, has_unread in rows:
        by_brand.setdefault(account.brand_id, []).append(
            BrandAccountSchema(
                id=account.id,
                platform=account.platform,
                username=account.username,
                view_name=account.view_name,
                is_active=account.is_active,
                # Считаем «и» на бэкенде, чтобы фронт не расходился с
                # поллингом: тумблер рисуется по is_active, а «работает или
                # молчит» — по effective_active.
                effective_active=bool(account.is_active
                                      and account.brand.is_active),
                # Честный bool, в отличие от -(has_error) в старом
                # GET /account/list: новая ручка не наследует ту странность.
                has_error=bool(account.has_error),
                thread_count=thread_count,
                has_unread=bool(has_unread),
            )
        )
        threads_by_brand[account.brand_id] = (
            threads_by_brand.get(account.brand_id, 0) + thread_count
        )
        unread_by_brand[account.brand_id] = (
            unread_by_brand.get(account.brand_id, False) or bool(has_unread)
        )

    return [
        BrandListItemSchema(
            id=brand.id,
            name=brand.name,
            is_active=brand.is_active,
            account_count=len(by_brand.get(brand.id, ())),
            thread_count=threads_by_brand.get(brand.id, 0),
            has_unread=unread_by_brand.get(brand.id, False),
            accounts=by_brand.get(brand.id, []),
        )
        for brand in brands
    ]


# ---- ссылки на соцсети ----

@brand_router.get("/get_social_media_links",
                  response_model=DetailBrandSocialMediaLinksSchema)
async def get_brand_social_media_links(brand_id: int,
                                       admin: admin_dependency,
                                       session: session_dependency):
    """Ссылки бренда — для редактора в админке.

    Список отдаётся нормализованным (без пробелов, пустых строк и повторов) —
    ровно в том виде и порядке, в каком он уйдёт собеседнику в подписи.
    """
    brand = await _get_brand_or_404(brand_id, admin, session)

    return {
        'brand_id': brand.id,
        'social_media_links': normalize_social_links(brand.social_media_links),
    }


# ---- фото сценариев ----

@brand_router.get("/get_coffee_scenario_photo_list",
                  response_model=list[DetailCofeeScenarioPhotoSchema])
async def get_brand_coffee_scenario_photo_list(brand_id: int,
                                               marker: ScenarioPhotoPurposeEnum,
                                               admin: admin_dependency,
                                               session: session_dependency):
    """Фото бренда одного purpose.

    Библиотека общая для всех ящиков бренда: одно и то же фото уходит и из
    инстаграма, и из фейсбука, заливать дважды не нужно.
    """
    await _get_brand_or_404(brand_id, admin, session)

    query = (
        select(CoffeeScenarioPhoto)
        .where(
            CoffeeScenarioPhoto.brand_id == brand_id,
            CoffeeScenarioPhoto.purpose == marker,
        )
        .order_by(CoffeeScenarioPhoto.id)
    )

    photos = (await execute_and_catch_db_error(session.execute(query),
                                               session)).scalars().all()

    for photo in photos:
        photo.media_url = generate_valid_media_url(photo.media_url)

    return photos


@brand_router.post("/create_coffee_scenario_photo")
async def create_brand_coffee_scenario_photo(data: CreateBrandCoffeePhotoSchema,
                                             admin: admin_dependency,
                                             session: session_dependency):
    await _get_brand_or_404(data.brand_id, admin, session)

    scenario_photo = CoffeeScenarioPhoto(
        brand_id=data.brand_id,
        media_url=data.media_url,
        purpose=data.purpose,
        name=data.name,
        description=data.description,
    )

    session.add(scenario_photo)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {
        'id': scenario_photo.id,
        'purpose': scenario_photo.purpose,
        'media_url': generate_valid_media_url(scenario_photo.media_url),
    }


@brand_router.post("/create_coffee_home_photo")
async def create_brand_coffee_home_photo(data: CreateBrandCoffeeHomePhotoSchema,
                                         admin: admin_dependency,
                                         session: session_dependency):
    await _get_brand_or_404(data.brand_id, admin, session)

    scenario_photo = CoffeeScenarioPhoto(
        brand_id=data.brand_id,
        media_url=data.media_url,
        purpose=data.purpose,
        name=data.name,
        description=data.description,
    )

    session.add(scenario_photo)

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


@brand_router.delete("/delete_coffee_scenario_photo")
async def delete_brand_coffee_scenario_photo(photo_id: int,
                                             admin: admin_dependency,
                                             session: session_dependency):
    """Удалить фото. Права проверяются по бренду-владельцу.

    Старая ручка /account/delete_coffee_scenario_photo прав не проверяла
    вовсе — здесь это исправлено.
    """
    photo = await session.get(CoffeeScenarioPhoto, photo_id)

    if not photo:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Photo not found')

    await _get_brand_or_404(photo.brand_id, admin, session)

    await session.delete(photo)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {'status': 'success'}


# ---- правка полей ----

@brand_router.patch("/update_active_status")
async def update_brand_active_status(data: PatchBrandActiveStatusSchema,
                                     admin: admin_dependency,
                                     session: session_dependency):
    """Рубильник на весь бренд.

    Собственные is_active ящиков не трогаются намеренно: иначе при обратном
    включении бренда оживут и те, что были выключены точечно. Ящик работает,
    когда включены оба флага, — это считает active_accounts_query.
    """
    brand = await _get_brand_or_404(data.brand_id, admin, session)

    if brand.is_active == data.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail='Nothing change')

    brand.is_active = data.is_active

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {
        'brand_id': brand.id,
        'is_active': brand.is_active,
    }


@brand_router.patch("/set_information")
async def set_brand_information(data: PatchBrandInformationSchema,
                                admin: admin_dependency,
                                session: session_dependency):
    brand = await _get_brand_or_404(data.brand_id, admin, session)

    if brand.information == data.information:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail='Nothing change')

    brand.information = data.information

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {
        'brand_id': brand.id,
        'information': brand.information,
    }


@brand_router.patch("/set_utc_timezone")
async def set_brand_utc_timezone(data: PatchBrandUtcZoneSchema,
                                 admin: admin_dependency,
                                 session: session_dependency):
    brand = await _get_brand_or_404(data.brand_id, admin, session)

    if data.utc not in utc_timezones:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f'Unknown timezone "{data.utc}"')

    brand.utc = data.utc

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {
        'brand_id': brand.id,
        'utc': brand.utc,
    }


@brand_router.patch("/set_social_media_links",
                    response_model=DetailBrandSocialMediaLinksSchema)
async def set_brand_social_media_links(data: EditBrandSocialMediaLinksSchema,
                                       admin: admin_dependency,
                                       session: session_dependency):
    brand = await _get_brand_or_404(data.brand_id, admin, session)

    brand.social_media_links = data.social_media_links

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    return {
        'brand_id': brand.id,
        'social_media_links': brand.social_media_links,
    }


@brand_router.patch("/set_admins")
async def set_brand_admins(data: SetBrandAdminsSchema,
                           admin: admin_dependency,
                           redis_pool: arq_dependency,
                           session: session_dependency):
    """Кому выдан бренд. Только суперадмин.

    Передаётся полный список, а не дельта: пустой отзывает у всех.

    Суперадминов в список класть нельзя — у них права на всё и без записи,
    а строка для них только расходилась бы с этим фактом.

    После правки каждому затронутому админу — и тем, кому выдали, и тем, у
    кого отобрали, — уходит admin.rights_changed. Без него открытое
    соединение доживало бы со старыми правами до переподключения.
    """
    _require_superadmin(admin)

    brand = await session.get(Brand, data.brand_id)

    if not brand:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail='Brand not found')

    wanted = set(data.admin_ids)

    if wanted:
        rows = (await execute_and_catch_db_error(
            session.execute(
                select(Admin.id, Admin.is_superadmin)
                .where(Admin.id.in_(wanted))
            ),
            session
        )).all()

        found = {admin_id for admin_id, _ in rows}
        missing = wanted - found

        if missing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f'Admins not found: {sorted(missing)}')

        supers = sorted(admin_id for admin_id, is_super in rows if is_super)

        if supers:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f'Superadmins already have access: {supers}')

    current = set(await _brand_admin_ids(data.brand_id, session))

    to_add = wanted - current
    to_remove = current - wanted

    if not to_add and not to_remove:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail='Nothing change')

    if to_remove:
        await execute_and_catch_db_error(
            session.execute(
                delete(AdminBrand).where(
                    AdminBrand.brand_id == data.brand_id,
                    AdminBrand.admin_id.in_(to_remove),
                )
            ),
            session
        )

    for admin_id in sorted(to_add):
        session.add(AdminBrand(admin_id=admin_id,
                               brand_id=data.brand_id,
                               created_at=datetime.now(tz=timezone.utc)))

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    for admin_id in sorted(to_add | to_remove):
        await publish_admin_rights_changed(redis_pool, admin_id)

    return {
        'brand_id': data.brand_id,
        'admin_ids': sorted(wanted),
        'added': sorted(to_add),
        'removed': sorted(to_remove),
    }


# ---- деталь ----
# Динамический маршрут объявлен последним, иначе он перехватил бы /list и
# остальные статические пути.

@brand_router.get("/{brand_id}",
                  response_model=DetailBrandSchema)
async def get_brand_by_id(brand_id: int,
                          admin: admin_dependency,
                          session: session_dependency):
    """Карточка бренда: всё, что правится на ней."""
    brand = await _get_brand_or_404(brand_id, admin, session)

    account_count = (await execute_and_catch_db_error(
        session.execute(
            select(func.count(Account.id)).where(Account.brand_id == brand_id)
        ),
        session
    )).scalar() or 0

    if brand.utc:
        utc = {brand.utc: utc_timezones.get(brand.utc)}
    else:
        utc = None

    return {
        'id': brand.id,
        'name': brand.name,
        'is_active': brand.is_active,
        'information': brand.information,
        'utc': utc,
        'social_media_links': normalize_social_links(brand.social_media_links),
        'ai_model_id': brand.ai_model_id,
        'created_at': brand.created_at,
        'account_count': account_count,
        'admin_ids': await _brand_admin_ids(brand_id, session),
    }
