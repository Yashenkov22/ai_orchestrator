"""Сбор переписок фейсбука через разметку страницы.

Почему не перехват сети, как в инстаграме: чаты аккаунта — сквозного
шифрования (адрес чата `/messages/e2ee/t/<id>/`). Открытый текст сервер не
отдаёт вообще, расшифровка идёт в WASM на странице, и в сетевых ответах
сообщений нет — проверено грепом по телам 112 пойманных ответов. Поэтому
разметка здесь не обходной путь, а единственный источник. Подробности
разведки — в docs/facebook_dom_recon.md.

Граница с остальным кодом та же, что у инстаграма: модуль отдаёт список
плоских словарей той же формы, что `extract_threads_from_inbox`, а всё, что
дальше (собеседник, тред, дедуп, сценарии, вебсокеты), — общее.
"""
import asyncio
import base64
import os
import random

from datetime import datetime, timezone
from pathlib import Path

import aiofiles

from arq import ArqRedis, Retry

from sqlalchemy.ext.asyncio import AsyncSession

from playwright.async_api import async_playwright, Page, TimeoutError as PlaywrightTimeoutError

from config import (FB_SECURE_STORAGE_PIN,
                    MEDIA_PATH,
                    TYPING_DELAY_MAX_MS,
                    TYPING_DELAY_MIN_MS,
                    VISION_BROWSER_HOST)
from db.base import Account, InstaUser, Message, Thread
from db.queries import (check_insta_user,
                        check_thread_in_db,
                        execute_and_catch_db_error,
                        get_message_only_by_id,
                        get_thread_by_id,
                        get_thread_message_ids,
                        try_add_insta_user,
                        try_add_new_thread)
from background.base import (PROFILE_TAB_LIMIT,
                             acquire_tab_slot,
                             release_tab_slot)
from utils.base import (CDP_CONNECT_TIMEOUT_MS,
                        CDP_KEYSTROKE_OVERHEAD_MS,
                        TYPE_SLACK_MS,
                        try_get_profile_port)
from utils.enums import MessageStatusEnum, MessageTypeEnum, PlatformEnum
from websocket.redis_listener import publish_event


FB_HOST = 'https://www.facebook.com'
INBOX_URL = f'{FB_HOST}/messages/t/'

# Сколько ждём появления строк списка. Мессенджер рисует список не сразу:
# сначала скелет, потом расшифровка. На живом профиле первые строки
# появлялись на 3–7 секунде.
LIST_WAIT_ROUNDS = 12
LIST_WAIT_STEP_MS = 1500

# Подгрузка списка прокруткой вниз.
#
# Шаг прокрутки — доля окна, а не прыжок в самый низ, и это обязательно:
# список виртуализирован, уехавшие строки мессенджер выбрасывает из
# разметки. Прыжок в конец пролистал бы середину мимо нас, и чаты оттуда в
# базу бы не попали. Шаг меньше окна, чтобы на стыке кругов ничего не
# проскочило.
THREAD_LIST_SCROLL_STEP = 0.8

# Потолок кругов полного обхода: ящик на тысячу чатов — это сотни шагов, и
# упереться в потолок раньше конца списка хуже, чем лишняя минута. Цикл всё
# равно выходит сам, едва список кончился.
THREAD_LIST_SCROLL_ROUNDS = 300

# Потолок обычного опроса, когда полный обход не заказан. Нужен затем, что
# первого экрана мало: мессенджер рисует сразу десяток-полтора строк, и чат,
# в котором написали, пока опрос не ходил, мог уехать ниже.
#
# Три круга — это около полусотни чатов и секунды четыре сверху. Не
# компромисс между «первым экраном» и «всем ящиком», а запас по сортировке:
# список идёт по времени, новое сообщение поднимает чат наверх, и полсотни
# строк — это с большим запасом то, что успевает натечь между опросами.
THREAD_LIST_SHORT_SCROLL_ROUNDS = 3

THREAD_LIST_SCROLL_WAIT_MS = 1200

# Сколько кругов подряд без новых строк терпим при полном обходе, прежде
# чем решить, что список кончился. Не один: подгрузка очередной порции
# иногда не укладывается в ожидание. Пять кругов — это около шести секунд
# терпения в самом низу списка, и платим мы их ровно один раз за проход.
#
# У короткой прокрутки терпения нет: добрать ящик целиком она и не
# пытается, так что упёрлись в дно — выходим сразу. На ящике в десяток
# чатов это экономит те самые секунды, ради которых всё и затевалось.
THREAD_LIST_SCROLL_IDLE_ROUNDS = 5
THREAD_LIST_SHORT_SCROLL_IDLE_ROUNDS = 1


# ---------------------------------------------------------------- сбор ----

# Якоря разметки списка.
#
# Опора — ссылка на переписку: `a[href*="/t/"]` с числовым thread_id. Путь
# бывает с /e2ee/, поэтому искать по "/messages/t/" бесполезно.
#
# Сама строка списка выводится из ссылки подъёмом по предкам, а не ищется
# своим селектором, и это важнее, чем кажется. Сначала строки брались по
# `data-pagelet="MWThreadListThreadListRow"`, и однажды разбор встал
# насухо: атрибута `data-pagelet` на странице не осталось ни одного —
# ни в списке, ни в переписке, — а мессенджер при этом работал как
# работал. Такой атрибут фейсбук ставит сам и в любой день может убрать,
# тогда как ссылка на переписку — это то, ради чего список существует.
#
# `role="row"` — нынешняя обёртка строки, пейджлет оставлен запасным: если
# его вернут, подъём найдёт его. Не нашлось ни того ни другого — берём
# саму ссылку: имя, превью и время лежат внутри неё, снаружи остаётся
# только пометка непрочитанности.
_THREAD_LIST_JS = r"""
() => {
  const out = [];
  const seen = new Set();

  for (const a of document.querySelectorAll('a[href*="/t/"]')) {
    const href = a.getAttribute('href') || '';
    const m = href.match(/\/t\/(\d+)/);
    if (!m) continue;

    // Одна переписка — одна строка: ссылка на неё может встретиться и
    // дважды, например в закреплённых поверх общего списка.
    if (seen.has(m[1])) continue;
    seen.add(m[1]);

    const row = a.closest('[data-pagelet="MWThreadListThreadListRow"]')
             || a.closest('[role="row"]')
             || a;

    // span[dir="auto"] внутри строки идут в порядке: имя, превью, разделитель,
    // время, разделитель, подсказка вроде "Ответить?". Берём первый как имя,
    // но на всякий случай тащим весь список — пусть питон решает.
    const spans = Array.from(a.querySelectorAll('span[dir="auto"]'))
      .map(s => (s.innerText || '').trim())
      .filter(Boolean);

    const abbr = a.querySelector('abbr');
    const img = a.querySelector('img');

    // Непрочитанность: мессенджер вешает её на строку как aria-label и/или
    // рисует точку. Собираем все aria-label строки — разбор в питоне, чтобы
    // не зашивать локализованные слова в JS.
    const arias = [];
    if (row.getAttribute('aria-label')) arias.push(row.getAttribute('aria-label'));
    for (const el of row.querySelectorAll('[aria-label]')) {
      arias.push(el.getAttribute('aria-label'));
    }

    out.push({
      thread_id: m[1],
      href: href,
      spans: spans,
      row_text: (row.innerText || '').trim(),
      time_label: abbr ? (abbr.getAttribute('aria-label') || abbr.innerText || '').trim() : null,
      photo_url: img ? (img.getAttribute('src') || null) : null,
      arias: arias,
      is_e2ee: href.includes('/e2ee/'),
    });
  }
  return out;
}
"""

# Прокрутка списка вниз.
#
# Контейнер выводится из разметки, а не ищется своим селектором: своего
# опознавательного знака у него нет, а классы мессенджера — это
# сгенерированная каша вроде `x78zum5 xdt5ytf x1iyjqo2`, которая меняется
# от сборки к сборке.
#
# Ищется он так: от каждой ссылки на чат поднимаемся до ближайшего предка,
# который сам прокручивается, и побеждает тот, под которым таких ссылок
# больше всего. Голосованием, а не подъёмом от первой ссылки, — и это не
# перестраховка: на живой странице первая по порядку `a[href*="/t/"]`
# лежала вне списка (15 ссылок на странице, 14 из них в списке), и подъём
# от неё приводил в обёртку всей страницы. Та прокручивалась на 56
# пикселей, разбор считал, что список кончился, и останавливался на первом
# экране.
#
# Прокручиваемость проверяется по computed-стилю, а не по одной лишь
# разнице высот: у обёрток страницы `overflow-y: visible` при
# scrollHeight чуть больше clientHeight, и без проверки стиля такая
# обёртка выигрывала бы у настоящего столбца.
_THREAD_LIST_SCROLL_JS = r"""
(step) => {
  const LINK = 'a[href*="/t/"]';
  const links = Array.from(document.querySelectorAll(LINK));
  if (!links.length) return {found: false, links: 0};

  const scrollable = n => {
    const s = getComputedStyle(n);
    return ['auto', 'scroll', 'overlay'].includes(s.overflowY)
           && n.scrollHeight > n.clientHeight + 20;
  };

  const tally = new Map();

  for (const a of links) {
    let up = a.parentElement;
    while (up && up !== document.documentElement) {
      if (scrollable(up)) {
        tally.set(up, (tally.get(up) || 0) + 1);
        break;
      }
      up = up.parentElement;
    }
  }

  if (!tally.size) return {found: false, links: links.length};

  let el = null;
  let best = -1;

  for (const [node, n] of tally) {
    if (n > best) { best = n; el = node; }
  }

  const before = el.scrollTop;
  el.scrollTop = before + el.clientHeight * step;
  const after = el.scrollTop;

  return {
    found: true,
    moved: after > before,
    at_bottom: after + el.clientHeight >= el.scrollHeight - 5,
    before: before,
    after: after,
    height: el.scrollHeight,
    view: el.clientHeight,
    rows: best,
    links: links.length,
    containers: tally.size,
  };
}
"""


# Слова, которыми мессенджер помечает непрочитанный чат. Список открытый:
# язык интерфейса задаётся профилем, и при смене языка сюда надо дописать.
UNREAD_MARKERS = ('непрочит', 'unread', 'ungelesen')


def _looks_unread(row: dict) -> bool:
    haystack = ' '.join(filter(None, row.get('arias') or [])).lower()
    return any(mark in haystack for mark in UNREAD_MARKERS)


def normalize_thread_row(row: dict) -> dict:
    """Строка разметки → словарь той же формы, что у инстаграма.

    `interop_messaging_user_fbid` намеренно None: в строке списка
    идентификатора собеседника нет — ни в атрибутах, ни ссылкой на профиль.
    Он появится при разборе сообщений, из префикса `data-message-id`.

    `last_message_ts` тоже None: в списке время относительное («4 дн.»),
    сравнивать его с `timestamp_last_seen_message` нельзя.
    """
    spans = row.get('spans') or []
    name = spans[0] if spans else None
    preview = spans[1] if len(spans) > 1 else None

    return {
        'thread_id': row['thread_id'],
        'thread_key': row['thread_id'],
        'thread_url': row.get('href'),
        'thread_title': name,
        'users': [],
        'username': name,
        'full_name': name,
        'interop_messaging_user_fbid': None,
        'profile_pic_url': row.get('photo_url'),
        'preview': preview,
        'time_label': row.get('time_label'),
        'last_activity': None,
        'last_message_ts': None,
        'is_group': False,
        'unread': _looks_unread(row),
        'is_e2ee': row.get('is_e2ee', False),
    }


# Поле для PIN-кода из окна «Введите PIN-код, чтобы восстановить чаты».
# Признак структурный, а не текстовый: у поля стоит `autocomplete` для
# одноразовых кодов и собственный id. Текст окна локализован, опознавать
# состояние по нему значило бы привязаться к языку интерфейса.
RESTORE_PIN_SELECTOR = ('input[autocomplete="one-time-code"], '
                        '#mw-numeric-code-input-prevent-composer-focus-steal')


class ThreadUnavailable(Exception):
    """Чат не открывается: на этом устройстве его больше нет.

    Шифрование у личных переписок сквозное, и список чатов хранится на
    устройстве. Удалённый чат пропадает из списка, а его адрес перестаёт
    открываться: страница висит на «Loading…», потом показывает «No chats
    selected» и, спустя полминуты, «Selected chat deleted».

    Снаружи это выглядело как молчаливый ноль сообщений, неотличимый от
    пустого чата, и разбор ходил в такой чат каждый круг. Так было с
    чатом 3093 ящика 18: в базе четырнадцать сообщений, разобранных 29
    декабря, а открыть его потом не удавалось ничем — ни перезагрузкой,
    ни второй формой адреса, ни минутой ожидания. Поиском по имени
    собеседника переписка при этом открывается: она жива на сервере, её
    нет именно здесь.
    """


class HistoryNotRestored(Exception):
    """Переписка не расшифрована: мессенджер просит PIN-код.

    Шифрование у личных чатов сквозное, ключи лежат на устройстве. После
    смены устройства — а запуск профиля заново фейсбук считает именно
    сменой — история запирается, и вместо каждого сообщения в разметке
    стоит заглушка «Сообщение не восстановлено».

    Разбирать в этом состоянии нельзя, и дело не только в пустых текстах:
    в заглушке нет ни имени автора, ни аватарки, так что определение
    направления возвращает «своё» для всей переписки разом. Запишись такой
    проход в базу — в треде окажется два десятка чужих сообщений, помеченных
    как наши, с одинаковым текстом заглушки.

    Снять это может только человек: PIN-код вводится в самом профиле.
    """


