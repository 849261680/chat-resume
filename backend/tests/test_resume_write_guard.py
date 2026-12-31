"""跨版本部署时验证旧写入被拒绝，排版和分析仍能独立保存。"""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.exc import IntegrityError


def test_mixed_version_writes():
    """对实际迁移执行旧版 SQL，覆盖失败、正常更新和降级。"""
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic"))
    with sa.create_engine("sqlite://").begin() as conn:
        sql = conn.exec_driver_sql
        sql("""CREATE TABLE resumes (title TEXT, content JSON, original_filename TEXT,
               revision INTEGER NOT NULL, layout_config JSON, applied_digest TEXT)""")
        sql("INSERT INTO resumes VALUES ('saved', '{}', NULL, 2, NULL, NULL)")
        with Operations.context(MigrationContext.configure(conn)):
            guard = scripts.get_revision("c1957f30bda1")
            assert guard
            guard.module.upgrade()
            for assignment in ("title='old'", "content='[]'", "original_filename='old'", "revision=1",
                               "title='invalid', revision=4"):
                with pytest.raises(IntegrityError, match="resume_revision_required"):
                    sql("UPDATE resumes SET " + assignment)
            sql("UPDATE resumes SET layout_config='{}', applied_digest='ok'")
            assert sql("SELECT title, revision, applied_digest FROM resumes").one() == ("saved", 2, "ok")
            sql("UPDATE resumes SET title='new', revision=3 WHERE revision=2")
            guard.module.downgrade()
            assert sql("SELECT title, revision FROM resumes").one() == ("new", 3)
            sql("UPDATE resumes SET title='legacy'")
