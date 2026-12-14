# Papers to Proof Problems

This is a synthetic data pipeline that turns mathematics research papers into self-contained **ProofWriting** and
**ProofStrategy** problems, with reference answers, grading rubrics, and source
provenance. The main pipeline produces natural-language tasks that ask for
complete proofs (ProofWriting) or structured proof plans (ProofStrategy). It
supports generating proof-writing datasets at training scale. 

We used this
pipeline to generate **TCSBench** and **TCSTraining** for
[*Training Language Models to Orchestrate Their Own Exploration*](https://arxiv.org/abs/2612.13552),
the paper introducing [LOrE](https://github.com/IanYHWu/LOrE). We have used it to
extract problems from **FOCS, STOC and SODA** papers.

The resulting tasks can be challenging for open-weight LLMs. On
**[TCSBench-2026](https://huggingface.co/datasets/HerrHruby/TCSBench-2026)**, the
paper's 120-problem theoretical computer science benchmark, the reported
chain-of-thought (CoT) scores are:

| Model | CoT score (%) |
|---|---:|
| Qwen3.5-9B | 11.0 |
| Qwen3.5-122B-A10B | 21.9 |
| Inkling-Small | 36.6 |
| DeepSeek-V4-Flash-0731 | 50.4 |
| Inkling-2-Small | 64.0 |

An optional [Lean add-on](#lean-add-on) can screen papers for mathlib coverage,
formalize the resulting ProofWriting tasks, and attempt kernel-checked proofs. 
We have constructed a small number of such tasks from **ISSAC** and **FPSAC** papers,
released as **[MathPaperProofs-Lean](https://huggingface.co/datasets/HerrHruby/MathPaperProofs-Lean)**.
This is an initial release of 41 problems, and we will be adding more soon.
The resulting Lean problems are difficult for open-weight models: in our
reported evaluation, **Qwen3.8-27B solved none of the evaluated problems with
the Pi harness and a 1M-token budget**, while **Sol was able to solve most problems
with the same harness**. See [Evaluation](#evaluation) for the judging protocols.
The default workflow produces NL problems and rubrics; neither Lean screening
nor formalization is required. The resulting dataset could therefore be useful for 
training open-weight LLMs for doing math in Lean.

## Datasets

Datasets generated using this pipeline:

| Dataset | Contents | Link |
|---|---|---|
| TCSProofs | 2,904 NL problems, reference answers, and rubrics from FOCS, STOC, and SODA 2023–2026 | [Hugging Face](https://huggingface.co/datasets/HerrHruby/TCSProofs) |
| TCSBench-2026 | 120 benchmark problems from FOCS and STOC 2026, used as TCSBench in the LOrE paper | [Hugging Face](https://huggingface.co/datasets/HerrHruby/TCSBench-2026) |
| TCSProofs-Artefacts | Source PDFs, parsed Markdown, and dependency DAGs for all 741 TCSProofs papers | [Hugging Face](https://huggingface.co/datasets/HerrHruby/TCSProofs-Artefacts) |
| MathPaperProofs-Lean | 41 Lean 4 problems from ISSAC and FPSAC 2026 papers, each with its NL problem, reference answer, rubric, and a kernel-checked Lean solution | [Hugging Face](https://huggingface.co/datasets/HerrHruby/MathPaperProofs-Lean) |

TCSProofs' `test` split is exactly TCSBench-2026; its `train` split contains the
remaining 2,784 problems. The two splits share no problem IDs, but can contain
different problems from the same paper. See the dataset cards for source-paper
filtering and evaluation guidance.

## Pipeline

The **default NL pipeline** uses the following models. Retrieval, sampling, and
structural checks do not use a model. Model names and reasoning levels are
configurable.

```text
Conference catalog or explicit paper manifest
    ↓
Retrieve PDF, verify title/authors, freeze source                 [no model]
    ↓
PDF → complete Markdown, with bounded continuation               [Gemini 3.8 Flash / medium]
    ↓
[Optional Lean-only insertion: paper-level mathlib topic filter]  [GPT-6.1 Sol / high]
    │ Off by default; see the Lean add-on section below.
    ↓
Extract nodes → deduplicate → wire dependencies → repair
    → enrich proof evidence → model validation                   [Gemini 3.8 Flash / medium]
    → final structural gate                                     [no model]
    ↓
Sample distinct theorem targets                                 [no model]
    ↓
Check source context → generate → refine → audit                 [GPT-6.1 Sol / high]
    ↓
If needed: recover source context and retry the same target       [GPT-6.1 Sol / high]
    ↓
NL problems + reference answers + rubrics + provenance
    │
    └─ Optional Lean-only continuation, run separately:
         Formalize                                              [GPT-6.1 Sol / xhigh]
           → compile + bounded repair                           [Lean; GPT-6.1 Sol / high]
           → independent semantic review                        [GPT-6.1 Sol / high]
           → Pi proof search                                    [GPT-6 Luna / high]
           → independent proof replay                           [Lean kernel; no model]
         Optional reference-assisted rescue                     [GPT-6.1 Sol / xhigh]
           → fresh semantic review + proof replay               [GPT-6.1 Sol / high; Lean kernel]
```

Here Gemini 3.8 Flash, GPT-6.1 Sol, and GPT-6 Luna refer to the API model IDs
`gemini-3.8-flash`, `gpt-6.1-sol`, and `gpt-6-luna`, respectively.
The optional paper screen runs between transcription and DAG construction;
uncertain papers receive a separate lenient review using the same default model.
It can be used to collect Lean-suitable NL tasks without running formalization.

The generator samples theorem nodes without steering toward easier results or
particular sections. It backfills from other distinct theorem targets when a
candidate cannot pass the checks. Context recovery supplements the original
target with existing DAG nodes or verified source spans; it cannot select an
easier theorem, invent assumptions, or replace the source proof.

Every admitted question passes refinement and a source-aware model audit.
The judge sees the question, reference answer, target, and source context, without
the proposed rubric or difficulty label. An audit is evidence of model review,
not a guarantee of mathematical correctness. Human review remains useful before
using generated reference answers as ground truth.

## Example: ProofWriting problem and rubric

An NL example from the ISSAC 2024 collection, based on Theorem 2.1 of Alexandre
Guillemot and Pierre Lairez's
[*Validated Numerics for Algebraic Path Tracking*](https://arxiv.org/abs/2401.17973).
Problem ID: `58efb7c731ad4e42404fe8dd`. Mathematical content and grading criteria
are retained below, with formatting adapted for this page.

### Problem

Let $V$ be a finite-dimensional real normed vector space, let
$B=\{v\in V:\|v\|\leq 1\}$, and write
$\|T\|_{\mathrm{op}}=\sup_{v\in B}\|Tv\|$ for the induced norm of a linear map
$T:V\to V$.

Let $f:V\to V$ be continuously differentiable, and fix $x\in V$, $r>0$,
$0<\rho<1$, and a linear map $A:V\to V$. Set $C=x+rB$. Assume that

$$
\bigl\|z-x-A\bigl(f(x)+Df(y)(z-x)\bigr)\bigr\|\leq\rho r
\qquad\text{for all }y,z\in C.
$$

Prove that $f$ has exactly one zero $\zeta$ in $C$, that $A$ and every $Df(y)$
with $y\in C$ are invertible, and that

$$
\|x-\zeta\|\leq\rho r,
$$

while, for every $y\in C$,

$$
\begin{aligned}
\bigl\|Df(y)^{-1}A^{-1}\bigr\|_{\mathrm{op}}
&\leq\frac{1}{1-\rho},\\
\|A\|_{\mathrm{op}}
&\leq(1+\rho)\|Df(y)^{-1}\|_{\mathrm{op}},\\
(1-\rho)\|y-\zeta\|
&\leq\|Af(y)\|\leq(1+\rho)\|y-\zeta\|.
\end{aligned}
$$

Give a proof without invoking a pre-existing zero-certification theorem.

### Rubric — 7 points

| Criterion | Points | Requirements |
|---|---:|---|
| Recover the auxiliary map | 1 | Introduce $g(y)=y-Af(y)$, or an equivalent construction, and identify $Dg(y)=I-ADf(y)$. Do not assume $A$ is invertible. |
| Extract the sharp derivative bound | 2 | Use the hypothesis at $v$ and $-v$ to cancel the affine offset and prove the operator norm of $I-ADf(y)$ is at most $\rho$. Integrate along segments to establish $\rho$-Lipschitz continuity on the entire ball. |
| Establish the invariant ball and fixed point | 2 | Use the combined hypothesis to prove $g(x+rB)\subseteq x+\rho rB$. Apply the contraction theorem on the complete closed ball, obtain the displacement bound, and identify the fixed point as the unique zero once invertibility is established. |
| Prove invertibility and operator estimates | 1 | Use finite dimensionality to prove $A$ and every $Df(y)$ invertible. Derive both the inverse-product bound with constant $(1-\rho)^{-1}$ and the bound on the operator norm of $A$ with constant $1+\rho$. |
| Prove the two-sided residual estimate | 1 | Relate $Af(y)$ to $y-\zeta$ and the difference of auxiliary-map values. Derive both inequalities with the exact constants $1-\rho$ and $1+\rho$. |

<details>
<summary>Zero-credit items: common invalid steps</summary>

These steps do not earn credit for the corresponding argument:

- Dropping the offset $-Af(x)$ inside the norm to assert a derivative bound.
  A translated norm bound requires cancellation using both $v$ and $-v$, or an
  equivalent valid argument.
- Applying the contraction theorem without showing that the map preserves the ball.
- Claiming the separate bounds on $Af(x)$ and $Dg$ give an image radius of
  $\rho r$. A direct triangle inequality gives only $2\rho r$; the sharper bound
  requires the original combined hypothesis.
- Treating a fixed point of $y-Af(y)$ as a zero of $f$ before proving $A$ injective.
- Applying Newton–Kantorovich while treating $A$ as $Df(x)^{-1}$, an identity
  that is not assumed, or simply citing the zero-certification result being proved.

</details>

## Installation

Requires **Python 3.11+ on Linux or macOS**. Runs use OpenAI and/or Google Gemini APIs.
Additional dependencies for the optional Lean features are described in the
[Lean add-on](#lean-add-on) section.

```bash
git clone https://github.com/IanYHWu/papers-to-proof-problems.git
cd papers-to-proof-problems
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .

export GEMINI_API_KEY="your-key"
export OPENAI_API_KEY="your-key"
```

[`.env.example`](.env.example) lists the supported credential variables. Environment
files are not loaded automatically. Set `S2_API_KEY` only if you want authenticated
Semantic Scholar discovery. The CLI never prompts for or writes API keys.

The defaults preserve the models used by the conference collection runs:

| Work | Backend/model | Reasoning | Maximum output tokens |
|---|---|---|---:|
| PDF parsing and DAG construction | Gemini / `gemini-3.8-flash` | `medium` | 65,536 |
| Questions, refinement, audits, context recovery | OpenAI / `gpt-6.1-sol` | `high` | 65,536 |

Model names and reasoning levels are configurable and require access through your
provider account. Use `--extract-model`, `--question-model`, `--extract-effort`,
and `--question-effort` to change them. Both extraction and question generation
support `--*-backend openai` or `gemini`.

PDF transcription and question generation default to temperature 0.2; DAG
extraction defaults to 0.0. Captions and figure descriptions from the transcription
are retained as DAG context. For the optional embedded-raster extraction fallback,
install `python -m pip install -e '.[figures]'`; the ordinary Markdown figure path
does not require PyMuPDF.

## Quick start

Run one paper from the included source manifest:

```bash
proof-problems run \
  --manifest examples/issac-2024.json \
  --output runs/first-paper \
  --task proof_writing \
  --questions-per-paper 5
```

This invokes paid model APIs. The requested count is a ceiling: a paper may have
fewer eligible theorems, insufficient source context, or candidates that fail
auditing. The pipeline retains the questions that pass and reports the shortfall.

For proof planning, use `--task proof_strategy`. Use `--task both` to request up to
the configured number **per task per paper**. These are the only supported task
types. Python module invocation is also available:

```bash
python -m papers_to_proof_problems --help
```

## Conference collections

Create and inspect a manifest before running models:

```bash
proof-problems discover --conference ISSAC --year 2024 --output manifests/issac-2024.json
proof-problems discover --conference FPSAC --year 2024 --output manifests/fpsac-2024.json
```

ISSAC discovery reads its official accepted-paper page. FPSAC discovery reads the
SLC conference proceedings, excluding the preface, non-research tributes, and
software presentations. FOCS, STOC, SODA, and ANTS use DBLP, or an explicit
`--accepted-url` for a supported accepted-paper table. An unrecognized page format
fails visibly; explicit manifests work for any mathematics conference or paper.

PDF retrieval verifies the accepted title and all author surnames. It tries
explicit URLs, title/author-matched OpenAlex locations, arXiv, and Semantic Scholar.
For FPSAC, a longer arXiv version cited by the proceedings is preferred only when
its title and authors match the accepted contribution. Related papers, sequels,
and renamed versions that cannot be matched are left as source failures.
You can supply a verified versioned PDF URL or local PDF in the manifest instead.

To collect up to 50 selected questions from a conference, requesting up to 20
audited questions from each paper:

```bash
proof-problems run \
  --manifest manifests/fpsac-2024.json \
  --output runs/fpsac-2024 \
  --task proof_writing \
  --questions-per-paper 20 \
  --target-per-conference 50 \
  --paper-concurrency 2
```

A manifest can contain multiple conferences. The quota applies independently to
each conference label. Already-running papers may finish above the quota; audited
extras remain in `all_audited.private.jsonl`. A depleted or inaccessible paper pool
can leave a shortfall. Status distinguishes source failures, paper rejections,
and completed papers. Nothing is automatically uploaded to a dataset repository.

## Explicit paper manifests

[`examples/issac-2024.json`](examples/issac-2024.json) is a complete example. The
manifest is a versioned JSON object with a `papers` list. Each paper requires:

| Field | Meaning |
|---|---|
| `paper_id` | Unique safe identifier, using letters, digits, `_`, or `-` |
| `title`, `authors` | Accepted paper title and a list of author names |
| `conference`, `year` | Provenance and collection grouping |
| `source_url` | HTTP(S) source landing page or official accepted list |

Optional fields are `pdf_urls`, `pdf_path`, `markdown_path`, and
`accepted_list_url`. Relative local paths resolve against the manifest's directory.
A local PDF is still checked for title and authors. An optional `markdown_path`
uses your complete existing transcription; the pipeline trusts its completeness
and records its bytes. The PDF is still required or retrieved for source provenance.
Unknown fields, duplicate IDs, and retired task names are rejected.

## Outputs and resuming

```text
runs/example/
  run-binding.json                # Inputs, configuration, implementation fingerprint
  status.json                     # Live counts, decisions, failures, active papers
  completion.json                 # End-of-invocation summary
  problems.public.jsonl           # Selected questions and provenance, without answers/rubrics
  problems.private.jsonl          # Selected questions plus reference answers and rubrics
  all_audited.private.jsonl       # Includes accepted quota overflow
  papers/<paper_id>/
    source/                      # Frozen PDF, metadata, complete Markdown, source hashes
    screening/                   # Optional first screen, review, evidence, final decision
    dag_stages/                  # Input-bound intermediate checkpoints
    dag.json
    proof_writing/                # Or proof_strategy/
      problems.json
      progress.json              # Per-target decisions, failures, recovery diagnostics
      <target_hash>/              # Context/generation/refinement/audit checkpoints
```

Private answers are prose proofs for ProofWriting and structured strategy objects
for ProofStrategy. Rubrics retain individual criteria, point values, descriptions,
and zero-credit items. Every exported row includes the paper source, authors,
conference/year, PDF/Markdown hashes, target node, and DAG hash. The private export
also records generation settings. Public files omit answers and rubrics, but paper
sources can reveal solutions; they are not an anonymity guarantee.

Inspect progress without credentials:

```bash
proof-problems status runs/first-paper
```

Resume with the **same command and options**, adding `--resume`. The manifest,
local input bytes, configuration, installed code, and prompts must match. Use a
new output directory after changing them. Completed stages are checkpointed;
failed stages can be retried without rebuilding successful earlier stages.
An interrupted paper reruns its orchestration while reusing intact checkpoints.
The exclusive run lock prevents two controllers from writing the same output.

Truncated transcriptions are saved only as `paper.partial.md`; they cannot pass as
complete Markdown. Context recovery runs after ordinary target attempts by default;
use `--no-context-recovery` to disable it. Question counts are updated after each
target. If the process is killed, the last atomic status remains readable.

By default two papers run concurrently. Wiring and proof enrichment use bounded
internal batches. On shared hosts with strict thread/process limits, set
`OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1` before launching Python.

## Evaluation

### Natural-language solutions

We grade the solver's **final answer**, excluding its private reasoning, against
the problem's reference answer and grading rubric. The default NL proof judge is
**`gpt-6-luna` / `high`**. We include the exact
[default judging prompt](docs/evaluation/proof_rubric_judge_prompt.txt): it asks
for a brief explanation and points awarded for each criterion, explicitly checks
any zero-credit clauses, and ends with `<score>N/M</score>`. Here `M` is the
rubric's total and `N` is the sum of the awarded points. Report normalized rubric
credit as `N/M`; it measures partial credit rather than a binary solve rate.

Keep the prompt, judge model, and reasoning level fixed across solver comparisons.
Retain the raw judgment and per-item explanation, and check that the denominator
matches the rubric and the awarded points are in range. This downstream grading
is separate from the source-aware generation audit described above, which checks
whether a generated task and its reference answer are suitable for admission.
The prompt is included for reuse; this repository does not include an NL solver
benchmark runner. See the [evaluation guide](docs/evaluation.md) for prompt inputs,
rubric formatting, final-answer extraction, and score handling.

### Lean problems

Lean evaluation has two parts. First, independent model reviews check whether
the formal statement faithfully represents the NL problem, supported by actual
compiler and diagnostic checks. Second, a fresh Lean kernel process replays the
submitted proof against the **frozen target**, auditing its transitive axioms.
Only `propext`, `Classical.choice`, and `Quot.sound` are allowed. A solver's success
message or compilation of a modified target does not count as a verified proof.

Report kernel-verified solves separately from formalization admission and semantic
review outcomes. A proof of a mismatched formalization does not resolve the
original NL task; formulation concerns remain `needs_review`. Reference-assisted
rescue attempts are labeled separately from ordinary proof search. The reported
Qwen3.8-27B experiment above used a 1M-token budget; the add-on's default attempt
budgets are documented separately in the [Lean guide](docs/lean.md).

## Lean add-on

Both features below are optional: paper-level topic filtering can run with the NL
pipeline, and downstream formalization consumes existing NL ProofWriting tasks.
They are independently enabled. The NL problems, answers, and rubrics remain
available regardless of formalization or proof-search outcomes.

### Paper-level topic filter

The filter requires Git, a pinned mathlib source checkout, and
[ripgrep](https://github.com/BurntSushi/ripgrep) (`rg`) on `PATH`; no Lean compiler
is needed. Screening and second-pass review use the question model
(default **`gpt-6.1-sol` / `high`**, with separate bounded budgets) and currently
require the OpenAI backend.

The filter runs **after complete Markdown transcription and before DAG generation**.
Clear topic mismatches stop the paper. An uncertain initial assessment receives
a separate, lenient review that reads the full paper, initial feedback, and
additional mathlib evidence. Papers reasonably likely to have a substantial
supported mathematical core can proceed.

The filter neither selects question targets nor supplies topic restrictions to
the generator. It does not reject difficulty or novelty, impose a one-definition
limit, or rescue an otherwise unsupported paper using an isolated elementary
lemma. The default NL workflow runs with the filter **off**.

The add-on uses a pinned environment:
**Lean 4.19.0**, mathlib commit
`c44e0c8ee63ca166450922a373c7409c5d26b00b`. This is a reproducible library snapshot,
not a claim about the newest mathlib revision. A Git checkout must be at this
commit with clean `Mathlib/` sources:

```bash
git clone https://github.com/leanprover-community/mathlib4.git ../mathlib4-screening
git -C ../mathlib4-screening checkout --detach c44e0c8ee63ca166450922a373c7409c5d26b00b

proof-problems run \
  --manifest manifests/fpsac-2024.json \
  --output runs/fpsac-2024-filtered \
  --questions-per-paper 20 \
  --target-per-conference 50 \
  --lean-topic-filter \
  --mathlib-root ../mathlib4-screening
```

For a source archive extracted from that exact revision, a `.screening-revision`
file containing the commit identifies the trusted snapshot. Retrieved source
files are hashed and checked on receipt reuse. The screen cites actual declarations
from those files and refuses invented evidence. Local archives must originate
from the stated revision; the marker itself does not authenticate an archive.

To inspect the assessment without building a DAG:

```bash
proof-problems screen \
  --markdown paper.md --title "Paper title" \
  --mathlib-root ../mathlib4-screening --output runs/screen/decision.json
```

The initial assessment, final decision, retrieval evidence, and API request/response
records are retained separately. Detailed behavior is in
[`docs/architecture.md`](docs/architecture.md).

### Formalization and proof search

The ordinary NL pipeline remains the default. On a Linux machine with the pinned
Lean/mathlib SIFs, Apptainer/Singularity, and Node 24+:

```bash
proof-problems lean setup-pi --output /absolute/path/pi-sdk
# Fill in the runtime paths and digests from examples/lean-config.json first.
proof-problems lean check --config /absolute/path/lean-config.json
proof-problems lean run \
  --problems runs/nl/problems.public.jsonl \
  --config /absolute/path/lean-config.json \
  --output runs/lean --limit 5
```

The module formalizes each NL target, checks elaboration, and independently
reviews its meaning before Pi attempts a proof. Defaults are:

| Stage | Model or verifier |
|---|---|
| Formalization | `gpt-6.1-sol` / `xhigh` |
| Compilation and bounded repairs | Lean; `gpt-6.1-sol` / `high` for repairs |
| Independent semantic and diagnostic reviews | `gpt-6.1-sol` / `high` |
| Pi proof search | `gpt-6-luna` / `high` |
| Independent proof replay | Lean kernel, with the target fixed |
| Optional reference-assisted rescue | `gpt-6.1-sol` / `xhigh`, followed by fresh `gpt-6.1-sol` / `high` semantic review and kernel replay |

Targets support up to 32 helper definitions and local proof lemmas. Pi has bounded
proof-search attempts; an explicit `--references` file enables private rescue.
Only fixed-target kernel replay and the required semantic reviews can produce a
verified result. ProofStrategy rows are skipped.

The main exports are:

| File | Contents |
|---|---|
| `lean.admitted.public.jsonl` | All admitted formalized targets and their dispositions, including those needing review |
| `lean.problems.public.jsonl` | Verified Lean targets |
| `lean.solutions.private.jsonl` | NL and Lean proofs, hashes, and reference-assisted rescue attribution |

Private per-problem artifacts retain reviews, compiler checks, proof-search
transcripts, and status. Public targets and private solutions are kept separate.

See [`docs/lean.md`](docs/lean.md) for runtime builds, model budgets, isolation,
formalization-only mode, outputs, controls and restart behavior. No Lean image,
Node installation, or paid proof search is needed for the ordinary NL pipeline.

## Development

```bash
python -m pip install -e '.[dev]'
python -m pytest
ruff check .
ruff format --check .
python -m build
```

Tests use offline fixtures and mocked model responses, with outbound connections
blocked. They cover both task types end to end, source identity, graph repair,
filtering and lenient review, source-span recovery, checkpoint integrity, exports,
and resume behavior. Lean tests also cover the optional controller, privacy,
fixed-target verification boundaries, and bounded Pi protocol. The separate Pi
SDK suite and opt-in real-container checks are described in
[`docs/lean.md`](docs/lean.md). Offline tests do not measure live model yield.

The package layout and extension points are documented in
[`docs/architecture.md`](docs/architecture.md).

## License

MIT; see [LICENSE](LICENSE) and [NOTICE](NOTICE). Paper text and third-party material
retain their own rights. Generated datasets and private run artifacts are not
bundled with this code release.

## Citation

If you use this pipeline or its TCS datasets, please cite:

```bibtex
@misc{wu2026traininglanguagemodelsorchestrate,
      title={Training Language Models to Orchestrate Their Own Exploration},
      author={Ian Wu and Yuxiao Qu and Amrith Setlur and Shilun Li and Xuandi Ren and Satyaki Chakraborty and Venkatesan Guruswami and Aviral Kumar},
      year={2026},
      eprint={2612.13552},
      archivePrefix={arXiv},
      primaryClass={cs.LG},
      url={https://arxiv.org/abs/2612.13552},
}
```
