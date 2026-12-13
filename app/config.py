from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    model_dir: Path = Path.home() / "Downloads"
    app_env: Literal["development", "production"] = "production"
    dev_username: str = "raam"
    dev_user_email: str = "dev@localhost"
    llama_model_file: str = "Llama-3.2-3B-Instruct-BF16.gguf"
    wan_model_file: str = "wan2.1-t2v-14b-BF16.gguf"
    music_model_file: str = "minimax_music3_dit_BF16.gguf"
    data_dir: Path = Path("./data")
    redis_url: str = "redis://localhost:6379/0"
    n_ctx: int = 4096
    n_threads: int = 0
    n_gpu_layers: int = 0
    job_inactivity_timeout_seconds: int = Field(default=600, ge=60, le=3600)
    job_queue_timeout_seconds: int = Field(default=1800, ge=60, le=86400)
    api_port: int = 8000
    max_tokens: int = 1024
    allow_signup: bool = True
    session_ttl_seconds: int = Field(default=604800, ge=900, le=2_592_000)
    session_cookie_secure: bool = False
    allowed_origins: str = "http://localhost:8000,http://127.0.0.1:8000"
    google_client_id: str = ""
    app_base_url: str = "http://localhost:8000"
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from_email: str = ""
    smtp_from_name: str = "JUNGLEGREEN"
    smtp_starttls: bool = True
    smtp_ssl: bool = False

    @property
    def secure_session_cookie(self) -> bool:
        return self.session_cookie_secure or self.app_base_url.startswith("https://")

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"


@lru_cache
def get_settings() -> Settings:
    return Settings()
