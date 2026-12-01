# Architecture

`papers_to_proof_problems` is an installable `src/` package. The CLI is a thin
adapter around typed configuration and library functions. It does not depend on
the old repository's shell scripts, working directory, caches, credentials, or
publication accounts.

| Module | Responsibility |
|---|---|
| `models.py` | Validated manifests, paper metadata, model and run settings |
| `sources/catalog.py` | Conference catalogs → manifests, without model calls |
| `sources/discovery.py` | DBLP, arXiv, and Semantic Scholar retrieval primitives |
| `sources/retrieve.py` | PDF identity checks, matching full-preprint selection, source receipts |
| `parsing.py` | PDF transcription, continuation, empty-response fallback, partial-output isolation |
| `figures.py` | Captions/descriptions from Markdown, with optional embedded-raster extraction fallback |
| `ontology.py` | Mathematical node and edge vocabulary; one domain |
| `graph/` | Extraction, deduplication, wiring, bounded structural repair, enrichment, validation |
| `questions/` | Theorem sampling, context sufficiency, generation, refinement, audits, source recovery |
| `screening/` | Optional broad topic filter, real mathlib retrieval, uncertain-paper review |
| `lean/` | Optional downstream formalization/review, isolated Pi search, independent Lean kernel replay |
| `providers/` | Lazy OpenAI/Gemini transports, structured responses, validation and bounded retries |
| `storage.py` | Atomic writes, exclusive controller lock, bound checkpoints |
| `pipeline.py` | Concurrent paper orchestration, quotas, exports, status |
| `cli.py` | Argument handling and process exit codes |

## Pipeline invariants

The default NL pipeline does not import Lean runtimes or invoke Pi. The explicit
`lean` command consumes its exports through an allowlisted, problem-only bridge.
Within that module, `inputs.py` owns the public/private source split;
`authoring.py` owns stateless strong-model requests and bounded repairs;
`runtime.py` and the three `checker/*.lean` files own independent expression
replay; `sandbox.py`, `sandbox_worker.py` and `resources.py` own tool containment;
`pi.py` owns the pinned SDK's JSONL bridge; and `pipeline.py` owns durable stage
decisions and exports. No scheduler, dataset publisher or source-specific
coordinator is required. See [the Lean module](lean.md) for its separate budgets,
sealed evidence and conservative restart policy.
The NL implementation identity excludes `lean/`, so changing that optional module
does not invalidate NL checkpoints. Lean runs bind their own complete assets and
implementation, including the shared storage helper.

The source PDF's title and all accepted author surnames must match before it is
frozen. Once frozen, the PDF and metadata hashes are checked on reuse. Local
inputs are also included in the run binding. User-provided Markdown is treated as
an explicitly trusted complete transcription and bound by its bytes.

Each DAG must contain unique node IDs and one overview root. Every other node
has exactly one outgoing primary parent, every primary path reaches the root,
all endpoints exist, and the complete edge set is acyclic. LLM repairs can only
propose bounded edge patches. Deterministic code applies and checks each patch;
the final edge set is also content-validated. Failure never produces an admitted
DAG. The automatic all-at-once/per-node wiring choice is retained because the
production DAG builder uses it for different graph sizes.

Proof contexts traverse `depends_on` and `cites` toward prerequisites, and `proves`
in the reverse direction toward proof evidence. Structural narrative edges do
not automatically become logical dependencies. The overview gives orientation.

The same sampled theorem must survive generation and refinement. ProofStrategy
must preserve both its original and selected target IDs. Refinement may change
the wording, not the reference answer, rubric, or theorem. An admitted audit
requires `pass`, affirmative source faithfulness, and consistent check booleans.
The audit receives the actual source target/context. Accepted problems are
deduplicated locally and again during collection export.

Context recovery reads the full paper and the failed context assessment. It can
select existing DAG nodes or retrieve literal passages. Whitespace-normalized
quotes and uniquely anchored passages are resolved back to the original source
span; model prose never substitutes for missing source text. Offsets and reasons
are recorded. The original theorem and DAG remain unchanged. A recovered context
must pass sufficiency, generation, refinement, and audit again.

## Optional topic admission

The paper gate is independent of DAG and question generation. It retrieves
declarations from a pinned mathlib source checkout, asks for further relevant
retrieval, and assesses the paper's main subject areas and infrastructure burden.
It does not recommend individual theorems, a restricted topic list for questions,
or easier proof paths.

The initial screen returns `accept`, `reject`, or `review`. Strict initial
acceptance requires fit ≥ 3, infrastructure burden ≤ 1, a positive coarse problem
estimate, and two distinct grounded declarations. Uncertain screens enter a
separate review with the full paper, initial feedback, and additional evidence.
Review is lenient: likely coverage of a substantial mathematical core is enough;
a positive estimate and at least one grounded declaration are required. It must
return a final `accept` or `reject`. Clear initial rejects are not overridden.

The initial assessment is never overwritten. Decisions and retrieval receipts
bind the paper bytes, model settings, exact evidence, implementation and prompt
hashes. Cached decisions validate cited modules/declarations against actual source
files. Review links to its initial screen by a sibling artifact name, so the
assessment bundle can be moved together without retaining a machine-local path.

## Persistence and failure semantics

Each run has one OS file lock. Within a run, papers execute under an asyncio
semaphore; their artifact directories are independent. Summaries and exports are
written atomically on the controller thread. Blocking retrieval, parsing, and
paper screening use worker threads; provider calls inside asynchronous DAG and
question stages are also dispatched to threads.

Run bindings cover the normalized manifest, local file hashes, typed configuration,
and installed Python/prompt files. Each completed checkpoint additionally covers
its inputs and serialized result. Altered inputs or results are refused rather
than treated as cached success. A failure leaves earlier completed checkpoints
available for an explicit resume.

Source failures, paper rejections, graph failures, and per-target generation
failures remain distinguishable. Valid NL results are retained even when other
targets fail. Counts can fall short of requests. Conference quotas select the
first admitted problems in manifest/task/target order; already-running work can
produce audited overflow, retained separately.

The code does not automatically publish anything. Public problem rows omit
answers/rubrics. Private rows, raw requests/responses, source papers, checkpoint
records and local manifests should be handled as separate artifacts when
preparing a dataset release.
