from app.celery_app import celery_app
from datetime import datetime, timezone

from app.engine import stream_chat
from app.storage import append_session_assistant, emit_event, save_job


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
            emit_event(job_id, {"type": "chunk", "data": chunk})
            choice = (chunk.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                content.append(delta["content"])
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
            append_session_assistant(session_id, user_text, "".join(content), job_id, model, owner_user_id)
        emit_event(job_id, {"type": "done"})
        save_job(job_id, status="completed", model=model, result=result)
        return result
    except Exception as exc:
        error = {"type": type(exc).__name__, "message": str(exc)}
        emit_event(job_id, {"type": "error", "data": error})
        emit_event(job_id, {"type": "done"})
        save_job(job_id, status="failed", model=model, error=error)
        raise
