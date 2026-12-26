import logging
from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.db.models import Base

logger = logging.getLogger(__name__)


def mask_database_url(url: str) -> str:
    """Redact credentials from a database URL before logging."""
    try:
        parsed = urlparse(url)
        if parsed.password:
            user = parsed.username or ""
            host = parsed.hostname or ""
            port = f":{parsed.port}" if parsed.port else ""
            return f"{parsed.scheme}://{user}:***@{host}{port}{parsed.path}"
        return url
    except Exception:
        return "<database-url>"


class DatabaseManager:
    """Manages async SQLAlchemy engine lifecycle and sessions."""

    def __init__(
        self,
        database_url: str,
        *,
        pool_size: int = 10,
        max_overflow: int = 5,
    ) -> None:
        self.database_url = database_url.strip()
        self._pool_size = pool_size
        self._max_overflow = max_overflow
        self.engine: AsyncEngine | None = None
        self.session_factory: async_sessionmaker[AsyncSession] | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self.database_url)

    async def start(self) -> None:
        if not self.is_configured or self.engine is not None:
            return
        kwargs: dict = {"pool_pre_ping": True}
        # SQLite (used in isolated tests) does not accept pool_size / max_overflow.
        if not self.database_url.startswith("sqlite"):
            kwargs["pool_size"] = self._pool_size
            kwargs["max_overflow"] = self._max_overflow
        try:
            self.engine = create_async_engine(self.database_url, **kwargs)
            self.session_factory = async_sessionmaker(
                self.engine,
                class_=AsyncSession,
                expire_on_commit=False,
            )
            logger.info("DatabaseManager initialized for %s", mask_database_url(self.database_url))
        except Exception as exc:
            self.engine = None
            self.session_factory = None
            raise RuntimeError(
                f"Failed to initialize database connection ({mask_database_url(self.database_url)}): {exc}"
            ) from exc

    async def create_schema(self) -> None:
        """Create tables (used in isolated SQLite tests; production uses Alembic)."""
        if self.engine is None:
            await self.start()
        if self.engine is None:
            return
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def close(self) -> None:
        if self.engine is not None:
            await self.engine.dispose()
            self.engine = None
            self.session_factory = None
            logger.info("DatabaseManager engine disposed.")
