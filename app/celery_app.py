from celery import Celery

from app.config import get_settings

settings = get_settings()
celery_app = Celery(
    "inference_engine",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["app.tasks", "app.mail_tasks"],
)
celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_soft_time_limit=1800,
    task_time_limit=1860,
    result_expires=86400,
    task_routes={"accounts.send_email": {"queue": "mail"}},
)
