"""User-database compatibility with the rollback image."""

from pathlib import Path

from alembic.script import ScriptDirectory


def test_user_database_head_matches_rollback_base():
    """Keep the migration head from commit 3792b51."""
    migrations = Path(__file__).resolve().parents[1] / "alembic_users"
    assert ScriptDirectory(str(migrations)).get_heads() == ["e8a2c4f6b1d3"]
