"""共享限流计数并作废旧日志中可能存在的重置链接。"""

import sqlalchemy as sa
from alembic import op

revision = "0bc91e038b27"
down_revision = "8a42b39c107e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """为计数过期清理建立索引。"""
    op.create_table("request_windows",
        sa.Column("bucket", sa.String(64), primary_key=True),
        sa.Column("expires", sa.Integer(), nullable=False, index=True),
        sa.Column("hits", sa.Integer(), nullable=False))
    op.execute("UPDATE password_reset_tokens SET used_at = CURRENT_TIMESTAMP WHERE used_at IS NULL")


def downgrade() -> None:
    """仅移除计数表，不恢复失效凭据。"""
    op.drop_table("request_windows")
