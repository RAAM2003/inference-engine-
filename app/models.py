from app.config import get_settings


def registry() -> list[dict]:
    settings = get_settings()
    entries = [
        ("llama-3.2-3b-instruct", settings.llama_model_file, "chat", True),
        ("wan2.1-t2v-14b", settings.wan_model_file, "text-to-video", False),
        ("minimax-music3-dit", settings.music_model_file, "music-generation", False),
    ]
    result = []
    for model_id, filename, capability, runtime_ready in entries:
        path = settings.model_dir / filename
        present = path.is_file()
        result.append({
            "id": model_id,
            "object": "model",
            "owned_by": "local",
            "capability": capability,
            "status": "ready" if present and runtime_ready else "adapter_required" if present else "missing_file",
            "available": present and runtime_ready,
            "filename": filename,
        })
    return result


def require_chat_model(model_id: str) -> str:
    model = next((item for item in registry() if item["id"] == model_id), None)
    if model is None:
        raise ValueError(f"Unknown model '{model_id}'. See GET /v1/models.")
    if model["capability"] != "chat":
        raise NotImplementedError(f"Model '{model_id}' requires a {model['capability']} runtime adapter.")
    if not model["available"]:
        raise FileNotFoundError(f"Model file '{model['filename']}' is not available in MODEL_DIR.")
    return str(get_settings().model_dir / model["filename"])
