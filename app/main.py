import hashlib
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from celery.result import AsyncResult
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from redis import Redis
from starlette.concurrency import run_in_threadpool

from app.celery_app import celery_app
from app import auth_store
from app.config import get_settings
from app.mailer import email_ready
from app.mail_tasks import send_account_email
from app.engine import chat, completion, stream_chat
from app.models import registry, require_chat_model
from app.prompts import RESPONSE_LENGTH_INSTRUCTION
from app.storage import (
    append_session_user,
    build_session_context,
    create_session,
    get_session,
    list_sessions,
    event_path,
    read_job,
    save_job,
    append_session_assistant,
    append_session_assistant_chunk,
    finish_session_assistant,
    start_session_assistant,
    adopt_legacy_data,
)
from app.tasks import run_chat

app = FastAPI(title="Local Inference Engine", version="0.1.0")
logger = logging.getLogger("inference_engine.auth")
SESSION_COOKIE = "jg_session"
PUBLIC_ROUTES = {
    ("GET", "/"),
    ("GET", "/favicon.ico"),
    ("GET", "/auth/me"),
    ("POST", "/auth/login"),
    ("POST", "/auth/signup"),
    ("POST", "/auth/logout"),
    ("GET", "/auth/google/config"),
    ("POST", "/auth/google"),
    ("POST", "/auth/verify"),
    ("POST", "/auth/verification"),
    ("POST", "/auth/password/forgot"),
    ("POST", "/auth/password/reset"),
}


@app.middleware("http")
async def authentication_and_security(request: Request, call_next):
    settings = get_settings()
    origin = request.headers.get("origin")
    if origin and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        allowed_origins = {item.strip().rstrip("/") for item in settings.allowed_origins.split(",") if item.strip()}
        if origin.rstrip("/") not in allowed_origins:
            return JSONResponse(status_code=403, content={"detail": "Request origin is not allowed"})

    if settings.app_env == "development":
        # Development bypass is deliberately restricted to loopback hostnames.
        if request.url.hostname not in {"localhost", "127.0.0.1", "::1"}:
            return JSONResponse(status_code=403, content={"detail": "Development mode is limited to localhost"})
        if request.url.path.startswith("/auth/") and (request.method, request.url.path) != ("GET", "/auth/me"):
            return JSONResponse(status_code=404, content={"detail": "Authentication endpoints are disabled in development mode"})
        request.state.user = _development_user()
    elif (request.method, request.url.path) not in PUBLIC_ROUTES:
        user = auth_store.user_for_session(request.cookies.get(SESSION_COOKIE))
        if user is None:
            authorization = request.headers.get("authorization", "")
            bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
            if bearer:
                if request.method != "POST" or request.url.path != "/v1/chat/completions":
                    return JSONResponse(status_code=403, content={"detail": "Service keys are only allowed for chat completions"})
                user = auth_store.user_for_api_key(bearer)
                if user is None:
                    return JSONResponse(status_code=401, content={"detail": "Service key is invalid or expired"})
                request.state.auth_method = "api_key"
            else:
                return JSONResponse(status_code=401, content={"detail": "Authentication required"})
        else:
            request.state.auth_method = "session"
        request.state.user = user

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


def _set_session_cookie(response: Response, token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        secure=settings.secure_session_cookie,
        samesite="strict",
        path="/",
    )


def _email(value: str) -> str:
    normalized = value.strip().lower()
    if len(normalized) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", normalized):
        raise HTTPException(422, "Enter a valid email address")
    return normalized


def _check_password_policy(password: str) -> None:
    if len(password) < 12 or len(password) > 128 or not password.strip():
        raise HTTPException(422, "Password must be 12 to 128 characters long")


def _development_user() -> dict:
    settings = get_settings()
    email = settings.dev_user_email.strip() or "dev@localhost"
    username = settings.dev_username.strip() or "Local developer"
    existing = auth_store.user_by_email(email)
    if existing:
        user = existing
        user["display_name"] = username
        user["dev_mode"] = True
        return user
    user_id = "dev-" + hashlib.sha256(email.lower().encode("utf-8")).hexdigest()[:24]
    return {
        "id": user_id,
        "email": email,
        "display_name": username,
        "created_at": "",
        "email_verified": True,
        "auth_methods": [],
        "dev_mode": True,
    }


class SignupRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    display_name: str = Field(min_length=1, max_length=60)
    password: str = Field(min_length=1, max_length=128)


class LoginRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class GoogleLoginRequest(BaseModel):
    credential: str = Field(min_length=20, max_length=8192)


class EmailRequest(BaseModel):
    email: str = Field(min_length=5, max_length=254)


class TokenRequest(BaseModel):
    token: str = Field(min_length=20, max_length=256)


class PasswordResetRequest(TokenRequest):
    new_password: str = Field(min_length=1, max_length=128)


class ProfileRequest(BaseModel):
    display_name: str = Field(min_length=1, max_length=60)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class APIKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    expires_in_days: int = Field(default=30, ge=1, le=365)


@app.get("/", response_class=HTMLResponse)
def chat_ui():
    page = Path(__file__).parent / "static" / "chat.html"
    return HTMLResponse(page.read_text(encoding="utf-8"))


@app.post("/auth/signup", status_code=202)
def signup(payload: SignupRequest, request: Request, response: Response):
    settings = get_settings()
    if not settings.allow_signup:
        raise HTTPException(403, "New account registration is disabled")
    verification_enabled = email_ready()
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = auth_store.consume_rate_limit(f"signup:{client_ip}", 8, 3600)
    if not allowed:
        raise HTTPException(429, f"Too many signup attempts. Try again in {retry_after} seconds.")
    email = _email(payload.email)
    display_name = payload.display_name.strip()
    if not display_name:
        raise HTTPException(422, "Display name cannot be blank")
    _check_password_policy(payload.password)
    try:
        user, first_account = auth_store.create_account(
            email, display_name, payload.password, email_verified=not verification_enabled
        )
    except FileExistsError:
        if not verification_enabled:
            raise HTTPException(409, "An account with this email already exists")
        # Keep account existence out of the response; a separate sign-in attempt
        # or verification email lets the owner recover access.
        return JSONResponse(status_code=202, content={"verification_required": True, "message": "If this address can be registered, a verification link will be sent."})

    if not verification_enabled:
        if first_account:
            adopt_legacy_data(user["id"])
        _set_session_cookie(response, auth_store.issue_session(user["id"]))
        return JSONResponse(status_code=201, content={"authenticated": True, "user": user})

    token = auth_store.issue_action_token(user["id"], "verify_email")
    try:
        send_account_email.delay(email, token, "verify_email")
    except Exception as exc:
        logger.error("Could not queue account verification email (%s)", type(exc).__name__)
        raise HTTPException(503, "Your account is saved, but the email queue is unavailable. Please retry verification shortly.") from exc
    return JSONResponse(status_code=202, content={"verification_required": True, "message": "If this address can be registered, a verification link will be sent."})


@app.post("/auth/verify")
def verify_email(payload: TokenRequest):
    verified = auth_store.verify_email_token(payload.token)
    if verified is None:
        raise HTTPException(400, "This verification link is invalid, expired, or already used")
    user, first_account = verified
    if first_account:
        adopt_legacy_data(user["id"])
    return {"verified": True, "message": "Email verified. You can now sign in."}


@app.post("/auth/verification")
def resend_verification(payload: EmailRequest, request: Request):
    email = _email(payload.email)
    client_ip = request.client.host if request.client else "unknown"
    email_key = hashlib.sha256(email.encode("utf-8")).hexdigest()
    allowed, retry_after = auth_store.consume_rate_limit(f"verify-resend:{client_ip}", 6, 900)
    email_allowed, email_retry = auth_store.consume_rate_limit(f"verify-resend-email:{email_key}", 3, 3600)
    if not allowed or not email_allowed:
        raise HTTPException(429, f"Too many requests. Try again in {max(retry_after, email_retry)} seconds.")
    user = auth_store.user_needing_verification(email)
    if user and email_ready():
        token = auth_store.issue_action_token(user["id"], "verify_email")
        try:
            send_account_email.delay(email, token, "verify_email")
        except Exception as exc:
            logger.error("Could not queue verification email (%s)", type(exc).__name__)
    return {"message": "If the address needs verification, an email will be sent."}


