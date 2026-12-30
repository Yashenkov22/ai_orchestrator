import re
import pytz
import aiohttp
import asyncio
import base64

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from urllib.parse import urlparse, parse_qs, unquote

from lingua import  Language

from passlib.context import CryptContext

from sqlalchemy.ext.asyncio import AsyncSession

from playwright.async_api import async_playwright

from config import ADMIN_URL, LIMIT_FOR_RAW_LOG_MESSAGES, X_TOKEN, VISION_BROWSER_HOST, VISION_BROWSER_PORT, TRANSLATOR_LINK
from db.base import Message
# from db.queries import get_new_thread_messages
# from utils.ai import ai_extract_user_info, generate_thread_context


INSTA_URL_PREFIX = 'https://www.instagram.com/'

# Сколько ждём отклика от браузера профиля при подключении по CDP.
#
# Своего значения playwright тут не просит, а его собственное —
# DEFAULT_PLAYWRIGHT_LAUNCH_TIMEOUT_IN_MILLISECONDS, то есть три минуты.
# Для запуска браузера это разумно, для подключения к уже работающему —
# нет: заклинивший профиль принимает сокет девтулзов и молчит, и задача
# стоит три минуты, а с перезапросом порта — шесть. У воркера отправки
# max_jobs = 10, так что десяток задач могут висеть впустую. Живой
# профиль отвечает за доли секунды, мёртвый не ответит и за час, так что
# сорока пяти секунд хватает с запасом, а цена ошибки падает в четыре
# раза.
CDP_CONNECT_TIMEOUT_MS = 45_000

# Во сколько обходится одно нажатие клавиши сверх задержки между ними:
# keydown, keypress, input и keyup идут по CDP туда и обратно. Нужны при
# расчёте бюджета на посимвольный набор: задержка — это пауза МЕЖДУ
# нажатиями, а не их полная стоимость.
CDP_KEYSTROKE_OVERHEAD_MS = 60

# Постоянная добавка к тому же бюджету: фокус, перерисовка, первый отклик.
TYPE_SLACK_MS = 10_000

# PREFIX_SYSTEM_PROMPT = 'Загружаю тебе полное описания личности. Теперь ты - эта личность. Думай как она, отвечай как она. Ни в коем случае не выдавай, что ты ИИ!!!'
PREFIX_SYSTEM_PROMPT = 'I am uploading a complete personality profile to you. You are now that person. Think like them and respond like them. Under no circumstances should you reveal that you are an AI.'


utc_timezones = {
    "Africa/Cairo": "UTC+02:00",
    "Africa/Johannesburg": "UTC+02:00",
    "Africa/Lagos": "UTC+01:00",
    "Africa/Nairobi": "UTC+03:00",
    "America/Anchorage": "UTC-09:00",
    "America/Argentina/Buenos_Aires": "UTC-03:00",
    "America/Bogota": "UTC-05:00",
    "America/Caracas": "UTC-04:00",
    "America/Chicago": "UTC-06:00",
    "America/Denver": "UTC-07:00",
    "America/Halifax": "UTC-04:00",
    "America/Los_Angeles": "UTC-08:00",
    "America/Mexico_City": "UTC-06:00",
    "America/New_York": "UTC-05:00",
    "America/Noronha": "UTC-02:00",
    "America/Phoenix": "UTC-07:00",
    "America/Santiago": "UTC-03:00",
    "America/Sao_Paulo": "UTC-03:00",
    "America/St_Johns": "UTC-03:30",
    "Asia/Bangkok": "UTC+07:00",
    "Asia/Dhaka": "UTC+06:00",
    "Asia/Dubai": "UTC+04:00",
    "Asia/Kabul": "UTC+04:30",
    "Asia/Karachi": "UTC+05:00",
    "Asia/Kathmandu": "UTC+05:45",
    "Asia/Kolkata": "UTC+05:30",
    "Asia/Shanghai": "UTC+08:00",
    "Asia/Singapore": "UTC+08:00",
    "Asia/Tashkent": "UTC+05:00",
    "Asia/Tehran": "UTC+03:30",
    "Asia/Tokyo": "UTC+09:00",
    "Asia/Yangon": "UTC+06:30",
    "Atlantic/Azores": "UTC-01:00",
    "Atlantic/Cape_Verde": "UTC-01:00",
    "Atlantic/Reykjavik": "UTC+00:00",
    "Atlantic/South_Georgia": "UTC-02:00",
    "Australia/Adelaide": "UTC+10:30",
    "Australia/Brisbane": "UTC+10:00",
    "Australia/Darwin": "UTC+09:30",
    "Australia/Eucla": "UTC+08:45",
    "Australia/Lord_Howe": "UTC+11:00",
    "Australia/Sydney": "UTC+11:00",
    "Etc/GMT+12": "UTC-12:00",
    "Europe/Berlin": "UTC+01:00",
    "Europe/Istanbul": "UTC+03:00",
    "Europe/Kyiv": "UTC+02:00",
    "Europe/London": "UTC+00:00",
    "Europe/Moscow": "UTC+03:00",
    "Europe/Paris": "UTC+01:00",
    "Pacific/Auckland": "UTC+13:00",
    "Pacific/Chatham": "UTC+13:45",
    "Pacific/Fiji": "UTC+12:00",
    "Pacific/Honolulu": "UTC-10:00",
    "Pacific/Kiritimati": "UTC+14:00",
    "Pacific/Marquesas": "UTC-09:30",
    "Pacific/Norfolk": "UTC+12:00",
    "Pacific/Noumea": "UTC+11:00",
    "Pacific/Pago_Pago": "UTC-11:00",
    "Pacific/Tongatapu": "UTC+13:00",
}


