"""
数据库连接管理模块

负责建立和管理数据库连接，包括引擎创建、会话管理和基础模型类。
使用SQLAlchemy ORM进行数据库操作。
"""

from __future__ import annotations

from time import perf_counter
from typing import Any, Callable, Generator, ParamSpec, TypeVar
from starlette.concurrency import run_in_threadpool

from sqlalchemy import create_engine, event
from sqlalchemy.pool import QueuePool, SingletonThreadPool
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.infra.config import settings
from app.infra.db_request_logging import record_checkout, record_query

class MeasuredPool(QueuePool):
    """在真正借用连接时测量等待。"""

    def connect(self):
        """记录连接池取出及预检查耗时。"""
        started = perf_counter()
        connection = super().connect()
        record_checkout((perf_counter() - started) * 1000)
        return connection


connect_args: dict[str, Any] = {}
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}

engine_kwargs: dict[str, Any] = {"connect_args": connect_args}
if not settings.DATABASE_URL.startswith("sqlite"):
    engine_kwargs.update(
        {
            "poolclass": MeasuredPool,
            "pool_pre_ping": True,
            "pool_recycle": 1800,
            "pool_size": 5,
            "max_overflow": 10,
        }
    )

engine = create_engine(settings.DATABASE_URL, **engine_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@event.listens_for(engine, "before_cursor_execute")
def before_cursor_execute(
    _conn, _cursor, _statement, _parameters, context, _executemany
):
    """用于处理before游标执行。"""
    context._query_started_at = perf_counter()


@event.listens_for(engine, "after_cursor_execute")
def after_cursor_execute(_conn, _cursor, statement, _parameters, context, _executemany):
    """用于处理after游标执行。"""
    query_started_at = getattr(context, "_query_started_at", None)
    if query_started_at is None:
        return
    record_query(statement, (perf_counter() - query_started_at) * 1000)


class Base(DeclarativeBase):
    """用于为所有 ORM 模型提供统一的声明式基类。"""


def get_db() -> Generator[Session, None, None]:
    """用于按请求生命周期提供数据库会话。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

_P = ParamSpec("_P")
_T = TypeVar("_T")


async def run_db(db: Session, fn: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """串行等待同步事务。线程私有的 SQLite 内存库只能在建库线程访问。"""
    if isinstance(db.get_bind().engine.pool, SingletonThreadPool):
        return fn(*args, **kwargs)
    return await run_in_threadpool(fn, *args, **kwargs)
