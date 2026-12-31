"""为简历正文和标题增加并发写入版本。"""

from alembic import op
import sqlalchemy as sa

revision = "ba73f425911e"
down_revision = "b23f6f0028bc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """存量简历从 2 开始，拒绝旧版客户端提交的无版本历史草稿。"""
    if not any(c["name"] == "revision" for c in sa.inspect(op.get_bind()).get_columns("resumes")):
        op.add_column("resumes", sa.Column("revision", sa.Integer(), nullable=False, server_default="2"))


def downgrade() -> None:
    """仅移除版本号，保留已保存的内容。"""
    op.drop_column("resumes", "revision")