@app.post("/auth/password/forgot")
def forgot_password(payload: EmailRequest, request: Request):
    email = _email(payload.email)
    client_ip = request.client.host if request.client else "unknown"
    email_key = hashlib.sha256(email.encode("utf-8")).hexdigest()
    allowed, retry_after = auth_store.consume_rate_limit(f"password-reset:{client_ip}", 6, 900)
    email_allowed, email_retry = auth_store.consume_rate_limit(f"password-reset-email:{email_key}", 3, 3600)
    if not allowed or not email_allowed:
        raise HTTPException(429, f"Too many requests. Try again in {max(retry_after, email_retry)} seconds.")
    user = auth_store.user_for_password_reset(email)
    if user and email_ready():
        token = auth_store.issue_action_token(user["id"], "reset_password")
        try:
            send_account_email.delay(email, token, "reset_password")
        except Exception as exc:
            logger.error("Could not queue password reset email (%s)", type(exc).__name__)
    return {"message": "If an eligible account exists, a password reset link will be sent."}


@app.post("/auth/password/reset")
def reset_password(payload: PasswordResetRequest):
    _check_password_policy(payload.new_password)
    if not auth_store.reset_password(payload.token, payload.new_password):
        raise HTTPException(400, "This reset link is invalid, expired, or already used")
    return {"reset": True, "message": "Password updated. Sign in with your new password."}


@app.get("/auth/google/config")
def google_signin_config(request: Request):
    settings = get_settings()
    if not settings.google_client_id:
        return {"enabled": False}
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = auth_store.consume_rate_limit(f"google-config:{client_ip}", 60, 60)
    if not allowed:
        raise HTTPException(429, f"Too many sign-in initializations. Try again in {retry_after} seconds.")
    return {"enabled": True, "client_id": settings.google_client_id, "nonce": auth_store.issue_google_nonce()}


