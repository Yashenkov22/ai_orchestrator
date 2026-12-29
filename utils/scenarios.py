from random import shuffle
from datetime import datetime, timezone, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from db.base import Account, CoffeeScenarioPhoto, Thread, Message

from utils.ai import (ask_is_photo_requested, generate_caption_to_coffee_scenario_photo,
                     generate_new_message_to_thread, generate_new_message_to_thread_coffee_scenario,
                     like_jev_ai_request, select_photo_for_thread)
from utils.enums import CoffeeStepTypeSchema, ScenarioPhotoPurposeEnum
from utils.schemas import (CoffeeStateSchema, GeneratedAnswerSchema,
                           LinkStateSchema, PreparingDataSchema)

# from typesafe_sdk import AsyncTypeSafeClient, Choice, Noul

from utils.base import get_raw_messages_log_and_new_last_message_id

from config import (GENERATE_PHOTO_CAPTION, HOME_PHOTO_COOLDOWN_HOURS,
                    TYPESAFE_API_KEY)


# coffee_scenario = {
#     'step_1': '''
#         Напиши, что ты устала.
#         Конкретную формулировку выбери самостоятельно в зависимости от контекста переписки:
#         насколько сильно ты устала и от чего именно.
#     ''',
#     'step_2': '''
#         Отправь подготовленное фото «Кофе-Уставшая».
#     ''',
#     'step_3': '''
#         Узнай, сможет ли он угостить тебя кофе. Подразумевается, что ты и собеседник в разных городах.
#     ''',
#     'step_4': '''
#        Отправь подготовленное фото «Кофе-Счастливая».
#     ''',
# }

base_coffee_state = {
    'status': 'active',
    'logs': {},
    'preparing_data': {},
    'current_step': 1,
    'is_scenario_step': True,
}

# coffee_scenario = {

#     'step_1': {
#         'type': CoffeeStepTypeSchema.TEXT_MESSAGE,
#         'instruction': '''
#             Напиши, что ты устала. Сделай это с легким намеком на то, что впереди еще дела, а у тебя уже нет сил.
#             Конкретную формулировку выбери самостоятельно в зависимости от контекста переписки:
#             насколько сильно ты устала и от чего именно.
#         '''
#     },
#     'step_2': {
#         'type': CoffeeStepTypeSchema.PHOTO_MESSAGE,
#         'instruction': '''
#             Отправь подготовленное фото «Кофе-до».
#         '''
#     },
#     'step_3': {
#         'type': CoffeeStepTypeSchema.TEXT_MESSAGE,
#         'instruction': '''
#             Узнай, сможет ли он угостить(оплатить) тебя кофе. Подразумевается, что ты и собеседник в разных городах.
#         '''
#     },
#     'step_4': {
#         'type': CoffeeStepTypeSchema.MODERATING,
#         'instruction': '''
#             Ожидание модерации, куда скинуть на кофе.
#         '''
#     },






#     'step_5': {
#         'type': CoffeeStepTypeSchema.TEXT_MESSAGE,
#         'instruction': '''
#             Поблагодари собеседника, скажи что скоро отправишь фото.
#         '''
#     },
#     'step_6': {
#         'type': CoffeeStepTypeSchema.PHOTO_MESSAGE,
#         'instruction': '''
#             Отправь подготовленное фото «Кофе-после».
#         '''
#     },
# }

coffee_scenario = {
    'step_1': {
        'type': CoffeeStepTypeSchema.PREPARING,
        'instruction': '''
            Проверь, есть ли в чате 100+ текстовых сообщений. До этого момента обычное общение.
        '''
    },
    'step_2': {
        'type': CoffeeStepTypeSchema.TEXT_MESSAGE,
        'instruction': '''
            Напиши, что ты устала. Сделай это с легким намеком на то, что впереди еще дела, а у тебя уже нет сил.
            Конкретную формулировку выбери самостоятельно в зависимости от контекста переписки:
            насколько сильно ты устала и от чего именно.
        '''
    },
    'step_3': {
        'type': CoffeeStepTypeSchema.PHOTO_MESSAGE,
        'instruction': '''
            Отправь подготовленное фото «Кофе-до».
        '''
    },
    'step_4': {
        'type': CoffeeStepTypeSchema.TEXT_MESSAGE,
        'instruction': '''
            Узнай, сможет ли собеседник угостить тебя кофе. Учти, что ты и собеседник находитесь в разных городах, и собеседник не сможет угостить тебя при встрече. Единственный вариант - скинуть денег на кофе. Узнай, сможет ли он сделать это.
        '''
    },
    'step_5': {
        'type': CoffeeStepTypeSchema.MODERATING,
        'instruction': '''
            Ожидание модерации, куда скинуть на кофе.
        '''
    },
}




