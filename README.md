# Local Inference Engine

Local, OpenAI-style HTTP API for the GGUF files in a configurable model directory. FastAPI serves requests, Celery processes queued chat jobs, Redis supplies the broker/result backend, and JSON files under `data/` keep an independent local record of submitted jobs.

## Models and runtimes

The default model directory is `~/Downloads`. The registry recognizes:

| Model ID | Default file | Intended capability | Runtime status |
| --- | --- | --- | --- |
| `llama-3.2-3b-instruct` | `Llama-3.2-3B-Instruct-BF16.gguf` | chat, completion, query | `llama-cpp-python` |
| `wan2.1-t2v-14b` | `wan2.1-t2v-14b-BF16.gguf` | text-to-video | recognized; adapter not configured |
| `minimax-music3-dit` | `minimax_music3_dit_BF16.gguf` | music generation | recognized; adapter not configured |

GGUF is a container format, not a guarantee that models share an inference runtime. This service runs chat/query through llama.cpp and reports the other model entries as recognized but unavailable until a compatible Wan or MiniMax adapter is added. It loads the selected text model on first request, lazily, in each API/worker process; it does not load all 37+ GB of weights at startup. Avoid running multiple worker processes on a memory-limited machine.

## Start locally

Requires Python 3.11+ and Redis. Run commands from the `inference-engine-` project directory (if your prompt already ends in `inference-engine- %`, you are there; do not `cd inference-engine-` again).

On macOS, run Redis with Homebrew without Docker Desktop:

```sh
brew install redis       # only needed once
brew services start redis
redis-cli ping           # should print PONG
```

Alternatively, with Docker Desktop installed and running, start the included Redis container:

```sh
cp .env.example .env
docker compose up -d redis
```

Then create the Python environment and start the API:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In a second terminal, with the same environment:

```sh
source .venv/bin/activate
celery -A app.celery_app:celery_app worker --loglevel=info --concurrency=1
```

The API listens on port `8000`; the chat UI is at `/` and interactive docs are at `/docs`. The UI has searchable chat history, account signup/sign-in, password changes, and a white alpine theme. Account sessions are server-validated; chat sessions and jobs are owned by a user ID. Keep Redis running, then start the worker in its own terminal:

```sh
source .venv/bin/activate
celery -A app.celery_app:celery_app worker --loglevel=info --concurrency=1
```

The UI submits Celery jobs and receives token chunks through `GET /v1/jobs/{job_id}/events`. For low-latency delivery, the worker publishes each chunk to a Redis Stream; the API forwards it to the browser as Server-Sent Events and the worker also appends it to a local JSONL journal under `data/jobs/`. Redis provides replay if the browser connects after generation starts, while JSONL keeps a local record. Chat session transcripts and episodic memories are saved as JSON under `data/sessions/`. Each session is isolated; requests include recent verbatim turns plus recent and keyword-relevant episode notes, while the full transcript remains archived. The finite model context prevents sending an unlimited transcript verbatim on every request. Both `POST /v1/chat/completions` and `POST /v1/jobs` accept an optional `session_id` to use this persistent memory. Without a session ID, callers must send their prior messages in `messages`; the API adds a continuity instruction when earlier turns are present. This decouples the browser/API connection from model execution, but does not make model token generation itself faster. The direct `POST /v1/chat/completions` endpoint also supports OpenAI-style `stream: true` without Celery.

`docker compose up --build` also builds and runs API, worker, and Redis as containers. That option uses CPU inference in the container and may need substantial RAM. For Apple Silicon acceleration, run the Python API and worker directly on the host and use Compose only for Redis; install a Metal-enabled `llama-cpp-python` build as described by that project's installation guide.

## Configuration

Copy `.env.example` to `.env` and adjust as needed:

- `MODEL_DIR`: parent directory containing the GGUF files; defaults to `~/Downloads`.
- `LLAMA_MODEL_FILE`, `WAN_MODEL_FILE`, `MUSIC_MODEL_FILE`: filenames relative to `MODEL_DIR`.
- `DATA_DIR`: local JSON job records; defaults to `./data`.
- `REDIS_URL`: broker and result backend; defaults to local Redis on port 6379.
- `N_CTX`, `N_THREADS`, `N_GPU_LAYERS`: llama.cpp resource controls. Keep `N_GPU_LAYERS=0` for CPU-only setup.
- `ALLOW_SIGNUP`: allow account creation; set to `false` after creating the intended accounts if registration should be closed.
- `SESSION_TTL_SECONDS`: server-side login session lifetime (default seven days).
- `SESSION_COOKIE_SECURE`: set `true` when serving through HTTPS; leave `false` for local HTTP on localhost.
- `ALLOWED_ORIGINS`: comma-separated exact origins allowed to make state-changing requests.

