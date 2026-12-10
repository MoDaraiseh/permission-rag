"""Runtime settings, loaded from the environment / .env."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    postgres_host: str = "localhost"
    postgres_port: int = 5433
    postgres_db: str = "ragdb"
    postgres_superuser: str = "postgres"
    postgres_superuser_password: str = "postgres-dev-only"
    rag_app_password: str = "app-dev-only"
    rag_ingest_password: str = "ingest-dev-only"
    rag_ops_password: str = "ops-dev-only"

    embedder: str = "bge-m3"
    claude_model: str = "claude-opus-5-5"
    # claude: grounded answers with native citations; extractive: offline, deterministic (tests, CI).
    answer_generator: str = "claude"
    # Model routing for ANSWER_GENERATOR=claude: "rules" picks per question
    # (app.answer.router); "fixed" always uses CLAUDE_MODEL.
    router: str = "rules"
    route_simple_model: str = "claude-sonnet-5-5"
    route_complex_model: str = "claude-opus-5-5"
    # Semantic answer cache (app.answer.cache). Reuse needs identical evidence AND
    # a question at least this similar (cosine on the query embedding).
    answer_cache: bool = True
    cache_min_similarity: float = 0.95
    cache_ttl_seconds: int = 7 * 86400

    permissions_file: Path = ROOT / "config" / "permissions.yaml"
    tenants_file: Path = ROOT / "config" / "tenants.yaml"
    public_sources_file: Path = ROOT / "config" / "public_sources.yaml"
    data_dir: Path = ROOT / "data"

    def dsn(self, role: str, db: str | None = None) -> str:
        """Connection string for one of the DB roles."""
        user, pw = {
            "app": ("rag_app", self.rag_app_password),
            "ingest": ("rag_ingest", self.rag_ingest_password),
            "ops": ("rag_ops", self.rag_ops_password),
            "super": (self.postgres_superuser, self.postgres_superuser_password),
        }[role]
        return (
            f"host={self.postgres_host} port={self.postgres_port} "
            f"dbname={db or self.postgres_db} user={user} password={pw}"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
