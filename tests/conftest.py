"""Offline fixtures. Test runs never contact providers or discovery services."""

import os
import socket
import sys

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from papers_to_proof_problems.graph.schemas import DAG, Node
from papers_to_proof_problems.models import Manifest, Paper


@pytest.fixture
def lean_execution():
    """Execution mocks need Linux affinity; live pidfds are checked by preflight."""
    if sys.platform != "linux" or not hasattr(os, "sched_getaffinity"):
        pytest.skip("optional Lean execution tests require Linux CPU affinity")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-fixture")
    monkeypatch.setenv("GEMINI_API_KEY", "offline-fixture")
    original = socket.socket.connect

    def connect(sock, address):
        if sock.family == socket.AF_UNIX:
            return original(sock, address)
        raise AssertionError(f"Network access in an offline test: {address}")

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(
        socket, "create_connection", lambda *a, **k: pytest.fail("Network access in offline test")
    )


def mathematical_dag():
    return DAG(
        paper_title="Fixture Paper",
        paper_url="https://example.org/paper",
        nodes=[
            Node(
                id="root",
                type="overview",
                title="Overview",
                summary="Finite algebra",
                source="derived",
                importance="context",
                source_text_excerpt="Paper overview",
            ),
            Node(
                id="t",
                type="theorem",
                title="A finite identity",
                summary="A finite identity",
                source="derived",
                importance="critical_path",
                formal_statement="For every n, n + 0 = n.",
                source_text_excerpt="The source gives the statement and its complete proof. " * 5,
                proof_content="Induct on n, using the recursive definition of addition. " * 5,
            ),
        ],
        edges=[{"from": "t", "to": "root", "relation": "elaborates", "is_primary": True}],
    )


def writing_question(node_id="t", text="Prove that n + 0 = n for every natural number n."):
    return {
        "node_id": node_id,
        "question": text,
        "ground_truth_proof": "Induct on n. The base and inductive step follow from the recursive equations.",
        "proof_source": "dag",
        "rubric": [
            {
                "criterion": "Valid induction",
                "points": 5,
                "description": "Correct base case and induction step",
            }
        ],
        "difficulty": "medium",
        "topic_tags": ["algebra"],
    }


class FixtureClient:
    def __init__(self):
        self.calls = []

    async def call(self, prompt, schema=None, **kwargs):
        self.calls.append((schema.__name__, prompt))
        dag = mathematical_dag()
        name = schema.__name__
        if name in {"DAG", "DedupResult"}:
            result = dag.model_dump(by_alias=True)
        elif name == "_EdgesResponse":
            result = {"edges": [e.model_dump(by_alias=True) for e in dag.edges]}
        elif name == "Bibliography":
            result = {"entries": []}
        elif name == "EnrichResult":
            result = {
                "entries": [
                    {
                        "node_id": "t",
                        "proof_type": "proof",
                        "proof_content": dag.nodes[1].proof_content,
                    }
                ]
            }
        elif name == "ValidationResult":
            result = {"is_valid": True, "issues": []}
        elif name == "ContextSufficiencyAssessment":
            result = {
                "target_node_id": "t",
                "prompt_type": "proof_strategy" if "proof_strategy" in prompt else "proof_writing",
                "sufficient": True,
                "reason": "All source definitions and proof evidence are present.",
            }
        elif name == "SyntheticQuestion":
            result = writing_question()
        elif name == "ProofStrategyQuestion":
            result = {
                "original_target_node_id": "t",
                "selected_target_node_id": "t",
                "target_level": "local_technical",
                "selection_reason": "Paper result",
                "question": "Outline a proof that n + 0 = n for every natural number n.",
                "reference_strategy": {
                    "main_obstacle": "Set up the induction",
                    "subgoals": [],
                    "auxiliary_ideas": [],
                    "suggested_order": [],
                    "composition_of_steps": "Induction",
                },
                "rubric": [
                    {
                        "criterion": "Valid plan",
                        "points": 5,
                        "description": "Feasible induction plan",
                    }
                ],
                "difficulty": "medium",
                "topic_tags": ["algebra"],
            }
        elif name in {"ProofWritingRefinement", "ProofStrategyRefinement"}:
            import json

            original = (
                json.JSONDecoder().raw_decode(prompt.split("<question>")[-1].lstrip())[0]
                if "<question>" in prompt
                else None
            )
            # Extract the supplied JSON object independently of surrounding prompt prose.
            if original is None:
                for index, char in enumerate(prompt):
                    if char == "{":
                        try:
                            candidate, _ = json.JSONDecoder().raw_decode(prompt[index:])
                            if isinstance(candidate, dict) and "question" in candidate:
                                original = candidate
                                break
                        except ValueError:
                            continue
            assert original is not None
            result = {
                "node_id" if name == "ProofWritingRefinement" else "selected_target_node_id": "t",
                "original_question": original["question"],
                "refined_question": original["question"],
                "refinement_summary": "Already self-contained",
                "abstraction_level": "theorem",
                "scaffolding_reduction": {
                    "removed_explicit_invariants": False,
                    "removed_explicit_case_splits": False,
                    "compressed_black_box_facts": False,
                    "removed_step_by_step_guidance": False,
                },
            }
        elif name in {"ProofWritingAudit", "ProofStrategyAudit"}:
            checks = schema.model_fields["checks"].annotation
            result = {
                "verdict": "pass",
                "summary": "Source-faithful and self-contained.",
                "checks": {
                    field: field != "depends_on_hidden_source_knowledge"
                    for field in checks.model_fields
                },
            }
        else:
            raise AssertionError(f"Unexpected model schema: {name}")
        schema.model_validate(result)
        return result


@pytest.fixture
def client():
    return FixtureClient()


@pytest.fixture
def local_manifest(tmp_path):
    pdf = tmp_path / "paper.pdf"
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 10 700 Td (Fixture Paper) Tj 0 -14 Td (Alice Smith) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(pdf)
    md = tmp_path / "paper.md"
    md.write_text("# Fixture Paper\nAlice Smith\n\nThe complete paper and proof evidence. " * 20)
    return Manifest(
        papers=[
            Paper(
                paper_id="p",
                title="Fixture Paper",
                authors=["Alice Smith"],
                conference="TEST_2024",
                year=2024,
                source_url="https://example.org/paper",
                pdf_path=pdf,
                markdown_path=md,
            )
        ]
    )
