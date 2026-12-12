import json
from pathlib import Path
from uuid import uuid4

from celery.result import AsyncResult
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
from redis import Redis
from starlette.concurrency import run_in_threadpool

from app.celery_app import celery_app
from app.config import get_settings
from app.engine import chat, completion, stream_chat
from app.models import registry, require_chat_model
from app.storage import read_job, save_job
from app.tasks import run_chat

app = FastAPI(title="Local Inference Engine", version="0.1.0")


@app.get("/", response_class=HTMLResponse)
def chat_ui():
    page = Path(__file__).parent / "static" / "chat.html"
    return HTMLResponse(page.read_text(encoding="utf-8"))


class ChatRequest(BaseModel):
    model: str = "llama-3.2-3b-instruct"
    messages: list[dict] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1, le=32768)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    stream: bool = False


class CompletionRequest(BaseModel):
    model: str = "llama-3.2-3b-instruct"
    prompt: str = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1, le=32768)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)


class QueryRequest(BaseModel):
    model: str = "llama-3.2-3b-instruct"
    query: str = Field(min_length=1)
    system: str = "You are a helpful assistant."
    max_tokens: int | None = Field(default=None, ge=1, le=32768)
    temperature: float | None = Field(default=None, ge=0, le=2)





def _options(request) -> dict:
    return request.model_dump(exclude={"model", "messages", "prompt", "query", "system", "stream"}, exclude_none=True)


def _sse_chat(request: ChatRequest):
    try:
        for chunk in stream_chat(request.model, request.messages, **_options(request)):
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
    except Exception as exc:
        error = {"error": {"message": str(exc), "type": type(exc).__name__}}
        yield f"data: {json.dumps(error, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, FileNotFoundError):
        return HTTPException(503, str(exc))
    if isinstance(exc, NotImplementedError):
        return HTTPException(501, str(exc))
    return HTTPException(400, str(exc))


@app.get("/health")
def health():
    settings = get_settings()
    try:
        redis_ok = bool(Redis.from_url(settings.redis_url, socket_connect_timeout=1).ping())
    except Exception:
        redis_ok = False
    models = registry()
    return {
        "status": "ok" if redis_ok else "degraded",
        "redis": "ok" if redis_ok else "unavailable",
        "model_directory": str(settings.model_dir),
        "models": models,
    }


@app.get("/v1/models")
def list_models():
    return {"object": "list", "data": registry()}


@app.post("/v1/chat/completions")
async def chat_completions(request: ChatRequest):
    if request.stream:
        try:
            require_chat_model(request.model)
        except (ValueError, FileNotFoundError, NotImplementedError) as exc:
            raise _http_error(exc) from exc
        return StreamingResponse(_sse_chat(request), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    try:
        return await run_in_threadpool(chat, request.model, request.messages, **_options(request))
    except (ValueError, FileNotFoundError, NotImplementedError) as exc:
        raise _http_error(exc) from exc
    except Exception as exc:
        raise HTTPException(500, f"Inference failed: {exc}") from exc


@app.post("/v1/completions")
async def completions(request: CompletionRequest):
    try:
        return await run_in_threadpool(completion, request.model, request.prompt, **_options(request))
    except (ValueError, FileNotFoundError, NotImplementedError) as exc:
        raise _http_error(exc) from exc
    except Exception as exc:
        raise HTTPException(500, f"Inference failed: {exc}") from exc


@app.post("/v1/query")
async def query(request: QueryRequest):
    messages = [{"role": "system", "content": request.system}, {"role": "user", "content": request.query}]
    try:
        result = await run_in_threadpool(chat, request.model, messages, **_options(request))
        return {"model": request.model, "query": request.query, "answer": result["choices"][0]["message"]["content"], "usage": result.get("usage")}
    except (ValueError, FileNotFoundError, NotImplementedError) as exc:
        raise _http_error(exc) from exc
    except Exception as exc:
        raise HTTPException(500, f"Inference failed: {exc}") from exc


@app.post("/v1/jobs", status_code=202)
def submit_job(request: ChatRequest):
    try:
        # Validate model and path before accepting work.
        from app.models import require_chat_model
        require_chat_model(request.model)
    except (ValueError, FileNotFoundError, NotImplementedError) as exc:
        raise _http_error(exc) from exc
    job_id = str(uuid4())
    save_job(job_id, status="queued", model=request.model, request={"messages": request.messages, "options": _options(request)})
    run_chat.apply_async(args=[request.model, request.messages, _options(request)], task_id=job_id)
    return {"id": job_id, "object": "inference.job", "status": "queued", "status_url": f"/v1/jobs/{job_id}"}


@app.get("/v1/jobs/{job_id}/events")
def stream_job_events(job_id: str, last_event_id: str | None = Header(default=None, alias="Last-Event-ID")):
    try:
        record = read_job(job_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if record is None:
        raise HTTPException(404, "Job not found")

    def events():
        client = Redis.from_url(get_settings().redis_url, decode_responses=True)
        key = f"inference:events:{job_id}"
        last_id = last_event_id or "0-0"
        while True:
            batches = client.xread({key: last_id}, count=64, block=1000)
            if not batches:
                yield ": keep-alive\n\n"
                current = read_job(job_id)
                if current and current.get("status") in {"completed", "failed"}:
                    yield "data: [DONE]\n\n"
                    return
                continue
            for _, entries in batches:
                for event_id, fields in entries:
                    last_id = event_id
                    event = json.loads(fields["payload"])
                    if event["type"] == "chunk":
                        yield f"id: {event_id}\ndata: {json.dumps(event['data'], ensure_ascii=False)}\n\n"
                    elif event["type"] == "error":
                        yield f"id: {event_id}\nevent: error\ndata: {json.dumps({'error': event['data']}, ensure_ascii=False)}\n\n"
                    elif event["type"] == "done":
                        yield f"id: {event_id}\ndata: [DONE]\n\n"
                        return

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/v1/jobs/{job_id}")
def get_job(job_id: str):
    record = read_job(job_id)
    if record is None:
        raise HTTPException(404, "Job not found")
    result = AsyncResult(job_id, app=celery_app)
    # Celery is authoritative while active; the JSON record remains readable after result expiry.
    if result.state in {"PENDING", "STARTED", "RETRY", "SUCCESS", "FAILURE"} and result.state != "PENDING":
        record["status"] = {"STARTED": "running", "RETRY": "queued", "SUCCESS": "completed", "FAILURE": "failed"}.get(result.state, record["status"])
    return record