Model paths are resolved at runtime from the environment. The project does not copy, modify, or upload model files.

## Reduce chat latency on Apple Silicon

The default `N_GPU_LAYERS=0` is CPU-only. On an Apple Silicon Mac, rebuild `llama-cpp-python` with its Metal backend, then set `N_GPU_LAYERS=-1` in `.env` to offload all supported layers:

```sh
source .venv/bin/activate
CMAKE_ARGS="-DGGML_METAL=on" pip install --upgrade --force-reinstall --no-cache-dir llama-cpp-python
```

The upstream project documents this Metal build option in its [installation guide](https://github.com/abetlen/llama-cpp-python#metal). Restart both Uvicorn and the Celery worker after rebuilding and changing `.env`. Confirm the startup logs report Metal/GPU offload; `N_GPU_LAYERS=-1` cannot enable Metal if the package was built CPU-only.

The first request in each process also pays the one-time cost to load the 6 GB BF16 model. The API and Celery worker are separate processes, so each loads its own model copy on first use. For shorter total responses, reduce `max_tokens` (for example, 32 for a short greeting); this lowers completion time but does not make the first token arrive sooner. If latency remains high, a smaller quantized GGUF such as Q4_K_M usually needs less memory bandwidth, with a quality tradeoff.

## API

Full endpoint schemas, SSE event formats, session behavior, examples, and error codes are documented in [docs/API.md](docs/API.md).

- `GET /health` — API, Redis, and model-file status.
- `GET /v1/models` — available and recognized model entries.
- `POST /v1/sessions` — create an isolated persistent chat session.
- `GET /v1/sessions` — list saved sessions.
- `GET /v1/sessions/{session_id}` — retrieve a session transcript and episode memory.
- `POST /v1/chat/completions` — OpenAI-compatible chat completion (text model only; accepts `session_id` for persistent session memory).
- `POST /v1/completions` — OpenAI-compatible text completion.
- `POST /v1/query` — simple prompt/answer query convenience route.
- `POST /v1/jobs` — enqueue a chat job; returns a job ID immediately.
- `GET /v1/jobs/{job_id}/events` — replay and stream queued job chunks from Redis Streams as SSE.
- `GET /v1/jobs/{job_id}` — read live queue state and locally persisted JSON record.

Example:

```sh
curl http://localhost:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"llama-3.2-3b-instruct","messages":[{"role":"user","content":"Say hello"}]}'
```

Queue a job with the same `model` and `messages` fields at `/v1/jobs`, then poll the returned `id` at `/v1/jobs/{id}`. Records are written atomically as JSON in `data/jobs/`. JSON is used for inspectability and broad tool support; a compact TOON export can be added later without changing the API or queue contract.

For API callers that want persistent memory, create a session once and reuse its returned ID on every turn:

```sh
curl -X POST http://localhost:8000/v1/sessions
curl http://localhost:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"llama-3.2-3b-instruct","session_id":"SESSION_ID","messages":[{"role":"user","content":"What did we discuss earlier?"}]}'
```

Replace `SESSION_ID` with the `id` from the first response. A session request only needs the latest user message; the server loads its transcript and episodic memory.

## Scaling

Run one worker per available model-serving memory budget. Celery can distribute jobs across workers when they share the same Redis broker and model storage. For horizontal scaling across hosts, set the same `REDIS_URL`, `MODEL_DIR` (shared read-only storage), and `DATA_DIR` (shared writable storage, or replace the JSON store with object storage/database) on each host. The included JSON store is suitable for a single host or a shared filesystem with atomic rename semantics; it is not a distributed database. Increase API replicas independently from inference workers. The service has password authentication, rate limits, origin checks, per-user ownership, and HttpOnly session cookies, but does not include email verification, password-reset email, MFA, or account recovery. Keep it on loopback by default; add TLS and an email-verification/recovery flow before internet-facing deployment.
