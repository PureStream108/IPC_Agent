"""Docker entrypoint: run Alembic only when the schema is not at head."""

from __future__ import annotations

import traceback
from pathlib import Path

from backend.persistence.startup import schema_is_current

ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


def migrate_if_needed() -> bool:
    """Upgrade in this process when needed; return whether Alembic ran."""
    if schema_is_current():
        return False
    from alembic import command
    from alembic.config import Config
    cfg = Config(str(ALEMBIC_INI)) if ALEMBIC_INI.is_file() else Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "persistence" / "migrations"))
    command.upgrade(cfg, "head")
    return True


def main() -> int:
    try:
        migrate_if_needed()
    except Exception:
        traceback.print_exc()
        return 1
    import uvicorn
    uvicorn.run("backend.server.app:app", host="0.0.0.0", port=8000)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
