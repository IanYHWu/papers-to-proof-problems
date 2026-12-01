from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel


class RubricItem(BaseModel):
    criterion: str
    points: int
    description: str


class ZeroCreditItem(BaseModel):
    claim: str
    explanation: str


class ContextSufficiencyAssessment(BaseModel):
    """Pre-generation gate for a target theorem and its proof context."""

    target_node_id: str
    prompt_type: Literal["proof_writing", "proof_strategy"]
    sufficient: bool
    reason: str
    missing_information: list[str] = []


class SyntheticQuestion(BaseModel):
    node_id: str
    question: str
    ground_truth_proof: str
    proof_source: Literal["dag", "llm"]
    rubric: list[RubricItem]
    zero_credit_items: list[ZeroCreditItem] = []
    difficulty: Literal["easy", "medium", "hard"]
    topic_tags: list[str]
    depends_on_nodes: list[str] = []
    notes: Optional[str] = None


class StrategySubgoal(BaseModel):
    label: str
    description: str


class ReferenceStrategy(BaseModel):
    main_obstacle: str
    subgoals: list[StrategySubgoal]
    auxiliary_ideas: list[str]
    suggested_order: list[str]
    composition_of_steps: str
    alternative_valid_directions: Optional[str] = None


class ProofStrategyQuestion(BaseModel):
    original_target_node_id: str
    selected_target_node_id: str
    target_level: Literal["paper_level", "bottleneck_subproblem", "local_technical"]
    selection_reason: str
    question: str
    reference_strategy: ReferenceStrategy
    rubric: list[RubricItem]
    zero_credit_items: list[ZeroCreditItem] = []
    difficulty: Literal["easy", "medium", "hard"]
    topic_tags: list[str]
    depends_on_nodes: list[str] = []
    notes: Optional[str] = None


class ScaffoldingReduction(BaseModel):
    removed_explicit_invariants: bool
    removed_explicit_case_splits: bool
    compressed_black_box_facts: bool
    removed_step_by_step_guidance: bool
    removed_hidden_proof_ingredients_from_givens: bool = False


class ProofWritingRefinement(BaseModel):
    node_id: str
    original_question: str
    refined_question: str
    refinement_summary: str
    scaffolding_reduction: ScaffoldingReduction


class ProofStrategyRefinement(BaseModel):
    selected_target_node_id: str
    original_question: str
    refined_question: str
    refinement_summary: str
    abstraction_level: str


class ProofWritingAuditChecks(BaseModel):
    preserves_target: bool
    source_faithful: Optional[bool] = None
    self_contained: bool
    fair: bool
    specific_enough: bool
    depends_on_hidden_source_knowledge: bool


class ProofWritingAudit(BaseModel):
    node_id: Optional[str] = None
    verdict: Literal["pass", "fail"]
    summary: str
    checks: ProofWritingAuditChecks
    main_issues: list[str] = []
    reason_for_failure: str = ""


class ProofStrategyAuditChecks(BaseModel):
    clear_target: bool
    source_faithful: Optional[bool] = None
    self_contained: bool
    fair_for_strategy: bool
    ground_truth_aligned: bool
    specific_enough: bool


class ProofStrategyAudit(BaseModel):
    verdict: Literal["pass", "fail"]
    summary: str
    checks: ProofStrategyAuditChecks
    main_issues: list[str] = []
    reason_for_failure: str = ""


PROMPT_TYPES = ("proof_writing", "proof_strategy")
PROMPT_TYPE_SCHEMA = {"proof_writing": SyntheticQuestion, "proof_strategy": ProofStrategyQuestion}
REFINABLE_PROMPT_TYPES = set(PROMPT_TYPES)
AUDITABLE_PROMPT_TYPES = set(PROMPT_TYPES)
REFINEMENT_SCHEMA = {
    "proof_writing": ProofWritingRefinement,
    "proof_strategy": ProofStrategyRefinement,
}
AUDIT_SCHEMA = {"proof_writing": ProofWritingAudit, "proof_strategy": ProofStrategyAudit}


def canonical_prompt_type(prompt_type: str) -> str:
    """Validate a supported task; retired task aliases are deliberately unsupported."""
    if prompt_type not in PROMPT_TYPES:
        raise ValueError(f"Unsupported task {prompt_type!r}; choose from {PROMPT_TYPES}")
    return prompt_type