_SEARCH_OPTIONS_JS = r"""
(headings) => {
  const box = document.querySelector('[role="listbox"]');
  if (!box) return {found: false, options: []};

  const walk = document.createTreeWalker(box, NodeFilter.SHOW_ELEMENT);
  const options = [];
  let strangers = false;

  while (walk.nextNode()) {
    const el = walk.currentNode;
    const role = el.getAttribute('role');
    const text = (el.innerText || '').trim();

    if (role === 'heading' || /^H[1-6]$/.test(el.tagName)) {
      if (headings.some(h => text.toLowerCase().includes(h))) strangers = true;
      continue;
    }

    if (role === 'option' && !strangers) {
      options.push({index: options.length,
                    text: text.split('\n')[0].trim(),
                    full: text.replace(/\n/g, ' | ').slice(0, 120)});
    }
  }

  return {found: true, options: options};
}
"""


def _search_key(text: str) -> str:
    """Имя в сравнимом виде: без регистра и лишних пробелов."""
    return ' '.join((text or '').split()).casefold()


def _pick_search_option(options: list[dict], name: str) -> dict | None:
    """Выбирает из выпадашки ту строку, что ведёт в нужную переписку.

    Берём только то, что выше заголовка с посторонними, и только при
    точном совпадении имени. Послабление «кандидат один — значит он»
    пробовалось и оказалось опасным: на «To Pakistano Matos Peres»
    мессенджер единственной строкой выше заголовка показал «Tony Saini
    Saini» — совершенно другого человека. Открывать чужую переписку
    из-за нечёткого поиска нельзя, так что при расхождении имени лучше
    не открыть ничего.
    """
    target = _search_key(name)

    if not target:
        return None

    for option in options:
        text = option['text']

        if any(text.lower().startswith(prefix)
               for prefix in SEARCH_MESSAGES_PREFIXES):
            continue

        if _search_key(text) == target:
            return option

    return None


async def _open_thread_by_search(page, thread_id: str, name: str) -> bool:
    """Открывает переписку поиском по имени собеседника.

    Зачем это нужно: удалённый с устройства чат по адресу не открывается
    совсем, а поиском находится и возвращается на устройство — после
    этого работает и прямая ссылка. Так в мессенджере поступает человек,
    и это единственный способ, который для таких чатов срабатывает.

    Открыть чужую переписку эта дорога не даст: после перехода сверяем,
    что в адресе оказался тот самый идентификатор, и только тогда
    считаем, что открылись.
    """
    if not name:
        print(f'  [fb] чат {thread_id}: имени собеседника нет, '
              f'искать не по чему')
        return False

    try:
        await page.goto(f'{FB_HOST}/messages/', wait_until='domcontentloaded')

        # Ждём не поле поиска, а список чатов: поле появляется раньше, чем
        # приложение готово искать, и набранное в него пропадает впустую.
        await page.wait_for_selector(SEARCH_READY_SELECTOR,
                                     timeout=COMPOSER_WAIT_MS)
    except Exception as ex:
        print(f'  [fb] чат {thread_id}: список чатов не открылся: {ex}')
        return False

    option = None

    for attempt in range(SEARCH_OPEN_ATTEMPTS):
        try:
            box = page.locator(SEARCH_INPUT_SELECTOR).first
            await box.wait_for(state='visible', timeout=COMPOSER_WAIT_MS)
            await box.click()
            await page.keyboard.press('ControlOrMeta+a')
            await page.keyboard.press('Delete')
            await page.wait_for_timeout(SEARCH_OPEN_STEP_MS)
            await page.keyboard.type(name, delay=80)
        except Exception as ex:
            print(f'  [fb] чат {thread_id}: в поиск набрать не вышло: {ex}')
            return False

        for _ in range(SEARCH_OPEN_ROUNDS):
            await page.wait_for_timeout(SEARCH_OPEN_STEP_MS)
            result = await page.evaluate(_SEARCH_OPTIONS_JS,
                                         list(SEARCH_STRANGERS_HEADINGS))
            option = _pick_search_option(result.get('options') or [], name)

            if option:
                break

        if option:
            break

        if attempt + 1 < SEARCH_OPEN_ATTEMPTS:
            print(f'  [fb] чат {thread_id}: выпадашка пуста, набираю имя '
                  f'заново')

    if not option:
        print(f'  [fb] чат {thread_id}: в поиске по {name!r} подходящей '
              f'переписки нет')
        return False

    print(f"  [fb] чат {thread_id}: открываю из поиска — {option['full']!r}")

    try:
        await page.locator('[role="option"]').nth(option['index']).click()
    except Exception as ex:
        print(f'  [fb] чат {thread_id}: по найденному не кликнулось: {ex}')
        return False

    for _ in range(SEARCH_OPEN_ROUNDS):
        await page.wait_for_timeout(SEARCH_OPEN_STEP_MS)

        if thread_id in page.url:
            print(f'  [fb] чат {thread_id}: открылся из поиска')
            return True

    print(f'  [fb] чат {thread_id}: из поиска открылось другое ({page.url}) '
          f'— ничего отсюда не берём')
    return False


async def _thread_gone_marker(page) -> str | None:
    """Чем страница объясняет пустоту, если объясняет."""
    try:
        text = await page.evaluate(
            '() => ((document.querySelector(\'[role="main"]\')'
            ' || document.body).innerText || "").toLowerCase()')
    except Exception as ex:
        print(f'  [fb] текст страницы прочитать не вышло: {ex}')
        return None

    for marker in THREAD_GONE_MARKERS:
        if marker in text:
            return marker

    return None


async def _check_history_restored(page):
    """Бросает `HistoryNotRestored`, если открыто окно с PIN-кодом."""
    if await page.locator(RESTORE_PIN_SELECTOR).count():
        raise HistoryNotRestored(
            'мессенджер просит PIN-код для восстановления истории чатов')


async def check_pin_code(page: Page) -> bool:

    """Проверяет наличие окна восстановления чатов и вводит PIN."""

    pin_input = page.locator('input[aria-label="PIN-код"][maxlength="6"]')

    try:

        await pin_input.wait_for(state='visible', timeout=3000)

    except PlaywrightTimeoutError:

        return False

    print('  [fb] обнаружено окно ввода PIN-кода')

    await pin_input.fill(FB_SECURE_STORAGE_PIN)

    print('  [fb] PIN-код введён')

    # Проверяем, исчезло ли окно после ввода

    try:

        await pin_input.wait_for(state='hidden', timeout=10000)

        print('  [fb] PIN принят, окно закрыто')

        return True

    except PlaywrightTimeoutError:

        print('  [fb] PIN не принят или окно осталось открытым')

        return False


async def collect_thread_list(page,
                              whole_list: bool = False) -> list[dict]:
    """Открывает список чатов и снимает с него строки.

    Прокручивается список в обоих случаях, разная только глубина:
    whole_list листает до конца, иначе берётся несколько кругов сверх
    первого экрана.
    """
    await page.goto(INBOX_URL, wait_until='domcontentloaded')

    # pin code check
    await check_pin_code(page)

    rows = []
    for attempt in range(LIST_WAIT_ROUNDS):
        await page.wait_for_timeout(LIST_WAIT_STEP_MS)
        rows = await page.evaluate(_THREAD_LIST_JS)
        print(f'  [fb] попытка {attempt + 1}: строк в списке — {len(rows)}')
        if rows:
            # ещё один круг: первая отрисовка часто неполная
            await page.wait_for_timeout(LIST_WAIT_STEP_MS)
            rows = await page.evaluate(_THREAD_LIST_JS)
            break

    # После отрисовки, а не до: окно с PIN-кодом появляется вместе со
    # списком. Проверяем и здесь, и в разборе чата — у списка превью тоже
    # подменены заглушкой, и сохранись она в last_preview, опрос гонял бы
    # в чат на каждом круге.
    await _check_history_restored(page)

    if rows:
        rows = await _scroll_for_threads(page, rows, whole=whole_list)

    return [normalize_thread_row(r) for r in rows]


async def _scroll_for_threads(page,
                              rows: list[dict],
                              whole: bool = False) -> list[dict]:
    """Докручивает список чатов вниз, пока подгружаются новые строки.

    whole — полный обход ящика: крутим до конца списка. Без него проход
    короткий, на несколько кругов: обычному опросу нужен не весь ящик, а
    запас сверх первого экрана.

    Устроено как прокрутка переписки и по той же причине осторожно: худший
    исход — недобор хвоста списка, а не зацикливание. Отсюда жёсткий потолок
    кругов и выход, едва количество строк перестало расти.

    Собранное копится в словаре, а не перечитывается со страницы заново:
    список мессенджер виртуализирует — уехавшие вверх строки он выбрасывает
    из разметки, и простое перечитывание на длинном ящике отдавало бы только
    текущее окно.

    Строка, встреченная повторно, не переписывается: первое чтение самое
    свежее. Список отсортирован по времени, читаем мы его сверху вниз, и
    пока мы листаем, в нём могут появиться новые сообщения — тогда чат
    всплывает наверх и попадается второй раз, уже с более старым превью,
    если страница успела его перерисовать.
    """
    max_rounds = (THREAD_LIST_SCROLL_ROUNDS if whole
                  else THREAD_LIST_SHORT_SCROLL_ROUNDS)
    idle_limit = (THREAD_LIST_SCROLL_IDLE_ROUNDS if whole
                  else THREAD_LIST_SHORT_SCROLL_IDLE_ROUNDS)

    collected = {row['thread_id']: row for row in rows if row.get('thread_id')}
    idle = 0

    for round_no in range(max_rounds):
        probe = await page.evaluate(_THREAD_LIST_SCROLL_JS,
                                    THREAD_LIST_SCROLL_STEP)

        if not probe or not probe.get('found'):
            print(f"  [fb] список: прокручивать нечего, контейнер не найден "
                  f"(ссылок на странице {probe.get('links') if probe else '?'})")
            break

        if round_no == 0:
            print(f"  [fb] список: {probe.get('height')} пикселей при окне "
                  f"{probe.get('view')}, строк в столбце {probe.get('rows')} "
                  f"из {probe.get('links')} ссылок на странице, "
                  f"прокручиваемых узлов {probe.get('containers')}")

        await page.wait_for_timeout(THREAD_LIST_SCROLL_WAIT_MS)
        batch = await page.evaluate(_THREAD_LIST_JS)

        was = len(collected)

        for row in batch:
            if row.get('thread_id'):
                collected.setdefault(row['thread_id'], row)

        if len(collected) > was:
            idle = 0
            print(f'  [fb] прокрутка списка {round_no + 1}: чатов стало '
                  f'{len(collected)}')
            continue

        idle += 1

        # Новых строк не приехало. Выходим не сразу: очередная порция
        # иногда не укладывается в ожидание, и круг, на котором ниже уже не
        # двинуться, но строки вот-вот приедут, обрубил бы сбор.
        if idle >= idle_limit and (
                probe.get('at_bottom') or not probe.get('moved')):
            print(f'  [fb] прокрутка списка: ниже некуда, всего '
                  f'{len(collected)}')
            break
    else:
        # Потолок. При полном обходе это повод сказать вслух, что ящик мог
        # не кончиться; при коротком проходе потолок — штатный выход.
        if whole:
            print(f'  [fb] прокрутка списка: потолок в {max_rounds} кругов, '
                  f'собрано {len(collected)} — список может быть длиннее')
        else:
            print(f'  [fb] короткая прокрутка: {max_rounds} круга, собрано '
                  f'{len(collected)}')

    return list(collected.values())


# ------------------------------------------------------- сохранение ----

async def _download_avatar(url: str | None, thread_id: str) -> str | None:
    """Аватарка собеседника.

    Переиспользует инстаграмную качалку, подсовывая ей thread_id вместо id
    юзера: имя файла она строит из идентификатора, а у фейсбучного
    собеседника его на этом этапе ещё нет.
    """
    if not url:
        return None

    from utils.tasks import download_profile_pic

    return await download_profile_pic({
        'profile_pic_url': url,
        'id': f'fb_{thread_id}',
    })


def normalize_preview(preview: str | None) -> str | None:
    """Превью к сравнимому виду: схлопнутые пробелы.

    Больше ничего не трогаем. Сравниваем мы выдачу списка с его же прошлой
    выдачей, а не с текстом сообщения, так что обрезку многоточием и язык
    интерфейса учитывать не нужно — они одинаковы с обеих сторон. Пробелы
    всё же нормализуем: в подписях мессенджера попадаются неразрывные.
    """
    if not preview:
        return None

    return ' '.join(preview.split()) or None


def _needs_message_parse(thread: Thread,
                         row: dict) -> bool:
    """Стоит ли открывать чат за сообщениями.

    У инстаграма здесь точная сверка: список отдаёт время последнего
    сообщения, его и сравнивают с сохранённым. Фейсбучный список времени
    не отдаёт — только относительную подпись («14 минут назад»), — поэтому
    признаков два: пометка о непрочитанном и превью последнего сообщения.

    Пометки одной мало: её снимает любой, кто откроет чат руками в том же
    профиле — в том числе мы сами, ведь разобрать переписку иначе как
    открыв её нельзя. Поэтому решает в основном превью.

    Превью сравнивается с превью, сохранённым на треде, а не с текстом
    последнего сообщения. С текстом не выходило: у вложения без подписи
    текста нет вовсе, а список показывает локализованное «Ardian
    отправил(-а) фото.» — не совпадёт никогда, и такой чат открывался бы
    на каждом опросе.
    """
    if thread.timestamp_last_seen_message is None:
        return True

    if row.get('unread'):
        return True

    stored = normalize_preview(thread.last_preview)
    current = normalize_preview(row.get('preview'))

    if not stored or not current:
        # Либо тред с прошлой версии кода, либо список превью не отдал.
        # В обоих случаях идём в чат: лишний разбор дешевле пропуска.
        return True

    return stored != current


