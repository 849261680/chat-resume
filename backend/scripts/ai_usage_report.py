"""从本地后端数据库汇总一天的模型尝试，不向前端公开经营数据。"""
import argparse
import json
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.infra.database import SessionLocal
from app.models.ai_usage import AIUsage as U


def daily_report(db: Session, day: date, user_id: int | None = None, by_request: bool = False):
    """按 UTC 日、用户、功能和模型分组，缺失价格的请求单列。"""
    start = datetime.combine(day, time.min, tzinfo=timezone.utc)
    groups = [U.user_id, U.feature, U.provider, U.model, U.price_version]
    if by_request:
        groups.append(U.request_id)
    query = select(
        *groups,
        func.count().label("attempts"),
        func.count(func.distinct(U.request_id)).label("requests"),
        func.count().filter(U.status == "failed").label("failed"),
        func.count().filter(U.status == "incomplete").label("incomplete"),
        func.sum(U.input_tokens).label("known_input_tokens"),
        func.sum(U.cached_tokens).label("known_cached_tokens"),
        func.sum(U.output_tokens).label("known_output_tokens"),
        func.sum(U.estimated_cost_usd).label("known_cost_usd"),
        func.count().filter(U.estimated_cost_usd.is_(None)).label("unknown_cost_attempts"),
        func.avg(U.latency_ms).label("avg_latency_ms"),
    ).where(U.created_at >= start, U.created_at < start + timedelta(days=1))
    if user_id is not None:
        query = query.where(U.user_id == user_id)
    return [dict(row) for row in db.execute(query.group_by(*groups).order_by(*groups)).mappings()]


def main():
    """运行只读报表，默认统计当天。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    parser.add_argument("--user-id", type=int)
    parser.add_argument("--by-request", action="store_true")
    args = parser.parse_args()
    with SessionLocal() as db:
        rows = daily_report(db, args.day, args.user_id, args.by_request)
    print(json.dumps({"utc_day": args.day, "groups": rows}, default=str, indent=2))


if __name__ == "__main__":
    main()
