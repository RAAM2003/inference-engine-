# Environment variables

This file describes the settings read by the API, Celery workers, model loader, and Docker Compose. The checked-in [.env.example](../.env.example) is a development template. Copy it to `.env`, adjust values, and keep `.env` private; it may contain SMTP credentials and should never be committed.

Settings are loaded from the process environment and `.env`. A process environment variable takes precedence over the same name in `.env`. The application caches settings when each process starts, so restart the API and workers after changing settings.

## Model files and inference

| Variable | Default | Capability and use |
| --- | --- | --- |
| `MODEL_DIR` | `~/Downloads` | Parent directory containing the GGUF files. Set one shared parent folder; model filenames below are resolved relative to it. Use an absolute path in deployment. |
| `LLAMA_MODEL_FILE` | `Llama-3.2-3B-Instruct-BF16.gguf` | GGUF filename used by the llama.cpp chat, completion, and query runtime. |
| `WAN_MODEL_FILE` | `wan2.1-t2v-14b-BF16.gguf` | Filename shown in the model registry for Wan video generation. The current app recognizes it but has no generation adapter. |
| `MUSIC_MODEL_FILE` | `minimax_music3_dit_BF16.gguf` | Filename shown in the registry for MiniMax music generation. The current app recognizes it but has no generation adapter. |
| `N_CTX` | `4096` | llama.cpp context window. Larger values allow more conversation history but use more memory. |
| `N_THREADS` | `0` | llama.cpp CPU thread count. Zero lets llama.cpp choose a default. |
| `N_GPU_LAYERS` | `0` | Number of model layers to offload to the available GPU backend. Zero is CPU-only; `-1` requests all supported layers. Apple Silicon requires a Metal-enabled `llama-cpp-python` build for Metal acceleration. |
| `JOB_INACTIVITY_TIMEOUT_SECONDS` | `600` | Fail and revoke a running inference job if no chunk has been saved within this many seconds. Range: 60–3600. |
| `JOB_QUEUE_TIMEOUT_SECONDS` | `1800` | Fail a queued inference job that has not started within this many seconds. Range: 60–86400. |
| `MAX_TOKENS` | `1024` | Default maximum generated token count when a request does not specify `max_tokens`. Request-level limits can override this default. |

The service loads model files lazily when a process first needs inference. The API and each inference worker can each hold their own model copy, so choose worker count based on available memory.

## API, queue, and local storage

| Variable | Default | Capability and use |
| --- | --- | --- |
| `DATA_DIR` | `./data` | Local root for account JSON, session transcripts and memories, job JSON, and event journals. Use persistent storage and back it up. The account/session JSON store is for a single host; it is not a distributed database. |
| `REDIS_URL` | `redis://localhost:6379/0` in code; `redis://localhost:6381/0` in `.env.example` | Celery broker/result backend and `mail` task queue. Compose overrides this with its private `redis:6379` address. Live inference SSE events use the shared `DATA_DIR` JSONL journal. Keep Redis private. Use authentication and TLS when traffic crosses a trust boundary. |
| `API_PORT` | `8000` | Host port published by the supplied Docker Compose file. The container listens on port 8000; when running Uvicorn directly, its `--port` argument controls the listening port. |
| `API_BIND` | `127.0.0.1` | Host interface used for the published API port. Keep loopback binding for a host-only development setup. |
| `REDIS_HOST_PORT` | `6381` | Host port published for optional Redis tools. The API and worker use Redis on the private Compose network and do not use this host mapping. |
| `INFERENCE_NETWORK_NAME` | `local-inference` | Stable Docker network name that lets a separate application container join the inference API network. The API is reachable there as `http://inference-api:8000`. |

The Celery worker must consume both chat and email queues. The documented local command is:

```sh
celery -A app.celery_app:celery_app worker --loglevel=info --concurrency=1 -Q celery,mail
```

Inference jobs have a 30-minute soft limit and a 31-minute hard limit. The SSE endpoint also detects queued or running jobs that exceed the configured queue or inactivity timeout, marks partial replies as interrupted, and closes the stream so the browser can recover.

## Accounts, sessions, and browser origins