# def count_tokens(text: str, encoding_name: str = "o200k_base") -> int:
#     encoding = tiktoken.get_encoding(encoding_name)
#     return len(encoding.encode(text))

# AVAILABLE_LANGUAGES = {
#     Language.RUSSIAN: "rus_Cyrl",
#     Language.ENGLISH: "eng_Latn",
#     Language.SPANISH: "spa_Latn",
#     Language.ARABIC: "arb_Arab",
#     Language.FRENCH: "fra_Latn",
#     Language.PORTUGUESE: "por_Latn",
#     Language.UKRAINIAN: "ukr_Cyrl",
#     Language.BELARUSIAN: "bel_Cyrl",
#     Language.CHINESE: "zho_Hans",
#     Language.ITALIAN: "ita_Latn",
#     Language.HINDI: "hin_Deva",
# }

# AVAILABLE_LANGUAGES = {
#     Language.RUSSIAN: "ru",
#     Language.ENGLISH: "en",
#     Language.SPANISH: "es",
#     Language.ARABIC: "ar",
#     Language.FRENCH: "fr",
#     Language.PORTUGUESE: "pt",
#     Language.UKRAINIAN: "uk",
#     Language.BELARUSIAN: "be",
#     Language.CHINESE: "zh",
#     Language.ITALIAN: "it",
#     Language.HINDI: "hi",
# }

# {
#     1: 'Узнай у собеседника, сможет ли он прислать тебе фото',
#     2: 'Если да - узнать куда ему будет удобно отправить. Если нет - напиши ответ, исходя из переписки. Конец сценария',
#     3: 'Если шаг 2 выполенен - отправь фото с благодарностью. Конец сценария',
# }

# {
#     1: {
#         'action': 'Узнай у собеседника, сможет ли он прислать тебе фото',
#         'status': '',
#         'result': '',
#     },
#     2: {
#         'action': 'Если да - узнать куда ему будет удобно отправить. Если нет - напиши ответ, исходя из переписки. Конец сценария',
#         'status': '',
#         'result': '',
#     },
#     3: {
#         'action': 'Если шаг 2 выполенен - отправь фото с благодарностью. Конец сценария',
#         'status': '',
#         'result': '',
#     },
# }


