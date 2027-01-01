import os
import sys
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from platformdirs import user_data_path
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MLSTUDIO_", env_file=".env", extra="ignore", populate_by_name=True
    )

    app_name: str = "ML Studio"
    environment: Literal["development", "production", "test"] = "development"
    api_prefix: str = "/api/v1"
    home: Path = Field(default_factory=lambda: user_data_path("ML Studio", appauthor=False))
    database_url: str | None = None
    resource_root: Path | None = None
    max_csv_upload_bytes: int = Field(default=50 * 1024 * 1024, gt=0)
    run_timeout_seconds: float = Field(default=1800, gt=0)
    run_log_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    run_result_bytes: int = Field(default=1024 * 1024, gt=0)
    run_model_bytes: int = Field(default=1024 * 1024 * 1024, gt=0)
    run_disk_reserve_bytes: int = Field(default=64 * 1024 * 1024, ge=0)
    run_termination_grace_seconds: float = Field(default=5, gt=0)
    code_execution_enabled: bool = False
    code_python_executable: Path = Field(
        default_factory=lambda: Path(os.path.abspath(sys.executable))
    )

    @field_validator("code_python_executable")
    @classmethod
    def absolute_interpreter(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("Code Python interpreter must be an absolute path")
        return value  # Do not resolve venv symlinks to a different interpreter.

    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    @field_validator("resource_root")
    @classmethod
    def absolute_resource_root(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("Migration resource root must be an absolute path")
        return value.resolve() if value is not None else None

    @field_validator("home")
    @classmethod
    def resolve_home(cls, value: Path) -> Path:
        return value.expanduser().resolve()

    @field_validator("api_prefix")
    @classmethod
    def validate_prefix(cls, value: str) -> str:
        if not value.startswith("/") or value.endswith("/"):
            raise ValueError("API prefix must start with / and have no trailing slash")
        return value

    @field_validator("cors_origins")
    @classmethod
    def validate_origins(cls, values: list[str]) -> list[str]:
        for value in values:
            parsed = urlsplit(value)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.path
                or parsed.query
                or parsed.fragment
                or parsed.username
            ):
                raise ValueError("CORS origins must be explicit HTTP(S) origins without paths")
        return values

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: str | None) -> str | None:
        if value is not None:
            url = make_url(value)
            if url.drivername not in {"sqlite", "sqlite+pysqlite"}:
                raise ValueError("Phase 0 supports synchronous SQLite only")
            if not url.database or not Path(url.database).is_absolute() or url.query:
                raise ValueError(
                    "Database URL must name an absolute SQLite file without URL options"
                )
        return value

    @property
    def resolved_database_url(self) -> URL:
        if self.database_url:
            return make_url(self.database_url)
        return URL.create("sqlite+pysqlite", database=str(self.home / "mlstudio.db"))
