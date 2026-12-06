from contextlib import asynccontextmanager
from typing import Any, Callable, TypeVar

from app.database.config import Settings
from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import Session, sessionmaker

settings = Settings()

SQLALCHEMY_DATABASE_URL = settings.DATABASE_URL

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    # Per-worker pool sizing. Aggregate ceiling = pool_size + max_overflow per
    # worker × gunicorn workers × ECS tasks. Keep the aggregate below RDS
    # max_connections with headroom for admin/replication/zombie slots.
    pool_size=5,
    max_overflow=10,
    pool_timeout=60,
    pool_pre_ping=True,  # Validate connections before use (guards stale RDS conns)
    pool_recycle=3600,
)

SessionLocal: sessionmaker[Session] = sessionmaker(
    autocommit=False, autoflush=False, bind=engine
)

Base = declarative_base()

T = TypeVar("T")


# Dependency for FastAPI
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@asynccontextmanager
async def aget_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def run_in_session(fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Call fn with a session of its own as `db`, closed as soon as it returns.

    For work that waits on something slow, such as a model, between its
    database calls: each call borrows a pooled connection only while it runs,
    rather than holding one idle in a transaction through the wait. What fn
    returns is detached. Attributes it loaded stay readable; a relationship or
    column it did not load raises instead of querying.
    """
    with SessionLocal() as db:
        return fn(*args, db=db, **kwargs)
