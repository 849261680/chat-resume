"""通过数据库在所有实例间共享短期操作计数。"""

import hmac
import time

from fastapi import HTTPException
from sqlalchemy import Column, Integer, String, Table, delete, text
from sqlalchemy.orm import Session

from app.infra.config import settings
from app.infra.database import Base

windows = Table(
    "request_windows", Base.metadata,
    Column("bucket", String(64), primary_key=True),
    Column("expires", Integer, nullable=False, index=True),
    Column("hits", Integer, nullable=False),
)


def _count(db: Session, subject: str, expires: int, maximum: int) -> None:
    """原子递增，达到上限后拒绝并告知等待时间。"""
    key = hmac.digest(settings.SECRET_KEY.encode(), f"{subject}:{expires}".encode(), "sha256").hex()
    hits = db.execute(text("""
        INSERT INTO request_windows (bucket, expires, hits) VALUES (:key, :expires, 1)
        ON CONFLICT (bucket) DO UPDATE SET hits = request_windows.hits + 1
        WHERE request_windows.hits < :maximum RETURNING hits
    """), {"key": key, "expires": expires, "maximum": maximum}).scalar_one_or_none()
    if hits is None:
        db.rollback()
        remaining = max(1, expires - int(time.time()))
        raise HTTPException(429, "rate_limited", headers={"Retry-After": str(remaining)})


def limit(db: Session, action: str, identity: str | int, maximum: int, seconds: int,
          global_max: int = 0) -> None:
    """仅在业务写入前调用，失败尝试也占用窗口。不采信客户端转发头。"""
    now = int(time.time())
    db.execute(delete(windows).where(windows.c.expires <= now))
    if global_max:
        _count(db, f"global:{action}", now // 60 * 60 + 60, global_max)
    expires = now // seconds * seconds + seconds
    _count(db, f"{action}:{str(identity).strip().casefold()}", expires, maximum)
    db.commit()