async def _enqueue_thread_parse(redis_pool: ArqRedis,
                                account: Account,
                                thread: Thread):
    """Ставит разбор сообщений чата.

    Очередь и форма `_job_id` те же, что у инстаграма: джоба одна на обе
    площадки, и два ящика не должны разъехаться по разным очередям.
    """
    await redis_pool.enqueue_job(
        'parse_thread',
        account.id,
        thread.id,
        _job_id=f'parse_thread:acoount:{account.id}:thread:{thread.id}',
        _queue_name='arq:threads',
    )

    await asyncio.sleep(0.5)


def _sync_thread_url_kind(thread: Thread,
                          row: dict) -> bool:
    """Переписывает вид ссылки чата тем, что сейчас отдал список.

    Нужно не только ради переезда чата между видами (такого мы не видели),
    а ради тредов, заведённых до появления признака: им при миграции
    проставлено True, и групповым это неверно. Первый же проход списка их
    поправит.
    """
    is_e2ee = row.get('is_e2ee')

    if is_e2ee is None or thread.is_e2ee == is_e2ee:
        return False

    print(f'  [fb] чат {thread.thread_id}: вид ссылки '
          f'{thread.is_e2ee} -> {is_e2ee}')

    thread.is_e2ee = is_e2ee

    return True


def _sync_interlocutor_name(thread: Thread,
                            name: str | None) -> bool:
    """Переписывает имя собеседника тем, что сейчас на странице.

    Не косметика, а условие работоспособности разбора. Направление
    сообщения определяется сравнением с именем собеседника
    (`_is_from_interlocutor`), и расходись оно с тем, что нарисовано на
    странице, — вся переписка уходила бы в базу как своя, а бот молчал бы
    в ответ на чужие сообщения.

    Разойтись имя может не только от переименования. Фейсбук рисует имена
    на языке интерфейса: при русском собеседник подписан «Кирилл
    Трапезников», при английском — «Kirill Trapeznikov». Смена языка в
    профиле и ломала разбор ровно так, молча.

    Оттого имя и берётся из списка чатов: список и переписку разбор читает
    в одном и том же профиле, значит и язык у них один. Собственное имя
    страницы («Вы отправили», «You sent») для сравнения не годится по той
    же причине, из-за которой возникла проблема.
    """
    if not name or not thread.insta_user:
        return False

    user = thread.insta_user
    name = ' '.join(name.split())

    if ' '.join((user.username or '').split()) == name:
        return False

    print(f'  [fb] собеседник треда {thread.thread_id}: имя '
          f'{user.username!r} → {name!r}')

    user.username = name
    user.full_name = name

    return True


async def process_fb_threads(threads: list[dict],
                             account: Account,
                             redis_pool: ArqRedis,
                             session: AsyncSession) -> dict:
    """Сверяет собранный список с базой: заводит новые треды, остальные трогает мягко.

    Отличие от инстаграмного `process_threads` — в порядке. Там собеседник
    создаётся первым, потому что его id приходит вместе со списком. Здесь id
    неизвестен, поэтому собеседник заводится вместе с тредом и ровно один
    раз: признак «уже видели» — существование треда, а не юзера. Благодаря
    этому повторный проход ничего не дублирует, хотя искать юзера по
    insta_id = NULL было бы нечем.

    Разбор сообщений ставится в очередь той же джобой `parse_thread`, что и
    у инстаграма: развилка по площадке живёт внутри неё.
    """
    stats = {'seen': 0, 'created': 0, 'existed': 0, 'skipped': 0, 'queued': 0}
    changed = False

    for thread in threads:
        stats['seen'] += 1
        thread_id = thread.get('thread_id')

        if not thread_id:
            stats['skipped'] += 1
            continue

        current_thread = await check_thread_in_db(thread_id,
                                                  account.id,
                                                  session)

        if current_thread:
            stats['existed'] += 1

            if _sync_interlocutor_name(current_thread,
                                       thread.get('username')):
                changed = True

            if _sync_thread_url_kind(current_thread, thread):
                changed = True

            if _needs_message_parse(current_thread,
                                    thread):
                # Превью запоминаем здесь, а не после удачного разбора:
                # дождаться его отсюда нельзя, разбор уходит в очередь.
                # Пропущенный из-за сбоя проход ничего не теряет — разметка
                # отдаёт всю видимую переписку целиком, а не хвост, так что
                # следующий удачный разбор подберёт и старые сообщения.
                current_thread.last_preview = thread.get('preview')
                changed = True

                await _enqueue_thread_parse(redis_pool,
                                            account,
                                            current_thread)
                stats['queued'] += 1

            continue

        photo_url = await _download_avatar(thread.get('profile_pic_url'),
                                          thread_id)

        insta_user = await try_add_insta_user({
            'platform': account.platform,
            'interop_messaging_user_fbid': None,
            'username': thread.get('username'),
            'full_name': thread.get('full_name'),
            'photo_url': photo_url,
        }, session)

        new_thread = await try_add_new_thread({
            'account_id': account.id,
            'platform_type': account.platform,
            'insta_user_id': insta_user.id,
            'thread_id': thread_id,
            'is_e2ee': thread.get('is_e2ee', True),
            'timestamp_last_seen_message': None,
            'is_unread': thread.get('unread'),
            'is_approved': True,
            'last_preview': thread.get('preview'),
        }, session)

        stats['created'] += 1

        print(f'  [fb] новый тред {thread_id} — {thread.get("username")!r}')

        # Новый тред разбираем всегда: сообщений у него в базе нет ни одного.
        await _enqueue_thread_parse(redis_pool,
                                    account,
                                    new_thread)
        stats['queued'] += 1

        await publish_event(redis_pool,
                            type='Thread for list updated',
                            payload={
                                'id': new_thread.id,
                                'account_id': new_thread.account_id,
                                # Площадка — с треда, а не с ящика: тред
                                # помнит её сам и свой ящик переживает.
                                # Фронт рисует по ней окантовку карточки и
                                # фильтрует доску. Здесь это особенно важно:
                                # событие публикуется только для новых
                                # тредов, то есть ровно для тех карточек,
                                # которые появляются в списке живыми.
                                'platform_type': new_thread.platform_type,
                                # Как в ручках списков, иначе живое событие
                                # подменит view_name сырым логином.
                                'account_name': (account.view_name
                                                 or account.username),
                                'user_name': insta_user.username,
                                'has_unread': new_thread.is_unread,
                                'last_activity': '',
                                'color_level': new_thread.color_level,
                                'is_approved': new_thread.is_approved,
                                'is_pinned': new_thread.is_pinned,
                                'is_blocked': new_thread.is_blocked,
                            },
                            account_id=account.id)

    if changed:
        # Новые треды коммитит try_add_new_thread; здесь остаётся только
        # сохранить превью, переписанные у существующих.
        await execute_and_catch_db_error(session.commit(),
                                         session,
                                         with_rollback=True)

    return stats


# -------------------------------------------------------- сообщения ----

# Адрес чата. Список чатов отдаёт ссылку с /e2ee/, но короткая форма
# открывает ту же переписку — проверено на живом профиле, разметка и набор
# сообщений совпадают. Берём короткую: она не зависит от того, шифрованный
# чат или нет.
THREAD_URL = f'{FB_HOST}/messages/t/{{thread_id}}/'
THREAD_URL_E2EE = f'{FB_HOST}/messages/e2ee/t/{{thread_id}}/'


def thread_url(thread_id: str,
               is_e2ee: bool = True) -> str:
    """Адрес переписки: с `/e2ee/` в пути или без него.

    Выбор не косметический. На боевом ящике личная переписка, открытая без
    `e2ee`, не отрисовывалась совсем: список чатов на месте, панель справа
    пустая, и так все двенадцать кругов ожидания. Тот же чат с `e2ee`
    отдавал свои восемь сообщений. Групповым, наоборот, список даёт ссылку
    без `e2ee`.

    Признак берётся с треда (`Thread.is_e2ee`), а туда попадает из ссылки,
    которую отдал список.
    """
    template = THREAD_URL_E2EE if is_e2ee else THREAD_URL

    return template.format(thread_id=thread_id)

MESSAGES_WAIT_ROUNDS = 12

# Повторные заходы короче первого: страница уже прогрета, и если чат не
# показался за эти круги, он не покажется и за двенадцать.
MESSAGES_RETRY_ROUNDS = 5

# Поиск внутри мессенджера — последний способ открыть чат.
SEARCH_INPUT_SELECTOR = ('input[aria-label="Search Messenger"], '
                         'input[aria-label="Поиск в Messenger"]')

# Заголовок, отделяющий существующие переписки от общего поиска по людям.
# Всё, что ниже него, — посторонние с таким же именем: на «Ze Fidalgo»
# мессенджер выдал шестерых, и ни один из них не собеседник.
SEARCH_STRANGERS_HEADINGS = ('more people', 'другие люди', 'ещё люди')

# Вариант «искать сообщения с таким текстом» — не переписка, это другое.
SEARCH_MESSAGES_PREFIXES = ('search messages for', 'поиск сообщений')

SEARCH_OPEN_ROUNDS = 8
SEARCH_OPEN_STEP_MS = 1500

# Набрать имя может потребоваться дважды: на только что открытой странице
# мессенджер иногда не отвечает на первый ввод вовсе — выпадашка остаётся
# пустой, и никакое ожидание её не наполняет. Повторный набор выручает.
SEARCH_OPEN_ATTEMPTS = 2

# Строка в списке чатов — признак, что приложение поднялось и поиску есть
# по чему искать. Без этого ожидания первый заход часто уходил впустую.
SEARCH_READY_SELECTOR = 'a[href*="/t/"]'

# Чем мессенджер сообщает, что открывать нечего. Язык профиля английский;
# русские варианты оставлены на случай возврата локали.
THREAD_GONE_MARKERS = (
    'selected chat deleted',
    'выбранный чат удалён',
    'выбранный чат удален',
    "this chat isn't available",
    'this chat is not available',
    'no chats selected',
    'чат не выбран',
)
MESSAGES_WAIT_STEP_MS = 1500

# Подгрузка истории прокруткой вверх.
SCROLL_ROUNDS = 10
SCROLL_WAIT_MS = 2000

# Время сообщения лежит в самом идентификаторе. Идентификатор имеет вид
# `<fbid автора>@msgr.<snowflake>`, и snowflake, сдвинутый вправо на 22
# бита, даёт unix-время в миллисекундах. Проверено на трёх сообщениях двух
# чатов: 7538576101342305985 → 2026-12-15 12:10:02Z, 7540354499219602966 →
# 2026-12-20 09:56:45Z, 7541084728202760621 → 2026-12-22 10:18:25Z — все
# три совпали с подписями «15 дек 2026 г., 19:10», «20 дек 2026 г., 16:56»
# и «Вт 17:18» (профиль показывает время в +07).
#
# Время берём отсюда, а не из подписи, намеренно: подпись локализована
# («15 декабрь 2026 г.»), у свежих сообщений вместо даты даёт день недели,
# а точность у неё минутная — для дедупа и порядка этого мало.
SNOWFLAKE_SHIFT = 22
SNOWFLAKE_SEPARATOR = '@msgr.'

# Нижняя отсечка здравого смысла для разобранного времени: 2015-01-01.
# Верхняя считается от «сейчас», ниже по коду.
_TS_MIN_MS = 1_420_070_400_000

# Текст-заглушка для сообщений, которые не удалось отнести ни к тексту, ни
# к вложению. Терять такое сообщение целиком нельзя: без него переписка в
# интерфейсе и в промпте будет рваной.
NON_TEXT_PLACEHOLDER = '* вложение неизвестного вида'

# Звонки. Мессенджер рисует их строкой без текста и без вложений, так что
# без разбора подписи они ложились в базу «вложением неизвестного вида».
#
# Приметы языкозависимы, иначе никак: ни data-атрибута, ни роли, по
# которым звонок отличался бы от прочего, в разметке нет — только подпись
# рядом с кнопкой «Call back». Живьём сняты английские «Missed audio call»
# и «Missed video call»; русские написаны по тому, как мессенджер называет
# их в интерфейсе, и живьём не проверялись.
#
# Порядок важен: «пропущенный звонок» — хвост списка, иначе он перехватил
# бы аудио и видео.
CALL_MARKERS = (
    ('missed audio call', '* пропущенный аудиозвонок'),
    ('пропущенный аудиозвонок', '* пропущенный аудиозвонок'),
    ('missed video call', '* пропущенный видеозвонок'),
    ('пропущенный видеозвонок', '* пропущенный видеозвонок'),
    ('missed call', '* пропущенный звонок'),
    ('пропущенный звонок', '* пропущенный звонок'),
)

# Звонок, чью подпись мы не знаем: отвеченный, исходящий, завершённый.
# Их формулировок живьём не видели, но строка всё равно про звонок, и
# пустой заглушки она не заслуживает.
CALL_WORDS = ('call', 'звон')
CALL_PLACEHOLDER = '* звонок в чате'


# Сколько вложений забираем из одного сообщения.
MAX_MEDIA_PER_MESSAGE = 10

# Сколько раз перечитываем страницу, если на ней есть сообщения, в которых
# не видно ничего: ни текста, ни ссылки, ни вложения.
#
# Пустыми они бывают не потому, что пусты, а потому, что картинку мессенджер
# ещё не положил в разметку. Шифрованное вложение он сперва качает и
# расшифровывает, и только потом подставляет в src готовую data-ссылку, —
# а пузырь сообщения к этому времени уже нарисован. Разбор, пришедший в
# эту щель, видел сообщение ни с чем и сохранял его заглушкой «вложение
# неизвестного вида». Навсегда: дедуп идёт по message_id, и к сохранённому
# сообщению разбор больше не возвращается.
MUTE_ROW_RETRIES = 2
MUTE_ROW_WAIT_MS = 1500