# async def get_request_to_jev_ai(state,
#                                 questions):
#     async with AsyncTypeSafeClient(api_key=TYPESAFE_API_KEY,
#                                    base_url='https://jev-ai.pro/api') as client:
#         response = await client.system_one(
#             state=state,
#             questions=questions,
#         )

#     return response.answers



# choice_prompt = '''Проанализируй сообщения и верни ОДНО слово из перечня [positive, negative, undefined].
#                     Слово выбирается следующим образом: есть вопрос - {question}\n
#                     Варианты ответа "positive": {positive}, "negative": {negative}, "undefined": {undefined}.
#                     Выбери наиболее подходящий ответ и верни соответствующее слово.'''


async def route_jev_coffee_scenario(thread: Thread,
                                    coffee_state: CoffeeStateSchema,
                                    last_messages: list[Message],
                                    session: AsyncSession):
    state = 'Тебе даны последние сообщения из переписки с пользователем. Ты общаешься от лица assistant, пользователь — от лица user. Вот сообщения: {}'
    
    current_step = coffee_state.current_step

    print(f'route step {current_step} for thread_id {thread.id}...')

    raw_messages_log, _, _ = await get_raw_messages_log_and_new_last_message_id(last_messages[:50],
                                                                                tz=thread.account.brand.utc)
    
    match current_step:
        case 1:
            message_limit = 100

            if len(last_messages) < message_limit:
                    print(f' -> меньше {message_limit} сообщений в шаге 1 !')
                    return {
                        'current_step': current_step,
                        'action': True,
                        'last_messages': raw_messages_log,
                        'switch_step': False,
                        'switch_to_basic_behaivor': False,
                    }
            else:
                    return {
                        'current_step': current_step,
                        'action': True,
                        'last_messages': raw_messages_log,
                        'switch_step': True,
                        'switch_to_basic_behaivor': False,
                    }
        case 2:
            _state = state.format(raw_messages_log)
            # _state += '\nХочу написать от лица assistant в следующем сообщении, что я(assistant) устала на работе(от работы)'
            # questions = {
            #     "question_1": Choice(
            #         instructions=(
            #             "Уместно ли в следующем сообщении написать от лица assistant, "
            #             "что assistant устала от работы(на работе)?"
            #         ),
            #         criteria={
            #             "yes": "Такая реплика уместна в контексте этой переписки",
            #             "no": "Такая реплика неуместна в контексте этой переписки",
            #             # "undefined": "По переписке нельзя однозначно сказать, уместно это или нет",
            #         },
            #     ),
            #     "question_2": Noul(
            #         instructions=(
            #             "Есть ли сообщение(я) от user, по типу 'Как дела', которые пока остались без ответа?"
            #         ),
            #     ),
            # }

            # jev_answer = await get_request_to_jev_ai(_state,
            #                                          questions)
            
            # choice_question_kwargs = {
            #     'question': 'Уместно ли в следующем сообщении написать от лица assistant, что assistant устала от работы(на работе)?',
            #     'positive': "Да, уместно",
            #     # 'negative': "Такая реплика неуместна в контексте этой переписки",
            #     # 'have_question': 'Есть сообщение(я) от user, по типу "Как дела", без ответа',
            #     'negative': "Нет, не уместно",
            # }

            # nual_question_kwargs = {
            #     'question': 'Есть ли сообщение(я) от user`а где он спрашивает как дела у assistant, которые остались без ответа?',
            #     'positive': "Да, есть",
            #     # 'negative': "Такая реплика неуместна в контексте этой переписки",
            #     # 'have_question': 'Есть сообщение(я) от user, по типу "Как дела", без ответа',
            #     'negative': "Нет, таких сообщений нет",
            # }
            # choice_question_kwargs = {
            #     'question': (
            #         'Можно ли естественно продолжить эту переписку сообщением от '
            #         'assistant о том, что она устала?'
            #     ),
            #     'positive': (
            #         'Да, такое сообщение можно естественно и правдоподобно '
            #         'вписать в переписку.'
            #     ),
            #     'negative': (
            #         'Нет, такое сообщение явно противоречит контексту переписки '
            #         'или предыдущим сообщениям assistant.'
            #     ),
            # }

            nual_question_kwargs = {
                'question': (
                    'Есть ли в переписке вопрос пользователя о самочувствии, '
                    'настроении или делах assistant, на который assistant ещё '
                    'не ответила по существу? Учитывай смысл вопроса, а не только '
                    'его точную формулировку.'
                ),
                'positive': (
                    'Да, есть хотя бы один такой вопрос.'
                ),
                'negative': (
                    'Нет, все подобные вопросы отсутствуют или уже получили '
                    'ответ по существу.'
                ),
            }

            # choice_answer = await like_jev_ai_request(system_prompt_kwargs=choice_question_kwargs,
            #                                        user_prompt=_state)

            nual_answer = await like_jev_ai_request(system_prompt_kwargs=nual_question_kwargs,
                                                   user_prompt=_state)
            
            # choice_result = choice_answer.lower()

            nual_result = nual_answer.lower()

            # if choice_result not in {'positive', 'negative'}:
            #     print(f'error with validate like jev answer - {choice_result}')
            #     return {
            #         'current_step': current_step,
            #         'action': False,
            #     }

            if nual_result not in {'positive', 'negative'}:
                print(f'error with validate like jev answer - {nual_result}')
                return {
                    'current_step': current_step,
                    'action': False,
                    'switch_step': False,
                    'switch_to_basic_behaivor': False,
                }
            
            # if choice_result == 'positive':
            #         return {
            #             'current_step': current_step,
            #             'action': True,
            #             'last_messages': raw_messages_log,
            #         }
            if nual_result == 'positive':
                    return {
                        'current_step': current_step,
                        'action': True,
                        'last_messages': raw_messages_log,
                        'switch_step': True,
                        'switch_to_basic_behaivor': False,
                    }
            else:
                    return {
                        'current_step': current_step,
                        'action': False,
                        'last_messages': raw_messages_log,
                        'switch_step': False,
                        'switch_to_basic_behaivor': False,
                    }

            # answer_1 = jev_answer.get('question_1') # Choice
            # answer_2 = jev_answer.get('question_2') # Noul


            # if not answer_1 and not answer_2:
            #     print('ERROR')
            # else:
            #     if answer_1.choice == 'yes' and answer_1.confidence >= 0.5:
            #         print(' -> STEP 1 | POSITIVE QUESTION 1')
            #         return {
            #             'current_step': current_step,
            #             'action': True,
            #             'last_messages': raw_messages_log,
            #         }
            #     elif answer_2.noul >= 0.6:
            #         print(' -> STEP 1 | POSITIVE QUESTION 2')
            #         return {
            #             'current_step': current_step,
            #             'action': True,
            #             'last_messages': raw_messages_log,
            #         }
            #     else:
            #         print(' -> STEP 1 | NEGATIVE')
            #         return {
            #             'current_step': current_step,
            #             'action': False,
            #             'last_messages': raw_messages_log,
            #         }
        case 3:
            # raw_messages_log, _, _ = await get_raw_messages_log_and_new_last_message_id(last_messages)
            # _state = state.format(raw_messages_log)
            # state += '\nХочу узнать как собеседник отреагировал на мое последнее сообщение(сообщение от assistant)'
            # questions = {
            #     "step_2": Choice(
            #         instructions=(
            #             "Как отреагировал собеседник на последнее сообщение от assistant?"
            #         ),
            #         criteria={
            #             "positive": "Собеседник хочет помочь/жалеет assistant",
            #             "neutral": "Собеседник не проявляет заинтересованность",
            #             "negative": "Собеседник переводит тему",
            #             # 'undefined': 'По переписке нельзя однозначно сказать, как отреагировал'
            #         },
            #     ),
            # }

            # jev_answer = await get_request_to_jev_ai(state,
            #                                          questions)

            # print(' -> jev answer', jev_answer)

            # step_answer = jev_answer.get('step_2')
            
            # if not step_answer:
            #     print('ERROR')
            # else:
            #     if step_answer.choice == 'positive' and step_answer.confidence >= 0.5:
                    # good result
                    # do step 1 (внутри меняем шаг на 2)
                    # switch to step_2 ?
            return {
                'current_step': current_step,
                'action': True,
                'last_messages': raw_messages_log,
                'switch_step': True,
                'switch_to_basic_behaivor': True,
            }
            #     else:
            #         return {
            #             'current_step': current_step,
            #             'action': False,
            #         }
            # pass
        case 4:
            # после отправки фото "До кофе"
            # raw_messages_log, _, _ = await get_raw_messages_log_and_new_last_message_id(last_messages)
            # _state = state.format(raw_messages_log)
            # state += '\nХочу узнать как собеседник отреагировал на мое последнее сообщение(сообщение от assistant)'
            # questions = {
            #     "step_3": Choice(
            #         instructions=(
            #             "Как отреагировал собеседник на последнее сообщение от assistant?"
            #         ),
            #         criteria={
            #             "positive": "Собеседник хочет помочь исправить ситуацию/жалеет assistant",
            #             # "neutral": "Собеседник не проявляет заинтересованность",
            #             # "negative": "Собеседник переводит тему",
            #             'undefined': 'По переписке нельзя однозначно сказать, как отреагировал'
            #         },
            #     ),
            # }

            # jev_answer = await get_request_to_jev_ai(state,
            #                                          questions)

            # step_answer = jev_answer.get('step_3')

            # print(' -> jev answer', jev_answer)
            
            # if not step_answer:
            #     print('ERROR')
            # else:
            #     if step_answer.choice == 'positive' and step_answer.confidence >= 0.5:
                    # good result
                    # do step 1 (внутри меняем шаг на 2)
                    # switch to step_2 ?
            return {
                'current_step': current_step,
                'action': True,
                'last_messages': raw_messages_log,
                'switch_step': True,
                'switch_to_basic_behaivor': False,
            }
                # else:
                #     return {
                #         'current_step': current_step,
                #         'action': False,
                #     }
        case 5:
            # raw_messages_log, _, _ = await get_raw_messages_log_and_new_last_message_id(last_messages)

            # print(f' -> last messages log\n{raw_messages_log}')

            _state = state.format(raw_messages_log)
            # state += '\nХочу узнать как собеседник(user) отреагировал на последние сообщения от assistant\nВ частности, на вопрос от assistant про кофе(если такой был)'
            # questions = {
            #     "question_1": Choice(
            #         instructions=(
            #             "Как собеседник отреагировал на вопрос assistant про кофе?"
            #         ),
            #         criteria={
            #             "positive": "Положительно",
            #             # "neutral": "Собеседник не проявляет заинтересованность",
            #             "negative": "Отрицательно",
            #             # 'undefined': 'По переписке пока нельзя однозначно сказать, как отреагировал'
            #         },
            #     ),
            #     "question_2": Noul(
            #         instructions=(
            #             "Есть ли в переданных сообщениях вопрос от assistant про кофе?"
            #         ),
            #         # criteria={
            #         #     "positive": "Положительно",
            #         #     # "neutral": "Собеседник не проявляет заинтересованность",
            #         #     "negative": "Отрицательно",
            #         #     # 'undefined': 'По переписке пока нельзя однозначно сказать, как отреагировал'
            #         # },
            #     ),
            # }
            # prompt = 'Проанализируй сообщения и верни ОДНО слово из перечня [positive, negative, undefined]. Слово выбирается следующим образом: есть вопрос - Как собеседник отреагировал на вопрос assistant <Сможет ли он угостить assistant кофе>?\nВарианты ответа "positive": "Положительно", "negative": "Отрицательно", "undefined": "По переписке пока нельзя однозначно сказать, как отреагировал".Выбери наиболее подходящий ответ и верни соответствующее слово.'

            # questions = {
            #     "step_4": Noul(
            #         instructions=(
            #             "Заинтересован ли собеседник вопросом от assistant "
            #             "о том, сможет ли он угостить assistant кофе?"
            #         ),
            #     ),
            # }

            # jev_answer = await get_request_to_jev_ai(state, questions)

            # jev_answer = await get_request_to_jev_ai(state,
            #                                          questions)
            choice_question_kwargs = {
                'question': 'Как собеседник отреагировал на вопрос assistant <Сможет ли он угостить assistant кофе>?',
                'positive': "Положительно",
                # 'negative': "Негативно",
                'negative': "Отрицательно",
            }

            nual_question_kwargs = {
                'question': 'Есть ли в переданных сообщениях вопрос от assistant про кофе?',
                'positive': "Да, есть",
                # 'negative': "Негативно",
                'negative': "Нет, такого вопроса",
            }

            choice_answer = await like_jev_ai_request(system_prompt_kwargs=choice_question_kwargs,
                                                      user_prompt=_state)

            nual_answer = await like_jev_ai_request(system_prompt_kwargs=nual_question_kwargs,
                                                      user_prompt=_state)

            # print(' -> jev answer', jev_answer)

            nual_result = nual_answer.lower()

            choice_result = choice_answer.lower()

            if nual_result not in {'positive', 'negative'}:
                print(f'error with validate like jev answer - {nual_result}')
                raise
            if choice_result not in {'positive', 'negative'}:
                print(f'error with validate like jev answer - {choice_result}')
                raise

            if nual_result != 'positive':
                return {
                    'current_step': current_step,
                    'action': False,
                    'last_messages': raw_messages_log,
                    'switch_step': False,
                    'switch_to_basic_behaivor': False,
                }
            if choice_result != 'positive':
                return {
                    'current_step': current_step,
                    'action': False,
                    'last_messages': raw_messages_log,
                    'switch_step': False,
                    'switch_to_basic_behaivor': False,
                }

            return {
                'current_step': current_step,
                'action': True,
                'last_messages': raw_messages_log,
                'switch_step': True,
                'switch_to_basic_behaivor': False,
            }
            # answer_1 = jev_answer.get('question_1')
            # answer_2 = jev_answer.get('question_2')
            
            # if not answer_1 and not answer_2:
            #     print('ERROR')
            # else:
            #     if answer_1.choice == 'positive' and answer_1.confidence >= 0.5:
            #         print(' -> STEP 4 | POSITIVE QUESTION 1')
            #         print(' -> перевод на модератора...')
            #         return {
            #             'current_step': current_step,
            #             'action': True,
            #             'last_messages': raw_messages_log,
            #         }
            #     elif answer_2.noul >= 0.6:
            #         print(' -> STEP 4 | POSITIVE QUESTION 2')
            #         print(' -> перевод на модератора...')
            #         return {
            #             'current_step': current_step,
            #             'action': True,
            #             'last_messages': raw_messages_log,
            #         }
            #     else:
            #         print(' -> STEP 4 | NEGATIVE')
            #         # print(' -> остался на шаге 4...')
            #         return {
            #             'current_step': current_step,
            #             'action': False,
            #         }


