"""恢复旧版面试表重建时丢失的 PostgreSQL 主键默认值。"""
import sqlalchemy as sa
from alembic import op

revision = "8a42b39c107e"
down_revision = "7c9d21f34eab"
branch_labels = None
depends_on = None
_TABLES = ("interview_sessions", "interview_turns")


def upgrade():
    """只修补缺省编号，保持原有序列、标识列与历史数据不变。"""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for table in _TABLES:
        column = next(c for c in sa.inspect(bind).get_columns(table) if c["name"] == "id")
        if column.get("default") or column.get("identity"):
            continue
        sequence = f"{table}_id_8a42b39c107e_seq"
        op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
        op.execute(f"CREATE SEQUENCE {sequence} OWNED BY {table}.id")
        op.execute(f"SELECT setval('{sequence}', GREATEST(COALESCE(MAX(id), 0)::bigint + 1, 1), false) FROM {table}")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN id SET DEFAULT nextval('{sequence}')")


def downgrade():
    """仅移除本次修补创建的默认值和序列。"""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for table in _TABLES:
        sequence = f"{table}_id_8a42b39c107e_seq"
        if sa.inspect(bind).has_sequence(sequence):
            op.execute(f"ALTER TABLE {table} ALTER COLUMN id DROP DEFAULT")
            op.execute(f"DROP SEQUENCE {sequence}")
