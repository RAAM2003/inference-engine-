from threading import Lock

from llama_cpp import Llama

from app.config import get_settings
from app.models import require_chat_model

_instances: dict[str, Llama] = {}
_lock = Lock()
_inference_lock = Lock()


def _llm(model_id: str) -> Llama:
    path = require_chat_model(model_id)
    with _lock:
        if path not in _instances:
            settings = get_settings()
            _instances[path] = Llama(
                model_path=path,
                n_ctx=settings.n_ctx,
                n_threads=settings.n_threads or None,
                n_gpu_layers=settings.n_gpu_layers,
                verbose=False,
            )
        return _instances[path]


def chat(model_id: str, messages: list[dict], **options) -> dict:
    settings = get_settings()
    llm = _llm(model_id)
    with _inference_lock:
        return llm.create_chat_completion(
            messages=messages,
            max_tokens=options.get("max_tokens", settings.max_tokens),
            temperature=options.get("temperature", 0.7),
            top_p=options.get("top_p", 0.95),
            stream=False,
        )


def stream_chat(model_id: str, messages: list[dict], **options):
    settings = get_settings()
    llm = _llm(model_id)
    # llama.cpp model instances should process one generation at a time.
    with _inference_lock:
        for chunk in llm.create_chat_completion(
            messages=messages,
            max_tokens=options.get("max_tokens", settings.max_tokens),
            temperature=options.get("temperature", 0.7),
            top_p=options.get("top_p", 0.95),
            stream=True,
        ):
            yield chunk


def completion(model_id: str, prompt: str, **options) -> dict:
    settings = get_settings()
    llm = _llm(model_id)
    with _inference_lock:
        return llm.create_completion(
            prompt=prompt,
            max_tokens=options.get("max_tokens", settings.max_tokens),
            temperature=options.get("temperature", 0.7),
            top_p=options.get("top_p", 0.95),
            stream=False,
        )
