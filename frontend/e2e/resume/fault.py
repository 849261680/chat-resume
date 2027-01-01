"""Inject a recovery timeout or hold two real PostgreSQL confirmation writers at a barrier."""
import os
import sys
import time
from pathlib import Path

import psycopg2


def serve(mode: str):
    """Patch only the local fixture process, after its offline model setup."""
    from importlib import import_module

    fixture = import_module("fixture")

    run = fixture.uvicorn.run

    def launch(app, **kwargs):
        """Choose a second listener or inject a timeout at the recovery tool boundary."""
        from app.agents.resume.agent import ResumeAgent

        if mode == "timeout":
            ResumeAgent._run_tool = timeout
        if mode == "secondary":
            kwargs["port"] = 18081
        run(app, **kwargs)

    fixture.uvicorn.run = launch
    fixture.serve()


def timeout(*args, **kwargs):
    """Mark execution so a different server error cannot masquerade as the injected fault."""
    (Path(os.environ["RESUME_E2E_DIR"]) / "timeout-hit").touch()
    raise TimeoutError("synthetic recovery timeout")


def barrier():
    """Release only after two writers are blocked, directly or via a session row lock."""
    with psycopg2.connect(os.environ["DATABASE_URL"]) as db, db.cursor() as cur:
        cur.execute("LOCK TABLE agent_events IN SHARE MODE")
        print("ready", flush=True)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            cur.execute("""
                WITH RECURSIVE waiters(pid) AS (
                    SELECT pg_backend_pid()
                    UNION
                    SELECT l.pid FROM pg_locks l JOIN waiters w
                    ON w.pid = ANY(pg_blocking_pids(l.pid))
                    WHERE NOT l.granted
                )
                SELECT count(*) FROM waiters
            """)
            if cur.fetchone()[0] == 3:
                return
        raise RuntimeError("Both confirmation requests must reach the lock barrier")


if __name__ == "__main__":
    if sys.argv[1] == "barrier":
        barrier()
    else:
        serve(sys.argv[1])