# Сколько молчунов за круг подводим к экрану. Ограничение нужно: каждый
# подвод — прокрутка и ожидание, а переписка бывает длинной.
MUTE_ROW_MAX_SCROLLS = 12

# Сколько раз переспрашиваем разметку о данных конкретного вложения.
MEDIA_GRAB_ATTEMPTS = 2
MEDIA_GRAB_WAIT_MS = 700

# Типы, которые умеем раскладывать по полкам. Ключ — mime из data-ссылки,
# значение — тип вложения (как его ждёт Attachment.media_type) и
# расширение файла. Видео и звук ещё не встречались живьём, но разбор у
# них общий с картинками, так что строки заведены заранее.
_MEDIA_BY_MIME = {
    'image/jpeg': (MessageTypeEnum.PHOTO.value, '.jpg'),
    'image/png': (MessageTypeEnum.PHOTO.value, '.png'),
    'image/webp': (MessageTypeEnum.PHOTO.value, '.webp'),
    'image/gif': (MessageTypeEnum.PHOTO.value, '.gif'),
    'video/mp4': (MessageTypeEnum.VIDEO.value, '.mp4'),
    'video/webm': (MessageTypeEnum.VIDEO.value, '.webm'),
    'audio/mpeg': (MessageTypeEnum.AUDIO.value, '.mp3'),
    'audio/mp4': (MessageTypeEnum.AUDIO.value, '.m4a'),
    'audio/ogg': (MessageTypeEnum.AUDIO.value, '.ogg'),
}

# Данные одного вложения забираем отдельным запросом по идентификатору
# сообщения — значение атрибута берём в кавычки, в нём есть `@` и точка.
_MESSAGE_MEDIA_JS = r"""
(messageId) => {
  const holder = document.querySelector(
    '[data-scope="messages_table"][data-message-id="' + messageId + '"]');
  if (!holder) return [];

  return Array.from(holder.querySelectorAll('img, video'))
    .map(el => el.getAttribute('src') || '')
    .filter(src => src.startsWith('data:'));
}
"""


# Якоря разметки сообщения. Вся нужная информация висит на одном элементе:
#   <div data-scope="messages_table"
#        data-message-id="61597625100271@msgr.7540354499219602966"
#        aria-label="В 20 декабрь 2026 г., 16:56, от Ardian: Hello 25">
# Внутри: h4 — короткое имя автора, span[dir=auto] > div[dir=auto] — текст.
#
# Перебираем сами эти элементы, а не обёртки `data-pagelet="MWMessageRow"`,
# как было вначале. Причина та же, что и в списке чатов: атрибут
# `data-pagelet` со страницы пропал целиком, и разбор переписки встал, хотя
# всё нужное — идентификатор, направление, текст, вложения — лежит здесь
# же. Служебные строки (отбивка даты, распорка сверху) отсеиваются сами:
# у них `data-scope="date_break"` либо нет `data-message-id`.
_THREAD_MESSAGES_JS = r"""
() => {
  const holders = Array.from(document.querySelectorAll(
    '[data-scope="messages_table"][data-message-id]'));
  const out = [];

  for (const holder of holders) {
    const body = holder.querySelector('span[dir="auto"] div[dir="auto"]');
    const author = holder.querySelector('h4');

    // Вложение приходит прямо в разметке: src="data:image/jpeg;base64,…".
    // Аватарка и отметка о прочтении, наоборот, ссылаются на scontent, так
    // что префикс src отличает содержимое сообщения от обвязки — и делает
    // это, в отличие от alt, независимо от языка интерфейса.
    //
    // Сами данные здесь не отдаём: одна картинка — это ~140 КБ base64, и
    // тащить их для всей переписки на каждом опросе незачем. Забираем
    // позже и только для новых сообщений, см. _fetch_media_sources.
    const media = Array.from(holder.querySelectorAll('img, video'))
      .filter(el => (el.getAttribute('src') || '').startsWith('data:'));

    out.push({
      message_id: holder.getAttribute('data-message-id'),
      aria: holder.getAttribute('aria-label'),
      text: body ? (body.innerText || '').trim() : null,
      author_name: author ? (author.innerText || '').trim() : null,
      imgs: Array.from(holder.querySelectorAll('img'))
        .map(i => i.getAttribute('alt') || ''),
      // Ссылка карточки репоста.
      //
      // Два отсева, и оба обязательны. Пустые ссылки отбрасываем: аватарка
      // собеседника тоже завёрнута в ссылку, а под ссылкой карточки лежат
      // автор и текст поста. И отбрасываем те, что лежат внутри тела
      // текста: адрес, написанный в обычном сообщении, мессенджер
      // оборачивает в ссылку сам, и без этого отсева такое сообщение
      // уходило бы в базу репостом с задвоенным адресом.
      link: (() => {
        const a = Array.from(holder.querySelectorAll('a[href^="http"]'))
          .filter(el => (el.innerText || '').trim().length > 0)
          .find(el => !(body && body.contains(el)));
        return a ? a.getAttribute('href') : null;
      })(),
      media_count: media.length,

      // Текст всей строки — и только у той, где ни тела, ни вложений.
      // Звонок своего текста не имеет: подпись «Missed audio call» лежит
      // отдельным span-ом рядом с кнопкой «Call back», в тело сообщения
      // она не попадает. По этому тексту звонок и опознаётся.
      //
      // Для остальных строк не забираем: лишние килобайты на каждом
      // опросе, а пользы ноль.
      inner: (body && (body.innerText || '').trim()) || media.length
        ? null
        : (holder.innerText || '').trim().slice(0, 200),
    });
  }
  return out;
}
"""

# Контейнер прокрутки ищем от самих сообщений вверх, а не от пейджлета
# списка вниз, как было: пейджлетов на странице не стало, и ветка молча
# перестала находить что бы то ни было.
#
# Подъём от первой строки сообщения — единственный надёжный путь: что бы
# ни прокручивалось, переписка лежит внутри, значит нужный узел
# обязательно среди её предков.
#
# Раньше подъём уже пробовали и он не работал, но подводил не он, а
# условие: прокручиваемых предков со строками сообщений несколько, и
# первый попавшийся (743 против 687 пикселей) оказывался не тем — scrollTop
# у него и без того нулевой, ничего не подгружалось, а проверка
# рапортовала об успехе. Поэтому берём не первого попавшегося, а того, у
# кого запас прокрутки больше всех: у настоящего контейнера переписки он
# на порядок больше, чем у попутных обёрток.
_SCROLL_UP_JS = r"""
() => {
  const ROW = '[data-scope="messages_table"][data-message-id]';
  const first = document.querySelector(ROW);
  if (!first) return {found: false};

  const scrollable = n => n.scrollHeight > n.clientHeight + 20
                          && !!n.querySelector(ROW);

  const candidates = [];
  let up = first.parentElement;

  while (up && up !== document.documentElement) {
    if (scrollable(up)) candidates.push(up);
    up = up.parentElement;
  }

  if (!candidates.length) return {found: false};

  const el = candidates.reduce((a, b) =>
    (b.scrollHeight - b.clientHeight) > (a.scrollHeight - a.clientHeight) ? b : a);

  const before = el.scrollTop;
  el.scrollTop = 0;

  return {found: true, moved: el.scrollTop < before, before: before,
          after: el.scrollTop, height: el.scrollHeight, view: el.clientHeight};
}
"""


def message_timestamp_ms(message_id: str | None) -> int | None:
    """Время сообщения из его идентификатора, в миллисекундах.

    Схема одна, а единица времени в ней — две. У обычного сообщения из-под
    сдвига выходят миллисекунды, у звонка — секунды: его идентификатор
    короче на три разряда. Проверено на чате 1930, где звонок в 12:17 по
    Бангкоку дал ровно 05:17 UTC. Пока разбор умел только миллисекунды,
    обе строки звонков отбрасывались вовсе — «не разобрали время».

    Какая единица перед нами, решает не длина, а попадание в разумный
    промежуток времени: он у секунд и миллисекунд разный на три порядка,
    спутать их невозможно.
    """
    if not message_id or SNOWFLAKE_SEPARATOR not in message_id:
        return None

    _, _, snowflake = message_id.partition(SNOWFLAKE_SEPARATOR)

    if not snowflake.isdigit():
        return None

    shifted = int(snowflake) >> SNOWFLAKE_SHIFT

    # Если фейсбук когда-нибудь сменит формат идентификатора, разбор даст
    # мусор. Молча записать мусор в created_at хуже, чем не записать
    # ничего: порядок переписки перемешается, и заметят это нескоро.
    upper = int(datetime.now(timezone.utc).timestamp() * 1000) + 86_400_000

    for timestamp in (shifted, shifted * 1000):
        if _TS_MIN_MS < timestamp < upper:
            return timestamp

    return None


def interlocutor_fbid(message_id: str | None) -> str | None:
    """Идентификатор собеседника — часть `data-message-id` до разделителя.

    Это НЕ автор сообщения, хотя поначалу выглядело именно так. Префикс
    одинаков у всех сообщений чата независимо от направления: в переписке
    с Ardian все четыре сообщения, включая отправленное нами, несут
    `61597625100271` — его идентификатор, а не наш (наш, из куки c_user, —
    `61587006240931`, и в префиксах он не встречается ни разу). В чате с
    Кириллом префикс у всех сообщений тоже один и равен его
    идентификатору. То есть префикс привязан к переписке, а не к автору.

    Для собеседника это ровно то, что нужно: список чатов его
    идентификатора не отдаёт, а здесь он есть у любого сообщения. Автора
    же приходится определять иначе, см. `_is_from_interlocutor`.
    """
    if not message_id or SNOWFLAKE_SEPARATOR not in message_id:
        return None

    fbid, _, _ = message_id.partition(SNOWFLAKE_SEPARATOR)

    return fbid or None


def _is_from_interlocutor(row: dict,
                          interlocutor_name: str | None) -> bool:
    """Чужое ли это сообщение.

    Имя автора мессенджер пишет в `h4` над пузырём: у чужого сообщения это
    имя собеседника («Ardian»), у своего — локализованное «Вы отправили».
    Плюс у чужого сообщения в строке есть аватарка с полным именем в alt.

    Опираемся на совпадение с именем собеседника, а не на распознавание
    «Вы отправили». Во-первых, локализация тогда влияет только на одну
    ветку. Во-вторых, важнее направление ошибки: всё неопознанное
    считается своим, и бот в худшем случае промолчит — тогда как ошибка в
    другую сторону заставила бы его отвечать на собственные реплики.

    Сравнение аватарки — на точное равенство, а не на вхождение: имя
    собеседника упоминает и отметка о прочтении («Просмотрено Ardian Betty
    в 15:53»), а висит она на последнем сообщении, которое собеседник
    видел, — в том числе на нашем. По вхождению имени своё сообщение
    считалось бы чужим, и бот отвечал бы сам себе.
    """
    if not interlocutor_name:
        return False

    name = ' '.join(interlocutor_name.split())

    for alt in (row.get('imgs') or []):
        if alt and ' '.join(alt.split()) == name:
            return True

    author = ' '.join((row.get('author_name') or '').split())

    if not author:
        return False

    # Короткое имя над пузырём — начало полного: «Ardian» от «Ardian Betty».
    return (name.casefold().startswith(author.casefold())
            or author.casefold().startswith(name.casefold()))


def normalize_message_row(row: dict,
                          interlocutor_name: str | None) -> dict | None:
    """Строка разметки → словарь той же формы, что у `process_thread_messages`.

    Возвращает None для строк, которые нечем идентифицировать во времени:
    положить их в базу всё равно некуда.
    """
    message_id = row.get('message_id')
    timestamp = message_timestamp_ms(message_id)

    if timestamp is None:
        print(f'  [fb] пропуск сообщения: не разобрали время из {message_id!r}')
        return None

    sender = 'user' if _is_from_interlocutor(row, interlocutor_name) \
        else 'assistant'

    text = (row.get('text') or '').strip() or None
    media_count = row.get('media_count') or 0
    link = row.get('link')

    # Тип пока предварительный: вложения ещё не забраны, а до тех пор не
    # известно, сколько их сохранится и какого они вида. Окончательный тип
    # проставляет _apply_media.
    if link and not media_count:
        # Репост мессенджер рисует карточкой-ссылкой. Картинки в ней —
        # обычные адреса CDN, а не data-URI, так что к вложениям такое
        # сообщение не относится; без этой ветки оно сохранялось как
        # «вложение неизвестного вида», то есть пропадало целиком.
        #
        # Размечаем тем же SHARED, которым репосты метит инстаграмный
        # разбор, и так же дописываем пометку к подписи отправителя.
        message_type = MessageTypeEnum.SHARED
        body = f'{text} [пост: {link}]' if text else f'[пост: {link}]'
    elif text:
        message_type = MessageTypeEnum.TEXT
        body = text
    elif media_count:
        message_type = MessageTypeEnum.PHOTO
        body = None
    elif call_note := _call_note(row):
        # Тем же SYSTEM, которым проект метит звонки в инстаграме, см.
        # разбор типа в background/tasks.py.
        message_type = MessageTypeEnum.SYSTEM
        body = call_note
    else:
        message_type = MessageTypeEnum.UNDEFINED
        body = NON_TEXT_PLACEHOLDER

    return {
        'message_id': message_id,
        'interlocutor_fbid': interlocutor_fbid(message_id),
        'sender': sender,
        'type': message_type,
        'timestamp': timestamp,
        'text': body,
        'media_count': media_count,
        'media_files': [],
        # Данные вложений, если их успели снять со страницы при сборе.
        'media_sources': row.get('media_sources') or [],
    }


