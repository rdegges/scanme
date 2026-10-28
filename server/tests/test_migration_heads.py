"""The migrations form one line: two PRs that each add a migration on the same parent leave two
heads, and `alembic upgrade head` then refuses to run. Whoever merges second renumbers."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[1]


def test_alembic_has_exactly_one_head():
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, f"alembic heads: {sorted(heads)}"
