"""Contract tests keeping lead/event validation, schemas, ORM columns, and extraction in sync.

These checks replace prose comments that previously asked humans to keep parallel field lists,
column lengths, and helper copies aligned by hand.
"""

import ast
from dataclasses import fields as dataclass_fields
from pathlib import Path

from sqlalchemy import String

from app.core import events as core_events
from app.core import extraction
from app.core import leads as core_leads
from app.models import Event, Lead
from app.schemas import LeadPatch

SERVER_ROOT = Path(__file__).resolve().parents[1]

_DUPLICATE_HELPERS = {
    "_FIELD_MAP": "app.core.extraction.EXTRACTION_FIELD_MAP",
    "_scorable": "app.core.leads.scorable",
    "_needs_review_no_extraction": "app.core.leads.needs_review_without_extraction",
    "_custom_field_keys": "app.core.leads.custom_field_keys",
}


def test_extraction_field_map_matches_result_model_and_derived_constants():
    """EXTRACTION_FIELD_MAP is the single source of truth for extracted contact fields."""
    result_fields = {f.name for f in dataclass_fields(extraction.ExtractionResult)}
    lead_columns = set(Lead.__table__.columns.keys())
    for contact_key, lead_attr in extraction.EXTRACTION_FIELD_MAP:
        assert contact_key in result_fields, (
            f"EXTRACTION_FIELD_MAP key {contact_key!r} is missing from ExtractionResult"
        )
        assert lead_attr in lead_columns, (
            f"EXTRACTION_FIELD_MAP column {lead_attr!r} is missing from Lead"
        )
    assert extraction.CONTACT_FIELDS == tuple(k for k, _ in extraction.EXTRACTION_FIELD_MAP)
    assert core_leads.EXTRACTION_FIELDS == frozenset(
        attr for _, attr in extraction.EXTRACTION_FIELD_MAP
    )


def test_core_fields_match_lead_patch_and_orm():
    """CORE_FIELDS and LeadPatch must name the same editable columns on Lead."""
    # custom_values and consent are applied by their own paths, not as Lead columns.
    patch_fields = set(LeadPatch.model_fields) - {"custom_values", "expected_updated_at", "consent"}
    assert set(core_leads.CORE_FIELDS) == patch_fields
    lead_columns = set(Lead.__table__.columns.keys())
    assert set(core_leads.CORE_FIELDS) <= lead_columns


def test_lead_and_event_limits_match_orm_column_widths():
    """Every bounded String(N) column checked in LIMITS must match its SQLAlchemy column width,
    and every editable String(N) column on Lead must have a corresponding LIMITS entry."""
    for module, model in ((core_leads, Lead), (core_events, Event)):
        assert set(module.LIMITS) == set(module.LABELS), (
            f"{module.__name__}.LIMITS and LABELS must cover the same fields"
        )
        for col_name, limit in module.LIMITS.items():
            col = model.__table__.columns[col_name]
            if isinstance(col.type, String) and col.type.length is not None:
                assert limit == col.type.length, (
                    f"{module.__name__}.LIMITS[{col_name!r}]={limit} disagrees with "
                    f"{model.__name__}.{col_name} String({col.type.length})"
                )

    for col_name in core_leads.CORE_FIELDS:
        col = Lead.__table__.columns[col_name]
        if isinstance(col.type, String) and col.type.length is not None:
            assert col_name in core_leads.LIMITS, (
                f"Editable column Lead.{col_name} String({col.type.length}) is missing from "
                "app.core.leads.LIMITS"
            )


def test_lead_helpers_are_not_duplicated_in_api_or_worker():
    """API and worker must import shared lead/extraction definitions instead of redefining them."""
    offenders: list[str] = []
    for rel in ("app/api/leads.py", "app/worker.py"):
        tree = ast.parse((SERVER_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in _DUPLICATE_HELPERS:
                    offenders.append(
                        f"{rel}:{node.lineno} defines {node.name} "
                        f"— import {_DUPLICATE_HELPERS[node.name]} instead"
                    )
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in _DUPLICATE_HELPERS:
                        offenders.append(
                            f"{rel}:{node.lineno} defines {target.id} "
                            f"— import {_DUPLICATE_HELPERS[target.id]} instead"
                        )
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id in _DUPLICATE_HELPERS
            ):
                offenders.append(
                    f"{rel}:{node.lineno} defines {node.target.id} "
                    f"— import {_DUPLICATE_HELPERS[node.target.id]} instead"
                )
    assert not offenders, "\n".join(offenders)