def parse_data_uri(source: str | None) -> tuple[str, str, bytes] | None:
    """`data:image/jpeg;base64,…` → (тип вложения, расширение, байты)."""
    if not source or not source.startswith('data:'):
        return None

    head, _, payload = source.partition(',')

    if not payload:
        return None

    mime = head[len('data:'):].split(';')[0].strip().lower()
    known = _MEDIA_BY_MIME.get(mime)

    if not known:
        print(f'  [fb] неизвестный тип вложения: {mime!r}')
        return None

    if ';base64' not in head:
        # Другой кодировки живьём не встречали; разбирать её наугад — значит
        # записать на диск мусор под видом картинки.
        print(f'  [fb] вложение {mime!r} не в base64, пропускаем')
        return None

    try:
        raw = base64.b64decode(payload)
    except Exception as ex:
        print(f'  [fb] вложение {mime!r} не декодируется: {ex}')
        return None

    media_type, extension = known

    return media_type, extension, raw


async def _fetch_media_sources(page,
                               message_id: str) -> list[str]:
    """Забирает data-ссылки вложений одного сообщения."""
    try:
        return await page.evaluate(_MESSAGE_MEDIA_JS, message_id)
    except Exception as ex:
        print(f'  [fb] не смогли забрать вложения сообщения {message_id}: {ex}')
        return []


def _call_note(row: dict) -> str | None:
    """Подпись звонка по тексту строки, иначе None.

    Имя собеседника из текста выбрасываем: иначе человек по имени Callum
    превращал бы любое своё пустое сообщение в звонок.
    """
    inner = (row.get('inner') or '').casefold()
    author = (row.get('author_name') or '').casefold().strip()

    if author:
        inner = inner.replace(author, ' ')

    if not inner:
        return None

    for marker, note in CALL_MARKERS:
        if marker in inner:
            return note

    if any(word in inner for word in CALL_WORDS):
        return CALL_PLACEHOLDER

    return None


def _row_is_mute(row: dict) -> bool:
    """Сообщение, в котором не видно ничего: ни текста, ни ссылки, ни медиа.

    Звонок молчуном не считается: текста у него и правда нет, но мы его
    понимаем — подводить такую строку к экрану и ждать нечего.
    """
    return (not (row.get('text') or '').strip()
            and not row.get('link')
            and not row.get('media_count')
            and not _call_note(row))


async def _bring_row_into_view(page, message_id: str) -> bool:
    """Подводит строку сообщения к видимой области."""
    try:
        await page.locator(f'[data-message-id="{message_id}"]').first\
            .scroll_into_view_if_needed(timeout=MUTE_ROW_WAIT_MS)
        return True
    except Exception:
        return False


async def _wait_for_mute_rows(page,
                              rows: list[dict]) -> list[dict]:
    """Добивается отрисовки сообщений, в которых пока не видно ничего.

    Одного ожидания мало, и это проверено на живом чате. Картинку
    мессенджер рисует только той строке, что попала в видимую область:
    у строки выше экрана `img` с data-URI нет вовсе, сколько её ни жди, а
    стоит подвести строку к экрану и выждать пару секунд — картинка
    появляется. Так в чате 1930 шесть наших же фотографий легли в базу
    «вложением неизвестного вида»: прокрутка читала строки, не показывая
    их.

    Поэтому молчунов не только ждут, но и подводят к экрану. Расход
    ограничен сверху и платится только там, где молчуны есть: чат, где всё
    разобралось с первого раза, не тратит ничего.

    Пустым сообщение может остаться и честно — наклейкой, которую мы не
    умеем читать, или звонком без подписи. Поэтому круги считаны: дождаться
    того, чего нет, нельзя, а разбор всей переписки задержать можно.
    """
    for attempt in range(MUTE_ROW_RETRIES):
        mute = [row for row in rows if _row_is_mute(row)]

        if not mute:
            return rows

        print(f'  [fb] сообщений без текста и вложений — {len(mute)}, '
              f'подвожу к экрану ({attempt + 1}/{MUTE_ROW_RETRIES})')

        for row in mute[:MUTE_ROW_MAX_SCROLLS]:
            message_id = row.get('message_id')

            if message_id:
                await _bring_row_into_view(page, message_id)

        await page.wait_for_timeout(MUTE_ROW_WAIT_MS)
        rows = await page.evaluate(_THREAD_MESSAGES_JS)

    return rows


async def _grab_media_sources(page,
                              rows: list[dict]):
    """Снимает данные вложений, пока сообщения ещё в разметке.

    Снимать их позже нельзя, и это не предосторожность. Переписку
    мессенджер виртуализирует: прокрутка вверх выбрасывает из разметки
    нижние сообщения — то есть самые свежие, ровно те, ради которых разбор
    и затевался. Проверено на живом чате: до прокрутки все четыре вложения
    отдавались, после пяти кругов — ни одного, и самих сообщений в разметке
    уже не было. А `_apply_media` ходит за данными как раз после сбора,
    когда прокрутка позади, — и получал пустоту, из которой выходила
    заглушка.

    Зовётся только на прокручиваемом проходе: без прокрутки со страницы
    ничего не уезжает, и платить base64 за всю видимую переписку на каждом
    опросе незачем — там данные по-прежнему забираются позже и только для
    новых сообщений.
    """
    for row in rows:
        if not row.get('media_count') or row.get('media_sources'):
            continue

        for attempt in range(MEDIA_GRAB_ATTEMPTS):
            sources = await _fetch_media_sources(page, row['message_id'])

            if sources:
                row['media_sources'] = sources
                break

            await page.wait_for_timeout(MEDIA_GRAB_WAIT_MS)
        else:
            print(f"  [fb] вложения сообщения {row['message_id']} не "
                  f"отдались, заявлено {row['media_count']}")


async def _save_media(sources: list[str],
                      thread_key: str,
                      message_id: str) -> list[tuple[str, str]]:
    """Пишет вложения на диск и отдаёт пары (тип, путь).

    Форма возврата — та же, что у инстаграмного `download_media`: дальше
    `try_add_messages` строит из этих пар Attachment, не зная, откуда они
    взялись.

    Раскладка файлов тоже инстаграмная — подпапка на чат внутри MEDIA_PATH,
    — чтобы отдача медиа и уборка работали одинаково для обеих площадок.
    """
    thread_dir = os.path.join(MEDIA_PATH, str(thread_key))
    Path(thread_dir).mkdir(parents=True, exist_ok=True)

    # В имени файла `@msgr.` ни к чему: идентификатор и без него уникален.
    safe_id = message_id.replace(SNOWFLAKE_SEPARATOR, '_')
    saved = []

    for index, source in enumerate(sources[:MAX_MEDIA_PER_MESSAGE]):
        parsed = parse_data_uri(source)

        if not parsed:
            continue

        media_type, extension, payload = parsed
        filename = f'{thread_key}_{safe_id}_{media_type}_{index}{extension}'
        filepath = os.path.join(thread_dir, filename)

        try:
            async with aiofiles.open(filepath, 'wb') as file:
                await file.write(payload)
        except Exception as ex:
            print(f'  [fb] не записали {filename}: {ex}')
            continue

        print(f'  [fb] вложение: {filename} ({len(payload) / 1024:.1f} КБ)')
        saved.append((media_type, filepath))

    return saved


async def _apply_media(page,
                       thread_key: str,
                       message: dict):
    """Докладывает в сообщение вложения и уточняет его тип.

    Вызывается только для новых сообщений: данные вложения приходят в
    разметке целиком (одна картинка — около 140 КБ base64), и забирать их
    для всей переписки на каждом опросе незачем.
    """
    if not message.get('media_count'):
        return

    # Снятое при сборе в приоритете: к этому моменту сообщения на странице
    # может уже не быть. Пустой список — это не «нет вложений», а «не
    # снимали», так что идём за ними сами.
    sources = message.get('media_sources') or await _fetch_media_sources(
        page, message['message_id'])

    media_files = await _save_media(sources,
                                    thread_key,
                                    message['message_id'])

    message['media_files'] = media_files

    if not media_files:
        # Вложение в разметке было, а на диск не легло. Текста у такого
        # сообщения обычно нет, так что без заглушки оно уедет в базу
        # пустым — и в переписке будет выглядеть как пропуск.
        print(f'  [fb] сообщение {message["message_id"]}: вложения не '
              f'сохранились, заявлено {message["media_count"]}')
        message['type'] = MessageTypeEnum.UNDEFINED

        if not message.get('text'):
            message['text'] = NON_TEXT_PLACEHOLDER

        return

    if len(media_files) > 1:
        message['type'] = MessageTypeEnum.MUTLI_MEDIA
    else:
        message['type'] = media_files[0][0]


async def _wait_for_messages(page,
                             thread_id: str,
                             rounds: int,
                             marker: str = '') -> list[dict]:
    """Ждёт, пока в разметке появятся строки сообщений."""
    rows = []

    for attempt in range(rounds):
        await page.wait_for_timeout(MESSAGES_WAIT_STEP_MS)
        rows = await page.evaluate(_THREAD_MESSAGES_JS)
        print(f'  [fb] чат {thread_id}{marker}, попытка {attempt + 1}: '
              f'сообщений — {len(rows)}')

        if rows:
            # ещё круг: первая отрисовка часто неполная
            await page.wait_for_timeout(MESSAGES_WAIT_STEP_MS)
            rows = await page.evaluate(_THREAD_MESSAGES_JS)
            break

    return rows


async def collect_thread_messages(page,
                                  thread_id: str,
                                  with_scroll: bool = False,
                                  is_e2ee: bool = True,
                                  name: str | None = None) -> list[dict]:
    """Открывает чат и снимает с него строки сообщений.

    Открытие — в три захода, и это не перестраховка. Мессенджер — одностра-
    ничное приложение, и переход по ссылке изнутри него и загрузка той же
    ссылки с нуля идут разными путями. Встретился чат (3093, ящик 18),
    который при холодной загрузке `/messages/e2ee/t/<id>` не открывается
    вовсе, а тем же самым адресом из поиска внутри мессенджера открывается
    сразу. Поэтому: загрузили, не вышло — перезагрузили, не вышло —
    пробуем вторую форму адреса. Вторая форма часто и срабатывает: переход
    с неё на правильную мессенджер делает сам, уже изнутри приложения, то
    есть тем самым путём, который работает.
    """
    await page.goto(thread_url(thread_id, is_e2ee),
                    wait_until='domcontentloaded')

    rows = await _wait_for_messages(page, thread_id, MESSAGES_WAIT_ROUNDS)

    # Примету смотрим сразу после каждого захода, а не в самом конце:
    # следующий переход страницу перерисует, и сказанное ею пропадёт.
    gone = await _thread_gone_marker(page) if not rows else None

    if not rows:
        # Перезагрузка: к этому моменту клиент успел синхронизироваться, и
        # вторая попытка видит то, чего не видела первая.
        print(f'  [fb] чат {thread_id}: пусто, перезагружаю страницу')
        await page.reload(wait_until='domcontentloaded')
        rows = await _wait_for_messages(page, thread_id,
                                        MESSAGES_RETRY_ROUNDS,
                                        ' (после перезагрузки)')
        gone = gone or (await _thread_gone_marker(page) if not rows else None)

    if not rows:
        other = thread_url(thread_id, not is_e2ee)
        print(f'  [fb] чат {thread_id}: пусто, пробую вторую форму адреса '
              f'{other}')
        await page.goto(other, wait_until='domcontentloaded')
        rows = await _wait_for_messages(page, thread_id,
                                        MESSAGES_RETRY_ROUNDS,
                                        ' (вторая форма)')
        gone = gone or (await _thread_gone_marker(page) if not rows else None)

    if not rows and name:
        # Последняя дорога: поиск по имени собеседника. Для чата,
        # удалённого с устройства, она единственная рабочая — и она же
        # возвращает переписку на устройство, так что следующий разбор
        # пойдёт уже по прямой ссылке.
        if await _open_thread_by_search(page, thread_id, name):
            rows = await _wait_for_messages(page, thread_id,
                                            MESSAGES_RETRY_ROUNDS,
                                            ' (из поиска)')
            gone = None if rows else gone

    await _check_history_restored(page)

    # Пустой чат и удалённый выглядят одинаково — нолём строк. Разница в
    # том, что в удалённый ходить больше незачем, и сказать об этом надо
    # словами, а не молчаливым нулём.
    if not rows and gone:
        raise ThreadUnavailable(
            f'чат не открывается, страница сообщает: {gone!r}')

    rows = await _wait_for_mute_rows(page, rows)

    if not rows or not with_scroll:
        return rows

    # До прокрутки, а не после: дальше эти сообщения из разметки уедут.
    await _grab_media_sources(page, rows)

    return await _scroll_for_history(page, rows)


