import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from papers_to_proof_problems.screening.assess import (
    MATHLIB_COMMIT,
    TOPIC_RETRIEVAL_SYSTEM,
    TOPIC_SYSTEM,
    retrieve_context,
    retrieve_requested_context,
    screen_paper,
    validate_assessment,
)


class MathlibScreenTests(unittest.TestCase):
    def setUp(self):
        self.context = [
            {
                "module": "Mathlib/LinearAlgebra/Matrix/Basic.lean",
                "declarations": [{"name": "mul_assoc"}, {"name": "map_mul"}],
            }
        ]
        self.assessment = {
            "decision": "accept",
            "mathlib_fit": 3,
            "infrastructure_burden": 1,
            "suitable_problem_count": 3,
            "reason": "Finite matrix identities with light setup.",
            "evidence": [
                {
                    "module": self.context[0]["module"],
                    "declaration": name,
                    "relevance": "Matrix multiplication prerequisite.",
                }
                for name in ["mul_assoc", "map_mul"]
            ],
        }

    def test_accept_requires_real_distinct_pinned_declarations(self):
        self.assertEqual(validate_assessment(self.assessment, self.context)["decision"], "accept")
        self.assessment["evidence"][1]["declaration"] = "made_up_theorem"
        with self.assertRaisesRegex(ValueError, "absent"):
            validate_assessment(self.assessment, self.context)

    def test_duplicate_evidence_or_missing_infrastructure_needs_review(self):
        for change in [
            {"evidence": [self.assessment["evidence"][0]] * 2},
            {"infrastructure_burden": 2},
            {"suitable_problem_count": 0},
            {"mathlib_fit": 2},
        ]:
            candidate = {**copy.deepcopy(self.assessment), **change}
            self.assertEqual(validate_assessment(candidate, self.context)["decision"], "review")

    def test_malformed_scores_are_not_coerced_to_a_pass(self):
        for value in [True, "3", 5, -1]:
            with self.assertRaises(ValueError):
                validate_assessment({**self.assessment, "mathlib_fit": value}, self.context)

    def test_retrieval_checks_revision_and_uses_actual_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "Mathlib/LinearAlgebra/Matrix/Basic.lean"
            source.parent.mkdir(parents=True)
            source.write_text("theorem mul_assoc (x : Nat) : x = x := rfl\n")
            with self.assertRaisesRegex(ValueError, "pinned"):
                retrieve_context(root, "Matrix products", "matrix")
            (root / ".screening-revision").write_text(MATHLIB_COMMIT)
            rows = retrieve_context(root, "Matrix products", "matrix")
            self.assertEqual(rows[0]["declarations"][0]["name"], "mul_assoc")
            self.assertNotIn("rfl", rows[0]["declarations"][0]["signature"])

    def test_requested_evidence_resolves_real_sources_and_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "Mathlib/Order/Basic.lean"
            path.parent.mkdir(parents=True)
            path.write_text("theorem meet_comm (n : Nat) : n = n := rfl\n")
            (root / "private.lean").write_text("axiom secret : False\n")
            rows = retrieve_requested_context(
                root,
                {
                    "queries": ["meet_comm", "nonexistent_api"],
                    "modules": ["../outside.lean", "private.lean"],
                },
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["module"], "Mathlib/Order/Basic.lean")
            self.assertEqual(rows[0]["declarations"][0]["name"], "meet_comm")
            with self.assertRaises(ValueError):
                retrieve_requested_context(root, {"queries": ["x"] * 13, "modules": []})

    def test_resolved_evidence_is_bound_and_reused_without_api_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".screening-revision").write_text(MATHLIB_COMMIT)
            basic = root / "Mathlib/LinearAlgebra/Matrix/Basic.lean"
            basic.parent.mkdir(parents=True)
            basic.write_text("theorem matrix_basic (n : Nat) : n = n := rfl\n")
            extra = root / "Mathlib/Topology/Extra.lean"
            extra.parent.mkdir(parents=True)
            extra.write_text(
                "theorem advanced_theorem (n : Nat) : n = n := rfl\ntheorem advanced_other (n : Nat) : n = n := rfl\n"
            )
            paper = root / "paper.md"
            paper.write_text("A matrix paper.")
            output = root / "screen.json"
            assessment = copy.deepcopy(self.assessment)
            assessment["evidence"] = [
                {
                    "module": "Mathlib/Topology/Extra.lean",
                    "declaration": name,
                    "relevance": "Supporting prerequisite",
                }
                for name in ["advanced_theorem", "advanced_other"]
            ]
            responses = []
            for content in [{"queries": ["advanced_theorem"], "modules": []}, assessment]:
                response = MagicMock()
                response.choices[0].finish_reason = "stop"
                response.choices[0].message.content = json.dumps(content)
                response.model_dump.return_value = {"content": content}
                response.usage = None
                responses.append(response)
            with patch("openai.OpenAI") as client:
                client.return_value.chat.completions.create.side_effect = responses
                kwargs = dict(
                    title="Matrix paper", markdown_path=paper, mathlib_root=root, output=output
                )
                first = screen_paper(**kwargs)
                self.assertEqual(first["assessment"]["decision"], "accept")
                self.assertEqual(first["binding"]["coverage_policy"], "paper_topics")
                calls = client.return_value.chat.completions.create.call_args_list
                self.assertEqual(calls[0].kwargs["messages"][0]["content"], TOPIC_RETRIEVAL_SYSTEM)
                self.assertEqual(calls[1].kwargs["messages"][0]["content"], TOPIC_SYSTEM)
                for call in calls:
                    self.assertIn(
                        "json", " ".join(m["content"] for m in call.kwargs["messages"]).lower()
                    )
                self.assertEqual(screen_paper(**kwargs, coverage_policy="paper_topics"), first)
                self.assertEqual(client.return_value.chat.completions.create.call_count, 2)
                receipt = output.with_name("screen.retrieval.json")
                evidence = json.loads(receipt.read_text())
                evidence["sources"] = []
                receipt.write_text(json.dumps(evidence))
                with self.assertRaisesRegex(ValueError, "receipt"):
                    screen_paper(**kwargs)


if __name__ == "__main__":
    unittest.main()
