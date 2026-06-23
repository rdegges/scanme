from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"

    # Database / cache
    database_url: str = "postgresql+asyncpg://scanme:scanme@localhost:5432/scanme"
    # Admin/migration role (a superuser locally; the owner role). Falls back to
    # database_url when unset (e.g. Render, where one role owns + runs the app).
    admin_database_url: str = ""
    redis_url: str = "redis://localhost:6379/0"

    # Auth / tokens
    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    access_token_ttl_seconds: int = 15 * 60
    refresh_token_ttl_seconds: int = 60 * 60 * 24 * 60
    refresh_grace_seconds: int = 60
    otp_ttl_seconds: int = 10 * 60
    otp_max_attempts: int = 5

    # Sign in with Apple
    apple_bundle_id: str = "co.scanme.app"
    apple_issuer: str = "https://appleid.apple.com"
    apple_jwks_url: str = "https://appleid.apple.com/auth/keys"

    # Email
    email_provider: str = "console"  # console | smtp | memory
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = "scanme <no-reply@scanme.local>"

    # S3-compatible object storage
    s3_endpoint_url: str = "http://localhost:9000"
    s3_public_endpoint_url: str = "http://localhost:9000"
    s3_region: str = "us-east-1"
    s3_bucket: str = "scanme-uploads"
    s3_access_key_id: str = "minioadmin"
    s3_secret_access_key: str = "minioadmin"
    upload_url_ttl_seconds: int = 300

    cors_origins: list[str] = ["*"]

    @staticmethod
    def _to_asyncpg(url: str) -> str:
        """Render hands out `postgresql://` / `postgres://`; asyncpg needs the +asyncpg driver."""
        if url.startswith(("postgresql+asyncpg://", "postgres+asyncpg://")):
            return url.replace("postgres+asyncpg://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://"):
            return "postgresql+asyncpg://" + url[len("postgresql://") :]
        if url.startswith("postgres://"):
            return "postgresql+asyncpg://" + url[len("postgres://") :]
        return url

    @property
    def sqlalchemy_url(self) -> str:
        return self._to_asyncpg(self.database_url)

    @property
    def admin_sqlalchemy_url(self) -> str:
        return self._to_asyncpg(self.admin_database_url or self.database_url)

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in {"production", "prod"}


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
