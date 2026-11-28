"""All configuration comes from environment variables. No secrets in code."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Postgres connection string (Supabase *Session pooler*, port 5432 — Render has no IPv6)
    database_url: str
    # Secret used to sign login cookies (JWT). Long random string.
    jwt_secret: str
    jwt_expiry_minutes: int = 480

    # Supabase Storage (private bucket). Service-role key is used ONLY on the server.
    supabase_url: str = ""
    supabase_service_key: str = ""
    storage_bucket: str = "po-pdfs"

    # Set to true on Render so the cookie is only sent over HTTPS
    cookie_secure: bool = False
    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