| Variable | Default | Capability and use |
| --- | --- | --- |
| `APP_ENV` | `production` in code; `development` in `.env.example` | `development` disables sign-in and uses one local development identity. Only use it with localhost; the app rejects non-local hostnames. `production` enforces account authentication on private routes, including `/docs`, `/redoc`, and `/openapi.json`. Set this explicitly in each deployment. |
| `DEV_USERNAME` | `raam` | Display name for the shared local development identity. It does not create an account. |
| `DEV_USER_EMAIL` | `dev@localhost` | Local identity label used to keep development chats associated with one stable user ID. It is not verified or used to send email. If it matches an existing account email, that account's ID is reused so its chats remain visible. |
| `ALLOW_SIGNUP` | `true` | Allows new password and Google accounts. Set `false` to stop new registrations while allowing existing accounts to sign in. |
| `SESSION_TTL_SECONDS` | `604800` (7 days) | Lifetime of server-side login sessions and the browser cookie. Accepted range is 900 seconds to 2,592,000 seconds (15 minutes to 30 days). |
| `SESSION_COOKIE_SECURE` | `false` | Adds the cookie `Secure` flag when true. It is also enabled automatically when `APP_BASE_URL` starts with `https://`. Keep false only for local HTTP development. |
| `ALLOWED_ORIGINS` | `http://localhost:8000,http://127.0.0.1:8000` | Comma-separated exact origins allowed on state-changing requests. Include scheme and port; do not add paths. Configure the browser-facing production origin here. |
| `GOOGLE_CLIENT_ID` | empty | Optional Google OAuth Web application client ID. Setting it enables the Google sign-in button. Register the app's browser origin in Google Cloud Console. This is a public client ID; do not put a client secret in the browser or this setting. |

Password signup works without email delivery: new accounts are marked verified and signed in immediately. Configure SMTP to require email verification and enable password recovery. Google signup also works without SMTP when Google is configured. Set `ALLOW_SIGNUP=false` after creating the intended accounts to close registration while keeping existing accounts usable.

Development mode has no password or sign-out flow: all local visitors to the localhost UI share the configured development identity. Do not use it on a public hostname. Set `DEV_USER_EMAIL` to the email on your existing local account if you want development mode to reuse that account's chat ownership. Production mode requires the normal account flow and protects the API documentation with the same session cookie as the chat UI.

## Verification and recovery email

When SMTP is configured, password signup verification and password recovery send one-time links through SMTP and the Celery `mail` queue. Production email links require an HTTPS `APP_BASE_URL`; plain HTTP is accepted only for `localhost` or `127.0.0.1` development. Without SMTP, password accounts are immediately verified and recovery is unavailable.

| Variable | Default | Capability and use |
| --- | --- | --- |
| `APP_BASE_URL` | `http://localhost:8000` | Public base URL placed in verification and password-reset links. Set this to the HTTPS URL users open in their browser. Its origin should also appear in `ALLOWED_ORIGINS`. |
| `SMTP_HOST` | empty | Hostname of the SMTP relay. Enables verification and recovery email; without it, password signup works without email verification. |
| `SMTP_PORT` | `587` | SMTP relay port; valid range is 1–65535. Port 587 commonly uses STARTTLS; port 465 commonly uses implicit TLS. |
| `SMTP_USERNAME` | empty | Optional SMTP account name. |
| `SMTP_PASSWORD` | empty | Optional SMTP credential. Keep it only in the ignored local `.env` or a deployment secret store. |
| `SMTP_FROM_EMAIL` | empty | Sender address authorized by the email provider. Required for delivery. |
| `SMTP_FROM_NAME` | `JUNGLEGREEN` | Display name shown to email recipients. |
| `SMTP_STARTTLS` | `true` | Upgrades a plain SMTP connection to TLS. Use this for the common port 587 setup. |
| `SMTP_SSL` | `false` | Starts an implicit TLS connection, commonly used with port 465. |

Use one encrypted SMTP mode: STARTTLS or implicit TLS. The app verifies TLS certificates. Delivery failures are retried by Celery; keep a worker consuming the `mail` queue. Configure the provider's sender verification and domain authentication separately (SPF, DKIM, and DMARC).

## Example production configuration

Replace the example values with the actual deployment host and credentials. Put secrets in the deployment's secret manager where available.

```dotenv
MODEL_DIR=/srv/models
APP_ENV=production
DATA_DIR=/srv/junglegreen/data
REDIS_URL=rediss://:replace-with-secret@redis.internal:6379/0
API_PORT=8000

APP_BASE_URL=https://chat.example.com
ALLOWED_ORIGINS=https://chat.example.com
SESSION_COOKIE_SECURE=true
SESSION_TTL_SECONDS=604800
ALLOW_SIGNUP=true
GOOGLE_CLIENT_ID=your-web-oauth-client-id

SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=your-smtp-user
SMTP_PASSWORD=load-this-from-a-secret-store
SMTP_FROM_EMAIL=accounts@example.com
SMTP_FROM_NAME=JUNGLEGREEN
SMTP_STARTTLS=true
SMTP_SSL=false
```

This does not make the JSON account store horizontally scalable. For multiple API hosts, move account, session, and rate-limit state to a transactional shared database before deployment. See [README.md](../README.md#scaling) for the service's current scaling limits.
