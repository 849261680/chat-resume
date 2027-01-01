"""为重启回归检查本机端口并独立读取 SQLite。"""
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys


def check_ports():
    """避免把请求发到其他实例，允许串行测试复用已经释放的端口。"""
    for port in ([13000, 18080, 18081] if os.getenv("RESUME_FAULT_API") else [13000, 18080]):
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))


def snapshot(resume_id: str):
    """只读取当前合成简历及其唯一会话，不返回事件载荷。"""
    if os.getenv("RESUME_FAULT_API"):
        return postgres_snapshot(resume_id)
    path = Path(os.environ["RESUME_E2E_DIR"]) / "test.db"
    with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        [(session_id, status)] = db.execute(
            "SELECT id, status FROM agent_sessions WHERE resume_id=?", (resume_id,)
        )
        events = db.execute(
            "SELECT sequence, event_type FROM agent_events WHERE session_id=? ORDER BY sequence",
            (session_id,),
        ).fetchall()
        title, revision, content = db.execute(
            "SELECT title, revision, content FROM resumes WHERE id=?", (resume_id,)
        ).fetchone()
    return dict(id=session_id, status=status, events=events, title=title, revision=revision,
                highlights=json.loads(content)["work_experience"][0].get("highlights", []))


def postgres_snapshot(resume_id: str):
    """Read one consistent snapshot from the disposable PostgreSQL container."""
    import psycopg2

    with psycopg2.connect(os.environ["DATABASE_URL"]) as db, db.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SELECT id, status FROM agent_sessions WHERE resume_id=%s", (resume_id,))
        [(session_id, status)] = cur.fetchall()
        cur.execute("SELECT sequence, event_type FROM agent_events WHERE session_id=%s ORDER BY sequence",
                    (session_id,))
        events = cur.fetchall()
        cur.execute("SELECT title, revision, content FROM resumes WHERE id=%s", (resume_id,))
        [(title, revision, content)] = cur.fetchall()
    return dict(id=session_id, status=status, events=events, title=title, revision=revision,
                highlights=content["work_experience"][0].get("highlights", []))


if __name__ == "__main__":
    if sys.argv[1] == "check":
        check_ports()
    else:
        print(json.dumps(snapshot(sys.argv[1])))
