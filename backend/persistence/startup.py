"""Cheap Alembic state check used by the container entrypoint."""

from __future__ import annotations

import ast
from functools import lru_cache
from pathlib import Path

from backend.persistence.database import database_url

_VERSIONS_DIR = Path(__file__).resolve().parent / "migrations" / "versions"


def _read_migration_heads(directory: Path) -> set[str]:
    """Read revision literals without importing Alembic's SQLAlchemy stack."""
    revisions: set[str] = set()
    parents: set[str] = set()
    for path in sorted(directory.glob("*.py")):
        if path.name == "__init__.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            raise ValueError(f"Unreadable migration: {path.name}") from exc
        found: dict[str, object] = {}
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                name = node.targets[0].id
                value = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                name = node.target.id
                value = node.value
            else:
                continue
            if name not in {"revision", "down_revision"}:
                continue
            try:
                found[name] = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                continue
        revision = found.get("revision")
        if not isinstance(revision, str) or not revision or revision in revisions or "down_revision" not in found:
            raise ValueError(f"Invalid migration declaration: {path.name}")
        revisions.add(revision)
        parent = found.get("down_revision")
        if isinstance(parent, str):
            parents.add(parent)
        elif isinstance(parent, (tuple, list)):
            if not parent or not all(isinstance(item, str) and item for item in parent):
                raise ValueError(f"Invalid parent: {path.name}")
            parents.update(parent)
        elif parent is not None:
            raise ValueError(f"Invalid parent: {path.name}")
    if parents - revisions:
        raise ValueError(f"Missing migration parents: {sorted(parents - revisions)}")
    return revisions - parents


@lru_cache(maxsize=1)
def _cached_default_heads() -> frozenset[str]:
    return frozenset(_read_migration_heads(_VERSIONS_DIR))


def migration_heads(directory: Path | None = None) -> set[str]:
    if directory is None:
        return set(_cached_default_heads())
    return _read_migration_heads(directory)


def schema_is_current(dsn: str | None = None) -> bool:
    """True only when alembic_version equals the single local head."""
    heads = migration_heads()
    if len(heads) != 1:
        return False
    try:
        import psycopg
        with psycopg.connect(database_url(dsn), connect_timeout=5) as connection:
            rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    except Exception:
        return False
    return {str(row[0]) for row in rows} == heads