async def generate_home_photo_answer(thread: Thread,
                                    account: Account,
                                    home_photos: list[CoffeeScenarioPhoto],
                                    last_messages: str | None,
                                    photo_data: PreparingDataSchema,
                                    account_utc: str | None = None) -> GeneratedAnswerSchema:
    """Обычный ответ, при случае — с домашним фото.

    Повторяет логику шага PREPARING кофе-сценария: холд между фото, пропуск
    уже отправленных в этот чат, подпись от модели. Нужна для обычного общения
    внутри link-сценария, где кофе не работает, а домашние фото нужны.

    Если фото сейчас неуместно или их нет — возвращает обычный текстовый
    ответ, то есть ровно прежнее поведение.
    """
    home_photo_id = None

    if home_photos:
        time_delta = datetime.now(tz=timezone.utc) - timedelta(
            hours=HOME_PHOTO_COOLDOWN_HOURS)
        last_send_time = photo_data.last_send_time

        if last_send_time and last_send_time >= time_delta:
            print(f' -> домашнее фото на холде до'
                  f' {last_send_time + timedelta(hours=HOME_PHOTO_COOLDOWN_HOURS)}')
        else:
            home_photo_id = await select_photo_for_thread(
                account_info=account.brand.information,
                thread=thread,
                new_messages=last_messages,
                photos=home_photos,
                sent_photo_ids=photo_data.photo_list or list(),
                account_utc=account_utc,
            )
    else:
        print(' -> у аккаунта нет домашних фото, отвечаю текстом')

    if home_photo_id:
        photo = [photo for photo in home_photos if photo.id == home_photo_id][0]
        attachment = {
            'media_type': 'photo',
            'media_url': photo.media_url,
            'purpose': photo.purpose,
        }
        message_text = await generate_caption_to_coffee_scenario_photo(
            account.brand.information,
            thread,
            last_messages,
            photo.purpose,
            photo.description,
            account_utc=account_utc)
    else:
        attachment = None
        message_text = await generate_new_message_to_thread(
            account_info=account.brand.information,
            thread=thread,
            thread_context=thread.context,
            new_messages=last_messages,
            account_utc=account_utc)

    return GeneratedAnswerSchema(text=message_text,
                                 attachment=attachment,
                                 home_photo_id=home_photo_id)


