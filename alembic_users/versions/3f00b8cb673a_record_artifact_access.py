"""Record authorization for processed files and task results."""

import sqlalchemy as sa
from alembic import op

revision = "3f00b8cb673a"
down_revision = "e8a2c4f6b1d3"
branch_labels = None
depends_on = None


def upgrade():
    """Add authorization records, leaving existing results inaccessible."""
    op.add_column("task_tree", sa.Column("result_private", sa.Boolean))
    op.create_table(
        "artifact_access",
        sa.Column("kind", sa.String, primary_key=True),
        sa.Column("tree", sa.String, primary_key=True),
        sa.Column("filename", sa.String, primary_key=True),
        sa.Column("user_id", sa.String, nullable=False),
        sa.Column("private", sa.Boolean, nullable=False),
        sa.Column("expires_at", sa.DateTime),
    )
    op.create_index("ix_artifact_access_expires_at", "artifact_access", ["expires_at"])


def downgrade():
    """Remove artifact authorization records."""
    op.drop_table("artifact_access")
    op.drop_column("task_tree", "result_private")
