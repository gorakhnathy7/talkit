"""Engine, session factory, and the declarative base.

Postgres everywhere -- local, CI, production. There is deliberately no SQLite
path: it would only ever be the development database, and a development database
that enforces different rules than production is how "works on my machine" bugs
are manufactured. See DECISIONS.md.
"""

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import DATABASE_URL

engine = create_async_engine(
    DATABASE_URL,

    pool_recycle=1800,
    pool_pre_ping=True,
    echo=False,
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

class Base(DeclarativeBase):
    pass

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency. One session per request, always closed."""
    async with SessionLocal() as session:
        yield session