async def do_current_step_coffee_scenario(jev_data: dict,
                                          thread: Thread,
                                          account: Account,
                                          coffee_state: CoffeeStateSchema,
                                          coffee_photos: list[CoffeeScenarioPhoto] | None = None,
                                          account_utc: str | None = None):
    current_step = jev_data.get('current_step')
    last_messages = jev_data.get('last_messages')

    coffee_scenario_key = f'step_{current_step}'

    scenario_step = coffee_scenario.get(coffee_scenario_key)

    scenario_step_type = scenario_step.get('type')
    scenario_step_insctruction = scenario_step.get('instruction')
    purpose = None

    if scenario_step_type == CoffeeStepTypeSchema.PREPARING:
        home_photos = [photo for photo in coffee_photos if photo.purpose == 'home_photo']

        preparing_data = coffee_state.preparing_data

        last_send_time = preparing_data.last_send_time
        used_photo_id_list = preparing_data.photo_list or list()

        time_delta = datetime.now(tz=timezone.utc) - timedelta(
            hours=HOME_PHOTO_COOLDOWN_HOURS)

        if last_send_time and last_send_time >= time_delta:
            print(f' -> actual time {datetime.now(tz=timezone.utc)} | last time send {last_send_time}')
            home_photo_id = None
        else:
            # запрос в бд, проверка по времени last_send_time
            home_photo_id = await select_photo_for_thread(
                account_info=account.brand.information,
                thread=thread,
                new_messages=last_messages,
                photos=home_photos,
                sent_photo_ids=used_photo_id_list,
                account_utc=account_utc,  # необязательно
            )

        if home_photo_id:
            photo = [photo for photo in home_photos if photo.id == home_photo_id][0]
            attachment = {
                'media_type': 'photo',
                'media_url': photo.media_url,
                'purpose': photo.purpose,
            }
            # generate photo caption
            message_text = await generate_caption_to_coffee_scenario_photo(account.brand.information,
                                                                            thread,
                                                                            last_messages,
                                                                            photo.purpose,
                                                                            photo.description,
                                                                            account_utc=account_utc)
        else:
            message_text = await generate_new_message_to_thread(account_info=thread.account.brand.information,
                                                                thread=thread,
                                                                thread_context=thread.context,
                                                                new_messages=last_messages,
                                                                account_utc=account_utc)
            attachment = None

        result = GeneratedAnswerSchema(text=message_text,
                                       attachment=attachment,
                                       home_photo_id=home_photo_id)
    
    elif scenario_step_type == CoffeeStepTypeSchema.TEXT_MESSAGE:
        message_text = await generate_new_message_to_thread_coffee_scenario(account.brand.information,
                                                                            thread,
                                                                            scenario_step_insctruction,
                                                                            new_messages=last_messages,
                                                                            account_utc=account_utc)
        # attachment = None

        result = GeneratedAnswerSchema(text=message_text)

    elif scenario_step_type == CoffeeStepTypeSchema.PHOTO_MESSAGE:
        # message_text = ''
        match current_step:
            case 3:
                purpose = 'before'

        message_text = await generate_caption_to_coffee_scenario_photo(account_info=thread.account.brand.information,
                                                                        thread=thread,
                                                                        new_messages=last_messages,
                                                                        purpose=purpose,
                                                                        account_utc=account_utc)

        photo_urls = [photo.media_url for photo in coffee_photos if photo.purpose == purpose]
        shuffle(photo_urls)
        selected_photo_url = photo_urls[0]

        attachment = {
            'media_type': 'photo',
            'media_url': selected_photo_url,
            'purpose': purpose,
        }

        result = GeneratedAnswerSchema(text=message_text,
                                       attachment=attachment)

    elif scenario_step_type == CoffeeStepTypeSchema.MODERATING:
        print(' -> waiting for moderate thread...')
        result = GeneratedAnswerSchema()
    
    return result

    