LANGUAGE_LIST = [
  "Afrikaans",
  "Arabic",
  "Bengali",
  "Bulgarian",
  "Cantonese",
  "Chinese",
  "Croatian",
  "Czech",
  "Danish",
  "Dutch",
  "English",
  "Finnish",
  "Filipino",
  "French",
  "German",
  "Greek",
  "Gujarati",
  "Hebrew",
  "Hindi",
  "Hungarian",
  "Indonesian",
  "Italian",
  "Japanese",
  "Kannada",
  "Korean",
  "Malay",
  "Malayalam",
  "Marathi",
  "Nigerian Pidgin",
  "Norwegian",
  "Odia",
  "Persian",
  "Polish",
  "Portuguese",
  "Punjabi",
  "Romanian",
  "Russian",
  "Serbian",
  "Slovak",
  "Spanish",
  "Swahili",
  "Swedish",
  "Tamil",
  "Telugu",
  "Thai",
  "Turkish",
  "Ukrainian",
  "Urdu",
  "Vietnamese",
  "Zulu"
]


moscow_tz = pytz.timezone('Europe/Moscow')


pwd_context = CryptContext(
    schemes=["argon2"],
    deprecated="auto"
)

RATIO_LIMIT = 0.3
RATIO_LEN_LIMIT = 4


def russian_ratio(text):
    letters = [c for c in text if c.isalpha()]

    if not letters:
        return 0

    russian = sum('А' <= c <= 'я' or c in 'Ёё' for c in letters)
    return russian / len(letters)


def generate_valid_media_url(url: str | None):
    if url is not None and not url.startswith('http'):
        url = f'{ADMIN_URL}/{url}'

    if isinstance(url, str):
        url = url.replace('./','')

    if isinstance(url, str):
        url = url.replace('/srv','')

    return url



def generate_valid_insta_url(username: str | None):
    if username is not None:
        username = f'{INSTA_URL_PREFIX}{username}'
    
    return username


async def get_vision_folder_list(_timeout: int = 10):
    timeout = aiohttp.ClientTimeout(connect=_timeout,
                                    sock_connect=_timeout,
                                    sock_read=_timeout)
    headers = {
    'X-Token': X_TOKEN,
    'Content-Type': 'application/json',
    }
    url = 'https://api.browser.vision/api/v1/folders' 
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url=url,
                                   headers=headers) as response:
            # response = await session.get(xml_url,
            #                              headers=headers,
            #                              timeout=_timeout)
                # content_type = response.headers.get('Content-Type', '').lower()
                _response = await response.json()
        
        print('FOLDER LIST', _response)
        return _response
    except Exception as ex:
        print(ex)
        raise


async def dismiss_notifications_popup(page):
    """Закрывает popup с запросом уведомлений"""
    dismiss_texts = [
        'ไม่ใช่ตอนนี้',   # тайский
        'Not Now',          # английский
        'Не сейчас',        # русский
        'Jetzt nicht',      # немецкий
    ]
    for text in dismiss_texts:
        try:
            btn = page.get_by_role('button', name=text)
            if await btn.is_visible():
                await btn.click()
                print(f"Notifications popup dismissed ({text})")
                return
        except Exception:
            continue


async def get_folder_profiles(folder_id: str,
                              _timeout: int = 5):
    timeout = aiohttp.ClientTimeout(connect=_timeout,
                                    sock_connect=_timeout,
                                    sock_read=_timeout)
    headers = {
    'X-Token': X_TOKEN,
    'Content-Type': 'application/json',
    }
    url = f'https://api.browser.vision/api/v1/folders/{folder_id}/profiles' 
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url=url,
                                   headers=headers,
                                timeout=timeout) as response:
            # response = await session.get(xml_url,
            #                              headers=headers,
            #                              timeout=_timeout)
                # content_type = response.headers.get('Content-Type', '').lower()
                _response = await response.json()
        
        print('FOLDER PROFILES', _response)
        return _response
    except Exception as ex:
        print(ex)
        raise


async def get_active_profiles():
    headers = {
    'X-Token': X_TOKEN,
    'Content-Type': 'application/json',
    }
    url = f'http://{VISION_BROWSER_HOST}:{VISION_BROWSER_PORT}/list'
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url=url,
                                   headers=headers) as response:
            # response = await session.get(xml_url,
            #                              headers=headers,
            #                              timeout=_timeout)
                # content_type = response.headers.get('Content-Type', '').lower()
                _response = await response.json()
        
        # print('FOLDER LIST', _response)
        return _response
    except Exception as ex:
        print(ex)
        raise



