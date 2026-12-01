# Optional Lean module

The default pipeline still produces natural-language ProofWriting and
ProofStrategy tasks. `proof-problems lean` is an independent, opt-in consumer of
its JSONL exports. It formalizes **ProofWriting only** and searches for proofs of
the exact admitted target. It does not regenerate, simplify, or discard the
upstream NL collection. The paper-level `--lean-topic-filter` is independent:
you can use either feature, both, or neither.

## Flow and model policy

1. Project each `proof_writing` row into its problem text and stable identity.
   Exclude reference answers, rubrics, difficulty, topic suggestions, annotations
   and previous author/reviewer notes from formalization context.
2. Ask **gpt-6.1-sol / xhigh** for a faithful Lean formulation, assumption
   mappings, optional hypothesis witnesses, bounded tests and a private optional
   reference proof. The model may discard an unsuitable or ambiguous problem.
3. Compile the target first. Use actual compiler diagnostics and bounded pinned
   Mathlib symbol lookups for at most **two repairs total**. Repairs use Sol/high.
   The target must not be weakened to compile.
4. Obtain a fresh **Sol/high blind semantic review** of the NL problem and exact
   definitions/target. The reviewer does not see author rationale, author proofs,
   reference answers, compiler feedback or diagnostics. Run actual Lean
   diagnostic obligations, then a separate Sol/high diagnostic review. Unknown
   or unsupported checks remain explicit; they cannot be relabeled as passes.
5. Freeze an admitted public packet. Pi searches with **gpt-6-luna / high**:
   at most **three attempts**, stopping at the first independently verified
   proof. Each gets **900 seconds**, **256,000 cumulative output tokens**
   (including reasoning and compaction), and at most **32,768 per request**.
   Each attempt starts a fresh public workspace and session.
   Retryable provider errors use up to eight retries with exponential backoff
   of 5, 10, 20, 40, then 60 seconds (capped). Waiting consumes the same attempt
   deadline, and requests remain charged through the existing token meter.
   A submitted-proof timeout consumes that attempt; it does not cancel the
   remaining attempts when the fixed target and checker are healthy.
6. Independently reconstruct the frozen target and replay the submitted
   expression in a fresh Lean kernel process, auditing transitive axioms. A
   helper's success message, exporter JSON, modified local target or successful
   compilation cannot certify acceptance.
7. Optionally, after ordinary attempts fail, use a matching NL reference answer
   for one private **Sol/xhigh** rescue attempt, with 1,800 seconds and the same
   token bounds. Require explicit formulation-issue classification. A semantic
   mismatch or uncertainty becomes `needs_review` regardless of whether a proof
   was submitted or verified. Notes survive failed rescue attempts.
   Other successful rescues require a fresh blind semantic review with concrete,
   nonblank reasons before export; approval flags alone cannot clear the gate.
   A failed review request is retained as an `unknown` outcome so other problems
   can continue; the failed paid stage is not automatically retried.

Formalization supports up to **32 ordinary `def`/`abbrev` declarations** using
the versioned `-- datapipelines-definitions-v2` header. This transport marker is
retained for compatibility with the existing checker SIF. Custom notation,
structures, inductives, namespaces, axioms and top-level helper lemmas remain
unsupported in target declarations; local lemmas inside a proof are allowed.
There is no one-definition limit in the new authoring workflow.

The environment is **Lean 4.19.0**, Mathlib commit
`c44e0c8ee63ca166450922a373c7409c5d26b00b`, with `import Mathlib`.
The allowed proof axioms are `propext`, `Classical.choice` and `Quot.sound`.
Pin changes require rebuilding the checker and reviewing the environment policy.

## Runtime requirements

The NL pipeline and paper filter do not need these dependencies. Running the
Lean module requires:

- Linux with CPU affinity, pidfds, user/PID/network namespaces, and a supported
  x86-64 or AArch64 sandbox worker. The bundled bootstrap downloads x86-64 Lean.
- Apptainer or Singularity on `PATH`, plus `taskset`. No model code runs directly
  on the host. The default `cgroup` mode needs functioning rootless memory/PID
  controllers; failure stops the run. Explicit `watchdog` mode instead uses
  per-process rlimits and a sampled aggregate RSS watchdog. It can overshoot
  between samples and does not provide a hard aggregate memory/PID ceiling.
- A pinned checker SIF, its environment manifest, and a separate solver SIF with
  the public Lean executable wrapper. No runtime images are bundled.
