# Evaluating generated problems

## Natural-language solution judging

Use the generated problem, private reference answer, and grading rubric to score
a solver's final answer. The default proof-rubric judge is **`gpt-6-luna` with
`high` reasoning**. The exact, reusable prompt is
[`evaluation/proof_rubric_judge_prompt.txt`](evaluation/proof_rubric_judge_prompt.txt).
It is independent of the solver model or harness. This repository includes the
prompt and protocol, rather than an NL solver benchmark runner.

### Prepare the inputs

The template takes four literal replacement fields:

| Field | Content |
|---|---|
| `{problem}` | The NL problem statement |
| `{reference}` | The private reference answer; use the literal string `None` when unavailable |
| `{rubric}` | The complete grading rubric, including point values, total, and zero-credit clauses |
| `{candidate}` | The solver's final answer only, excluding private reasoning and intermediate exploration |

The NL pipeline's `problems.private.jsonl` export supplies `problem`, `answer`,
`rubric`, and `zero_credit_items`. Render each structured rubric criterion with
its name, point value, and description. Sum the criterion point values to obtain
the maximum, and include a `Total: M points` line. Append every zero-credit item
and its explanation; dropping those items changes the grading task. For a
ProofStrategy row, render the structured reference strategy as readable text
preserving its fields. The reported TCSBench protocol uses this prompt for
ProofWriting solutions.

For example, after preparing these strings:

```python
from pathlib import Path

from openai import OpenAI

template = Path("docs/evaluation/proof_rubric_judge_prompt.txt").read_text()
prompt = template.format(
    problem=problem_text,
    reference=reference_text if reference_text else "None",
    rubric=rubric_text,
    candidate=final_answer_text,
)

response = OpenAI().responses.create(
    model="gpt-6-luna",
    reasoning={"effort": "high"},
    input=prompt,
    max_output_tokens=32768,
)
if response.status != "completed":
    raise RuntimeError(f"Incomplete judge response: {response.status}")
judgment = response.output_text
```

This example makes a paid API request using `OPENAI_API_KEY`. It submits the
rendered prompt as user input through the Responses API. Replacements are
performed once, so braces in LaTeX input values remain literal.

In the original tagged-rollout evaluation protocol, the final answer is the text
after the **last** `</think>` delimiter. A missing closing delimiter receives an
automatic zero, recorded as `no_think_close`, without a judge request. Preserve
that rule when reproducing those runs. For APIs that already return final text
and reasoning separately, use the final-text field and document that extraction
policy; do not require a synthetic reasoning delimiter. Missing reference or
rubric records must be recorded explicitly; the original runner records a
missing problem/rubric lookup as an automatic zero (`no_rubric_row`).

### Judge and score

The prompt requests a short, visible explanation for each criterion, an explicit
check of zero-credit clauses, and a final line of the form:

```text
<score>N/M</score>
```

Read the final score tag. Check that its denominator equals the rubric's actual
maximum, that `0 <= N <= M`, and that the per-item awards sum to `N`. A denominator
mismatch, malformed response, or API failure should remain an explicit grading
issue; do not silently rescale or discard it. Use the rubric's maximum as the
normalization denominator. The normalized score is `N/M`, and a dataset's mean
normalized rubric score can be reported as a percentage. This is partial-credit
scoring. A full-credit rate or a binary solve rate is a different metric and must
be labeled separately.

Keep stable problem/sample IDs, the raw judge response, visible explanation,
parsed score, rubric maximum, prompt version or hash, judge model and reasoning
level, and any extraction or grading errors. Compare solver models using the
same judge setup. Inspect questionable judgments manually, particularly when a
valid proof uses a different route from the reference.

The solution judge sees the rubric and reference. The **generation audit** is a
different stage: it checks the task and reference against source evidence while
hiding the proposed rubric and difficulty label. Neither model judgment is a
formal mathematical correctness guarantee.

## Lean evaluation

Formalization review and proof verification answer separate questions:

1. **Does the formal statement capture the NL task?** A blind semantic reviewer
   sees the NL problem and exact Lean definitions/target. Actual Lean diagnostic
   obligations and a separate diagnostic review provide additional evidence.
   Compilation alone does not establish semantic faithfulness.
2. **Does the submitted proof prove that exact statement?** The verifier
   reconstructs the frozen target in a fresh Lean kernel process, replays the
   submitted proof expression, and audits transitive axioms. It allows only
   `propext`, `Classical.choice`, and `Quot.sound`. Changing the target, adding
   axioms, or reporting success from a solver tool cannot certify a solve.

Report the number of attempted NL tasks, admitted formalizations, targets needing
review, and independently verified proofs separately. State the denominator of
any solve rate, the Lean/mathlib pins, solver/harness, attempts and token/time
budgets. Keep reference-assisted rescue results separate from ordinary attempts.
A formulation concern retains `needs_review` even if a proof passes the kernel;
successful rescues also require a fresh semantic review before verified export.

The README's reported Qwen3.8-27B result used Pi with a **1M-token budget**, with
no solves among the evaluated Lean problems; Sol could solve problems using the
same harness. This experiment is separate from the add-on's configured default
proof-search budgets.

See the [Lean module guide](lean.md) for the exact runtime, review gates, proof
replay, model policy, budgets, exports, and private audit artifacts.