async def _scroll_for_history(page,
                              rows: list[dict]) -> list[dict]:
    """Докручивает переписку вверх, пока подгружаются старые сообщения.

    На обоих тестовых чатах прокручивать было нечего — вся переписка влезла
    в экран, — так что ветка с настоящей подгрузкой не проверена. Написана
    она поэтому так, чтобы худшим исходом был недобор истории, а не
    зацикливание: жёсткий потолок кругов и выход, едва количество
    сообщений перестало расти.

    Собранное копится в словаре, а не перечитывается заново: длинные
    переписки мессенджер может виртуализировать, выбрасывая из разметки
    уехавшие вниз строки.
    """
    collected = {row['message_id']: row for row in rows if row.get('message_id')}

    for round_no in range(SCROLL_ROUNDS):
        probe = await page.evaluate(_SCROLL_UP_JS)

        if not probe or not probe.get('found'):
            print('  [fb] прокручивать нечего: контейнер не найден')
            break

        if round_no == 0:
            print(f"  [fb] прокрутка: {probe.get('height')} пикселей "
                  f"переписки при окне {probe.get('view')}")

        await page.wait_for_timeout(SCROLL_WAIT_MS)

        # Терпение нужно и здесь, а не только на первом экране. Картинка в
        # зашифрованной переписке приезжает в разметку как data-URI, и
        # появляется он не вместе со строкой, а после расшифровки. Круг
        # прокрутки читал строку раньше этого момента, видел ноль вложений
        # и запоминал её молчуном навсегда: дальше строка уже лежала в
        # collected, и переспросить её было некому. Так в чате 1930 шесть
        # наших же фотографий легли в базу «вложением неизвестного вида».
        batch = await _wait_for_mute_rows(page,
                                          await page.evaluate(
                                              _THREAD_MESSAGES_JS))

        was = len(collected)
        arrived = []

        for row in batch:
            message_id = row.get('message_id')

            if not message_id:
                continue

            known = collected.get(message_id)

            if known is not None:
                # Строку, которая была молчуном, а теперь заговорила,
                # переписываем: это та же строка, просто дорисовалась.
                if _row_is_mute(known) and not _row_is_mute(row):
                    print(f'  [fb] сообщение {message_id} дорисовалось, '
                          f'перечитываю')
                    collected[message_id] = row
                    arrived.append(row)

                continue

            collected[message_id] = row
            arrived.append(row)

        # Вложения снимаем сразу, этим же кругом: следующий выбросит эти
        # сообщения из разметки, и забирать будет уже неоткуда.
        await _grab_media_sources(page, arrived)

        if len(collected) > was or arrived:
            print(f'  [fb] прокрутка {round_no + 1}: сообщений стало '
                  f'{len(collected)}')
            continue

        # Новых сообщений не приехало. Если узел при этом ещё и не
        # сдвинулся, он уже на самом верху — история добрана.
        #
        # Проверять сдвиг до подсчёта нельзя: подгрузка может не уложиться
        # в ожидание, и тогда круг, на котором наверх уже не двинуться, но
        # сообщения вот-вот приедут, обрубил бы разбор. Поэтому сдвиг —
        # условие выхода только вместе с отсутствием прибавки.
        if not probe.get('moved'):
            print(f'  [fb] прокрутка: выше некуда, всего {len(collected)}')
            break

    return list(collected.values())


async def _backfill_interlocutor(thread: Thread,
                                 messages: list[dict],
                                 session: AsyncSession):
    """Дописывает собеседнику его идентификатор на площадке.

    Список чатов его не отдаёт — ни атрибутом, ни ссылкой на профиль, — и
    собеседник заводится с insta_id = NULL. Первое же входящее сообщение
    идентификатор приносит: это префикс его `data-message-id`.
    """
    user: InstaUser = thread.insta_user

    if user is None or user.insta_id:
        return

    # Префикс одинаков у всех сообщений чата, так что годится любое.
    fbid = next((msg['interlocutor_fbid'] for msg in messages
                 if msg.get('interlocutor_fbid')),
                None)

    if not fbid:
        return

    # Уникальность в таблице стоит на паре (platform, insta_id). Если этот
    # собеседник уже заведён другой записью, проставлять нельзя: флаш
    # упадёт и утащит за собой сообщения. Такую пару надо сливать руками,
    # поэтому просто говорим о ней вслух.
    existing = await check_insta_user(fbid,
                                      session,
                                      platform=PlatformEnum.FACEBOOK.value)

    if existing and existing.id != user.id:
        print(f'  [fb] собеседник {fbid} уже заведён записью '
              f'{existing.id}, у треда запись {user.id} — insta_id не трогаем')
        return

    user.insta_id = fbid
    print(f'  [fb] собеседнику {user.id} проставлен insta_id {fbid}')


async def process_fb_thread_messages(thread: Thread,
                                     rows: list[dict],
                                     page,
                                     session: AsyncSession,
                                     redis_pool: ArqRedis) -> dict:
    """Сверяет разобранные сообщения с базой и дописывает новые.

    Дедуп поимённый, по message_id, а не по времени: разметка каждый раз
    отдаёт всю видимую переписку, а не хвост после последнего виденного.
    """
    known = await get_thread_message_ids(thread.id,
                                         session)

    interlocutor_name = thread.insta_user.username if thread.insta_user else None

    fresh = []

    for row in rows:
        message = normalize_message_row(row,
                                        interlocutor_name)

        if not message or message['message_id'] in known:
            continue

        fresh.append(message)

    if not fresh:
        print(f'  [fb] чат {thread.thread_id}: новых сообщений нет '
              f'(на странице {len(rows)})')
        return {'seen': len(rows), 'added': 0}

    # Дальше по конвейеру ждут порядок «новые → старые»: try_add_messages
    # разворачивает список и по последнему элементу проставляет треду время
    # и непрочитанность.
    fresh.sort(key=lambda message: message['timestamp'],
               reverse=True)

    # Вложения забираем только здесь, когда уже известно, какие сообщения
    # новые: страница отдаёт их байтами прямо в разметке.
    for message in fresh:
        await _apply_media(page,
                           thread.thread_id,
                           message)

    await _backfill_interlocutor(thread,
                                 fresh,
                                 session)

    from utils.tasks import try_add_messages

    await try_add_messages({'thread_id': thread.id,
                            'messages': fresh,
                            'mark_as_unread': fresh[0]['sender'] == 'user'},
                           thread,
                           session,
                           redis_pool)

    print(f'  [fb] чат {thread.thread_id}: добавлено сообщений — {len(fresh)}')

    return {'seen': len(rows), 'added': len(fresh)}


# ------------------------------------------------------------ вход ----

async def parse_facebook_account(account: Account,
                                 profile_port: int,
                                 redis_pool: ArqRedis,
                                 session: AsyncSession) -> dict:
    """Фейсбучный аналог `test_playwright`: список чатов ящика целиком.

    Порядок подключения повторяет инстаграмный намеренно, включая повторную
    попытку получить порт и потолок открытых вкладок: профиль у площадок
    может быть общий, и шесть вкладок — это шесть на профиль, а не на ящик.
    """
    async with async_playwright() as p:
        try:
            browser = await p.chromium.connect_over_cdp(
                f'http://{VISION_BROWSER_HOST}:{profile_port}',
                timeout=CDP_CONNECT_TIMEOUT_MS)
            print(f'[fb] CONNECTED ON {profile_port} PORT')
        except Exception as ex:
            print(f'[fb] ERROR WITH TRY CONNECT TO BROWSER WITH {profile_port} PORT', ex)
            new_profile_port = await try_get_profile_port(account.folder_id,
                                                          account.profile_id)
            if not new_profile_port:
                return {'error': 'no port'}

            browser = await p.chromium.connect_over_cdp(
                f'http://{VISION_BROWSER_HOST}:{new_profile_port}',
                timeout=CDP_CONNECT_TIMEOUT_MS)
            print(f'[fb] CONNECTED ON {new_profile_port} PORT')

        context = browser.contexts[0] if browser.contexts else await browser.new_context()

        # Слот под вкладку занимается, а не просто считается. Прежняя
        # проверка `len(context.pages) >= 6` ничего не резервировала: у
        # воркера разбора max_jobs = 20, задачи стартуют вместе, все читают
        # счётчик до того, как появится первая вкладка, и все его проходят.
        # В профиле открывалось полтора десятка вкладок вместо шести.
        tab_slot = acquire_tab_slot(account.folder_id,
                                    account.profile_id)

        if not tab_slot:
            print(f'[fb] свободных вкладок в профиле нет '
                  f'(потолок {PROFILE_TAB_LIMIT}), откладываю разбор ящика '
                  f'{account.id}')
            raise Retry(defer=5)

        try:
            page = await context.new_page()
        except Exception:
            release_tab_slot(account.folder_id, account.profile_id, tab_slot)
            raise

        try:
            try:
                threads = await collect_thread_list(
                    page, whole_list=account.parse_whole_thread_list)
            except HistoryNotRestored as ex:
                print(f'[fb] ящик {account.id}: {ex}. Разбор пропущен — '
                      f'нужно ввести PIN-код в самом профиле')
                return {'error': 'history not restored'}

            print(f'[fb] собрано чатов: {len(threads)}')

            stats = await process_fb_threads(threads,
                                             account,
                                             redis_pool,
                                             session)
            print(f'[fb] итог: {stats}')
            return stats
        finally:
            try:
                await page.close()
                await asyncio.sleep(1)
            except Exception as ex:
                print('[fb] ERROR WITH CLOSE PAGE', ex)

            release_tab_slot(account.folder_id, account.profile_id, tab_slot)


async def parse_facebook_thread(account: Account,
                                thread: Thread,
                                profile_port: int,
                                session: AsyncSession,
                                redis_pool: ArqRedis) -> dict:
    """Фейсбучный аналог `parse_thread_playwright`: сообщения одного чата.

    Историю докручиваем только при первом разборе треда. Дальше новые
    сообщения приходят вниз, туда же открывается чат, и крутить вверх
    незачем.
    """
    async with async_playwright() as p:
        try:
            browser = await p.chromium.connect_over_cdp(
                f'http://{VISION_BROWSER_HOST}:{profile_port}',
                timeout=CDP_CONNECT_TIMEOUT_MS)
            print(f'[fb] CONNECTED ON {profile_port} PORT')
        except Exception as ex:
            print(f'[fb] ERROR WITH TRY CONNECT TO BROWSER WITH {profile_port} PORT', ex)
            new_profile_port = await try_get_profile_port(account.folder_id,
                                                          account.profile_id)
            if not new_profile_port:
                return {'error': 'no port'}

            browser = await p.chromium.connect_over_cdp(
                f'http://{VISION_BROWSER_HOST}:{new_profile_port}',
                timeout=CDP_CONNECT_TIMEOUT_MS)
            print(f'[fb] CONNECTED ON {new_profile_port} PORT')

        context = browser.contexts[0] if browser.contexts else await browser.new_context()

        # Слот под вкладку занимается, а не просто считается. Прежняя
        # проверка `len(context.pages) >= 6` ничего не резервировала: у
        # воркера разбора max_jobs = 20, задачи стартуют вместе, все читают
        # счётчик до того, как появится первая вкладка, и все его проходят.
        # В профиле открывалось полтора десятка вкладок вместо шести.
        tab_slot = acquire_tab_slot(account.folder_id,
                                    account.profile_id)

        if not tab_slot:
            print(f'[fb] свободных вкладок в профиле нет '
                  f'(потолок {PROFILE_TAB_LIMIT}), откладываю разбор чата '
                  f'{thread.thread_id}')
            raise Retry(defer=25)

        try:
            page = await context.new_page()
        except Exception:
            release_tab_slot(account.folder_id, account.profile_id, tab_slot)
            raise

        try:
            try:
                rows = await collect_thread_messages(
                    page,
                    thread.thread_id,
                    with_scroll=thread.timestamp_last_seen_message is None,
                    is_e2ee=thread.is_e2ee,
                    name=(thread.insta_user.username
                          if thread.insta_user else None))
            except HistoryNotRestored as ex:
                print(f'[fb] чат {thread.thread_id}: {ex}. Разбор пропущен — '
                      f'нужно ввести PIN-код в самом профиле')
                return {'error': 'history not restored'}
            except ThreadUnavailable as ex:
                print(f'[fb] чат {thread.thread_id}: {ex}. На этом устройстве '
                      f'переписки больше нет — разбирать нечего')
                return {'error': 'thread unavailable'}

            print(f'[fb] чат {thread.thread_id}: строк на странице — {len(rows)}')

            # Открывали, возможно, не тем адресом, которым собирались:
            # запоминаем тот, на котором чат в итоге показался, чтобы
            # следующий разбор и отправка шли по нему сразу. Коммит здесь
            # свой: ниже по течению он случается только когда есть что
            # дописать, а вид ссылки важен и для чата без новых сообщений.
            if rows and _sync_thread_url_kind(
                    thread, {'is_e2ee': '/e2ee/' in page.url}):
                await execute_and_catch_db_error(session.commit(),
                                                 session,
                                                 with_rollback=True)

            stats = await process_fb_thread_messages(thread,
                                                     rows,
                                                     page,
                                                     session,
                                                     redis_pool)
            print(f'[fb] итог по чату {thread.thread_id}: {stats}')

            return stats
        finally:
            try:
                await page.close()
                await asyncio.sleep(1)
            except Exception as ex:
                print('[fb] ERROR WITH CLOSE PAGE', ex)

            release_tab_slot(account.folder_id, account.profile_id, tab_slot)


# ------------------------------------------------------------ отправка ----

# Поле ввода ищем внутри пейджлета композера, а не по всей странице.
# `role="textbox"` на странице может оказаться не один (поиск по чатам,
# переименование переписки), а aria-label у поля локализован — «Написать в
# Ardian Betty», — так что опираться на него нельзя.
COMPOSER_PAGELET = '[data-pagelet="MWInboxDetail_MessageList_ThreadComposer"]'
COMPOSER_WAIT_MS = 30000

# Чем ищем поле, когда пейджлета на странице нет (а его может не быть
# вовсе — фейсбук убирал `data-pagelet` целиком). `data-lexical-editor`
# ставит редактор поля ввода, и на открытой переписке такое поле одно.
COMPOSER_SELECTOR = (f'{COMPOSER_PAGELET} div[role="textbox"], '
                     'div[role="textbox"][data-lexical-editor="true"]')

