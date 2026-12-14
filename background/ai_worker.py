from .tasks import (background_ai_generation,
                    background_coffee_scenario,
                    background_how_are_you_generation,
                    background_link_scenario)
from background.base import (redis_settings,
                             _redis_pool,
                             get_redis_background_pool)

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore

from db.base import session

from config import REDIS_HOST, REDIS_PASSWORD, JOB_STORE_URL


async def startup(ctx):
    global _redis_pool
    # jobstores = {
    #     'sqlalchemy': SQLAlchemyJobStore(url=JOB_STORE_URL),
    # }

    # Создание и настройка планировщика
    # scheduler = AsyncIOScheduler(jobstores=jobstores)

    if not _redis_pool:
        _redis_pool = await get_redis_background_pool()

    # scheduler.start()
    #
    # ctx['scheduler'] = scheduler
    ctx['sessionmaker'] = session
    ctx['redis_pool'] = _redis_pool    
    #
    print("Worker for parse threads is starting up...")

async def shutdown(ctx):
    print("Worker for parse threads is shutting down...")

class WorkerSettings:
    functions = [
        background_ai_generation,
        background_coffee_scenario,
        background_how_are_you_generation,
        background_link_scenario,
        ]
    on_startup = startup
    on_shutdown = shutdown
    queue_name = "arq:ai"
    redis_settings = redis_settings
    max_jobs = 20
    keep_result = 0
    job_timeout = 900
    job_defaults = {
        'max_tries': 3,
    }


