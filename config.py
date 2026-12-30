import os

from dotenv import load_dotenv

from sqlalchemy.engine import URL


load_dotenv()


#DATABASE
DB_USER = os.environ.get('POSTGRES_USER')
DB_PASS = os.environ.get('POSTGRES_PASSWORD')
DB_HOST = os.environ.get('POSTGRES_HOST')
DB_PORT = os.environ.get('DB_PORT')
DB_NAME = os.environ.get('POSTGRES_DB')


db_url = URL.create(
    'postgresql+asyncpg',
    username=DB_USER,
    password=DB_PASS,
    host=DB_HOST,
    port=DB_PORT,
    database=DB_NAME,
)


#Redis
REDIS_HOST = os.environ.get('REDIS_HOST')
REDIS_PASSWORD = os.environ.get('REDIS_PASSWORD')
REDIS_PORT = os.environ.get('REDIS_PORT')

REDIS_URL = f"redis://:{REDIS_PASSWORD}@{REDIS_HOST}:{REDIS_PORT}/0"

# JWT
JWT_SECRET_KEY = os.environ.get('JWT_SECRET_KEY')
JWT_ALGORITHM = os.environ.get('JWT_ALGORITHM')

# API
API_PREFIX = '/api'

SECRET_FOR_PASSWORD = os.environ.get('SECRET_FOR_PASSWORD')


SECRET_API = os.environ.get('SECRET_API')


ADMIN_URL = os.environ.get('ADMIN_URL')


JOB_STORE_URL= f'postgresql+psycopg2://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}'

X_TOKEN = os.environ.get('X_TOKEN')

VISION_BROWSER_HOST = os.environ.get('VISION_BROWSER_HOST')

VISION_BROWSER_PORT = os.environ.get('VISION_BROWSER_PORT')

UPLOAD_DIR = 'media'

LIMIT_FOR_RAW_LOG_MESSAGES = 20

AI_API_TOKEN = os.environ.get('AI_API_TOKEN')

DEEPSEEK_API_TOKEN = os.environ.get('DEEPSEEK_API_TOKEN')
AI_ORCA_API_TOKEN = os.environ.get('AI_ORCA_API_TOKEN')

TRANSLATOR_URL = os.environ.get('TRANSLATOR_URL')

TRANSLATOR_PORT = os.environ.get('TRANSLATOR_PORT')

if TRANSLATOR_PORT:
    TRANSLATOR_LINK = f'{TRANSLATOR_URL}:{TRANSLATOR_PORT}'
else:
    TRANSLATOR_LINK = TRANSLATOR_URL


MEDIA_PATH = os.environ.get('MEDIA_PATH')

# Легаси: глобальный список id ящиков, общий для всех не-суперадминов.
# Код прав его больше не читает — права лежат в admin_brands. Переменная
# оставлена только ради бэкфилла в миграции a1c9e4b73f82: другого источника
# истины о том, кому что было выдано, нет. После применения миграции её
# можно убрать из окружения.
ID_LIST_FOR_PERMISSION = os.environ.get('ID_LIST_FOR_PERMISSION')

if ID_LIST_FOR_PERMISSION:
    ID_LIST_FOR_PERMISSION = [
        int(x)
        for x in ID_LIST_FOR_PERMISSION.split(",")
        if x.strip()
    ]


TYPESAFE_API_KEY = os.environ.get('TYPESAFE_API_KEY')

GENERATE_PHOTO_CAPTION = 'GENERATE_PHOTO_CAPTION'

# ---- link-сценарий (отправка фото со ссылками на соцсети) ----
# Дефолт для messages_until_action. Бэкенд предлагает это число в окне
# настроек, оператор подтверждает или меняет; в state попадает подтверждённое
# значение.
#
# Раньше здесь была пара границ и дефолт бросался случайно из 50–100. Случайность
# убрана намеренно: порог задан как 30 сообщений с момента активации, и
# предложение должно быть предсказуемым. Менять его оператор по-прежнему может —
# и в окне активации, и потом через marker='edit'.
LINK_DEFAULT_MESSAGES_UNTIL_ACTION = int(os.environ.get('LINK_DEFAULT_MESSAGES_UNTIL_ACTION', 30))

# Верхний предел того, что оператор может выставить руками.
LINK_MESSAGES_UNTIL_ACTION_LIMIT = int(os.environ.get('LINK_MESSAGES_UNTIL_ACTION_LIMIT', 1000))

# Выдержка между взятым порогом и отправкой сообщения со ссылками. Конкретная
# длительность бросается случайно из этих границ один раз — в момент, когда
# порог взят, — и сохраняется в link_state.silence_until как готовая дата.
# Хранить саму длительность нельзя: задача-будильник ходит раз в 10 минут, и
# на каждом проходе кубик бросался бы заново, так что окно не кончилось бы
# никогда.
#
# Считаем в минутах, а не в часах. Боевое окно от этого не меняется — дефолты
# те же 4 и 8 часов, — но в часах не выражается короткая выдержка, а она нужна,
# чтобы сценарий вообще можно было проверить целиком, не дожидаясь полусуток.
# Переопределяется через окружение: LINK_SILENCE_MIN_MINUTES и
# LINK_SILENCE_MAX_MINUTES.
LINK_SILENCE_MIN_MINUTES = int(os.environ.get('LINK_SILENCE_MIN_MINUTES', 4 * 60))
LINK_SILENCE_MAX_MINUTES = int(os.environ.get('LINK_SILENCE_MAX_MINUTES', 8 * 60))

