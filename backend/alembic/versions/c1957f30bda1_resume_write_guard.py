"""拒绝旧后端不带版本递增的简历更新。"""

from alembic import op

revision = "c1957f30bda1"
down_revision = "ba73f425911e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """新旧实例重叠时仅允许一次更新同时写入正文与下一个版本。"""
    dialect = op.get_bind().dialect.name
    trigger = """
        CREATE TRIGGER resume_write_guard
        BEFORE UPDATE OF title, content, original_filename, revision ON resumes
        FOR EACH ROW WHEN (NEW.revision <> OLD.revision + 1)
    """
    if dialect == "postgresql":
        op.execute("""
            CREATE FUNCTION reject_unversioned_resume_write() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'resume_revision_required' USING ERRCODE = '23514';
            END;
            $$
        """)
        op.execute(trigger + " EXECUTE FUNCTION reject_unversioned_resume_write()")
    elif dialect == "sqlite":
        op.execute(trigger + " BEGIN SELECT RAISE(ABORT, 'resume_revision_required'); END")
    else:
        raise RuntimeError("Unsupported resume write guard dialect")


def downgrade() -> None:
    """移除写入保护前必须排空旧写入端。"""
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER resume_write_guard ON resumes")
        op.execute("DROP FUNCTION reject_unversioned_resume_write()")
    else:
        op.execute("DROP TRIGGER resume_write_guard")