@app.post("/auth/google")
def google_signin(payload: GoogleLoginRequest, request: Request, response: Response):
    settings = get_settings()
    if not settings.google_client_id:
        raise HTTPException(503, "Google sign-in is not configured")
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = auth_store.consume_rate_limit(f"google-login:{client_ip}", 12, 900)
    if not allowed:
        raise HTTPException(429, f"Too many sign-in attempts. Try again in {retry_after} seconds.")
    try:
        from google.auth.transport.requests import Request as GoogleRequest
        from google.oauth2 import id_token
        claims = id_token.verify_oauth2_token(payload.credential, GoogleRequest(timeout=5), settings.google_client_id)
    except Exception as exc:
        raise HTTPException(401, "Google credential could not be verified") from exc
    email_claim = claims.get("email")
    email = email_claim.strip().lower() if isinstance(email_claim, str) else ""
    nonce = claims.get("nonce", "")
    valid_email = bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email))
    if (claims.get("iss") not in {"accounts.google.com", "https://accounts.google.com"}
            or not claims.get("sub") or claims.get("email_verified") is not True or not valid_email
            or not auth_store.consume_google_nonce(nonce)):
        raise HTTPException(401, "Google credential is invalid or expired; try again")
    try:
        user, first_account = auth_store.create_or_get_google_account(
            email, claims.get("name", "")[:60], claims["sub"], settings.allow_signup
        )
    except FileExistsError as exc:
        raise HTTPException(409, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    if first_account:
        adopt_legacy_data(user["id"])
    _set_session_cookie(response, auth_store.issue_session(user["id"]))
    return {"authenticated": True, "user": user}


@app.post("/auth/login")
def login(payload: LoginRequest, request: Request, response: Response):
    email = _email(payload.email)
    client_ip = request.client.host if request.client else "unknown"
    ip_allowed, ip_retry = auth_store.consume_rate_limit(f"login-ip:{client_ip}", 12, 900)
    email_allowed, email_retry = auth_store.consume_rate_limit(f"login-email:{email}", 6, 900)
    if not ip_allowed or not email_allowed:
        raise HTTPException(429, f"Too many sign-in attempts. Try again in {max(ip_retry, email_retry)} seconds.")
    user = auth_store.verify_credentials(email, payload.password)
    if user is None:
        raise HTTPException(401, "Email or password is incorrect")
    if not user.get("email_verified", True):
        raise HTTPException(403, "Verify your email before signing in")
    _set_session_cookie(response, auth_store.issue_session(user["id"]))
    return {"authenticated": True, "user": user}


@app.get("/auth/me")
def current_user(request: Request):
    settings = get_settings()
    if settings.app_env == "development":
        return {
            "authenticated": True,
            "auth_required": False,
            "dev_mode": True,
            "user": request.state.user,
            "signup_enabled": False,
            "email_auth_enabled": False,
            "google_signin_enabled": False,
        }
    verification_enabled = email_ready()
    user = auth_store.user_for_session(request.cookies.get(SESSION_COOKIE))
    if user is None:
        return {
            "authenticated": False,
            "user": None,
            "signup_enabled": settings.allow_signup,
            "email_auth_enabled": True,
            "email_verification_enabled": verification_enabled,
            "google_signin_enabled": bool(settings.google_client_id),
        }
    return {
        "authenticated": True,
        "user": user,
        "signup_enabled": settings.allow_signup,
        "email_auth_enabled": True,
        "email_verification_enabled": verification_enabled,
        "google_signin_enabled": bool(settings.google_client_id),
    }


@app.post("/auth/logout")
def logout(request: Request, response: Response):
    auth_store.revoke_session(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(key=SESSION_COOKIE, path="/", httponly=True, secure=get_settings().secure_session_cookie, samesite="strict")
    return {"authenticated": False}


@app.patch("/auth/me")
def update_current_user(payload: ProfileRequest, request: Request):
    display_name = payload.display_name.strip()
    if not display_name:
        raise HTTPException(422, "Display name cannot be blank")
    user = auth_store.update_profile(request.state.user["id"], display_name)
    if user is None:
        raise HTTPException(401, "Authentication required")
    return {"authenticated": True, "user": user}


@app.post("/auth/password")
def change_password(payload: PasswordChangeRequest, request: Request, response: Response):
    _check_password_policy(payload.new_password)
    user_id = request.state.user["id"]
    if not auth_store.change_password(user_id, payload.current_password, payload.new_password):
        raise HTTPException(400, "Current password is incorrect")
    _set_session_cookie(response, auth_store.issue_session(user_id))
    return {"changed": True}


@app.post("/auth/api-keys", status_code=201)
def create_service_api_key(payload: APIKeyCreateRequest, request: Request):
    name = payload.name.strip()
    if not name:
        raise HTTPException(422, "Key name cannot be blank")
    try:
        raw_key, record = auth_store.create_api_key(request.state.user["id"], name, payload.expires_in_days)
    except KeyError as exc:
        raise HTTPException(401, "Authentication required") from exc
    return {**record, "key": raw_key, "message": "Copy this key now. It will not be shown again."}


@app.get("/auth/api-keys")
def get_service_api_keys(request: Request):
    return {"data": auth_store.list_api_keys(request.state.user["id"])}


@app.delete("/auth/api-keys/{key_id}")
def delete_service_api_key(key_id: str, request: Request):
    if not auth_store.revoke_api_key(request.state.user["id"], key_id):
        raise HTTPException(404, "Service key not found")
    return {"revoked": True}


class ChatRequest(BaseModel):
    model: str = "llama-3.2-3b-instruct"
    messages: list[dict] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1, le=32768)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    stream: bool = False
    session_id: str | None = None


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
    return request.model_dump(exclude={"model", "messages", "prompt", "query", "system", "stream", "session_id"}, exclude_none=True)


def _messages_with_continuity(messages: list[dict]) -> list[dict]:
    instruction = ""
    if len(messages) >= 2:
        instruction = (
            "This request contains earlier turns from this same conversation. They are real chat history. "
            "If asked what was discussed, answer from those earlier messages. Do not say this is the beginning "
            "or that nothing happened when prior turns are included."
        )
        earlier = messages[:-1][-8:]
        recap = "\n".join(
            f"{message.get('role', 'unknown')}: {str(message.get('content', ''))[:400]}"
            for message in earlier
            if message.get("role") in {"user", "assistant"}
        )
        if recap:
            instruction += "\n\nRecent prior turns from the transcript:\n" + recap
    instruction = f"{instruction}\n\n{RESPONSE_LENGTH_INSTRUCTION}" if instruction else RESPONSE_LENGTH_INSTRUCTION
    normalized = [dict(message) for message in messages]
    if normalized[0].get("role") == "system":
        existing = normalized[0].get("content", "")
        normalized[0]["content"] = f"{existing}\n\n{instruction}" if existing else instruction
    else:
        normalized.insert(0, {"role": "system", "content": instruction})
    return normalized


def _request_context(request: ChatRequest, owner_user_id: str) -> tuple[list[dict], str | None]:
    if request.session_id:
        try:
            session = get_session(request.session_id, owner_user_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if session is None:
            raise HTTPException(404, "Chat session not found")
        latest = request.messages[-1]
        if latest.get("role") != "user" or not isinstance(latest.get("content"), str):
            raise HTTPException(422, "Session requests must end with a user message containing text")
        user_text = latest["content"]
        session = append_session_user(request.session_id, {"content": user_text}, owner_user_id)
        return build_session_context(session, user_text), user_text
    return _messages_with_continuity(request.messages), None


def _sse_chat(request: ChatRequest, messages: list[dict], user_text: str | None, owner_user_id: str):
    response_text = []
    stream_id = str(uuid4())
    try:
        if request.session_id and user_text is not None:
            start_session_assistant(request.session_id, user_text, stream_id, request.model, owner_user_id)
        for chunk in stream_chat(request.model, messages, **_options(request)):
            choice = (chunk.get("choices") or [{}])[0]
            delta_text = (choice.get("delta") or {}).get("content")
            if isinstance(delta_text, str):
                response_text.append(delta_text)
                if request.session_id and user_text is not None and delta_text:
                    append_session_assistant_chunk(request.session_id, user_text, delta_text, stream_id, request.model, owner_user_id)
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        if request.session_id and user_text is not None:
            finish_session_assistant(request.session_id, stream_id, owner_user_id)
        yield "data: [DONE]\n\n"
    except Exception as exc:
        if request.session_id and user_text is not None:
            try:
                finish_session_assistant(request.session_id, stream_id, owner_user_id, status="interrupted")
            except Exception:
                pass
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


@app.post("/v1/sessions", status_code=201)
def new_session(request: Request):
    session = create_session(request.state.user["id"])
    return {key: session[key] for key in ("id", "title", "created_at", "updated_at", "messages", "episodes")}


@app.get("/v1/sessions")
def sessions(request: Request):
    return {"object": "list", "data": list_sessions(request.state.user["id"])}


@app.get("/v1/sessions/{session_id}")
def session_detail(session_id: str, request: Request):
    try:
        session = get_session(session_id, request.state.user["id"])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if session is None:
        raise HTTPException(404, "Chat session not found")
    for episode in session.get("episodes", []):
        if episode.get("status") != "streaming":
            continue
        job_id = episode.get("id")
        job = read_job(job_id) if job_id else None
        status = job.get("status") if job else None
        if status not in {"completed", "failed"} and job_id:
            try:
                result = AsyncResult(job_id, app=celery_app)
                if result.state == "SUCCESS":
                    status = "completed"
                    if job and isinstance(result.result, dict):
                        save_job(job_id, status=status, result=result.result)
                elif result.state == "FAILURE":
                    status = "failed"
                    if job:
                        save_job(job_id, status=status, error={"type": type(result.result).__name__, "message": str(result.result)})
            except Exception:
                logger.debug("Could not reconcile session job %s", job_id, exc_info=True)
        if status in {"completed", "failed"}:
            finish_session_assistant(
                session_id,
                job_id,
                request.state.user["id"],
                status="complete" if status == "completed" else "interrupted",
            )
    session = get_session(session_id, request.state.user["id"]) or session
    return session


@app.post("/v1/chat/completions")
async def chat_completions(request: ChatRequest, http_request: Request):
    try:
        require_chat_model(request.model)
    except (ValueError, FileNotFoundError, NotImplementedError) as exc:
        raise _http_error(exc) from exc
    try:
        owner_user_id = http_request.state.user["id"]
        messages, user_text = _request_context(request, owner_user_id)
    except HTTPException:
        raise
    except (ValueError, FileNotFoundError) as exc:
        raise _http_error(exc) from exc
    if request.stream:
        return StreamingResponse(_sse_chat(request, messages, user_text, owner_user_id), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    try:
        result = await run_in_threadpool(chat, request.model, messages, **_options(request))
        if request.session_id and user_text is not None:
            assistant_text = result["choices"][0]["message"]["content"]
            append_session_assistant(request.session_id, user_text, assistant_text, str(uuid4()), request.model, owner_user_id)
        return result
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
    system = f"{request.system}\n\n{RESPONSE_LENGTH_INSTRUCTION}"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": request.query}]
    try:
        result = await run_in_threadpool(chat, request.model, messages, **_options(request))
        return {"model": request.model, "query": request.query, "answer": result["choices"][0]["message"]["content"], "usage": result.get("usage")}
    except (ValueError, FileNotFoundError, NotImplementedError) as exc:
        raise _http_error(exc) from exc
    except Exception as exc:
        raise HTTPException(500, f"Inference failed: {exc}") from exc


@app.post("/v1/jobs", status_code=202)
def submit_job(payload: ChatRequest, http_request: Request):
    try:
        # Validate model and path before accepting work.
        from app.models import require_chat_model
        require_chat_model(payload.model)
    except (ValueError, FileNotFoundError, NotImplementedError) as exc:
        raise _http_error(exc) from exc
    try:
        owner_user_id = http_request.state.user["id"]
        messages, user_text = _request_context(payload, owner_user_id)
    except HTTPException:
        raise
    except (ValueError, FileNotFoundError) as exc:
        raise _http_error(exc) from exc
    session_id = payload.session_id

    job_id = str(uuid4())
    if session_id and user_text is not None:
        start_session_assistant(session_id, user_text, job_id, payload.model, owner_user_id)
    save_job(job_id, status="queued", model=payload.model, session_id=session_id, owner_user_id=owner_user_id, request={"messages": payload.messages, "options": _options(payload)})
    try:
        run_chat.apply_async(args=[payload.model, messages, _options(payload), session_id, user_text, owner_user_id], task_id=job_id)
    except Exception as exc:
        if session_id and user_text is not None:
            finish_session_assistant(session_id, job_id, owner_user_id, status="interrupted")
        save_job(job_id, status="failed", error={"type": type(exc).__name__, "message": "Could not queue inference job."})
        raise HTTPException(503, "The inference worker is unavailable.") from exc
    return {"id": job_id, "object": "inference.job", "status": "queued", "session_id": session_id, "status_url": f"/v1/jobs/{job_id}"}


@app.get("/v1/jobs/{job_id}/events")
def stream_job_events(job_id: str, request: Request, last_event_id: str | None = Header(default=None, alias="Last-Event-ID")):
    try:
        record = read_job(job_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if record is None or record.get("owner_user_id") != request.state.user["id"]:
        raise HTTPException(404, "Job not found")

    def events():
        journal = event_path(job_id)
        byte_offset = 0
        sequence = 0
        try:
            last_sequence = max(0, int(last_event_id or "0"))
        except ValueError:
            last_sequence = 0
        next_status_check = 0.0
        last_keepalive = time.monotonic()

        while True:
            complete_lines = []
            try:
                with journal.open("rb") as handle:
                    handle.seek(byte_offset)
                    pending = handle.read()
                newline = pending.rfind(b"\n")
                if newline >= 0:
                    complete_lines = pending[: newline + 1].splitlines()
                    byte_offset += newline + 1
            except FileNotFoundError:
                pass

            for raw_line in complete_lines:
                sequence += 1
                if sequence <= last_sequence:
                    continue
                try:
                    event = json.loads(raw_line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    logger.warning("Skipping malformed event line for job %s", job_id)
                    continue
                if event.get("type") == "chunk":
                    session_id = record.get("session_id")
                    if session_id:
                        session = get_session(session_id, record.get("owner_user_id"))
                        if session is not None:
                            yield f"id: {sequence}\nevent: session\ndata: {json.dumps(session, ensure_ascii=False)}\n\n"
                    else:
                        yield f"id: {sequence}\ndata: {json.dumps(event.get('data', {}), ensure_ascii=False)}\n\n"
                elif event.get("type") == "error":
                    yield f"id: {sequence}\nevent: error\ndata: {json.dumps({'error': event.get('data', {})}, ensure_ascii=False)}\n\n"
                elif event.get("type") == "done":
                    yield f"id: {sequence}\ndata: [DONE]\n\n"
                    return

            now = time.monotonic()
            current = read_job(job_id)
            if now >= next_status_check:
                next_status_check = now + 1.0
                terminal_from_celery = False
                try:
                    result = AsyncResult(job_id, app=celery_app)
                    if result.state == "SUCCESS" and current and current.get("status") not in {"completed", "failed"}:
                        value = result.result if isinstance(result.result, dict) else None
                        current = save_job(job_id, status="completed", result=value)
                        if record.get("session_id"):
                            finish_session_assistant(record["session_id"], job_id, record.get("owner_user_id"))
                        terminal_from_celery = True
                    elif result.state == "FAILURE" and current and current.get("status") not in {"completed", "failed"}:
                        error = {"type": type(result.result).__name__, "message": str(result.result)}
                        current = save_job(job_id, status="failed", error=error)
                        if record.get("session_id"):
                            finish_session_assistant(record["session_id"], job_id, record.get("owner_user_id"), status="interrupted")
                        terminal_from_celery = True
                except Exception:
                    logger.debug("Celery status lookup failed for job %s", job_id, exc_info=True)

                if current and current.get("status") in {"running", "queued"} and not terminal_from_celery:
                    timeout = get_settings().job_inactivity_timeout_seconds
                    try:
                        if current["status"] == "running":
                            try:
                                activity_time = journal.stat().st_mtime
                            except FileNotFoundError:
                                activity_time = datetime.fromisoformat(current["updated_at"].replace("Z", "+00:00")).timestamp()
                        else:
                            activity_time = datetime.fromisoformat(current["created_at"].replace("Z", "+00:00")).timestamp()
                            timeout = get_settings().job_queue_timeout_seconds
                    except (KeyError, ValueError):
                        activity_time = time.time()
                    if time.time() - activity_time > timeout:
                        try:
                            celery_app.control.revoke(job_id, terminate=True, signal="SIGTERM")
                        except Exception:
                            logger.warning("Could not revoke inactive inference job %s", job_id, exc_info=True)
                        error = {"type": "InferenceTimeout", "message": "No inference progress was saved before the inactivity timeout."}
                        current = save_job(job_id, status="failed", error=error)
                        if record.get("session_id"):
                            try:
                                finish_session_assistant(record["session_id"], job_id, record.get("owner_user_id"), status="interrupted")
                            except Exception:
                                logger.exception("Could not mark inactive job %s as interrupted", job_id)

            if current and current.get("status") in {"completed", "failed"}:
                if current["status"] == "failed":
                    error = current.get("error") or {"type": "InferenceError", "message": "Inference job failed."}
                    yield f"event: error\ndata: {json.dumps({'error': error}, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                return

            if now - last_keepalive >= 15:
                yield ": keep-alive\n\n"
                last_keepalive = now
            time.sleep(0.25)

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/v1/jobs/{job_id}")
def get_job(job_id: str, request: Request):
    record = read_job(job_id)
    if record is None or record.get("owner_user_id") != request.state.user["id"]:
        raise HTTPException(404, "Job not found")
    result = AsyncResult(job_id, app=celery_app)
    # Celery is authoritative while active; the JSON record remains readable after result expiry.
    if result.state in {"PENDING", "STARTED", "RETRY", "SUCCESS", "FAILURE"} and result.state != "PENDING":
        record["status"] = {"STARTED": "running", "RETRY": "queued", "SUCCESS": "completed", "FAILURE": "failed"}.get(result.state, record["status"])
    return record