# Холд между домашними фото в одном чате. Один и тот же для кофе-сценария и
# для обычного общения внутри link-сценария: иначе под «Ссылками» фото
# полетели бы чаще, чем под кофе, и поведение персонажа разъехалось бы.
HOME_PHOTO_COOLDOWN_HOURS = int(os.environ.get('HOME_PHOTO_COOLDOWN_HOURS', 2))
# Предел длины Account.social_media_links: защита от случайной простыни в директе.
SOCIAL_LINKS_LIMIT = int(os.environ.get('SOCIAL_LINKS_LIMIT', 20))

# ---- ввод текста в композер Instagram ----
# Задержка между нажатиями, мс. Значение выбирается случайно в этих границах
# один раз на строку, поэтому разные сообщения печатаются с разной скоростью.
# Дефолты совпадают с тем, что уже было зашито в отправке обычного текста.
# ---- потолок ответа модели ----
# max_tokens нужен не для экономии токенов, а для брони: OpenRouter резервирует
# под каждый запрос входные токены плюс столько выходных, сколько разрешает
# max_tokens. Не задан — резервируется полная выходная ёмкость модели, и на
# 20 параллельных задачах бюджет in-flight запросов упирается в потолок при
# живом балансе (402 in_flight_budget_exhausted).
#
# Значения — потолок, а не цель: модель не обязана его выбирать. Если ответ
# упрётся в лимит, в логе появится предупреждение об обрезке — тогда поднимайте
# соответствующую переменную, а не убирайте её.
#
# Осторожно с reasoning-моделями в Thread.ai_model (qwen3, glm): у них в
# max_tokens входят ещё и рассуждения, поэтому потолок ответа в директ им мал.
AI_MAX_TOKENS_GATE = int(os.environ.get('AI_MAX_TOKENS_GATE', 50))
AI_MAX_TOKENS_PHOTO_CHOICE = int(os.environ.get('AI_MAX_TOKENS_PHOTO_CHOICE', 50))
AI_MAX_TOKENS_CAPTION = int(os.environ.get('AI_MAX_TOKENS_CAPTION', 300))
AI_MAX_TOKENS_REPLY = int(os.environ.get('AI_MAX_TOKENS_REPLY', 800))
AI_MAX_TOKENS_TRANSLATE = int(os.environ.get('AI_MAX_TOKENS_TRANSLATE', 2000))
AI_MAX_TOKENS_CONTEXT = int(os.environ.get('AI_MAX_TOKENS_CONTEXT', 2000))
AI_MAX_TOKENS_PROFILE = int(os.environ.get('AI_MAX_TOKENS_PROFILE', 1500))
AI_MAX_TOKENS_VISION = int(os.environ.get('AI_MAX_TOKENS_VISION', 1000))

TYPING_DELAY_MIN_MS = float(os.environ.get('TYPING_DELAY_MIN_MS', 30))
TYPING_DELAY_MAX_MS = float(os.environ.get('TYPING_DELAY_MAX_MS', 90))

# ---- отправка медиа ----
# Сколько ждать вердикта по заливке: успеха ИЛИ отказа, что придёт раньше.
# Успех приходит за секунду-две, а отказ — примерно через 14 с: Instagram
# внутри сам делает две попытки записи по 7 с (видно в теле ответа 400).
# Поэтому потолок 20 с: в нормальном случае он ничего не стоит, а при отказе
# мы успеваем узнать о нём ДО нажатия Enter, даже если подпись короткая.
MEDIA_VERDICT_TIMEOUT_MS = int(os.environ.get('MEDIA_VERDICT_TIMEOUT_MS', 20_000))

# Сколько раз перевложить файл, если Instagram отказал. Их собственные
# повторы идут с тем же идентификатором заливки и помечены retriable=false —
# смысл есть только в новой сессии, то есть в повторном прикреплении.
MEDIA_UPLOAD_RETRIES = int(os.environ.get('MEDIA_UPLOAD_RETRIES', 2))

# Отменять ли отправку, когда заливка вложения провалилась.
# Instagram отвечал 400 на все попытки загрузки, и Enter в этом случае
# отправлял одну подпись без фото: для link-сценария это худший исход —
# сообщение со ссылками ушло, сценарий закрылся, а фото собеседник не увидел.
# Лучше оставить сообщение неотправленным и повторить.
ABORT_SEND_ON_UPLOAD_FAILURE = os.environ.get(
    'ABORT_SEND_ON_UPLOAD_FAILURE', 'true').lower() == 'true'

# Сколько ждать подтверждения отправки: композер очистился, вложение ушло.
SEND_CONFIRM_TIMEOUT_MS = int(os.environ.get('SEND_CONFIRM_TIMEOUT_MS', 20_000))

FB_SECURE_STORAGE_PIN = os.environ.get('FB_SECURE_STORAGE_PIN')