# ---------------------------------------------------------------------------
# Link-сценарий: одно фото + ссылки на соцсети подписью.
# ---------------------------------------------------------------------------

def normalize_social_links(social_media_links: list | None) -> list[str]:
    """Ссылки в том виде, в каком они уйдут в сообщение.

    Порядок — как в массиве: его задаёт оператор, ARRAY его сохраняет.
    Пустые строки и повторы отбрасываются; снимок в link_state.sent_links
    собирается этой же функцией, чтобы совпадать с отправленным текстом.
    """
    links = []

    for link in (social_media_links or []):
        if not isinstance(link, str):
            continue

        link = link.strip()

        if link and link not in links:
            links.append(link)

    return links


def format_social_links(social_media_links: list | None) -> str:
    """Блок ссылок для подписи: по одной ссылке в строке, без названий соцсетей."""
    return '\n'.join(normalize_social_links(social_media_links))


def pick_link_scenario_photo(scenario_photos: list[CoffeeScenarioPhoto] | None) -> CoffeeScenarioPhoto | None:
    """Случайное фото с purpose='links'.

    Таблица coffee_scenario_photos общая для сценариев, поэтому фильтр
    по purpose обязателен: без него в link-сценарий уедет кофейное фото.
    """
    photos = [photo for photo in (scenario_photos or [])
              if photo.purpose == ScenarioPhotoPurposeEnum.LINKS]

    if not photos:
        return None

    shuffle(photos)

    return photos[0]


