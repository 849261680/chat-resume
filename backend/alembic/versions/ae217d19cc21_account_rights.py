"""Record signup consent and short-lived deletion challenges without backfilling consent."""
import sqlalchemy as sa
from alembic import op

revision = "ae217d19cc21"
down_revision = "0bc91e038b27"


def upgrade():
    """Allow existing accounts to keep their original signup state."""
    op.add_column("users", sa.Column("policy_version", sa.String(32)))
    op.add_column("users", sa.Column("accepted_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("deletion_digest", sa.String(64)))
    op.add_column("users", sa.Column("deletion_expires", sa.Integer()))


def downgrade():
    """Remove only account rights metadata."""
    for name in ("deletion_expires", "deletion_digest", "accepted_at", "policy_version"):
        op.drop_column("users", name)
