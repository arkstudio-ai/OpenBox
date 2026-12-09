"""Settings for a task producer or a standalone worker."""

import os
from dataclasses import dataclass, field

from sqlalchemy import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


@dataclass(frozen=True)
class TaskQueueSettings:
    database_url: str = field(repr=False)
    modules: tuple[str, ...] = ()
    executor_id: str | None = None
    application_version: str = "1"
    database_pool_size: int = 4

    @classmethod
    def from_env(cls) -> "TaskQueueSettings":
        database_url = os.environ.get("OPENBOX_TASK_DATABASE_URL", "").strip()
        if not database_url:
            raise ValueError("OPENBOX_TASK_DATABASE_URL is required")
        return cls(
            database_url=database_url,
            modules=tuple(
                item.strip()
                for item in os.getenv("OPENBOX_TASK_MODULES", "").split(",")
                if item.strip()
            ),
            executor_id=os.getenv("OPENBOX_TASK_EXECUTOR_ID", "").strip() or None,
            application_version=os.getenv("OPENBOX_TASK_VERSION", "1").strip(),
        )

    @property
    def postgres_url(self) -> URL:
        url = make_url(self.database_url)
        if url.get_backend_name() != "postgresql" or not url.database:
            raise ValueError(
                "The task queue requires a PostgreSQL database URL with a database name"
            )
        return url

    @property
    def dbos_url(self) -> str:
        return self.postgres_url.set(drivername="postgresql+psycopg").render_as_string(
            hide_password=False
        )

    def async_engine(self) -> AsyncEngine:
        return create_async_engine(
            self.postgres_url.set(drivername="postgresql+asyncpg"),
            pool_size=self.database_pool_size,
            max_overflow=0,
            pool_pre_ping=True,
            connect_args={"server_settings": {"synchronous_commit": "on"}},
        )
