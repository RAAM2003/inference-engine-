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
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

In a second terminal, with the same environment:

```sh
source .venv/bin/activate
celery -A app.celery_app:celery_app worker --loglevel=info --concurrency=1
```

The API listens on port `8000`; interactive docs are at `/docs`. `docker compose up --build` also builds and runs API, worker, and Redis as containers. That option uses CPU inference in the container and may need substantial RAM. For Apple Silicon acceleration, run the Python API and worker directly on the host and use Compose only for Redis; install a Metal-enabled `llama-cpp-python` build as described by that project's installation guide.

## Configuration

Copy `.env.example` to `.env` and adjust as needed:

- `MODEL_DIR`: parent directory containing the GGUF files; defaults to `~/Downloads`.
- `LLAMA_MODEL_FILE`, `WAN_MODEL_FILE`, `MUSIC_MODEL_FILE`: filenames relative to `MODEL_DIR`.
- `DATA_DIR`: local JSON job records; defaults to `./data`.
- `REDIS_URL`: broker and result backend; defaults to local Redis on port 6379.
- `N_CTX`, `N_THREADS`, `N_GPU_LAYERS`: llama.cpp resource controls. Keep `N_GPU_LAYERS=0` for CPU-only setup.

Model paths are resolved at runtime from the environment. The project does not copy, modify, or upload model files.

## API

- `GET /health` — API, Redis, and model-file status.
- `GET /v1/models` — available and recognized model entries.
- `POST /v1/chat/completions` — OpenAI-compatible chat completion (text model only).
- `POST /v1/completions` — OpenAI-compatible text completion.
- `POST /v1/query` — simple prompt/answer query convenience route.
- `POST /v1/jobs` — enqueue a chat job; returns a job ID immediately.
- `GET /v1/jobs/{job_id}` — read live queue state and locally persisted JSON record.

Example:

```sh
curl http://localhost:8000/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"llama-3.2-3b-instruct","messages":[{"role":"user","content":"Say hello"}]}'
```

Queue a job with the same `model` and `messages` fields at `/v1/jobs`, then poll the returned `id` at `/v1/jobs/{id}`. Records are written atomically as JSON in `data/jobs/`. JSON is used for inspectability and broad tool support; a compact TOON export can be added later without changing the API or queue contract.

## Scaling

Run one worker per available model-serving memory budget. Celery can distribute jobs across workers when they share the same Redis broker and model storage. For horizontal scaling across hosts, set the same `REDIS_URL`, `MODEL_DIR` (shared read-only storage), and `DATA_DIR` (shared writable storage, or replace the JSON store with object storage/database) on each host. The included JSON store is suitable for a single host or a shared filesystem with atomic rename semantics; it is not a distributed database. Increase API replicas independently from inference workers. Add authentication, rate limits, and TLS before exposing this service beyond a trusted network.
