
"""
Database engine, session factory, and the declarative base.
Everything that interacts with Postgres goes through this module, so 
connection concerns live in exactly one place.
"""


from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

class Base(DeclarativeBase):
    pass

def db_url() -> str:
    # normalise the provider's connection string to the format that SQLAlchemy expects
    url = get_settings().database_url.split("?")[0]
    _, _, rest = url.partition("://")
    return f"postgresql+asyncpg://{rest}"

engine = create_async_engine(db_url(),
                             connect_args={"ssl": "require"},
                             pool_pre_ping=True,
                             pool_size=5,
                             max_overflow=0,
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session