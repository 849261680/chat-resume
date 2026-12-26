"""保留之前已完成面试用量，此后新建和重练均在创建时计次。"""
import sqlalchemy as sa
from alembic import op

revision = "7c9d21f34eab"
down_revision = "6f7a8b9c0d1e"
branch_labels = None
depends_on = None


def upgrade():
    """用独立流水保留已使用的配额，不复制面试内容。"""
    op.create_table(
        "billing_usage",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("feature", sa.String(32), nullable=False),
        sa.Column("target", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_billing_usage_user_id", "billing_usage", ["user_id"])
    op.execute("""
        INSERT INTO billing_usage (user_id, feature, created_at)
        SELECT user_id, 'monthly_interviews', ended_at FROM interview_sessions
        WHERE status = 'completed' AND ended_at IS NOT NULL
    """)


def downgrade():
    """仅撤销新增的用量表。"""
    op.drop_table("billing_usage")
