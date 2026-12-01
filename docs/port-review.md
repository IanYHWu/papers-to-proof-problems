# Port scope and experimental paths for review

This port starts from `CohenQU/AI-Math-TCS`, source HEAD `5614444`, plus the
uncommitted `codex/paper-review` changes used in the recent ISSAC/FPSAC collections.
It introduces a standalone package and controller; it does not copy the old Git
history, generated datasets, run directories, environment files, or account-specific
publishing scripts. Exact source fingerprints are in `port-provenance.json`.

## Retained

- Conference catalogs and explicit manifests, conservative source matching,
  frozen PDF identity and matching longer FPSAC preprints.
- PDF parsing with continuation, empty-native-response text fallback, and
  isolation of incomplete output.
- Figure captions and descriptions supplied to DAG extraction, with the existing
  optional PyMuPDF fallback for embedded raster assets.
- The active DAG stages: extraction, deduplication, automatic wiring strategy,
  deterministic structure checks and edge repair, proof/citation enrichment,
  final content validation and structural gate.
- Only `proof_writing` and `proof_strategy`, with distinct-theorem sampling,
  context sufficiency, refinement, source-aware audits, and deduplication.
- Targeted source-context recovery, which was used in the recent collections.
- Optional broad paper-level mathlib filtering with lenient second-pass review.
- Optional downstream Lean formalization, independent semantic/diagnostic review,
  Pi search, and trusted kernel replay from `IanYHWu/datapipelines` main at
  `22240a0`. This is a separate command; the NL default remains unchanged.
- Per-paper and per-target diagnostics, source provenance, private/public
  exports, bounded concurrency, collection quotas and retained extras.

## Flagged for your review; deliberately not ported

These paths exist in the source repository or its run tooling but are outside
the initial public workflow. Their omission is explicit, not a claim that none
could be useful later.

| Path or experiment | What it does | Why omitted / decision to revisit |
|---|---|---|
| Earlier AI-Math-TCS Lean pilot scripts: `lean_feasibility.py`, `screen_lean_questions.py`, `run_lean_posthoc.py`, `run_lean_paper.py`, `run_lean_until_ready.py` | Experimental per-question screening and proof attempts | Superseded here by the separately ported, optional `datapipelines` author/review/Pi/kernel workflow. The old pilot wrappers and result formats are not retained. |
| Topic-scoped question generation discussed during Lean experiments | Recommends specific paper portions or restricts the generator to selected topics | Superseded by broad admission followed by independent ordinary generation; risks steering toward easier local results. No compatibility mode retained. |
| `synthetic/final_answer*.py` and answer-specific builders/releases | Numerical or algebraic final-answer tasks, independent solving and equivalence grading | Different task contract from the two requested proof tasks. |
| `synthetic/hidden_moves.py`, `aggregate_hidden_moves.py` | Extracts non-obvious paper-level moves through a separate multi-call workflow | Experimental alternate generation route; not used for the current conference collections. |
| `exploration/`, `synthetic/choose_targets.py`, target-selection prompts | Key-idea/strategy exploration and LLM-curated targets | The active proof generator samples distinct theorem targets instead. |
| `synthetic/hints.py` and hint-generation prompts | Additional hints and scaffolded questions | Separate output product; omitted from the proof-task contract. |
| `p6_generate_summaries.py`, `p7_generate_insights.py`, `summaries/` | Paper summaries and insight tasks | Available in the old general repository, but not used by the current proof-problem collections. |
| `eval/`, `graph/viz/`, `viz_hf/` | Solver/judge evaluation, corpus auditing and visualization servers | Useful downstream tools, but independent of problem construction. |
| Figure-reasoning tasks and image-question payloads | Generates separate questions about figures | The release keeps figure metadata in DAG extraction, but does not expose this separate question category or send raster images through the proof generator. |
| Alternative provider/serving adapters | Anthropic, NVIDIA, vLLM, DeepSeek and Together | Current maintained runs use Gemini and OpenAI. Future providers can be added behind the package transport interface. |
| Hugging Face uploads and dataset assembly utilities | Pushes tasks/DAGs, merges datasets, migrates splits, publishes named releases | Dataset-specific and account-specific operations are separate from the public generation API. The port writes portable JSONL with provenance. |
| `datapipelines` scientific and CS suites, family catalogs, corpus loaders, shared add-ons, private evaluation services, PBS coordinators and continuation scripts | Other evaluation products and cluster orchestration | Outside the Lean module. Runtime paths, CPUs and budgets are explicit; operators provide their own compute allocation. |
| `datapipelines` global target-packet cache, historical run-policy migrations, local-rootfs caches and active-runtime pointer | Experimental optimization and old-run compatibility | Not included. Current authoring policy, immutable explicit SIFs and fresh final proof verification are used. Attempt-local successful obligations keep their provenance-backed reuse. |

## Removed as requested or superseded

Physics discovery, category/tag induction, corpus selection, physics schemas,
domain routing, hidden-move Slurm jobs and physics prompts are absent.
`find_lemma`, distractor-lemma tasks and their prompts/schemas are absent.

The old Phase 3 refinement-tree/exploration path and duplicate file-based synthetic
CLI are absent. There is one supported orchestration entry point. The
`standalone_easy` / `standalone_hard` names and backwards-compatible aliases are
not accepted. Old cache schemas, cycle-only legacy graph migration, dataset
repair/append/release scripts, old release manifests and HPC wrappers are absent.

## Packaging and behavior changes

- Installable `src/` package with typed manifests and one `proof-problems` CLI.
- No `sys.path` mutations, interactive API-key capture, repository-specific paths,
  automatic data uploads, or implicit model-provider selection.
- Explicit source and configuration fingerprints replace the old wrappers' cache
  and directory conventions. Old caches are not migrated or accepted.
- Intermediate DAG stages and each question stage have independently bound
  checkpoints. Resume refuses altered artifacts and avoids repeating completed
  calls after an interruption.
- Contradictory audit booleans cannot be hidden by an overall `pass` verdict.
  Refinement must return the same target and exact original question.
- Oversized papers fail the full-read check instead of being silently truncated.
- Reference answers, structured rubrics, source hashes and model settings remain
  attached to private exports; public exports omit answers and rubrics.

The source workspace remains untouched by the port. Existing datasets and all
older collection outputs remain where they were.
