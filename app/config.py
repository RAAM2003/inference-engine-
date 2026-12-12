from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    model_dir: Path = Path.home() / "Downloads"
    llama_model_file: str = "Llama-3.2-3B-Instruct-BF16.gguf"
    wan_model_file: str = "wan2.1-t2v-14b-BF16.gguf"
    music_model_file: str = "minimax_music3_dit_BF16.gguf"
    data_dir: Path = Path("./data")
    redis_url: str = "redis://localhost:6379/0"
    n_ctx: int = 4096
    n_threads: int = 0
    n_gpu_layers: int = 0
    api_port: int = 8000
    max_tokens: int = 1024
    allow_signup: bool = True
    session_ttl_seconds: int = 604800
    session_cookie_secure: bool = False
    allowed_origins: str = "http://localhost:8000,http://127.0.0.1:8000"
    google_client_id: str = ""

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"


@lru_cache
def get_settings() -> Settings:
    return Settings()
