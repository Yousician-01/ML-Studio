"""Read-only schema compatibility check; never migrates a user's database."""

from functools import lru_cache
from pathlib import Path

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from mlstudio.core.config import Settings
from mlstudio.db.resources import resource_root


@lru_cache(maxsize=8)
def _heads(root: Path):
    heads = tuple(ScriptDirectory(str(root / "alembic")).get_heads())
    if not heads:
        raise RuntimeError("Backend migration resources contain no revision heads")
    return heads


def required_heads(settings: Settings | None = None):
    return _heads(resource_root(settings))


def migration_message(connection, settings: Settings | None = None):
    required = required_heads(settings) if settings is not None else required_heads()
    current = MigrationContext.configure(connection).get_current_heads()
    if set(current) != set(required):
        return (
            f"Database migration required. Current revision: {', '.join(current) or 'none'}. "
            f"Required revision: {', '.join(required)}. "
            "Stop ML Studio and run mls install for a backed-up upgrade. "
            "In a development checkout, from the backend directory run: "
            "python -m alembic upgrade head. "
            "If the database is from a newer app version, use that version instead."
        )
    return None
