from app.celery_app import celery_app
from app.engine import chat
from app.storage import save_job


@celery_app.task(bind=True, name="inference.chat")
def run_chat(self, model: str, messages: list[dict], options: dict | None = None) -> dict:
    job_id = self.request.id
    save_job(job_id, status="running", model=model)
    try:
        result = chat(model, messages, **(options or {}))
        save_job(job_id, status="completed", model=model, result=result)
        return result
    except Exception as exc:
        save_job(job_id, status="failed", model=model, error={"type": type(exc).__name__, "message": str(exc)})
        raise
