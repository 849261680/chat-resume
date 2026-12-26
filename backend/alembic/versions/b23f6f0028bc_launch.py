"""Verify new accounts and deduplicate charged requests."""
from alembic import op
import sqlalchemy as sa

revision = "b23f6f0028bc"
down_revision = "ae217d19cc21"


def upgrade():
    """Keep historical verification unknown and retire old password sessions."""
    op.create_table("signup_challenges", sa.Column("mailbox", sa.String(64), primary_key=True),
                    sa.Column("digest", sa.String(64), nullable=False),
                    sa.Column("expires", sa.Integer(), nullable=False))
    op.add_column("resumes", sa.Column("analyzed_digest", sa.String(64)))
    op.add_column("resumes", sa.Column("applied_digest", sa.String(64)))
    op.add_column("users", sa.Column("email_verified_at", sa.DateTime(timezone=True)))
    op.add_column("billing_usage", sa.Column("request_key", sa.String(64)))
    op.create_index("uq_usage_request", "billing_usage", ["request_key"], unique=True)
    op.execute("UPDATE refresh_sessions SET revoked_at=CURRENT_TIMESTAMP WHERE revoked_at IS NULL "
               "AND user_id IN (SELECT id FROM users WHERE hashed_password IS NOT NULL)")


def downgrade():
    """Never resurrect revoked sessions during rollback."""
    op.drop_index("uq_usage_request", table_name="billing_usage")
    op.drop_column("billing_usage", "request_key")
    op.drop_column("resumes", "analyzed_digest")
    op.drop_column("resumes", "applied_digest")
    op.drop_column("users", "email_verified_at")
    op.drop_table("signup_challenges")