# Подтверждение отправки: композер очистился.
SEND_CONFIRM_TIMEOUT_MS = 20000

# Сколько ждём, пока композер примет приложенный файл.
ATTACH_WAIT_MS = 30000

# Сколько ждём, пока вложение уйдёт из композера после Enter.
ATTACH_SENT_WAIT_MS = 60000

# Сколько даём разметке перестроиться после снятия карточки предпросмотра.
LINK_PREVIEW_DROP_WAIT_MS = 600

# Сколько ждём, пока опустевшее поле ввода перерисуется.
COMPOSER_CLEAR_WAIT_MS = 300

# Сколько ждём, пока у отправленного сообщения появится идентификатор.
# Мессенджер рисует своё сообщение сразу, а `data-message-id` проставляет,
# когда отправку подтвердит сервер.
SENT_ID_WAIT_ROUNDS = 12
SENT_ID_WAIT_STEP_MS = 1000

_COMPOSER_EMPTY_JS = (
    "() => {"
    "  let boxes = document.querySelectorAll('" + COMPOSER_SELECTOR + "');"
    "  if (!boxes.length) boxes = document.querySelectorAll('div[role=\"textbox\"]');"
    "  const last = boxes[boxes.length - 1];"
    "  return !!last && last.innerText.trim() === '';"
    "}"
)

# Признак принятого вложения — кнопка его удаления. В её aria-label стоит
# имя файла: приставка локализована, имя нет, поэтому сверяем по имени и
# заодно убеждаемся, что композер принял именно тот файл.
_ATTACHED_JS = r"""
(names) => names.every(name =>
  Array.from(document.querySelectorAll('[role="button"][aria-label]'))
    .some(b => (b.getAttribute('aria-label') || '').includes(name)));
"""

# Обратный признак: вложений в композере не осталось, то есть Enter их забрал.
_ATTACHMENTS_GONE_JS = r"""
(names) => names.every(name =>
  !Array.from(document.querySelectorAll('[role="button"][aria-label]'))
    .some(b => (b.getAttribute('aria-label') || '').includes(name)));
"""

# Ссылка в тексте поднимает над композером карточку предпросмотра, и вместе
# с приложенной картинкой мессенджер её не отправляет: Enter забирает
# картинку, а текст с карточкой молча пропадает. Композер при этом
# очищается, так что отправка выглядит удавшейся — в базе сообщение с
# текстом, в переписке одно фото. Проверено на живом чате: текст к моменту
# Enter в поле лежит целиком, а в ленту приходит только картинка.
#
# Поэтому перед отправкой с вложением карточку снимаем. Одна она не мешает:
# без картинки сообщение со ссылкой уходит как надо.
#
# Кнопка ищется сначала по подписи, потом по размеру. Подпись локализована
# («Remove link preview from message»), а размер — нет: в композере это
# единственная кнопка мельче 20 пикселей, остальные 24, 36 и 48. Кнопку
# снятия вложения отличаем по имени файла в подписи, оно не переводится.
_DROP_LINK_PREVIEW_JS = r"""
() => {
  const box = document.querySelector('div[role="textbox"][data-lexical-editor="true"]')
            || document.querySelector('div[role="textbox"]');
  if (!box) return {found: false, why: 'нет композера'};

  let root = box.parentElement;
  for (let i = 0; i < 8 && root && root.parentElement; i++) root = root.parentElement;
  if (!root) return {found: false, why: 'нет контейнера композера'};

  const marks = ['link preview', 'предпросмотр ссылки',
                 'предварительный просмотр ссылки'];

  const buttons = Array.from(root.querySelectorAll('[role="button"]'));

  let hit = buttons.find(b => {
    const label = (b.getAttribute('aria-label') || '').toLowerCase();
    return marks.some(m => label.includes(m));
  });

  if (!hit) {
    hit = buttons.find(b => {
      const label = b.getAttribute('aria-label') || '';
      if (/\.(jpe?g|png|gif|webp|mp4|mov|heic)/i.test(label)) return false;
      const r = b.getBoundingClientRect();
      return r.width > 0 && r.width <= 20 && r.height <= 20;
    });
  }

  if (!hit) return {found: false, why: 'кнопки не видно'};

  const label = hit.getAttribute('aria-label') || '';
  hit.click();

  return {found: true, label: label};
}
"""


async def _wait_composer(page) -> bool:
    """Ждёт поле ввода. False — чат так и не открылся."""
    try:
        await page.wait_for_selector(COMPOSER_SELECTOR,
                                     timeout=COMPOSER_WAIT_MS)
        return True
    except Exception as ex:
        print(f'[fb] композер не появился за {COMPOSER_WAIT_MS} мс: {ex}')
        return False


async def _composer(page):
    """Поле ввода сообщения."""
    scoped = page.locator(COMPOSER_SELECTOR)

    if await scoped.count():
        return scoped.last

    # Последний рубеж: поле ввода у открытой переписки на странице
    # последнее. Сюда доходим, только если не стало ни пейджлета, ни
    # пометки редактора.
    print('[fb] композер не опознан по якорям, беру последний textbox')

    return page.locator('div[role="textbox"]').last


async def _wait_composer_cleared(page) -> bool:
    """Очистился ли композер — признак того, что сообщение ушло.

    Тот же признак, что у инстаграма, и по той же причине: сетевой ответ
    подтверждает не отправку, а что страница жива. У фейсбука это вдобавок
    единственный доступный признак — переписка шифрованная, и по телам
    ответов отправку не опознать.
    """
    try:
        await page.wait_for_function(_COMPOSER_EMPTY_JS,
                                     timeout=SEND_CONFIRM_TIMEOUT_MS)
        return True
    except Exception as ex:
        print(f'  [fb] композер не очистился за {SEND_CONFIRM_TIMEOUT_MS} мс: {ex}')
        return False


async def _wait_attachments_sent(page,
                                 paths: list[str]) -> bool:
    """Ушло ли вложение из композера после Enter."""
    names = [os.path.basename(p) for p in paths]

    try:
        await page.wait_for_function(_ATTACHMENTS_GONE_JS,
                                     arg=names,
                                     timeout=ATTACH_SENT_WAIT_MS)
        return True
    except Exception as ex:
        print(f'  [fb] вложения {names} не ушли из композера за '
              f'{ATTACH_SENT_WAIT_MS} мс: {ex}')
        return False


async def _drop_link_preview(page) -> bool:
    """Снимает карточку предпросмотра ссылки, если она поднялась.

    Зовётся только когда к сообщению приложен файл: вдвоём с картинкой
    карточка отправку текста отменяет. Возвращает, пришлось ли снимать.
    """
    try:
        result = await page.evaluate(_DROP_LINK_PREVIEW_JS)
    except Exception as ex:
        print(f'  [fb] предпросмотр ссылки снять не вышло: {ex}')
        return False

    if not result.get('found'):
        return False

    print(f"  [fb] снял карточку предпросмотра ссылки "
          f"({result.get('label')!r}) — с вложением она отменяет текст")

    await page.wait_for_timeout(LINK_PREVIEW_DROP_WAIT_MS)

    return True


def _typing_budget(length: int, char_delay: float) -> int:
    """Сколько давать на посимвольный набор строки.

    Считалось `длина * задержка + 5 секунд`, и этого не хватало. Задержка
    — только пауза МЕЖДУ нажатиями, а каждое нажатие само по себе стоит
    кругового похода по CDP: четыре события (keydown, keypress, input,
    keyup) туда и обратно. На загруженном профиле это добавляет к символу
    столько же, сколько сама задержка, если не больше.

    На проде это выглядело так: `Timeout 7155ms exceeded` на строке в
    шестьдесят пять символов — ровно `65 * 33 + 5000`, то есть бюджет был
    выбран впритык и сгорел на накладных расходах, хотя композер нашёлся и
    текст уже набирался.

    Поэтому накладные расходы теперь в формуле, а не в надежде на запас.
    """
    return int(length * (char_delay + CDP_KEYSTROKE_OVERHEAD_MS)) + TYPE_SLACK_MS


async def _clear_composer(page, box) -> bool:
    """Опустошает поле ввода, если в нём что-то осталось.

    Мессенджер хранит черновик переписки: недописанный текст переживает
    уход со страницы и ждёт в поле при следующем заходе. Пока ошибка
    отправки гасилась, это было незаметно — повтора не было. Теперь
    неудача пробрасывается, arq повторяет задачу, и недобитый черновик
    прошлой попытки оказался бы впереди нового текста: собеседник получил
    бы склейку из обрывка и целого сообщения.
    """
    try:
        current = (await box.inner_text()).strip()
    except Exception as ex:
        print(f'  [fb] черновик прочитать не вышло: {ex}')
        return False

    if not current:
        return False

    print(f'  [fb] в поле остался черновик ({len(current)} симв.), убираю')

    await box.click()
    await page.keyboard.press('ControlOrMeta+a')
    await page.keyboard.press('Delete')
    await page.wait_for_timeout(COMPOSER_CLEAR_WAIT_MS)

    return True


async def _insert_multiline(page, text: str):
    """Вставляет текст целиком, без посимвольного набора.

    Запасной путь: потерять отправку хуже, чем отправить её не так
    по-человечески. Переносы по-прежнему Shift+Enter, иначе Enter внутри
    текста разорвёт его на отдельные сообщения.
    """
    for index, line in enumerate(text.split('\n')):
        if index:
            await page.keyboard.press('Shift+Enter')

        if line:
            await page.keyboard.insert_text(line)


async def _type_multiline(page,
                          box,
                          text: str):
    """Набирает текст в композер, не разрывая его на отдельные сообщения.

    Перевод строки набирать как символ нельзя. press_sequentially отдаёт
    '\n' нажатием Enter, а Enter в композере мессенджера — это отправка:
    текст из нескольких абзацев уходил не одним сообщением, а по сообщению
    на абзац. У link-сценария из-за этого подпись улетала отдельно от
    ссылок, и собеседник получал два сообщения подряд вместо одного.

    Мягкий перенос внутри сообщения — Shift+Enter, ровно как у человека.
    """
    lines = text.split('\n')

    try:
        for index, line in enumerate(lines):
            if index:
                await page.keyboard.press('Shift+Enter')

            if not line:
                continue

            char_delay = random.uniform(TYPING_DELAY_MIN_MS,
                                        TYPING_DELAY_MAX_MS)

            await box.press_sequentially(
                line,
                delay=char_delay,
                timeout=_typing_budget(len(line), char_delay))
    except Exception as ex:
        # Набранное к этому моменту надо убрать: вставка допишется к
        # обрывку, и уйдёт текст с удвоенным началом.
        print(f'  [fb] посимвольный ввод не дался ({ex}), вставляю целиком')

        await _clear_composer(page, box)
        await _insert_multiline(page, text)


async def _find_sent_message_id(page,
                                known: set[str],
                                interlocutor_name: str | None,
                                text: str | None,
                                with_media: bool = False) -> tuple[str | None,
                                                                   list[dict]]:
    """Идентификатор отправленного сообщения и его строки-близнецы.

    Ищем среди тех, которых ещё нет в базе, отбрасываем чужие — собеседник
    мог ответить, пока мы ждём, — и берём самый свежий по времени.

    Когда отправляли вложение, берём только строку с вложением, и это
    принципиально. Подпись к вложению мессенджер отправляет отдельным
    сообщением: на одно наше сообщение в ленте появляются две строки — одна
    с текстом, другая с картинкой. Раньше поиск предпочитал совпадение по
    тексту, находил строку с подписью на первой же попытке и возвращал
    управление — отправка закрывала вкладку примерно на второй секунде, не
    дождавшись картинки, и картинка пропадала.

    Нужно это, чтобы следующий разбор не записал наше сообщение вторым
    экземпляром: дедуп у фейсбука поимённый, а у строки, созданной при
    отправке, идентификатора площадки нет.

    Вторым значением отдаются остальные наши свежие строки — те, что
    площадка создала из той же отправки, но которые мы не взяли себе.
    Без них дедуп закрывает ровно одну строку из двух, и подпись к
    вложению всё равно приезжала в базу повторно.
    """
    for attempt in range(SENT_ID_WAIT_ROUNDS):
        await page.wait_for_timeout(SENT_ID_WAIT_STEP_MS)

        try:
            rows = await page.evaluate(_THREAD_MESSAGES_JS)
        except Exception as ex:
            print(f'  [fb] не смогли поискать своё сообщение: {ex}')
            return None, []

        fresh = [row for row in rows
                 if row.get('message_id')
                 and row['message_id'] not in known
                 and message_timestamp_ms(row['message_id'])
                 and not _is_from_interlocutor(row, interlocutor_name)]

        # Отбор для выбора своей строки сужаем, а список близнецов
        # считаем по полному набору: иначе строка с подписью, отсеянная
        # ради картинки, осталась бы ничьей — а она и есть тот самый
        # второй экземпляр.
        candidates = fresh

        if with_media:
            fresh = [row for row in fresh if row.get('media_count')]
        elif text:
            matched = [row for row in fresh
                       if (row.get('text') or '').strip() == text]
            fresh = matched or fresh

        if fresh:
            newest = max(fresh,
                         key=lambda row: message_timestamp_ms(row['message_id']))

            siblings = [row for row in candidates
                        if row['message_id'] != newest['message_id']]

            print(f'  [fb] отправленное сообщение найдено: '
                  f'{newest["message_id"]} (попытка {attempt + 1}), '
                  f'строк-близнецов {len(siblings)}')

            return newest['message_id'], siblings

    print(f'  [fb] идентификатор отправленного сообщения не нашёлся за '
          f'{SENT_ID_WAIT_ROUNDS} попыток')

    return None, []