async def try_start_profile(folder_id: str,
                            profile_id: str):
    headers = {
    'X-Token': X_TOKEN,
    'Content-Type': 'application/json',
    }
    url = f'http://{VISION_BROWSER_HOST}:{VISION_BROWSER_PORT}/start/{folder_id}/{profile_id}'
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url=url,
                                   headers=headers) as response:
            # response = await session.get(xml_url,
            #                              headers=headers,
            #                              timeout=_timeout)
                # content_type = response.headers.get('Content-Type', '').lower()
                _response = await response.json()
                # print('START STATUS -> ',response.status)
                # print('START RESULT -> ', _response)
        
        # print('FOLDER LIST', _response)
        return _response
    except Exception as ex:
        print(ex)
        raise


async def try_get_profile_port(folder_id: str,
                               profile_id: str):
    actived_profile = await try_start_profile(folder_id,
                                              profile_id)
    
    print(actived_profile)
    
    return actived_profile.get('port')


async def try_stop_profile(folder_id: str,
                           profile_id: str):
    headers = {
    'X-Token': X_TOKEN,
    'Content-Type': 'application/json',
    }
    url = f'http://{VISION_BROWSER_HOST}:{VISION_BROWSER_PORT}/stop/{folder_id}/{profile_id}'
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url=url,
                                   headers=headers) as response:
            # response = await session.get(xml_url,
            #                              headers=headers,
            #                              timeout=_timeout)
                # content_type = response.headers.get('Content-Type', '').lower()
                _response = await response.json()
                # print('STOP STATUS -> ',response.status)
                # print('STOP RESULT -> ', _response)
        
        # print('FOLDER LIST', _response)
        return _response
    except Exception as ex:
        print(ex)
        raise


async def cleanup_pages(context):
    """Закрыть все вкладки во всех контекстах браузера профиля."""
    for page in list(context.pages[1:]):
        try:
            await page.close()
            await asyncio.sleep(1)
        except Exception as e:
            print(f"[cleanup] failed to close {page.url}: {e!r}")


async def try_connect_to_main_instagram_page(profile_port: int):
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(
                f'http://{VISION_BROWSER_HOST}:{profile_port}',
                timeout=CDP_CONNECT_TIMEOUT_MS)
            print(f"CONNECTED ON {profile_port} PORT")

            context = browser.contexts[0] if browser.contexts else await browser.new_context()

            await cleanup_pages(context)

            if len(context.pages) == 0:
                page = await context.new_page()

            return True
        

async def reject_request_chat(page, thread_url: str):
    """
    action: 'delete' — просто удалить тред (без блокировки)
            'block'  — заблокировать пользователя и удалить тред
    """
    await page.goto(thread_url, wait_until="domcontentloaded")

    # ждём реального признака готовности страницы, а не фиксированную паузу
    # try:
    #     await page.wait_for_selector('div[role="textbox"], button:has-text("Block")',
    #                                  timeout=20000)
    # except Exception:
    #     print(f"[reject] page didn't render expected UI in time, url={page.url}")
    
    await asyncio.sleep(4)

    await dismiss_notifications_popup(page)

    btn = page.get_by_role("button", name=re.compile(r"Block|บล็อก", re.I))

    btn_count = 0
    for _ in range(10):
        btn_count = await btn.count()
        if btn_count > 0:
            break
        await asyncio.sleep(1)

    print(f"[reject] Block button count after wait: {btn_count}")

    if await btn.count() == 0:
        return False

    await btn.first.click()
    await asyncio.sleep(2)

    # Block/Delete обычно открывает confirm-диалог — подтверди действие
    # (у Instagram часто всплывает модалка "Block этого пользователя?" с доп. кнопкой Block/Cancel)
    confirm_btn = page.get_by_role("button", name=re.compile(r"^Block$|^Delete$|ยืนยัน", re.I))
    if await confirm_btn.count() > 0:
        await confirm_btn.first.click()
        await asyncio.sleep(1.5)
        return True
        

async def try_block_thread(profile_port: int,
                           thread_url: str):
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(
                f'http://{VISION_BROWSER_HOST}:{profile_port}',
                timeout=CDP_CONNECT_TIMEOUT_MS)
            print(f"CONNECTED ON {profile_port} PORT")

            context = browser.contexts[0] if browser.contexts else await browser.new_context()

            _page = await context.new_page()

            try:
                await asyncio.sleep(2)
                res = await reject_request_chat(_page,
                                                thread_url)
                
                print(' -> RES ',res)
                return res
            except Exception as ex:
                print(ex)
            finally:
                await _page.close()
                await asyncio.sleep(1)


