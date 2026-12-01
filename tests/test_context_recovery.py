import asyncio
import copy
import unittest
from unittest.mock import AsyncMock

from papers_to_proof_problems.graph.schemas import DAG, Edge, Node
from papers_to_proof_problems.questions.context_recovery import (
    RecoveryPlan,
    apply_plan,
    recover_context,
)


def node(name, kind="theorem"):
    return Node(
        id=name,
        type=kind,
        title=name,
        summary="Source description",
        formal_statement="An exact target statement.",
        source="derived",
        importance="supporting",
        source_text_excerpt="Source evidence. " * 10,
        proof_content="Source proof. " * 10,
    )


class ContextRecoveryTests(unittest.TestCase):
    def fixture(self):
        target, lemma, definition = (
            node("target"),
            node("lemma", "lemma"),
            node("definition", "definition"),
        )
        dag = DAG(
            paper_title="Paper",
            nodes=[target, lemma, definition, node("unrelated")],
            edges=[
                Edge.model_validate(
                    {"from": "target", "to": "lemma", "relation": "generalizes", "is_primary": True}
                ),
                Edge.model_validate(
                    {
                        "from": "lemma",
                        "to": "definition",
                        "relation": "depends_on",
                        "is_primary": True,
                    }
                ),
            ],
        )
        return dag, target

    def test_selected_nodes_restore_dependencies_without_changing_theorem_or_source_dag(self):
        dag, target = self.fixture()
        before = copy.deepcopy(dag.model_dump())
        plan = RecoveryPlan(
            target_node_id="target",
            recoverable=True,
            reason="Missing setup",
            include_node_ids=["lemma"],
        )
        ctx, spans = apply_plan(dag, target.id, "Complete source", plan)
        self.assertEqual({n.id for n in ctx.nodes}, {"target", "lemma", "definition"})
        self.assertEqual(next(n for n in ctx.nodes if n.id == target.id), target)
        self.assertEqual(dag.model_dump(), before)
        self.assertEqual(spans, [])
        self.assertEqual({e.relation for e in ctx.edges}, {"generalizes", "depends_on"})

    def test_passages_copy_exact_source_with_offsets_even_when_whitespace_normalized(self):
        dag, target = self.fixture()
        quote = "A necessary definition with a precise mathematical condition."
        paper = "Opening.\n" + quote.replace("with a", "with\n  a") + "\nEnd."
        plan = RecoveryPlan(
            target_node_id="target",
            recoverable=True,
            reason="Missing definition",
            source_passages=[{"quote": quote, "kind": "definition", "reason": "States the domain"}],
        )
        ctx, spans = apply_plan(dag, target.id, paper, plan)
        passage = next(n for n in ctx.nodes if n.id.startswith("recovery_source_"))
        span = spans[0]
        self.assertEqual(passage.formal_statement, paper[span["start_char"] : span["end_char"]])
        self.assertIn("with\n  a", passage.formal_statement)
        self.assertEqual(next(n for n in ctx.nodes if n.id == target.id), target)

    def test_unknown_nodes_invented_quotes_changed_target_and_oversized_context_are_rejected(self):
        dag, target = self.fixture()
        common = dict(target_node_id="target", recoverable=True, reason="Recover")
        for change in [
            {"include_node_ids": ["invented"]},
            {"target_node_id": "unrelated"},
            {
                "source_passages": [
                    {
                        "quote": "An invented lemma never stated anywhere in this source.",
                        "kind": "proof_technique",
                        "reason": "Unjustified",
                    }
                ]
            },
        ]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                apply_plan(dag, target.id, "Actual paper", RecoveryPlan(**{**common, **change}))
        passages = [
            {"quote": str(i) + "x" * 15999, "kind": "definition", "reason": "Too much"}
            for i in range(6)
        ]
        with self.assertRaisesRegex(ValueError, "bound"):
            apply_plan(dag, target.id, "paper", RecoveryPlan(**common, source_passages=passages))

    def test_anchor_retrieval_copies_intervening_source_instead_of_trusting_stitched_model_text(
        self,
    ):
        dag, target = self.fixture()
        head = " ".join(f"openingword{i}" for i in range(20))
        tail = " ".join(f"closingword{i}" for i in range(20))
        paper = head + "\nAn equation and its actual hypotheses appear here.\n" + tail
        proposed = head + " A model paraphrase that must never enter the context. " + tail
        plan = RecoveryPlan(
            target_node_id=target.id,
            recoverable=True,
            reason="Recover proof",
            source_passages=[{"quote": proposed, "kind": "proof_technique", "reason": "Proof"}],
        )
        ctx, spans = apply_plan(dag, target.id, paper, plan)
        recovered = next(n for n in ctx.nodes if n.id.startswith("recovery_source_"))
        self.assertEqual(recovered.proof_content, paper)
        self.assertNotIn("model paraphrase", recovered.proof_content)
        self.assertEqual(spans[0]["retrieval_method"], "source_anchors")

    def test_retrieval_receives_full_paper_feedback_and_dag_and_can_abstain(self):
        dag, target = self.fixture()
        client = AsyncMock()
        client.call.return_value = {
            "target_node_id": "target",
            "recoverable": False,
            "reason": "Proof is external",
            "include_node_ids": [],
            "source_passages": [],
        }
        assessment = {
            "target_node_id": "target",
            "sufficient": False,
            "reason": "Missing proof",
            "missing_information": ["External proof"],
        }
        plan, context, spans = asyncio.run(
            recover_context(dag, target, "Complete paper content", assessment, client)
        )
        self.assertFalse(plan.recoverable)
        self.assertIsNone(context)
        self.assertEqual(spans, [])
        prompt = client.call.call_args.args[0]
        self.assertIn("Complete paper content", prompt)
        self.assertIn("External proof", prompt)
        self.assertIn("unrelated", prompt)

    def test_invalid_source_quote_gets_one_bounded_citation_repair_without_changing_target(self):
        dag, target = self.fixture()
        quote = "An actual source definition long enough for the quoted evidence."
        client = AsyncMock()
        plan = dict(
            target_node_id=target.id,
            recoverable=True,
            reason="Restore definition",
            source_passages=[
                {
                    "quote": "An invented source definition long enough for the quoted evidence.",
                    "kind": "definition",
                    "reason": "Definition",
                }
            ],
        )
        repaired = {
            **plan,
            "source_passages": [{"quote": quote, "kind": "definition", "reason": "Definition"}],
        }
        client.call.side_effect = [plan, repaired]
        assessment = {"target_node_id": target.id, "sufficient": False}
        _, ctx, _ = asyncio.run(recover_context(dag, target, quote, assessment, client))
        self.assertEqual(client.call.await_count, 2)
        self.assertIn("failed exact-span validation", client.call.call_args.args[0])
        self.assertEqual(next(n for n in ctx.nodes if n.id == target.id), target)


if __name__ == "__main__":
    unittest.main()