- Node **24+** and the pinned Pi SDK installation. No global Pi CLI is required.
- `OPENAI_API_KEY` for actual author/review/solver requests. Credentials are read
  from the environment; source-specific key files are not used.

Run within an allocation appropriate for these workloads. This package does not
submit jobs, choose an HPC account or move work between machines. Problems run
sequentially; `cpus` selects CPUs inside the controller's existing affinity.
Tool commands have a 120-second ceiling, an 8-GiB resource budget and bounded
output. The public Lean feedback helper has a 90-second timeout. Trusted checks
have 180 seconds per process and a 600-second end-to-end proof deadline.
Checker exporters/verifiers and Pi tools both install the affinity/namespace
seccomp filter and process/file-descriptor rlimits before executing Lean.
The checker uses per-process rlimits and the aggregate RSS watchdog; tool cgroups
are separate. `RLIMIT_NPROC` counts the real user's processes, rather than only
this run's processes. The checker guard is copied into its readonly input mount
and its hash is part of the runtime/check-reuse identity.

## Setup

Existing checker/solver images from the current `datapipelines/math_with_lean`
workflow can be reused when their manifest pins and the **exact three trusted
Lean checker sources** match this package. The sources are preserved byte for
byte. Solver images must contain `/opt/lean/bin/lean`, the offline Mathlib tree,
Python 3, and the wrapper that restores `LEAN_PATH` in the sanitized environment.
No task-specific private data should be baked into either image.

To build new images, supply a trusted base SIF and its independently obtained
SHA-256. The base must have `/usr/local/bin/python` (Python 3.11+), `python3`, Git,
curl, CA certificates, and the libraries required by the Lean binary. Host setup
requires Git, curl, tar, zstd, and permission to build with `--fakeroot`.

```bash
proof-problems lean build-runtime \
  --base-image /absolute/path/python-base.sif \
  --base-sha256 YOUR_VERIFIED_BASE_IMAGE_SHA256 \
  --output /absolute/path/runtime
```

This explicit trusted setup downloads and checks the Lean archive, verifies the
Mathlib Git revision, retrieves its pinned binary cache, compiles the trusted
drivers and builds the images. It does not execute model-authored Lean code.
`runtime/assets.json` contains their paths and digests. Builds are not automatic
during a model run. Incomplete setup outputs are retained; choose a new output
directory after resolving a setup failure.

Install Pi into a separate directory:

```bash
proof-problems lean setup-pi --output /absolute/path/pi-sdk
npm --prefix /absolute/path/pi-sdk test
```

Setup runs `npm ci --ignore-scripts` from the bundled lockfile. Direct pins are
`@earendil-works/pi-ai` **1.4.0**, `@earendil-works/pi-coding-agent` **1.4.0**,
and `typebox` **1.3.27**. The trusted driver, SDK tests and lockfile are copied
unchanged from the source revision recorded in `lean-port-provenance.json`.
No `node_modules` tree enters this repository or its wheel.
The driver includes the upstream minute-scale retry policy from revision
`168a435`. Existing Pi installations must be refreshed into a new directory
after this update because their driver digest changes; point `pi_directory`
at the new installation. The SDK pins and Lean checker/solver images are
unchanged, so the Lean images do not need rebuilding.
The installed tree must have no directory symlinks. npm's `.bin` file links are
allowed only when their target bytes are inside the fully hashed dependency tree.

Copy [`examples/lean-config.json`](../examples/lean-config.json), replace all
placeholder paths and the solver SHA-256, and select `apptainer` or `singularity`.
Paths must be absolute with no symlink components or bind delimiters. The optional
`node` value can be an executable on `PATH` or an absolute executable path.
Budget fields are validated; the supplied model policy is fixed by stage.

```bash
proof-problems lean check --config /absolute/path/lean-config.json
```

This makes **no model calls**. It verifies image/manifest/source hashes, actual
installed Pi code, Node version, and CPU availability. It then checks that a
known valid proof kernel-replays, a `sorry` proof is rejected, and the public
solver helper works inside the sandbox. `lean run` repeats these controls before
any paid stage. Use `--formalize-only` to check only the checker runtime.

## Run

After an ordinary NL run, use its public export:

```bash
proof-problems lean run \
  --problems runs/nl/problems.public.jsonl \
  --config /absolute/path/lean-config.json \
  --output runs/lean \
  --limit 5
```