def attachment_paths(message: Message) -> list[str]:
    """Файлы вложений сообщения на диске.

    Фейсбучный разбор кладёт в media_url полный путь, инстаграмный — путь
    относительно MEDIA_PATH, иногда с ведущим «./» или «media/». Отправке
    достаётся и то и другое, поэтому разбираем оба вида.
    """
    paths = []

    for attachment in (message.attachments or []):
        media_url = (attachment.media_url or '').strip()

        if not media_url:
            continue

        if media_url.startswith('./'):
            media_url = media_url[2:]

        if media_url.startswith('media/'):
            media_url = media_url[len('media/'):]

        paths.append(media_url if os.path.isabs(media_url)
                     else os.path.join(MEDIA_PATH, media_url))

    return paths


async def _attach_media(page,
                        paths: list[str]) -> bool:
    """Прикладывает файлы к композеру и убеждается, что он их принял.

    Подтверждение здесь слабее инстаграмного, и сильнее быть не может:
    там успех заливки видно по ответам сервиса загрузки, а тут переписка
    шифрованная и по трафику об отправке ничего не сказать. Кнопка
    удаления означает, что файл принят на странице, — а дошёл ли он,
    покажет появление сообщения в ленте уже после Enter.
    """
    names = [os.path.basename(p) for p in paths]

    try:
        await page.locator('input[type="file"]').set_input_files(paths)
    except Exception as ex:
        print(f'  [fb] не удалось приложить файлы {names}: {ex}')
        return False

    try:
        await page.wait_for_function(_ATTACHED_JS,
                                     arg=names,
                                     timeout=ATTACH_WAIT_MS)
    except Exception as ex:
        print(f'  [fb] композер не показал вложения {names} за '
              f'{ATTACH_WAIT_MS} мс: {ex}')
        return False

    print(f'  [fb] вложений приложено: {len(names)}')

    return True


async def send_facebook_message(message: Message,
                                profile_port: int,
                                folder_id: str,
                                profile_id: str,
                                session: AsyncSession,
                                redis_pool: ArqRedis) -> bool:
    """Фейсбучный аналог `playwright_send_message`: текст и вложения.

    Входящие сообщения перед отправкой не вычитываются, в отличие от
    инстаграмного пути: там страница всё равно открыта и разбор уже
    написан, а здесь это был бы отдельный проход. Новые сообщения подберёт
    ближайший опрос.
    """
    thread = message.thread
    text = (message.text or '').strip()

    paths = attachment_paths(message)
    missing = [p for p in paths if not os.path.isfile(p)]

    if missing:
        # Отправить подпись без файла — худший исход: собеседник получит
        # обрывок, а сообщение закроется как отправленное.
        print(f'[fb] сообщение {message.id}: файлы вложений не найдены '
              f'{missing}, отправку отменяю')
        return False

    if not text and not paths:
        print(f'[fb] сообщение {message.id} пустое — отправлять нечего')
        return False

    async with async_playwright() as p:
        try:
            browser = await p.chromium.connect_over_cdp(
                f'http://{VISION_BROWSER_HOST}:{profile_port}',
                timeout=CDP_CONNECT_TIMEOUT_MS)
            print(f'[fb] CONNECTED ON {profile_port} PORT')
        except Exception as ex:
            print(f'[fb] ERROR WITH TRY CONNECT TO BROWSER WITH {profile_port} PORT', ex)
            new_profile_port = await try_get_profile_port(folder_id,
                                                          profile_id)
            if not new_profile_port:
                return False

            browser = await p.chromium.connect_over_cdp(
                f'http://{VISION_BROWSER_HOST}:{new_profile_port}',
                timeout=CDP_CONNECT_TIMEOUT_MS)
            print(f'[fb] CONNECTED ON {new_profile_port} PORT')

        context = browser.contexts[0] if browser.contexts else await browser.new_context()

        # Слот под вкладку занимается, а не просто считается. Прежняя
        # проверка `len(context.pages) >= 6` ничего не резервировала: у
        # воркера разбора max_jobs = 20, задачи стартуют вместе, все читают
        # счётчик до того, как появится первая вкладка, и все его проходят.
        # В профиле открывалось полтора десятка вкладок вместо шести.
        tab_slot = acquire_tab_slot(folder_id, profile_id)

        if not tab_slot:
            print(f'[fb] свободных вкладок в профиле нет '
                  f'(потолок {PROFILE_TAB_LIMIT}), откладываю отправку '
                  f'сообщения {message.id}')

            # Счётчик попыток на сообщении ведёт отправитель, а не arq: по
            # нему оператор видит, что сообщение висит.
            await publish_event(redis_pool,
                                type='Message send count updated',
                                payload={
                                    'thread_id': message.thread_id,
                                    'message': {
                                        'id': str(message.id),
                                        'retry_send_count': message.retry_send_count,
                                    },
                                },
                                account_id=thread.account_id)

            raise Retry(defer=15)

        try:
            page = await context.new_page()
        except Exception:
            release_tab_slot(folder_id, profile_id, tab_slot)
            raise

        send_success = False
        sibling_rows = []

        try:
            await page.goto(thread_url(thread.thread_id, thread.is_e2ee),
                            wait_until='domcontentloaded')

            if not await _wait_composer(page):
                # Как и при разборе: холодная загрузка открывает чат не
                # всегда, а вторая форма адреса уводит на правильную уже
                # изнутри приложения — тем путём, который работает.
                other = thread_url(thread.thread_id, not thread.is_e2ee)
                print(f'[fb] чат {thread.thread_id}: композера нет, '
                      f'пробую вторую форму адреса {other}')
                await page.goto(other, wait_until='domcontentloaded')

                if not await _wait_composer(page):
                    # Та же последняя дорога, что и при разборе.
                    name = (thread.insta_user.username
                            if thread.insta_user else None)

                    if not await _open_thread_by_search(page,
                                                        thread.thread_id,
                                                        name):
                        print(f'[fb] сообщение {message.id}: чат не открылся '
                              f'ни ссылкой, ни поиском, отправку отменяю')
                        return False

                    if not await _wait_composer(page):
                        print(f'[fb] сообщение {message.id}: чат из поиска '
                              f'открылся, а поля ввода нет, отправку отменяю')
                        return False

                if _sync_thread_url_kind(thread,
                                         {'is_e2ee': '/e2ee/' in page.url}):
                    await execute_and_catch_db_error(session.commit(),
                                                     session,
                                                     with_rollback=True)

            known = await get_thread_message_ids(thread.id,
                                                 session)

            # До вложений: чистим только текст, и пока в поле ещё нет
            # прикреплённого файла, которого выделение могло бы коснуться.
            await _clear_composer(page, await _composer(page))

            # Файлы прикладываем до подписи, как в инстаграмном пути:
            # композер перерисовывается, принимая вложение, и набранный
            # заранее текст может пропасть.
            if paths and not await _attach_media(page, paths):
                return False

            box = await _composer(page)

            # Фокус обязателен: поле — редактор Lexical, и без клика ввод
            # уходит в никуда. То же самое у инстаграма.
            await box.click()
            await asyncio.sleep(random.uniform(0.3, 0.7))

            if text:
                await _type_multiline(page, box, text)

            # Только при вложении: без него карточка не мешает, а ссылка с
            # предпросмотром выглядит живее.
            if text and paths:
                await _drop_link_preview(page)

            await asyncio.sleep(random.uniform(0.4, 1.0))
            await page.keyboard.press('Enter')

            send_success = await _wait_composer_cleared(page)

            if not send_success:
                print(f'[fb] отправку сообщения {message.id} подтвердить не удалось')
                return False

            # Очистившийся композер говорит только про текст. Вложение
            # живёт отдельной сущностью, и его уход — отдельный признак:
            # именно на нём раньше и прокалывались, считая отправку
            # состоявшейся по пустому полю ввода.
            if paths and not await _wait_attachments_sent(page, paths):
                print(f'[fb] сообщение {message.id}: вложение осталось '
                      f'в композере, отправка не подтверждена')
                return False

            print(f'[fb] сообщение {message.id} отправлено '
                  f'(композер очистился, вложений {len(paths)})')

            sent_id, sibling_rows = await _find_sent_message_id(
                page,
                known,
                thread.insta_user.username if thread.insta_user else None,
                text or None,
                with_media=bool(paths))
        finally:
            try:
                await page.close()
                await asyncio.sleep(1)
            except Exception as ex:
                print('[fb] ERROR WITH CLOSE PAGE', ex)

            release_tab_slot(folder_id, profile_id, tab_slot)

    await _mark_message_sent(message,
                             sent_id,
                             session,
                             redis_pool,
                             sibling_rows=sibling_rows)

    return True


async def _save_sibling_messages(thread: Thread,
                                 rows: list[dict],
                                 session: AsyncSession) -> list[Message]:
    """Записывает строки, которые площадка создала из одной нашей отправки.

    Подпись к вложению мессенджер отправляет отдельным сообщением: на одну
    нашу отправку в ленте появляются две строки. Свою мы помечаем
    идентификатором строки с картинкой, а строка с подписью оставалась
    ничьей — ближайший разбор видел её незнакомой и записывал вторым
    экземпляром того же текста. Эти строки в базе и видел оператор как
    дубль.

    Записываем их как есть, разбирая тем же normalize_message_row, что и
    обычный разбор: так строка в базе ничем не отличается от той, что
    появилась бы сама, только приезжает сразу и не плодит повтор.

    Строки с вложениями пропускаем: файлы для них не скачаны, и запись без
    файла была бы тем же пропуском, от которого мы уходим. Такая строка
    может встретиться, только если площадка создала из одной отправки две
    картинки, чего мы ни разу не видели.
    """
    if not rows:
        return []

    known = await get_thread_message_ids(thread.id, session)
    interlocutor_name = thread.insta_user.username if thread.insta_user else None

    saved = []

    for row in rows:
        if row.get('message_id') in known:
            continue

        if row.get('media_count'):
            print(f"  [fb] строка-близнец {row.get('message_id')} с вложением "
                  f"— пропускаю, файл не скачан")
            continue

        parsed = normalize_message_row(row, interlocutor_name)

        if not parsed:
            continue

        sent_at = datetime.fromtimestamp(parsed['timestamp'] / 1000,
                                         tz=timezone.utc)

        saved.append(Message(thread_id=thread.id,
                             sender='assistant',
                             status=MessageStatusEnum.APPROVED.value,
                             type=parsed['type'],
                             text=parsed['text'],
                             message_id=parsed['message_id'],
                             created_at=sent_at,
                             updated_at=sent_at))

    if not saved:
        return []

    session.add_all(saved)

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    print(f'  [fb] записано строк-близнецов: {len(saved)}')

    return saved


async def _mark_message_sent(message: Message,
                             sent_id: str | None,
                             session: AsyncSession,
                             redis_pool: ArqRedis,
                             sibling_rows: list[dict] | None = None):
    """Отмечает сообщение отправленным и запоминает его идентификатор.

    Время берём из идентификатора площадки, а не из `now()`: так у своего
    сообщения оно такое же, как было бы при разборе, и порядок переписки не
    зависит от того, кто строку создал.

    Сообщение и тред перечитываются из этой сессии. Пришедшие в задачу
    объекты загружены в другой, уже закрытой: читать их можно (поля
    подгружены заранее), а записи в них до базы не дойдут.
    """
    saved: Message = await get_message_only_by_id(message.id,
                                                  session)
    thread: Thread = await get_thread_by_id(message.thread_id,
                                            session)

    if not saved or not thread:
        print(f'[fb] сообщение {message.id} или его тред пропали из базы, '
              f'статус не трогаем')
        return

    timestamp = message_timestamp_ms(sent_id) if sent_id else None

    if timestamp:
        sent_at = datetime.fromtimestamp(timestamp / 1000,
                                         tz=timezone.utc)
    else:
        sent_at = datetime.now(tz=timezone.utc)

    if sent_id:
        saved.message_id = sent_id
    else:
        # Без идентификатора ближайший разбор увидит наше сообщение в
        # разметке как незнакомое и запишет вторым экземпляром: дедуп у
        # фейсбука поимённый, сверять больше нечем.
        print(f'[fb] у сообщения {message.id} не проставлен идентификатор '
              f'площадки — следующий разбор может записать его повторно')

    saved.status = MessageStatusEnum.APPROVED.value
    saved.created_at = sent_at
    saved.updated_at = sent_at

    thread.timestamp_last_seen_message = sent_at
    thread.is_unread = False

    await execute_and_catch_db_error(session.commit(),
                                     session,
                                     with_rollback=True)

    siblings = await _save_sibling_messages(thread, sibling_rows or [], session)

    # Подпись к вложению площадка отправила отдельным сообщением, и его мы
    # только что записали. Своей строке текст поэтому больше не нужен: она
    # взяла себе идентификатор картинки, а текст несёт близнец. Без этого
    # одна и та же подпись лежала бы в базе дважды — тот самый дубль,
    # который видно в переписке и который дважды уедет в контекст модели.
    #
    # Снимаем после записи близнеца, а не до: не записался — текст
    # остаётся при нас, и потерять его нельзя.
    text_twin = next((row for row in siblings if row.text), None)

    if saved.text and text_twin:
        print(f'  [fb] подпись ушла отдельным сообщением '
              f'{text_twin.message_id} — снимаю её со своей строки')

        saved.text = None

        await execute_and_catch_db_error(session.commit(),
                                         session,
                                         with_rollback=True)

    await publish_event(redis_pool,
                        type='Message updated',
                        payload={
                            'thread_id': saved.thread_id,
                            'message': {
                                'id': str(saved.id),
                                'modStatus': saved.status,
                                'ts': sent_at.strftime('%Y-%d-%m %H:%M'),
                            },
                        },
                        account_id=thread.account_id)
