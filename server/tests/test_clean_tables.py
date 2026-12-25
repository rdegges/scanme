"""The `clean_tables` fixture in conftest.py empties every table between tests.

It runs `TRUNCATE <_TABLES> ... CASCADE`, and Postgres also truncates every table with a foreign
key to a table it truncates, whatever the key's ON DELETE action. What a pass proves: every
table in `Base.metadata` is either in `_TABLES` or reaches a listed table through a chain of
foreign keys, and every name in `_TABLES` is a model table. So a new table that neither holds a
foreign key nor is listed fails here, before its rows leak from one test into the next.
test_schema_drift.py proves that the models' foreign keys are the migrated schema's.
"""

from app.models import Base
from tests.conftest import _TABLES

LISTED = {name.strip() for name in _TABLES.split(",")}


def _cleared() -> set[str]:
    cleared = set(LISTED)
    grew = True
    while grew:
        grew = False
        for table in Base.metadata.tables.values():
            if table.name not in cleared and any(
                fk.column.table.name in cleared for fk in table.foreign_keys
            ):
                cleared.add(table.name)
                grew = True
    return cleared


def test_every_listed_table_is_a_model_table():
    assert LISTED - set(Base.metadata.tables) == set()


def test_every_model_table_is_truncated_between_tests():
    missed = set(Base.metadata.tables) - _cleared()
    assert missed == set(), (
        f"{sorted(missed)}: add each to _TABLES in tests/conftest.py, or give it a foreign key "
        "to a listed table"
    )
