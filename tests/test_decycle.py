from __future__ import annotations

import asyncio
import unittest

from papers_to_proof_problems.graph.schemas import (
    DAG,
    CycleRepairPatch,
    Edge,
    Node,
    ValidationResult,
)
from papers_to_proof_problems.graph.stages import decycle, enrich, validate


def _node(node_id: str, node_type: str = "theorem") -> Node:
    return Node(
        id=node_id,
        type=node_type,
        title=node_id,
        summary=f"Summary for {node_id}",
        source="derived",
        importance="critical_path",
        source_text_excerpt=f"Excerpt for {node_id}",
    )


def _edge(
    child: str,
    parent: str,
    *,
    primary: bool,
    relation: str = "depends_on",
) -> Edge:
    return Edge.model_validate(
        {
            "from": child,
            "to": parent,
            "relation": relation,
            "is_primary": primary,
        }
    )


def _valid_dag() -> DAG:
    return DAG(
        paper_title="Test",
        nodes=[_node("root", "overview"), _node("a"), _node("b", "lemma")],
        edges=[
            _edge("a", "root", primary=True),
            _edge("b", "a", primary=True),
        ],
    )


class _FakeClient:
    def __init__(self, responses: list[dict | Exception]):
        self.responses = list(responses)
        self.prompts: list[str] = []

    async def call(self, prompt: str, *, schema=None) -> dict:
        self.prompts.append(prompt)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class DecycleTests(unittest.TestCase):
    def test_enrichment_preserves_paper_url(self) -> None:
        dag = DAG(
            paper_title="Provenance",
            paper_url="https://example.test/paper",
            nodes=[_node("root", "overview")],
            edges=[],
        )
        client = _FakeClient([{"entries": []}])

        enriched = asyncio.run(enrich.run(dag, "paper", client))

        self.assertEqual(enriched.paper_url, dag.paper_url)

    def test_acyclic_graph_skips_llm(self) -> None:
        client = _FakeClient([])
        repaired, log = asyncio.run(decycle.run(_valid_dag(), client))
        self.assertEqual(repaired, _valid_dag())
        self.assertEqual(log, [])
        self.assertEqual(client.prompts, [])
        self.assertEqual(decycle.structural_issues(repaired), [])

    def test_cycle_report_finds_self_loop_and_two_node_cycle(self) -> None:
        dag = _valid_dag()
        dag.edges.extend(
            [
                _edge("a", "b", primary=False, relation="elaborates"),
                _edge("root", "root", primary=False),
            ]
        )

        components = decycle.cyclic_components(dag)
        self.assertEqual(components, [["root"], ["a", "b"]])
        report = decycle.cycle_report(dag)
        witnesses = [
            component["representative_shortest_cycle"]["node_ids"]
            for component in report["cyclic_components"]
        ]
        self.assertIn(["root", "root"], witnesses)
        self.assertTrue(any(set(witness) == {"a", "b"} for witness in witnesses))
        self.assertEqual(report["primary_cyclic_components"], [])

    def test_llm_patch_removes_secondary_cycle_edge(self) -> None:
        dag = _valid_dag()
        dag.edges.append(_edge("a", "b", primary=False, relation="elaborates"))
        client = _FakeClient(
            [
                {
                    "remove_edges": [{"edge_id": "edge_0002", "reason": "redundant"}],
                    "add_edges": [],
                    "summary": "Remove the reverse secondary link.",
                }
            ]
        )

        repaired, log = asyncio.run(decycle.run(dag, client))

        self.assertEqual(repaired, _valid_dag())
        self.assertEqual(len(log), 1)
        self.assertIn("edge_0002", client.prompts[0])
        self.assertEqual(decycle.structural_issues(repaired), [])

    def test_primary_cycle_requires_replacement_parent(self) -> None:
        dag = DAG(
            paper_title="Primary cycle",
            nodes=[_node("root", "overview"), _node("a"), _node("b")],
            edges=[
                _edge("a", "b", primary=True),
                _edge("b", "a", primary=True),
            ],
        )
        patch = CycleRepairPatch.model_validate(
            {
                "remove_edges": [{"edge_id": "edge_0000", "reason": "break cycle"}],
                "add_edges": [
                    {
                        "edge": {
                            "from": "a",
                            "to": "root",
                            "relation": "depends_on",
                            "is_primary": True,
                        },
                        "reason": "attach the component to the root",
                    }
                ],
                "summary": "Replace one cyclic parent.",
            }
        )

        report = decycle.cycle_report(dag)
        self.assertEqual(len(report["primary_cyclic_components"]), 1)
        self.assertEqual(
            set(
                report["primary_cyclic_components"][0]["representative_shortest_cycle"]["edge_ids"]
            ),
            {"edge_0000", "edge_0001"},
        )

        repaired = decycle.apply_patch(dag, patch)

        self.assertEqual(decycle.structural_issues(repaired), [])
        self.assertEqual(
            {(e.from_, e.to) for e in repaired.edges},
            {("a", "root"), ("b", "a")},
        )

    def test_invalid_endpoint_is_removed_by_edge_repair(self) -> None:
        dag = _valid_dag()
        dag.edges.append(_edge("a", "missing", primary=False))
        client = _FakeClient(
            [
                {
                    "remove_edges": [
                        {
                            "edge_id": "edge_0002",
                            "reason": "target is not a declared node",
                        }
                    ],
                    "add_edges": [],
                    "summary": "Remove the dangling secondary edge.",
                }
            ]
        )

        repaired, log = asyncio.run(decycle.run(dag, client))

        self.assertEqual(repaired, _valid_dag())
        self.assertEqual(len(log), 1)
        self.assertIn("unknown target", client.prompts[0])

    def test_invalid_overview_count_fails_before_llm(self) -> None:
        dag = _valid_dag()
        dag.nodes[0] = _node("root")
        client = _FakeClient([])

        with self.assertRaisesRegex(decycle.CycleRepairError, "overview root"):
            asyncio.run(decycle.run(dag, client))
        self.assertEqual(client.prompts, [])

    def test_repair_fails_closed_after_budget(self) -> None:
        dag = _valid_dag()
        dag.edges.append(_edge("a", "b", primary=False))
        client = _FakeClient(
            [
                {
                    "remove_edges": [],
                    "add_edges": [],
                    "summary": "No changes.",
                }
            ]
        )

        with self.assertRaisesRegex(
            decycle.CycleRepairError,
            "exhausted 1 round",
        ) as raised:
            asyncio.run(decycle.run(dag, client, max_rounds=1))
        self.assertEqual(len(raised.exception.repairs), 1)
        self.assertIn("rejected", raised.exception.repairs[0])

    def test_later_llm_failure_keeps_prior_repair_audit(self) -> None:
        dag = _valid_dag()
        dag.edges.append(_edge("a", "b", primary=False))
        client = _FakeClient(
            [
                {
                    "remove_edges": [
                        {
                            "edge_id": "edge_9999",
                            "reason": "invalid selector",
                        }
                    ],
                    "add_edges": [],
                    "summary": "Rejected attempt.",
                },
                RuntimeError("repair model unavailable"),
            ]
        )

        with self.assertRaisesRegex(
            decycle.CycleRepairError,
            "round 2 failed",
        ) as raised:
            asyncio.run(decycle.run(dag, client, max_rounds=2))

        self.assertEqual(len(raised.exception.repairs), 2)
        self.assertIn("rejected", raised.exception.repairs[0])
        self.assertIn("call_error", raised.exception.repairs[1])

    def test_validation_edge_removal_selector_removes_edge(self) -> None:
        dag = _valid_dag()
        dag.paper_url = "https://example.test/paper"
        dag.edges.append(_edge("b", "a", primary=False))
        result = ValidationResult.model_validate(
            {
                "is_valid": False,
                "issues": [],
                "suggested_removals": [
                    {
                        "from": "b",
                        "to": "a",
                        "relation": "depends_on",
                        "is_primary": True,
                    }
                ],
            }
        )

        repaired = validate._apply_fixes(dag, result)

        self.assertEqual(
            [(edge.from_, edge.to, edge.is_primary) for edge in repaired.edges],
            [("a", "root", True), ("b", "a", False)],
        )
        self.assertEqual(repaired.paper_url, dag.paper_url)

    def test_validation_skips_cycle_creating_auto_edge(self) -> None:
        dag = _valid_dag()
        result = ValidationResult(
            is_valid=False,
            suggested_new_edges=[_edge("a", "b", primary=False)],
        )

        repaired = validate._apply_fixes(dag, result)

        self.assertEqual(repaired.edges, dag.edges)
        self.assertEqual(decycle.structural_issues(repaired), [])

    def test_validation_cycle_suggestion_does_not_repair_loop(self) -> None:
        dag = _valid_dag()
        suggestion = {
            "is_valid": False,
            "issues": [],
            "suggested_new_edges": [
                {
                    "from": "a",
                    "to": "b",
                    "relation": "depends_on",
                    "is_primary": False,
                }
            ],
        }
        client = _FakeClient([suggestion, suggestion])

        repaired, _result, repairs = asyncio.run(
            validate.run_with_cycle_repair(dag, "paper text", client)
        )

        self.assertEqual(repaired.edges, dag.edges)
        self.assertEqual(repairs, [])
        self.assertEqual(len(client.prompts), 2)

    def test_validation_applies_removal_before_replacement_edges(self) -> None:
        dag = _valid_dag()
        result = ValidationResult(
            is_valid=False,
            suggested_removals=["edge:b->a:depends_on:primary=true"],
            suggested_new_edges=[
                _edge("b", "root", primary=True),
                _edge("a", "b", primary=False),
            ],
        )

        repaired = validate._apply_fixes(dag, result)

        self.assertEqual(decycle.structural_issues(repaired), [])
        self.assertIn(_edge("a", "b", primary=False), repaired.edges)

    def test_rejected_patch_feedback_is_sent_on_retry(self) -> None:
        dag = _valid_dag()
        dag.edges.append(_edge("a", "b", primary=False))
        client = _FakeClient(
            [
                {
                    "remove_edges": [{"edge_id": "edge_9999", "reason": "wrong ID"}],
                    "add_edges": [],
                    "summary": "Invalid first attempt.",
                },
                {
                    "remove_edges": [{"edge_id": "edge_0002", "reason": "break cycle"}],
                    "add_edges": [],
                    "summary": "Valid retry.",
                },
            ]
        )

        repaired, log = asyncio.run(decycle.run(dag, client, max_rounds=2))

        self.assertEqual(decycle.structural_issues(repaired), [])
        self.assertEqual(len(log), 2)
        self.assertIn("unknown edge IDs", client.prompts[1])

    def test_final_repaired_graph_is_revalidated(self) -> None:
        dag = _valid_dag()
        dag.edges.append(_edge("a", "b", primary=False))
        client = _FakeClient(
            [
                {"is_valid": True, "issues": []},
                {
                    "remove_edges": [
                        {
                            "edge_id": "edge_0002",
                            "reason": "break the secondary cycle",
                        }
                    ],
                    "add_edges": [],
                    "summary": "Remove the reverse link.",
                },
                {"is_valid": True, "issues": []},
            ]
        )

        repaired, validation, log = asyncio.run(
            validate.run_with_cycle_repair(dag, "paper", client)
        )

        self.assertTrue(validation.is_valid)
        self.assertEqual(decycle.structural_issues(repaired), [])
        self.assertEqual(len(log), 1)
        self.assertEqual(len(client.prompts), 3)
        self.assertNotIn('"from": "a",\n      "to": "b"', client.prompts[-1])

    def test_revalidation_failure_keeps_prior_repair_audit(self) -> None:
        dag = _valid_dag()
        dag.edges.append(_edge("a", "b", primary=False))
        client = _FakeClient(
            [
                {"is_valid": True, "issues": []},
                {
                    "remove_edges": [
                        {
                            "edge_id": "edge_0002",
                            "reason": "break the secondary cycle",
                        }
                    ],
                    "add_edges": [],
                    "summary": "Remove the reverse link.",
                },
                RuntimeError("validator unavailable"),
            ]
        )

        with self.assertRaisesRegex(
            decycle.CycleRepairError,
            "validation round 2 failed",
        ) as raised:
            asyncio.run(validate.run_with_cycle_repair(dag, "paper", client))

        self.assertEqual(len(raised.exception.repairs), 2)
        self.assertEqual(raised.exception.repairs[0]["validation_round"], 1)
        self.assertIn("validation_error", raised.exception.repairs[1])


if __name__ == "__main__":
    unittest.main()