ProofStrategy rows are skipped and counted. Missing or duplicate problem IDs and
invalid NL payloads fail visibly. `--limit` selects the first N ProofWriting rows;
it does not promise N verified proofs. Use `--formalize-only` to stop after target
admission without Pi attempts. The current configuration schema still requires
all asset fields, but unused solver/Pi paths are not opened in that mode.

Private rescue is disabled unless you supply an explicit matching reference file:

```bash
proof-problems lean run \
  --problems runs/nl/problems.public.jsonl \
  --references runs/nl/problems.private.jsonl \
  --config /absolute/path/lean-config.json \
  --output runs/lean-with-rescue
```

Answers are matched by both problem ID and **exact NL problem text**. A private
input export alone does not enable rescue. Rubrics are never model context.
Ordinary Pi attempts see only the admitted public packet, public helper and
solver instructions. Only the explicit rescue attempt sees its matched answer.
Neither tool environment receives provider credentials or host repositories.
Node is the trusted API controller; all four model tools cross the JSONL bridge
to fresh disposable containers. Hosted search, private evaluation and shared
add-on tools from the upstream generic Pi driver are disabled.

## Outputs and restart behavior

All run directories and files are private by default, including the files named
`public`. Copy out public exports deliberately when publishing.

| Output | Contents |
|---|---|
| `lean.admitted.public.jsonl` | All initially admitted Lean targets, with current `disposition` including `needs_review` when rescue flags a concern |
| `lean.problems.public.jsonl` | Only targets with independently verified proofs |
| `lean.solutions.private.jsonl` | NL/Lean submissions for verified problems, proof/certificate hashes, rescue attribution |
| `problems/<source-hash>/` | Private model requests, responses, accounting, reviews, diagnostics, solver transcripts, verification reports and sealed outcome |
| `status.json` | Counts for formalized, discarded, unsolved, needs-review, verified and infrastructure/error outcomes |

Proof verification establishes the formal target, not the correctness of the NL
explanation or semantic equivalence to the paper. Those rely on separate model
reviews and can benefit from human inspection. `verified` means kernel verification
**and** the required semantic admission/review gates passed.

```bash
proof-problems lean status runs/lean
# Reuse intact sealed outcomes with identical inputs, config, implementation and assets:
proof-problems lean run --problems runs/nl/problems.public.jsonl \
  --config /absolute/path/lean-config.json --output runs/lean --limit 5 --resume
```

An exclusive writer lock prevents concurrent controllers. Resume authenticates
all sealed outcomes, their exact source identity, and the complete run binding
(including provenance, configuration, implementation and assets) before rewriting
exports. Copying an outcome directory from another source or run does not make it reusable.
It does not rerun completed
discarded or unsolved problems. Interrupted, unsealed work is **not retried
automatically**, because its paid API outcome may be ambiguous. Completed
infrastructure failures remain explicit; choose a new run to retry intentionally.
API calls with a demonstrably unsent connection/DNS failure have a small bounded
retry policy; ambiguous authoring requests are retained without resubmission.
Pi's bounded SDK retry/continuation policy is metered inside its attempt.

Attempt-local successful authoring checks and identical blind requests can be
reused with original receipts. Final submitted proofs always receive fresh kernel
verification. The experimental cross-problem target cache is not included.
Digests of unchanged trusted runtime files can be reused in process memory,
guarded by their full device/inode/mode/size/mtime/ctime identity. This avoids
re-reading multi-gigabyte images during each repair. Evidence files are freshly
hashed, and replacing a selected checker asset stops the run.

## Validation

The ordinary offline suite tests both NL tasks and the optional Lean controller,
including fresh/reused reviews, compile repairs, exact targets, private-reference
isolation, malformed submissions, sandbox arguments, CPU bounds, unknown outcomes
and seal tampering. Linux execution mocks are skipped when CPU-affinity support
is absent, so the ordinary macOS development suite remains usable. Portable
authoring, declaration and codec checks still run. Pi's separate SDK suite uses local fake providers; it requires
Node and the installed pinned dependencies, but no provider credentials.

The repository also tests the retry count, delay cap, conservative token
accounting and deadline interruption against that installed SDK:

```bash
PAPERS_PI_DIRECTORY=/absolute/path/pi-sdk node --test tests/pi_retry_policy.mjs
```

To run actual kernel controls on a machine with the configured SIFs:

```bash
PAPERS_LEAN_CONFIG=/absolute/path/lean-config.json \
  python -m pytest tests/test_lean_integration.py
```

The real-container test is skipped without this variable. Offline tests do not
establish live model yield, and this port has not run a new paid collection.
