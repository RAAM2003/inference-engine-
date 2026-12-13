# Local Inference Engine API Reference

This document describes the HTTP API implemented by the local inference server. The service listens on `http://127.0.0.1:8000` by default. Interactive OpenAPI documentation is also available at [`/docs`](http://localhost:8000/docs).

## Contents

- [Runtime and model support](#runtime-and-model-support)
- [Conventions](#conventions)
- [Health](#health)
- [Models](#models)
- [Chat sessions and episodic memory](#chat-sessions-and-episodic-memory)
- [Chat completions](#chat-completions)
- [Text completions](#text-completions)
- [Query](#query)
- [Queued inference jobs](#queued-inference-jobs)
- [Errors](#errors)
- [Configuration](#configuration)
- [Local storage and security](#local-storage-and-security)

## Runtime and model support

The API uses FastAPI and `llama-cpp-python` for synchronous text inference. Celery sends queued chat jobs to Redis. For queued streaming, the worker saves each generated chunk to the session JSON file and a per-job JSONL journal. The API tails that journal and sends the current saved session contents to clients as Server-Sent Events (SSE).

| Model ID | Capability | API availability |
| --- | --- | --- |
| `llama-3.2-3b-instruct` | Chat, text completion, query | Available when its configured GGUF file exists. Served by llama.cpp. |
| `wan2.1-t2v-14b` | Text-to-video | Listed for discovery; a compatible generation adapter is not configured. |
| `minimax-music3-dit` | Music generation | Listed for discovery; a compatible generation adapter is not configured. |

Only the Llama model can currently be used with the chat, completion, query, and job routes. GGUF is a file format; it does not make different model architectures interchangeable.

## Conventions

- Request and response bodies use JSON unless a route is explicitly described as SSE.
- JSON request bodies should use `Content-Type: application/json`.
- The default base URL is `http://localhost:8000`.
- Model IDs are the stable API identifiers shown by `GET /v1/models`.
- In `APP_ENV=production`, API, model, session, job, health, and documentation routes require an authenticated account. The HTML page at `/` and auth endpoints are public. In `APP_ENV=development`, authentication is bypassed for localhost development only; never use that mode on a public hostname.
- Browser authentication uses an HttpOnly, SameSite=Strict session cookie. Raw session and service API key values are never stored; only SHA-256 digests are kept in the filesystem account store.
- The server binds to loopback in the documented local setup. Public deployments need HTTPS, an intentional signup policy (verified email or closed registration), secure session cookies, and an operational security review.
- Verification and reset tokens are temporarily carried by Celery/Redis for mail delivery. Keep Redis private, authenticated, and TLS-protected when it crosses a trust boundary; never expose its port publicly.
- Standard FastAPI validation failures return HTTP `422` with a `detail` field.

## Authentication and accounts

Account credentials are stored in `DATA_DIR/auth/accounts.json`. Passwords are hashed with Argon2id and are never returned by an API. Login sessions are opaque, random tokens stored as digests server-side, expire after `SESSION_TTL_SECONDS` (default seven days), and can be revoked at logout. The cookie is `HttpOnly` and `SameSite=Strict`; set `SESSION_COOKIE_SECURE=true` when serving over HTTPS. State-changing requests that include an `Origin` header must match one of `ALLOWED_ORIGINS`.

### `POST /auth/signup`

Creates a password account. When SMTP email is configured, the account remains pending until the single-use verification link is used. Without SMTP, the account is marked verified and signed in immediately, like a local-first workspace; password recovery and email verification are unavailable until SMTP is configured. Registration is enabled by default; set `ALLOW_SIGNUP=false` after creating permitted accounts to close it. Passwords must contain 12–128 characters.

Request:

```json
{"email":"person@example.com","display_name":"Avery","password":"a long unique passphrase"}
```

Returns `202 Accepted` with a generic verification message when email verification is enabled. Without SMTP, returns `201 Created`, sets the authenticated session cookie, and returns the new user. Returns `409` for a duplicate email in no-email mode, `422` for invalid input, `429` after signup rate limits, or `403` when signup is disabled.

### `POST /auth/verify`

Accepts `{"token":"<email verification token>"}`. The token is stored only as a SHA-256 digest, expires after 30 minutes, and is single-use. Returns `{ "verified": true }`; invalid or expired tokens return `400`. The web UI accepts the emailed `#verify=...` link and calls this endpoint; the fragment keeps the token out of HTTP requests and access logs.

### `POST /auth/verification`

Accepts `{"email":"person@example.com"}` and resends a verification link when a pending account exists. The response is generic regardless of account existence.

### `POST /auth/password/forgot`

Accepts `{"email":"person@example.com"}` and sends a reset link only for an existing, verified password account. The response is generic regardless of account existence.

### `POST /auth/password/reset`

Accepts `{"token":"<reset token>","new_password":"a new long passphrase"}`. Tokens expire after 30 minutes and can be used once. A successful reset revokes all active sessions. The UI accepts the emailed `#reset=...` link; the fragment keeps the token out of HTTP requests and access logs. Invalid or expired tokens return `400`.

### `POST /auth/login`

Signs in with an email and password. Request:

```json
{"email":"person@example.com","password":"a long unique passphrase"}
```

Returns `200`, sets a new session cookie, and returns the public user object with `id`, `email`, `display_name`, `created_at`, `email_verified`, and `auth_methods`. Incorrect credentials use the same `401` response. Unverified email accounts receive `403`. Login attempts are rate-limited per IP and email.

### Google Identity Services

Set `GOOGLE_CLIENT_ID` to a Google OAuth Web application client ID and add the app origin (for local development, `http://localhost:8000`) to its authorized JavaScript origins in Google Cloud Console. No client secret is used by this browser flow.

`GET /auth/google/config` returns `{ "enabled": false }` when unconfigured. When enabled, it returns the client ID and a short-lived one-time nonce used to bind the credential to this sign-in attempt. The UI uses Google Identity Services to obtain the ID token.

`POST /auth/google` accepts `{ "credential": "<Google ID token>" }`. The server verifies the signature, audience, issuer, expiry, verified email, and nonce, then finds or creates the local account and sets the standard JUNGLEGREEN session cookie. If the verified email already belongs to a password account, Google is not automatically linked; the existing sign-in method must be used. New-account creation observes `ALLOW_SIGNUP`; Google sign-in is rate-limited. Errors include `401` for invalid credentials, `403` when signup is disabled for a new account, `409` for an email or identity conflict, and `503` when Google sign-in is not configured.

### `GET /auth/me`

Public status endpoint used by the sign-in page. Returns `200` in either state:

```json
{"authenticated":false,"user":null,"signup_enabled":true,"email_auth_enabled":true,"email_verification_enabled":false}
```

When signed in, `user` contains `id`, `email`, `display_name`, and `created_at`. `email_verification_enabled` reports whether SMTP email verification and recovery are configured. Password login remains available without SMTP.

### `POST /auth/logout`

Revokes the current server-side session and clears the cookie. Returns `{ "authenticated": false }`.

### `PATCH /auth/me`

Requires authentication. Updates the current user’s display name.

```json
{"display_name":"Avery R."}
```

### `POST /auth/password`

Requires authentication. Changes the password, revokes all existing sessions, and creates a replacement session for the current browser.

```json
{"current_password":"old long passphrase","new_password":"new unique passphrase, 12+ chars"}
```

Password reset is available through the email flow above. Google-only accounts do not have a local password to change.

### Service API keys

Signed-in users can create expiring service keys from the account menu's **Service API keys** panel or through these endpoints:

- `POST /auth/api-keys` with `{"name":"Revolution Agent Space","expires_in_days":30}` creates a key. Expiry must be 1–365 days. The raw key is returned once; copy it when created.
- `GET /auth/api-keys` lists the signed-in user's key names, IDs, and expiry dates. It never returns key material.
- `DELETE /auth/api-keys/{key_id}` revokes one of the signed-in user's keys.

Keys are stored as SHA-256 digests under `DATA_DIR/auth/accounts.json`. They are accepted only as `Authorization: Bearer <key>` on `POST /v1/chat/completions`; other routes reject service-key auth. Expired and revoked keys are rejected. Set the copied value as `INFERENCE_API_KEY` in Revolution's environment, then restart its worker.

## Health

### `GET /health`

Returns Redis reachability, the model directory, and the model registry. The service reports `degraded` when Redis is unavailable; direct synchronous inference may still work, but queued jobs do not.

Example response:

```json
{
  "status": "ok",
  "redis": "ok",
  "model_directory": "/Users/example/Downloads",
  "models": [
    {
      "id": "llama-3.2-3b-instruct",
      "object": "model",
      "owned_by": "local",
      "capability": "chat",
      "status": "ready",
      "available": true,
      "filename": "Llama-3.2-3B-Instruct-BF16.gguf"
    }
  ]
}
```

## Models

### `GET /v1/models`

Lists configured model entries. `available` is true only when the model file exists and the corresponding runtime is enabled. Models with `adapter_required` or `missing_file` status are not accepted by text generation routes.

Example response:

```json
{
  "object": "list",
  "data": [
    {
      "id": "llama-3.2-3b-instruct",
      "object": "model",
      "owned_by": "local",
      "capability": "chat",
      "status": "ready",
      "available": true,
      "filename": "Llama-3.2-3B-Instruct-BF16.gguf"
    },
    {
      "id": "wan2.1-t2v-14b",
      "object": "model",
      "owned_by": "local",
      "capability": "text-to-video",
      "status": "adapter_required",
      "available": false,
      "filename": "wan2.1-t2v-14b-BF16.gguf"
    }
  ]
}
```

Possible `status` values:

| Status | Meaning |
| --- | --- |
| `ready` | The file exists and the route has a configured inference runtime. |
| `missing_file` | The configured filename is not present in `MODEL_DIR`. |
| `adapter_required` | The file exists, but a runtime for this model capability is not configured. |

## Chat sessions and episodic memory

Sessions are stored as JSON in `DATA_DIR/sessions/`. Each session has an independent transcript and episodic memory. The full message history remains archived; each inference request uses recent verbatim messages plus recent and keyword-relevant episode notes to fit the configured model context window.

### `POST /v1/sessions`

Creates an empty chat session. No request body is required.

```sh
curl -X POST http://localhost:8000/v1/sessions
```

Example response (`201 Created`):

```json
{
  "id": "7d75f269c9944ef8adf75c9c6f0138ba",
  "title": "New chat",
  "created_at": "2026-12-12T09:00:00+00:00",
  "updated_at": "2026-12-12T09:00:00+00:00",
  "messages": [],
  "episodes": []
}
```

### `GET /v1/sessions`

Lists sessions, newest first. Transcript contents are omitted from the list response.

Example response:

```json
{
  "object": "list",
  "data": [
    {
      "id": "7d75f269c9944ef8adf75c9c6f0138ba",
      "title": "Plan a trip",
      "created_at": "2026-12-12T09:00:00+00:00",
      "updated_at": "2026-12-12T09:05:00+00:00",
      "message_count": 4,
      "episode_count": 2
    }
  ]
}
```

### `GET /v1/sessions/{session_id}`

Returns a session’s complete stored transcript and episode records.

```json
{
  "id": "7d75f269c9944ef8adf75c9c6f0138ba",
  "title": "Plan a trip",
  "created_at": "2026-12-12T09:00:00+00:00",
  "updated_at": "2026-12-12T09:05:00+00:00",
  "messages": [
    {"role": "user", "content": "Help me plan a trip to Kyoto."},
    {"role": "assistant", "content": "What time of year are you going?"}
  ],
  "episodes": [
    {
      "id": "job-identifier",
      "created_at": "2026-12-12T09:01:00+00:00",
      "model": "llama-3.2-3b-instruct",
      "user": "Help me plan a trip to Kyoto.",
      "assistant": "What time of year are you going?",
      "keywords": ["help", "plan", "trip", "kyoto", "time", "year"]
    }
  ]
}
```

Returns `404` if the session does not exist and `400` if the session ID contains invalid characters.

### Using a persistent session

Create a session once, then pass its `id` as `session_id` on each chat-completion or job request. With a session ID, send the latest user message in `messages`; the server loads the prior transcript and episode memory.

```sh
curl -X POST http://localhost:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"llama-3.2-3b-instruct","session_id":"7d75f269c9944ef8adf75c9c6f0138ba","messages":[{"role":"user","content":"What did we decide about the trip?"}]}'
```

Without `session_id`, callers must include the conversation history themselves in `messages`. When multiple turns are supplied, the API prepends a continuity instruction and a brief recap of earlier turns.

## Chat completions

### `POST /v1/chat/completions`

Generates a chat response using the selected chat model. Supports standard JSON responses and SSE streaming.

#### Request body

| Field | Type | Required | Default / constraints | Description |
| --- | --- | --- | --- | --- |
| `model` | string | No | `llama-3.2-3b-instruct` | Model ID from `GET /v1/models`. |
| `messages` | array of objects | Yes | At least one message | Chat messages with `role` and `content`. Use `system`, `user`, and `assistant` roles. |
| `max_tokens` | integer or null | No | Model setting | Maximum generated tokens; from 1 through 32768. |
| `temperature` | number or null | No | `0.7` | Sampling temperature from 0 through 2. |
| `top_p` | number or null | No | `0.95` | Nucleus sampling value greater than 0 and at most 1. |
| `stream` | boolean | No | `false` | Return SSE chunks when true. |
| `session_id` | string or null | No | `null` | Persistent session to load and update. The final message must be a text user message when set. |

Example request:

```json
{
  "model": "llama-3.2-3b-instruct",
  "messages": [
    {"role": "system", "content": "Answer briefly."},
    {"role": "user", "content": "What does Redis do?"}
  ],
  "max_tokens": 100,
  "temperature": 0.7,
  "top_p": 0.9,
  "stream": false
}
```

#### Non-streaming response

Returns the `llama-cpp-python` OpenAI-style chat completion JSON object, including `id`, `object`, `created`, `model`, `choices`, and `usage`. The returned `model` can be the resolved local model path supplied by llama.cpp.

```sh
curl http://localhost:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"llama-3.2-3b-instruct","messages":[{"role":"user","content":"Say hello."}],"max_tokens":64}'
```

#### Streaming response

Set `stream` to `true`. The response is `text/event-stream`; each `data:` line contains a JSON `ChatCompletionChunk` from llama.cpp. The stream ends with `data: [DONE]`.

```sh
curl -N http://localhost:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"llama-3.2-3b-instruct","messages":[{"role":"user","content":"Tell me a short fact."}],"stream":true,"max_tokens":64}'
```

If `session_id` is provided, the user message is saved before inference and the assistant response is saved after successful completion. Streaming errors are returned inside the SSE stream as `data: {"error":{"message":"...","type":"..."}}`, followed by `[DONE]`.

## Text completions

### `POST /v1/completions`

Generates a text continuation. This route is non-streaming.

Request fields:

| Field | Type | Required | Default / constraints | Description |
| --- | --- | --- | --- | --- |
| `model` | string | No | `llama-3.2-3b-instruct` | Chat-capable model ID. |
| `prompt` | string | Yes | Non-empty | Text to continue. |
| `max_tokens` | integer or null | No | Model setting | 1–32768 generated tokens. |
| `temperature` | number or null | No | `0.7` | 0–2. |
| `top_p` | number or null | No | `0.95` | Greater than 0 and at most 1. |

Example:

```sh
curl http://localhost:8000/v1/completions \
  -H 'content-type: application/json' \
  -d '{"model":"llama-3.2-3b-instruct","prompt":"A good morning routine begins with","max_tokens":48}'
```

The response uses the llama.cpp OpenAI-style text-completion format with `choices[].text` and token usage.

## Query

### `POST /v1/query`

A convenience endpoint that turns one query into a system/user chat and returns a simplified answer object. It is non-streaming and does not store a conversation session.

| Field | Type | Required | Default / constraints | Description |
| --- | --- | --- | --- | --- |
| `model` | string | No | `llama-3.2-3b-instruct` | Chat model ID. |
| `query` | string | Yes | Non-empty | User’s question. |
| `system` | string | No | `You are a helpful assistant.` | System instruction. |
| `max_tokens` | integer or null | No | Model setting | 1–32768 generated tokens. |
| `temperature` | number or null | No | `0.7` | 0–2. |

Example response:

```json
{
  "model": "llama-3.2-3b-instruct",
  "query": "What does Redis do?",
  "answer": "Redis is an in-memory data store often used for queues and caching.",
  "usage": {"prompt_tokens": 25, "completion_tokens": 14, "total_tokens": 39}
}
```

## Queued inference jobs

Queued routes require Redis and a running Celery worker.

### `POST /v1/jobs`

Enqueues a chat completion and returns HTTP `202 Accepted`. It accepts the chat-completion request fields. The `stream` field does not change job submission; queued jobs can be streamed from the separate events route.

For persistent session memory, include `session_id` and put the latest user text in the final `messages` item. Without a session ID, provide the full conversation in `messages`.

```sh
curl -X POST http://localhost:8000/v1/jobs \
  -H 'content-type: application/json' \
  -d '{"model":"llama-3.2-3b-instruct","session_id":"7d75f269c9944ef8adf75c9c6f0138ba","messages":[{"role":"user","content":"Summarize our plan so far."}],"max_tokens":128}'
```

Response:

```json
{
  "id": "7edc91ef-2d07-4d5c-a53b-a0a6ff61f445",
  "object": "inference.job",
  "status": "queued",
  "session_id": "7d75f269c9944ef8adf75c9c6f0138ba",
  "status_url": "/v1/jobs/7edc91ef-2d07-4d5c-a53b-a0a6ff61f445"
}
```

The API records the job before queue submission. If Redis is unavailable, the request cannot be queued.

### `GET /v1/jobs/{job_id}`

Returns the persisted job record, including request, status, and either result or error when available. Job records are JSON files under `DATA_DIR/jobs/`.

Statuses are `queued`, `running`, `completed`, or `failed`.

Example completed response:

```json
{
  "id": "7edc91ef-2d07-4d5c-a53b-a0a6ff61f445",
  "created_at": "2026-12-12T09:10:00+00:00",
  "updated_at": "2026-12-12T09:10:04+00:00",
  "status": "completed",
  "model": "llama-3.2-3b-instruct",
  "session_id": "7d75f269c9944ef8adf75c9c6f0138ba",
  "result": {
    "id": "chatcmpl-example",
    "object": "chat.completion",
    "created": 1797066600,
    "model": "llama-3.2-3b-instruct",
    "choices": [
      {"index": 0, "message": {"role": "assistant", "content": "Here is the summary."}, "finish_reason": "stop"}
    ]
  }
}
```

Returns `404` if the job ID is not present in the local JSON store.

### `GET /v1/jobs/{job_id}/events`

Opens an SSE connection and replays then streams events from the job’s JSONL journal under `DATA_DIR/jobs/`. For requests with a `session_id`, each chunk event carries the current saved session record as an `event: session` payload; the browser renders that persisted record. Requests without a session ID receive the original chat completion chunk. The journal is shared by the API and worker through `DATA_DIR` and supports reconnecting after a browser refresh. The endpoint detects terminal Celery states and expires jobs that exceed the configured queue or no-progress timeout, emitting an error and `[DONE]` so clients can release busy state.

Example:

```sh
curl -N http://localhost:8000/v1/jobs/7edc91ef-2d07-4d5c-a53b-a0a6ff61f445/events
```

Event formats:

| Event | SSE format |
| --- | --- |
| Session update | `id: <journal-line-number>`, `event: session`, and `data: <saved session JSON>` |
| Generated chunk without a session ID | `id: <journal-line-number>` followed by `data: <ChatCompletionChunk JSON>` |
| Worker error | `event: error` and `data: {"error":{"type":"...","message":"..."}}` |
| Completion | `data: [DONE]` |
| Keepalive | SSE comment line `: keep-alive` |

The endpoint accepts the standard `Last-Event-ID` header used by `EventSource` reconnections; IDs are JSONL line numbers. A missing job returns `404`; malformed job IDs return `400`.

## Errors

| HTTP status | Typical cause |
| --- | --- |
| `400 Bad Request` | Unknown model ID or malformed job/session ID. |
| `404 Not Found` | Job or session ID does not exist. |
| `422 Unprocessable Entity` | Invalid request fields, missing required prompt/messages, or invalid last message for session requests. |
| `501 Not Implemented` | Selected model is recognized but needs an unsupported runtime adapter, such as the current Wan or MiniMax entries. |
| `503 Service Unavailable` | Configured chat model file is missing. |
| `500 Internal Server Error` | Synchronous inference failed unexpectedly. |

For SSE routes, errors may occur after the HTTP response has started. These are sent in the stream as an error event or an error-shaped `data:` message, followed by `[DONE]`.

## Configuration

Settings are read from process environment variables and `.env`. For setup instructions and detailed explanations of every setting, see [ENVIRONMENT.md](ENVIRONMENT.md).

| Variable | Default | Purpose |
| --- | --- | --- |
| `MODEL_DIR` | `~/Downloads` | Parent folder containing model files. |
| `LLAMA_MODEL_FILE` | `Llama-3.2-3B-Instruct-BF16.gguf` | Chat GGUF filename relative to `MODEL_DIR`. |
| `WAN_MODEL_FILE` | `wan2.1-t2v-14b-BF16.gguf` | Wan GGUF filename relative to `MODEL_DIR`. |
| `MUSIC_MODEL_FILE` | `minimax_music3_dit_BF16.gguf` | MiniMax GGUF filename relative to `MODEL_DIR`. |
| `DATA_DIR` | `./data` | Local job, session, and event storage root. |
| `REDIS_URL` | `redis://localhost:6379/0` | Celery broker/result backend and live event stream. |
| `N_CTX` | `4096` | llama.cpp context window. |
| `N_THREADS` | `0` | CPU threads; zero lets llama.cpp choose. |
| `N_GPU_LAYERS` | `0` | llama.cpp GPU offload layer count. |
| `MAX_TOKENS` | `1024` | Default generation limit when request omits it. |
| `API_PORT` | `8000` | Compose host port setting. |
| `ALLOW_SIGNUP` | `true` | Allow account registration. Set false to close signup. |
| `GOOGLE_CLIENT_ID` | empty | Optional Google OAuth Web client ID; enables Google sign-in when configured. |
| `APP_BASE_URL` | `http://localhost:8000` | Public application URL used in email links. Use HTTPS for release deployments. |
| `SMTP_HOST` | empty | SMTP relay hostname; required for signup verification and password recovery. |
| `SMTP_PORT` | `587` | SMTP port. |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | empty | Optional SMTP relay credentials. |
| `SMTP_FROM_EMAIL` | empty | Verified sender address used for account email. |
| `SMTP_FROM_NAME` | `JUNGLEGREEN` | Sender display name. |
| `SMTP_STARTTLS` | `true` | Upgrade SMTP to TLS when `SMTP_SSL` is false. |
| `SMTP_SSL` | `false` | Use implicit TLS for SMTP (commonly port 465). |
| `SESSION_TTL_SECONDS` | `604800` | Server-side session lifetime. |
| `SESSION_COOKIE_SECURE` | `false` | Set true when served through HTTPS. |
| `ALLOWED_ORIGINS` | localhost and 127.0.0.1 on port 8000 | Comma-separated allowed origins for state-changing requests. |

## Local storage and security

- Account hashes and session-token digests: `DATA_DIR/auth/accounts.json` (owner file permissions are restricted).
- Session transcripts and episodic memories: `DATA_DIR/sessions/*.json`, each record includes `owner_user_id`.
- Job state and result records: `DATA_DIR/jobs/*.json`, each record includes `owner_user_id`.
- Per-job event journal: `DATA_DIR/jobs/*.jsonl`.
- Live event transport: the per-job JSONL journal under `DATA_DIR/jobs/`.
- The GUI stores only the active session ID and selected model in browser local storage; account identity comes from the authenticated server session.
- Model files are read from `MODEL_DIR`; they are not copied by the API.
- Routes check the authenticated user against session and job ownership before returning data or event streams.
- Signup, login, verification resend, Google sign-in, and password recovery are rate-limited. Email verification and one-time password-reset links are enabled when SMTP is configured. MFA and account deletion are not implemented.
- Keep the service on loopback unless TLS and a reviewed deployment configuration are in place.
