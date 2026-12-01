# Papers to Proof Problems

Turn mathematics research papers into self-contained **ProofWriting** and
**ProofStrategy** problems, with reference answers, grading rubrics, source
provenance, and model audit records.

This repository contains the maintained natural-language pipeline extracted from
[AI-Math-TCS](https://github.com/CohenQU/AI-Math-TCS). It also includes an optional
paper-level Lean/mathlib topic filter and an optional downstream Lean module
ported from [datapipelines](https://github.com/IanYHWu/datapipelines). The filter
assesses likely library coverage; the separate module formalizes ProofWriting
problems, runs Pi proof search, and independently verifies proofs in Lean.

## Pipeline

```text
Conference catalog or explicit paper manifest
    ↓
Retrieve PDF and verify title/authors; freeze the source
    ↓
PDF → complete Markdown, with bounded continuation
    ↓
Optional paper-level mathlib topic filter
    ├─ accept → continue
    ├─ uncertain → full-paper, lenient second-pass review → accept or reject
    └─ reject → stop this paper
    ↓
Extract nodes → deduplicate → wire dependencies → repair structure
    → enrich proof evidence → validate → final structural gate
    ↓
Sample distinct theorem targets
    ↓
Check source context → generate → refine → audit
    ↓
If needed: recover missing context from the same source and retry the same target
    ↓
Problems + reference answers + rubrics + provenance
```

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

## Installation

Requires **Python 3.11+ on Linux or macOS**. Runs use OpenAI and/or Google Gemini APIs. The optional
mathlib filter also requires Git, a pinned mathlib source checkout, and
[ripgrep](https://github.com/BurntSushi/ripgrep) (`rg`) on `PATH`. No Lean compiler
is needed for topic filtering.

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
| Optional topic screening and review | OpenAI / question model | `high` by default | Separate bounded budgets |

Model names and reasoning levels are configurable and require access through your
provider account. Use `--extract-model`, `--question-model`, `--extract-effort`,
and `--question-effort` to change them. Both extraction and question generation
support `--*-backend openai` or `gemini`. The optional topic filter currently
requires an OpenAI question model.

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

## Optional Lean topic filter

The filter runs **after complete Markdown transcription and before DAG generation**.
Clear topic mismatches stop the paper. An uncertain initial assessment receives
a separate, lenient review that reads the full paper, initial feedback, and
additional mathlib evidence. Papers reasonably likely to have a substantial
supported mathematical core can proceed.

The filter neither selects question targets nor supplies topic restrictions to
the generator. It does not reject difficulty or novelty, impose a one-definition
limit, or rescue an otherwise unsupported paper using an isolated elementary
lemma. The default NL workflow runs with the filter **off**.

Screening preserves the existing pipeline's pinned environment:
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

## Optional Lean formalization and proof search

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

Sol formalizes and independently reviews each target before Pi attempts a proof.
Targets support up to 32 helper definitions. Pi uses Luna/high for bounded proof
search; an explicit `--references` file enables private Sol/xhigh rescue.
Only fixed-target kernel replay and the required semantic reviews can produce a
verified result. ProofStrategy rows are skipped. Public targets, private solutions,
and audit evidence are exported separately; the upstream NL tasks are preserved.

See [`docs/lean.md`](docs/lean.md) for runtime builds, model budgets, isolation,
formalization-only mode, outputs, controls and restart behavior. No Lean image,
Node installation, or paid proof search is needed for the ordinary NL pipeline.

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
[`docs/architecture.md`](docs/architecture.md). The migration scope and experiments
deliberately left out for review are listed in
[`docs/port-review.md`](docs/port-review.md).

## License and provenance

MIT; see [LICENSE](LICENSE) and [NOTICE](NOTICE). Paper text and third-party material
retain their own rights. The code port includes the uncommitted paper-review and
context-recovery improvements from the source workspace; its source revision and
fingerprints are recorded in [`docs/port-provenance.json`](docs/port-provenance.json).
Generated datasets and private run artifacts are not bundled with this code release.
