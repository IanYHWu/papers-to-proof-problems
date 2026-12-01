import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from papers_to_proof_problems.screening.assess import load_paper_coverage
from papers_to_proof_problems.screening.evidence import MATHLIB_COMMIT
from papers_to_proof_problems.screening.review import (
    REVIEW_SYSTEM,
    assess_paper,
    review_paper,
    validate_review,
)
from papers_to_proof_problems.storage import digest, write_json


class PaperReviewTests(unittest.TestCase):
    def fixture(self, root):
        (root / ".screening-revision").write_text(MATHLIB_COMMIT)
        source = root / "Mathlib/NumberTheory/Basic.lean"
        source.parent.mkdir(parents=True)
        source.write_text("theorem residue_identity (n : Nat) : n = n := rfl\n")
        extra = root / "Mathlib/NumberTheory/Extra.lean"
        extra.write_text("theorem modular_identity (n : Nat) : n = n := rfl\n")
        paper = root / "paper.md"
        paper.write_text(
            "Complete paper, including arithmetic and a secondary complexity analysis."
        )
        context = [
            {
                "module": source.relative_to(root).as_posix(),
                "sha256": digest(source.read_bytes()),
                "declarations": [{"name": "residue_identity", "line": 1}],
            }
        ]
        assessment = {
            "decision": "review",
            "mathlib_fit": 2,
            "infrastructure_burden": 2,
            "suitable_problem_count": 4,
            "reason": "Uncertain complexity prerequisites.",
            "evidence": [
                {
                    "module": context[0]["module"],
                    "declaration": "residue_identity",
                    "relevance": "Arithmetic core.",
                }
            ],
        }
        binding = {
            "coverage_policy": "paper_topics",
            "paper_sha256": digest(paper.read_bytes()),
            "mathlib_commit": MATHLIB_COMMIT,
            "context_sha256": digest(json.dumps(context, sort_keys=True)),
        }
        initial = root / "screen.json"
        write_json(initial, {"binding": binding, "assessment": assessment})
        write_json(root / "screen.retrieval.json", {"binding": binding, "sources": context})
        write_json(
            root / "screen.request.json",
            {"messages": [{"content": json.dumps({"title": "Paper"})}]},
        )
        return (
            dict(
                title="Paper",
                markdown_path=paper,
                mathlib_root=root,
                initial_screen=initial,
                output=root / "review.json",
            ),
            assessment,
            context,
        )

    @staticmethod
    def responses(*contents):
        responses = []
        for content in contents:
            response = MagicMock()
            response.choices[0].finish_reason = "stop"
            response.choices[0].message.content = json.dumps(content)
            response.model_dump.return_value = {"content": content}
            response.usage = None
            responses.append(response)
        return responses

    def test_full_paper_feedback_additional_retrieval_and_lenient_cached_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            kwargs, initial, _ = self.fixture(Path(directory))
            original = kwargs["initial_screen"].read_bytes()
            final = {
                **initial,
                "decision": "accept",
                "reason": "Arithmetic core is supported despite secondary complexity.",
                "evidence": [
                    {
                        "module": "Mathlib/NumberTheory/Extra.lean",
                        "declaration": "modular_identity",
                        "relevance": "Supports the main arithmetic arguments.",
                    }
                ],
            }
            with patch("openai.OpenAI") as client:
                create = client.return_value.chat.completions.create
                create.side_effect = self.responses(
                    {"queries": ["modular_identity"], "modules": []}, final
                )
                first = review_paper(**kwargs)
                self.assertEqual(first["assessment"]["decision"], "accept")
                self.assertEqual(first["assessment"]["mathlib_fit"], 2)
                self.assertEqual(first["assessment"]["infrastructure_burden"], 2)
                self.assertEqual(first["initial_assessment"], initial)
                self.assertEqual(kwargs["initial_screen"].read_bytes(), original)
                for call in create.call_args_list:
                    payload = json.loads(call.kwargs["messages"][-1]["content"])
                    self.assertEqual(
                        payload["full_paper_markdown"], kwargs["markdown_path"].read_text()
                    )
                    self.assertEqual(payload["initial_screen"]["assessment"], initial)
                    self.assertEqual(call.kwargs["model"], "gpt-6.1-sol")
                    self.assertEqual(call.kwargs["reasoning_effort"], "high")
                self.assertEqual(create.call_args.kwargs["messages"][0]["content"], REVIEW_SYSTEM)
                self.assertEqual(review_paper(**kwargs), first)
                self.assertEqual(create.call_count, 2)
                loaded = load_paper_coverage(
                    kwargs["output"], kwargs["markdown_path"], kwargs["mathlib_root"], "Paper"
                )
                self.assertEqual(loaded["assessment"]["decision"], "accept")
                with self.assertRaisesRegex(ValueError, "binding"):
                    review_paper(**{**kwargs, "effort": "xhigh"})
                changed = json.loads(kwargs["initial_screen"].read_text())
                changed["assessment"]["reason"] = "Changed feedback"
                write_json(kwargs["initial_screen"], changed)
                with self.assertRaisesRegex(ValueError, "binding"):
                    load_paper_coverage(
                        kwargs["output"], kwargs["markdown_path"], kwargs["mathlib_root"], "Paper"
                    )

    def test_clear_decisions_cannot_be_overridden_and_initial_cannot_be_overwritten(self):
        for decision in ["accept", "reject"]:
            with self.subTest(decision=decision), tempfile.TemporaryDirectory() as directory:
                kwargs, assessment, context = self.fixture(Path(directory))
                value = json.loads(kwargs["initial_screen"].read_text())
                assessment.update(
                    decision=decision,
                    mathlib_fit=3,
                    infrastructure_burden=1,
                    evidence=assessment["evidence"]
                    + [{**assessment["evidence"][0], "declaration": "other"}],
                )
                context[0]["declarations"].append({"name": "other"})
                value["assessment"] = assessment
                value["binding"]["context_sha256"] = digest(json.dumps(context, sort_keys=True))
                write_json(kwargs["initial_screen"], value)
                write_json(
                    Path(directory) / "screen.retrieval.json",
                    {"binding": value["binding"], "sources": context},
                )
                with (
                    patch("openai.OpenAI") as client,
                    self.assertRaisesRegex(ValueError, "only for initial review"),
                ):
                    review_paper(**kwargs)
                client.assert_not_called()
                with self.assertRaisesRegex(ValueError, "overwrite"):
                    review_paper(**{**kwargs, "output": kwargs["initial_screen"]})

    def test_final_decision_and_real_evidence_required(self):
        with tempfile.TemporaryDirectory() as directory:
            _, assessment, context = self.fixture(Path(directory))
            for changes in [
                {"decision": "review"},
                {"decision": "accept", "evidence": []},
                {"decision": "accept", "suitable_problem_count": 0},
                {
                    "decision": "accept",
                    "evidence": [{"module": "invented", "declaration": "fake", "relevance": "x"}],
                },
            ]:
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    validate_review({**copy.deepcopy(assessment), **changes}, context)
            self.assertEqual(
                validate_review({**assessment, "decision": "reject", "evidence": []}, context)[
                    "decision"
                ],
                "reject",
            )

    def test_incomplete_or_failed_review_never_saves_an_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            kwargs, assessment, _ = self.fixture(Path(directory))
            responses = self.responses(
                {"queries": [], "modules": []}, {**assessment, "decision": "accept"}
            )
            responses[-1].choices[0].finish_reason = "length"
            with patch("openai.OpenAI") as client:
                client.return_value.chat.completions.create.side_effect = responses
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    review_paper(**kwargs)
            self.assertFalse(kwargs["output"].exists())

    def test_complete_gate_output_is_the_final_decision_with_separate_initial_receipt(self):
        for initial_decision in ["review", "reject"]:
            with (
                self.subTest(initial_decision=initial_decision),
                tempfile.TemporaryDirectory() as directory,
            ):
                kwargs, assessment, _ = self.fixture(Path(directory))
                output = Path(directory) / "gate.json"
                initial_path = Path(directory) / "gate.initial.json"
                assessment = {**assessment, "decision": initial_decision}
                value = json.loads(kwargs["initial_screen"].read_text())
                value["assessment"] = assessment
                final = {**assessment, "decision": "accept"}

                def initial_screen(**parameters):
                    self.assertEqual(parameters["output"], initial_path)
                    write_json(initial_path, value)
                    for suffix in [".request.json", ".retrieval.json"]:
                        initial_path.with_name(initial_path.stem + suffix).write_bytes(
                            kwargs["initial_screen"]
                            .with_name(kwargs["initial_screen"].stem + suffix)
                            .read_bytes()
                        )
                    return value

                def second_pass(**parameters):
                    self.assertEqual(parameters["initial_screen"], initial_path)
                    self.assertEqual(parameters["output"], output)
                    write_json(output, {"assessment": final})
                    return {"assessment": final}

                with (
                    patch(
                        "papers_to_proof_problems.screening.review.screen_paper",
                        side_effect=initial_screen,
                    ),
                    patch(
                        "papers_to_proof_problems.screening.review.review_paper",
                        side_effect=second_pass,
                    ) as review,
                ):
                    result, saved = assess_paper(
                        title="Paper",
                        markdown_path=kwargs["markdown_path"],
                        mathlib_root=kwargs["mathlib_root"],
                        output=output,
                    )
                expected = "accept" if initial_decision == "review" else "reject"
                self.assertEqual(saved, output)
                self.assertEqual(result["assessment"]["decision"], expected)
                self.assertEqual(json.loads(output.read_text())["assessment"]["decision"], expected)
                self.assertEqual(
                    json.loads(initial_path.read_text())["assessment"]["decision"], initial_decision
                )
                self.assertEqual(review.call_count, int(initial_decision == "review"))


if __name__ == "__main__":
    unittest.main()
