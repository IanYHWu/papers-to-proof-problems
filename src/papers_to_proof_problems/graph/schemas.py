"""Pydantic v2 models for the paper decomposition pipeline."""

from __future__ import annotations

import logging
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)

_SOURCE_VALUES = {"derived", "cited", "assumed"}
_IMPORTANCE_VALUES = {"critical_path", "supporting", "context"}


def _allowed_node_types() -> set[str]:
    from papers_to_proof_problems.ontology import current_domain

    return set(current_domain().all_node_types())


def _allowed_edge_relations() -> set[str]:
    from papers_to_proof_problems.ontology import current_domain

    return set(current_domain().all_edge_relations())


class Node(BaseModel):
    id: str
    type: str
    title: str
    summary: str
    formal_statement: Optional[str] = None
    source: Literal["derived", "cited", "assumed"]
    citation: Optional[str] = None
    section_ref: Optional[str] = None
    importance: Literal["critical_path", "supporting", "context"]
    source_text_excerpt: str
    proof_type: Optional[Literal["proof", "citation", "sketch"]] = None
    proof_content: Optional[str] = None
    citation_full: Optional[str] = None
    figure_refs: list[str] = []

    @model_validator(mode="before")
    @classmethod
    def _fix_swapped_source_importance(cls, data: dict) -> dict:
        """Auto-correct when the LLM puts an importance value in source or vice-versa."""
        if not isinstance(data, dict):
            return data
        src = data.get("source")
        imp = data.get("importance")
        if src in _IMPORTANCE_VALUES and imp in _SOURCE_VALUES:
            # Swapped — fix both
            logger.warning(
                "Node %s: source/importance swapped ('%s'/'%s'), auto-correcting.",
                data.get("id"),
                src,
                imp,
            )
            data["source"], data["importance"] = imp, src
        elif src in _IMPORTANCE_VALUES and imp in _IMPORTANCE_VALUES:
            # source got an importance value; default source to 'derived'
            logger.warning(
                "Node %s: source='%s' is invalid, defaulting to 'derived'.",
                data.get("id"),
                src,
            )
            data["source"] = "derived"
        elif src not in _SOURCE_VALUES:
            logger.warning(
                "Node %s: source='%s' is invalid, defaulting to 'derived'.",
                data.get("id"),
                src,
            )
            data["source"] = "derived"

        # Validate node type against domain config (warn, don't error)
        t = data.get("type")
        if t:
            allowed = _allowed_node_types()
            if t not in allowed:
                logger.warning(
                    "Node %s: unknown type '%s' for domain, allowing.",
                    data.get("id"),
                    t,
                )
        return data


class Edge(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from")
    to: str
    relation: str
    is_primary: bool
    description: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _validate_relation(cls, data: dict) -> dict:
        if not isinstance(data, dict):
            return data
        rel = data.get("relation")
        if rel:
            allowed = _allowed_edge_relations()
            if rel not in allowed:
                logger.warning(
                    "Edge %s->%s: unknown relation '%s' for domain, allowing.",
                    data.get("from"),
                    data.get("to"),
                    rel,
                )
        return data


class DAG(BaseModel):
    paper_title: str
    paper_url: Optional[str] = None
    nodes: list[Node]
    edges: list[Edge] = []


class MergeLogEntry(BaseModel):
    merged_ids: list[str]
    survivor_id: str
    reason: str


class DedupResult(BaseModel):
    paper_title: str
    nodes: list[Node]
    edges: list[Edge] = []
    merge_log: list[MergeLogEntry] = []


class BibEntry(BaseModel):
    key: str
    full_reference: str


class Bibliography(BaseModel):
    entries: list[BibEntry]


class EnrichEntry(BaseModel):
    node_id: str
    proof_type: Literal["proof", "citation", "sketch"]
    proof_content: str


class EnrichResult(BaseModel):
    entries: list[EnrichEntry]


class ValidationIssue(BaseModel):
    check_number: int
    severity: Literal["error", "warning", "suggestion"]
    description: str
    suggested_fix: Optional[str] = None


class ValidationResult(BaseModel):
    is_valid: bool
    issues: list[ValidationIssue] = []
    suggested_new_nodes: list[Node] = []
    suggested_new_edges: list[Edge] = []
    suggested_removals: list[str | Edge] = []

    @model_validator(mode="before")
    @classmethod
    def _normalize_removals(cls, data: dict) -> dict:
        """Normalize suggested_removals: accept both string IDs and edge objects."""
        if not isinstance(data, dict):
            return data
        removals = data.get("suggested_removals", [])
        normalized = []
        for item in removals:
            if isinstance(item, str):
                normalized.append(item)
            elif isinstance(item, dict):
                # Edge object — convert to a string representation
                # Handle nested {'edge': {...}, 'reason': ...} format
                edge_data = item.get("edge", item)
                from_id = edge_data.get("from", edge_data.get("from_", "?"))
                to_id = edge_data.get("to", "?")
                rel = edge_data.get("relation", "?")
                primary = edge_data.get("is_primary")
                selector = f"edge:{from_id}->{to_id}:{rel}"
                if isinstance(primary, bool):
                    selector += f":primary={str(primary).lower()}"
                normalized.append(selector)
            else:
                normalized.append(str(item))
        data["suggested_removals"] = normalized
        return data


# ---------------------------------------------------------------------------
# Deterministic cycle detection + LLM edge repair
# ---------------------------------------------------------------------------


class CycleEdgeRemoval(BaseModel):
    """One existing edge selected for removal by its stable prompt-local ID."""

    edge_id: str
    reason: str


class CycleEdgeAddition(BaseModel):
    """One replacement edge proposed while repairing a cyclic component."""

    edge: Edge
    reason: str


class CycleRepairPatch(BaseModel):
    """Minimal edge-only patch proposed by the cycle-repair model."""

    remove_edges: list[CycleEdgeRemoval] = []
    add_edges: list[CycleEdgeAddition] = []
    summary: str