async def do_link_scenario_step(thread: Thread,
                                account: Account,
                                scenario_photos: list[CoffeeScenarioPhoto] | None,
                                last_messages: str,
                                account_utc: str | None = None) -> GeneratedAnswerSchema | None:
    """Готовит сообщение со ссылками. None — отправлять нечего.

    Фото необязательно: есть фото с purpose='links' — уйдёт вместе с ним,
    нет — уйдёт один текст со ссылками. Обязательны только сами ссылки,
    ради них сценарий и существует.

    Ссылки дописывает код, а не модель: модель ссылку переврёт. В промпте
    ей прямо запрещено писать адреса (см. ask-ветку 'links' в utils.ai).
    """
    links_block = format_social_links(account.brand.social_media_links)

    if not links_block:
        print(f' -> link scenario: у аккаунта {account.id} не заполнены social_media_links')
        return None

    photo = pick_link_scenario_photo(scenario_photos)

    if not photo:
        print(f' -> link scenario: у аккаунта {account.id} нет фото с purpose=links,'
              f' отправляю только ссылки')

    caption = await generate_caption_to_coffee_scenario_photo(
        account_info=account.brand.information,
        thread=thread,
        new_messages=last_messages,
        # Без фото нужен другой промпт: иначе модель подведёт к картинке,
        # которой в сообщении не будет.
        purpose=(ScenarioPhotoPurposeEnum.LINKS.value if photo else 'links_text'),
        photo_description=photo.description if photo else None,
        account_utc=account_utc,
    )

    message_text = f'{(caption or "").strip()}\n\n{links_block}'.strip()

    attachment = None

    if photo:
        attachment = {
            'media_type': 'photo',
            'media_url': photo.media_url,
            'purpose': photo.purpose,
        }

    return GeneratedAnswerSchema(text=message_text,
                                  attachment=attachment)
