from app.celery_app import celery_app
from datetime import datetime, timezone
import logging

from app.engine import stream_chat
from app.storage import append_session_assistant_chunk, emit_event, finish_session_assistant, save_job

logger = logging.getLogger(__name__)


@celery_app.task(bind=True, name="inference.chat")
def run_chat(self, model: str, messages: list[dict], options: dict | None = None, session_id: str | None = None, user_text: str | None = None, owner_user_id: str | None = None) -> dict:
    job_id = self.request.id
    save_job(job_id, status="running", model=model)
    try:
        content = []
        first_chunk = None
        finish_reason = "stop"
        for chunk in stream_chat(model, messages, **(options or {})):
            if first_chunk is None:
                first_chunk = chunk
            choice = (chunk.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                delta_text = delta["content"]
                content.append(delta_text)
                if session_id and user_text is not None and delta_text:
                    append_session_assistant_chunk(session_id, user_text, delta_text, job_id, model, owner_user_id)
            emit_event(job_id, {"type": "chunk", "data": chunk})
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
        result = {
            "id": (first_chunk or {}).get("id", job_id),
            "object": "chat.completion",
            "created": (first_chunk or {}).get("created", int(datetime.now(timezone.utc).timestamp())),
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(content)}, "finish_reason": finish_reason}],
        }
        if session_id and user_text is not None:
            finish_session_assistant(session_id, job_id, owner_user_id)
        save_job(job_id, status="completed", model=model, result=result)
        try:
            emit_event(job_id, {"type": "done"})
        except Exception:
            logger.exception("Could not append completion event for job %s", job_id)
        return result
    except Exception as exc:
        if session_id and user_text is not None:
            try:
                finish_session_assistant(session_id, job_id, owner_user_id, status="interrupted")
            except Exception:
                logger.exception("Could not mark session %s as interrupted", session_id)
        error = {"type": type(exc).__name__, "message": str(exc)}
        save_job(job_id, status="failed", model=model, error=error)
        try:
            emit_event(job_id, {"type": "error", "data": error})
            emit_event(job_id, {"type": "done"})
        except Exception:
            logger.exception("Could not append failure events for job %s", job_id)
        raise