async def try_translate_text(text: str):
    url = f'http://{TRANSLATOR_LINK}/translate/translate_text?text={text}'
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url=url) as response:
            # response = await session.get(xml_url,
            #                              headers=headers,
            #                              timeout=_timeout)
                # content_type = response.headers.get('Content-Type', '').lower()
                _response = await response.text()
        
        # print('FOLDER LIST', _response)
        return _response
    except Exception as ex:
        print(ex)
        raise




# Куда Instagram заливает байты вложения. Сам факт ответа 200 на такой URL —
# единственный надёжный признак, что медиа доехало: превью в композере
# рисуется из локального файла и появляется задолго до конца загрузки.
MEDIA_UPLOAD_URL_MARKERS = (
    # Фактический адрес из логов 14 декабря:
    # https://rupload.instagram.com/messenger_image/<uuid>?...
    'rupload.instagram.com',
    'messenger_image',
    'messenger_video',
    # Старые адреса мобильного API — на случай, если веб вернётся к ним.
    'rupload_igphoto',
    'rupload_igvideo',
)


def is_media_upload_response(response) -> bool:
    """Ответ на заливку байтов вложения."""
    return any(marker in response.url for marker in MEDIA_UPLOAD_URL_MARKERS)


def decode_efg(url: str) -> str | None:
    """Расшифровывает параметр efg у ссылок fbcdn.

    Instagram кладёт туда base64 с пометкой, что это за картинка: по ней и
    отличают медиа директа от аватарок и прочей обвязки страницы.
    """
    qs = parse_qs(urlparse(url).query)
    efg = qs.get('efg', [None])[0]

    if not efg:
        return None

    try:
        return base64.b64decode(efg + '=' * (-len(efg) % 4)).decode('utf-8')
    except Exception:
        return None


def is_video_thumbnail_response(response) -> bool:
    if response.request.resource_type != 'image':
        return False

    if 'fbcdn.net' not in response.url:
        return False

    return 'igd_messenger_video_thumbnail' in (decode_efg(response.url) or '')


def _to_local(dt: datetime, tz: ZoneInfo) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # naive считаем UTC
    return dt.astimezone(tz)


async def get_raw_messages_log_and_new_last_message_id(
    messages: list[Message],
    tz: ZoneInfo,
):
    unread_lines: list[str] = []
    user_lines: list[str] = []

    new_last_message_id = None

    for message in messages:
        line = f"{message.text} | {_to_local(message.created_at, ZoneInfo(tz)):%Y-%m-%d %H:%M} | {message.sender}\n"
        unread_lines.append(line)
        new_last_message_id = message.id

        if message.sender == 'user':
            user_lines.append(line)

    return (
        ''.join(unread_lines),
        ''.join(user_lines),
        new_last_message_id,
    )


# async def get_raw_messages_log_and_new_last_message_id(messages: list[Message]):
#     unread_messages_text = ''
#     user_message_text_only = ''

#     new_last_message_id = None

#     for message in messages:
#         _text = f'{message.text} | {message.created_at} | {message.sender}\n'
#         unread_messages_text += _text
#         new_last_message_id = message.id

#         if message.sender == 'user':
#             user_message_text_only += _text
    
#     return (
#         unread_messages_text,
#         user_message_text_only,
#         new_last_message_id,
#     )


def get_local_time_info(tz_name: str | None) -> tuple[str, str] | None:
    """Возвращает (локальное время с днём недели, строка пояса) или None."""
    if not tz_name:
        return None
    try:
        now = datetime.now(ZoneInfo(tz_name))
    except ZoneInfoNotFoundError:
        return None

    weekdays = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    local_str = f"{now:%Y-%m-%d %H:%M}, {weekdays[now.weekday()]}"
    offset = now.strftime("%z")  # например +0700
    tz_str = f"{tz_name} (UTC{offset[:3]}:{offset[3:]})"
    return local_str, tz_str