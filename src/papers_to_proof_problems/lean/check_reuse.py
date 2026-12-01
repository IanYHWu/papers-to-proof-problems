"""Attempt-local successful authoring obligations with durable original receipts.

This cache never discovers entries on disk. Its in-memory index belongs to one
process_source attempt; durable receipts are evidence, not a cross-run cache.
"""

import hashlib
import os
import stat
import threading
from dataclasses import asdict, fields, is_dataclass
from pathlib import Path

_PRIVATE_FIELDS = {
    "reference_proof",
    "hypothesis_witness",
    "witness_obligation",
    "witness_proof",
    "bounded_tests",
    "reason",
    "rationale",
    "assumption_mapping",
    "conclusion_mapping",
    "assumptions",
    "decision",
}
_REUSED_REASON = (
    "Reused the original successful authoring obligation; "
    "no fresh kernel replay or lint inspection in this check."
)
_MAX_LAUNCHER_BYTES = 128 * 1024**2


def _signature(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _private_directory(path):
    info = path.lstat()
    if (
        path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("authoring evidence directory is not private and controller-owned")


def _launcher_digest(path, *, private=False, destination=None):
    """Read launcher evidence as data, with no following aliases or execution."""
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("authoring launcher evidence path is not plain absolute")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_size > _MAX_LAUNCHER_BYTES
            or (
                private
                and (before.st_nlink != 1 or before.st_uid != os.getuid() or before.st_mode & 0o077)
            )
        ):
            raise ValueError("authoring launcher evidence is not a bounded plain private file")
        if private and destination is None:
            # The optional trusted job cache checks every file's full stat
            # fingerprint. Retain our descriptor, ownership and path checks.
            digest = _lean()._runtime_file_digest(path)
        else:
            hasher = hashlib.sha256()
            size = 0
            while chunk := stream.read(1024**2):
                size += len(chunk)
                if size > _MAX_LAUNCHER_BYTES:
                    raise ValueError("authoring launcher evidence is oversized")
                hasher.update(chunk)
                if destination is not None:
                    destination.write(chunk)
            digest = hasher.hexdigest()
        signature = _signature(before)
        if (
            _signature(os.fstat(stream.fileno())) != signature
            or _signature(path.lstat()) != signature
            or path.resolve(strict=True) != path
        ):
            raise ValueError("authoring launcher evidence changed while reading")
    return digest, signature


def _lean():
    from . import runtime

    return runtime


def _public(candidate):
    # Keep unknown envelope fields conservatively: omitted public information
    # must never let an unrelated target/source borrow a success.
    return {k: v for k, v in candidate.items() if k not in _PRIVATE_FIELDS}


def _input(candidate, name):
    definitions = candidate.get("definitions", "")
    if name == "target":
        return {"public": _public(candidate), "proof": None}
    if name == "reference_proof":
        return {"public": _public(candidate), "proof": candidate.get("reference_proof")}
    if name == "hypothesis_witness":
        witness = candidate.get("hypothesis_witness", {})
        statement = candidate.get("witness_obligation") or (
            witness.get("statement") if isinstance(witness, dict) else None
        )
        proof = candidate.get("witness_proof") or (
            witness.get("proof") if isinstance(witness, dict) else None
        )
        return {"public": {"statement": statement, "definitions": definitions}, "proof": proof}
    if name.startswith("bounded_tests[") and name.endswith("]"):
        test = candidate["bounded_tests"][int(name[14:-1])]
        proposition = test["proposition"] if test["expected"] else f"¬ ({test['proposition']})"
        return {
            "public": {"statement": proposition, "definitions": definitions},
            "proof": "by decide",
            "declared_test": test,
        }
    raise ValueError("unknown authoring obligation")


def _read(path, expected_hash=None):
    lean = _lean()
    path = Path(path)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("authoring receipt path is not plain absolute")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > lean.MAX_PACKET_BYTES
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("authoring receipt is not a bounded plain file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(lean.MAX_PACKET_BYTES + 1)
        if (
            _signature(os.fstat(descriptor)) != _signature(info)
            or _signature(path.lstat()) != _signature(info)
            or path.resolve(strict=True) != path
        ):
            raise ValueError("authoring receipt changed while reading")
    finally:
        os.close(descriptor)
    digest = hashlib.sha256(data).hexdigest()
    if expected_hash is not None and digest != expected_hash:
        raise ValueError("authoring receipt digest mismatch")
    return lean.lean_json_loads(data), digest, (info.st_dev, info.st_ino)


def _source_identity():
    root = Path(__file__).resolve().parent
    sources = [
        root / name
        for name in (
            "runtime.py",
            "check_reuse.py",
            "resources.py",
            "process_resources.py",
            "sandbox_worker.py",
            "sources.py",
        )
    ]
    sources += sorted((root / "checker").glob("*.lean"))
    return [
        {
            "path": str(path),
            "logical_path": path.relative_to(root).as_posix(),
            "sha256": _lean()._runtime_file_digest(path),
        }
        for path in sources
    ]


def _logical_sources(sources):
    if not isinstance(sources, list):
        raise ValueError("authoring checker identities must be a list")
    result = {}
    roots = set()
    for source in sources:
        path = Path(source["path"])
        logical = source.get("logical_path")
        if logical is None:
            # A custom trusted test runtime may supply an absolute source only.
            identity = str(path)
        else:
            relative = Path(logical)
            if relative.is_absolute() or ".." in relative.parts or relative.as_posix() != logical:
                raise ValueError("invalid logical checker source identity")
            if (
                len(path.parts) <= len(relative.parts)
                or tuple(path.parts[-len(relative.parts) :]) != relative.parts
            ):
                raise ValueError("logical checker source does not match original absolute path")
            roots.add(path.parents[len(relative.parts) - 1])
            identity = logical
        if identity in result:
            raise ValueError("duplicate logical checker source identity")
        result[identity] = source["sha256"]
    if len(roots) > 1:
        raise ValueError("checker sources come from inconsistent frozen source roots")
    return result


def _policy(engine):
    lean = _lean()
    config = getattr(engine, "config", None)
    if config is not None and not is_dataclass(config):
        raise ValueError("authoring reuse requires an explicit dataclass runtime configuration")
    values = asdict(config) if config is not None else {}
    values = {
        key: str(value) if isinstance(value, Path) else value for key, value in values.items()
    }
    runtime_files = []
    for name in ("image", "manifest"):
        value = getattr(config, name, None)
        if value is not None:
            path = lean._runtime_file(value, "authoring reuse runtime " + name)
            runtime_files.append(
                {"kind": name, "path": str(path), "sha256": lean._runtime_file_digest(path)}
            )
    identity = engine.identity
    effective_runtime = str(getattr(config, "image", ""))
    if "image_sha256" in identity:
        actual = next(item["sha256"] for item in runtime_files if item["kind"] == "image")
        manifest = lean._runtime_json(Path(config.manifest), "authoring reuse runtime manifest")
        if (
            actual != identity["image_sha256"]
            or manifest.get("image_sha256") != actual
            or manifest.get("checker_sha256") != identity.get("checker_sha256")
            or any(manifest.get(key) != value for key, value in lean.ENVIRONMENT.items())
        ):
            raise RuntimeError(
                "authoring reuse actual runtime differs from verified engine identity"
            )
        # Revalidate the selected immutable SIF on
        # every round, including hits. Its job-local path may disappear after
        # the job; durable identity remains the source SIF's verified bytes.
        effective_runtime = str(engine._runtime_image())
    executable = lean.shutil.which(getattr(config, "runtime", "singularity"))
    if executable is not None:
        executable = Path(executable).resolve(strict=True)
        before = _signature(executable.stat())
        digest = lean._runtime_file_digest(executable)
        if _signature(executable.stat()) != before:
            raise ValueError("authoring launcher changed while identifying runtime")
        runtime_files.append(
            {
                "kind": "launcher",
                "path": str(executable),
                "sha256": digest,
                "producer_stat": list(before),
            }
        )
    return {
        "config": values,
        "runtime_files": runtime_files,
        "effective_runtime_path": effective_runtime,
        "logical_cpus": len(os.sched_getaffinity(0)),
        "obligation_workers": lean._obligation_workers(lean.MAX_OBLIGATION_WORKERS),
        "max_packet_bytes": lean.MAX_PACKET_BYTES,
        "max_source_bytes": lean.MAX_SOURCE_BYTES,
        "max_packet_integer_digits": lean.MAX_PACKET_INTEGER_DIGITS,
    }


def _successful(name, result):
    if name == "target":
        checks = result.get("checks", {})
        return (
            result.get("status") == "pass"
            and checks.get("wellformed", {}).get("status") == "pass"
            and checks.get("wellformed", {}).get("kernel_replayed") is True
            and result.get("kernel_certificate", {}).get("verified") is True
            and result.get("kernel_certificate", {}).get("kernel_replayed") is True
            and checks.get("semantic_lints", {}).get("status") == "pass"
        )
    checks = result.get("checks", {})
    return (
        result.get("status") == "pass"
        and result.get("valid") is True
        and not result.get("infrastructure_error")
        and checks.get("wellformed", {}).get("status") == "pass"
        and checks.get("proof", {}).get("status") == "pass"
        and checks.get("proof", {}).get("kernel_replayed") is True
    )


def _reused(result):
    lean = _lean()
    result = lean.lean_json_loads(lean._canonical(result))

    def visit(value):
        if isinstance(value, dict):
            for key in ("kernel_replayed", "fresh_kernel_replayed"):
                if key in value:
                    value[key] = False
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(result)
    for name, row in result.get("checks", {}).items():
        if name in {"wellformed", "proof", "semantic_lints"} and row.get("status") == "pass":
            row["reason"] = _REUSED_REASON
    return result


class CandidateCheckCache:
    """One explicitly owned attempt cache. Never load previous process state."""

    def __init__(self, attempt_root: Path, *, public_context=None):
        lean = _lean()
        root = Path(attempt_root)
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError("authoring reuse requires a plain permitted absolute attempt root")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = root
        self._root_identity = (root.stat().st_dev, root.stat().st_ino)
        self._context = lean._canonical(public_context or {})
        self._entries = {}
        self._launchers = {}
        self._lock = threading.RLock()

    def _directory(self):
        _private_directory(self.root)
        directory = self.root / "check-reuse"
        directory.mkdir(mode=0o700, exist_ok=True)
        _private_directory(directory)
        return directory

    def _archive_launcher(self, artifact):
        # Only one callback writes any given archival file. The launcher is
        # copied once per actual producer identity, not once per obligation.
        key = (artifact["path"], artifact["sha256"], tuple(artifact["producer_stat"]))
        with self._lock:
            directory = self._directory()
            existing = self._launchers.get(key)
            if existing is not None:
                path, signature = existing
                digest, actual = _launcher_digest(path, private=True)
                if digest != artifact["sha256"] or actual != signature:
                    raise ValueError("archived authoring launcher was changed or replaced")
                return {**artifact, "archive_path": str(path)}
            descriptor, filename = _lean().tempfile.mkstemp(
                prefix="runtime-launcher-", suffix=".bin", dir=directory
            )
            path = Path(filename)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    digest, signature = _launcher_digest(artifact["path"], destination=stream)
                if digest != artifact["sha256"] or signature != key[2]:
                    raise ValueError("authoring launcher changed before archival")
                archived_digest, archived_signature = _launcher_digest(path, private=True)
                if archived_digest != digest:
                    raise ValueError("authoring launcher archive differs from producer")
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            self._launchers[key] = path, archived_signature
            return {**artifact, "archive_path": str(path)}

    def _validate_launcher(self, binding):
        for artifact in binding["execution_policy"]["runtime_files"]:
            if artifact["kind"] == "launcher" and self._archive_launcher(artifact) != artifact:
                raise ValueError("authoring launcher archive binding changed")

    def binding(self, engine, candidate):
        lean = _lean()
        info = self.root.stat()
        if (
            self.root.resolve(strict=True) != self.root
            or (info.st_dev, info.st_ino) != self._root_identity
        ):
            raise ValueError("authoring attempt root was moved or replaced")
        policy = _policy(engine)
        policy["runtime_files"] = [
            self._archive_launcher(artifact) if artifact["kind"] == "launcher" else artifact
            for artifact in policy["runtime_files"]
        ]
        return {
            "schema": "lean-authoring-reuse-binding-v1",
            "attempt_root": str(self.root),
            "public_packet_sha256": lean._digest(_public(candidate)),
            "public_context_sha256": hashlib.sha256(self._context).hexdigest(),
            "runtime_identity": engine.identity,
            "execution_policy": policy,
            "checker_sources": _source_identity(),
        }

    def run(self, candidate, name, binding, function):
        lean = _lean()
        self._validate_launcher(binding)
        obligation = _input(candidate, name)
        identity = {**binding, "obligation_sha256": lean._digest(obligation)}
        key = lean._digest(identity)
        with self._lock:
            entry = self._entries.get(key)
        if entry is not None:
            path, digest, inode = entry
            try:
                original, _, actual_inode = _read(path, digest)
                if (
                    actual_inode != inode
                    or original.get("binding") != identity
                    or original.get("cache_key") != key
                    or original.get("schema") != "lean-authoring-obligation-v1"
                    or not _successful(name, original.get("result", {}))
                ):
                    raise ValueError("invalid original authoring obligation")
                event = self._event(name, key, path, digest, True)
                return _reused(original["result"]), event
            except (OSError, ValueError, TypeError, KeyError):
                with self._lock:
                    self._entries.pop(key, None)
        result = function()
        if not _successful(name, result):
            return result, {
                "name": name,
                "cache_key": key,
                "cache_hit": False,
                "fresh_kernel_replayed": False,
                "retained": False,
            }
        receipt = {
            "schema": "lean-authoring-obligation-v1",
            "cache_key": key,
            "binding": identity,
            "input": obligation,
            "result": result,
            "fresh_kernel_replayed": True,
        }
        directory = self._directory()
        descriptor, filename = lean.tempfile.mkstemp(
            prefix="original-", suffix=".json", dir=directory
        )
        os.close(descriptor)
        path = Path(filename)
        lean.write_lean_json(path, receipt)
        _, digest, inode = _read(path)
        with self._lock:
            self._entries[key] = path, digest, inode
        return result, self._event(name, key, path, digest, False)

    @staticmethod
    def _event(name, key, path, digest, hit):
        return {
            "name": name,
            "cache_key": key,
            "cache_hit": hit,
            "fresh_kernel_replayed": not hit,
            "retained": True,
            "original_receipt_path": str(path),
            "original_receipt_sha256": digest,
        }


def enumerate_bound_receipts(report):
    """List all private originals, including the launcher's archived bytes."""
    reuse = report.get("authoring_reuse", {})
    originals = [
        {"path": row["original_receipt_path"], "sha256": row["original_receipt_sha256"]}
        for row in reuse.get("obligations", [])
        if row.get("retained")
    ]
    artifacts = reuse.get("binding", {}).get("execution_policy", {}).get("runtime_files", [])
    originals += [
        {"path": artifact["archive_path"], "sha256": artifact["sha256"]}
        for artifact in artifacts
        if artifact.get("kind") == "launcher"
    ]
    return originals


def _reported_row(report, name):
    checks = report.get("checks", {})
    if name == "target":
        return checks.get("wellformed", {})
    if name.startswith("bounded_tests["):
        index = int(name[14:-1])
        rows = checks.get("bounded_tests", {}).get("tests", [])
        if index >= len(rows):
            raise ValueError("missing current bounded obligation result")
        return rows[index]
    return checks.get(name, {})


def _has_unbound_reuse(value):
    """An explicit reused success cannot become fresh by deleting its binding."""
    if isinstance(value, dict):
        if value.get("status") == "pass" and (
            value.get("kernel_replayed") is False
            or value.get("fresh_kernel_replayed") is False
            or value.get("cache_hit") is True
            or value.get("reason") == _REUSED_REASON
        ):
            return True
        return any(
            _has_unbound_reuse(item) for item in value.values() if isinstance(item, (dict, list))
        )
    if isinstance(value, list):
        return any(_has_unbound_reuse(item) for item in value)
    return False


def validate_candidate_reuse(report, candidate, *, attempt_root=None, public_context=None):
    """Validate retained successes against this exact current candidate.

    Callers still hash/seal the report and original receipts in their publication
    evidence. This validates provenance, never creates a new Lean certificate.
    """
    lean = _lean()
    reuse = report.get("authoring_reuse")
    if "authoring_reuse" not in report:
        if _has_unbound_reuse(report):
            raise ValueError("reused authoring success is missing original receipt provenance")
        return []
    lean.validate_public(candidate)
    if not isinstance(reuse, dict) or reuse.get("schema") != "lean-authoring-reuse-v1":
        raise ValueError("invalid authoring reuse evidence")
    binding = reuse.get("binding", {})
    root = Path(binding.get("attempt_root", ""))
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("authoring reuse root is not plain absolute")
    if attempt_root is not None and root != Path(attempt_root):
        raise ValueError("authoring reuse attempt scope mismatch")
    if (
        binding.get("schema") != "lean-authoring-reuse-binding-v1"
        or binding.get("public_packet_sha256") != lean._digest(_public(candidate))
        or report.get("source_sha256") != lean._digest(candidate)
        or report.get("environment") != binding.get("runtime_identity")
    ):
        raise ValueError("authoring reuse current candidate binding mismatch")
    if public_context is not None and binding.get("public_context_sha256") != lean._digest(
        public_context
    ):
        raise ValueError("authoring reuse source context mismatch")
    # Receipts bind the current installed implementation, not historical snapshots.
    expected_sources = _source_identity()
    if _logical_sources(binding.get("checker_sources")) != _logical_sources(expected_sources):
        raise ValueError("authoring reuse checker source identity is incomplete or changed")
    policy = binding.get("execution_policy", {})
    config = policy.get("config", {})
    runtime_files = policy.get("runtime_files", [])
    if (
        not isinstance(config, dict)
        or set(config) != {field.name for field in fields(lean.LeanConfig)}
        or type(policy.get("logical_cpus")) is not int
        or policy["logical_cpus"] < 1
        or policy.get("obligation_workers")
        != min(policy["logical_cpus"], lean.MAX_OBLIGATION_WORKERS)
        or policy.get("max_packet_bytes") != lean.MAX_PACKET_BYTES
        or policy.get("max_source_bytes") != lean.MAX_SOURCE_BYTES
        or policy.get("max_packet_integer_digits") != lean.MAX_PACKET_INTEGER_DIGITS
        or not isinstance(policy.get("effective_runtime_path"), str)
        or not Path(policy["effective_runtime_path"]).is_absolute()
        or ".." in Path(policy["effective_runtime_path"]).parts
        or not isinstance(runtime_files, list)
    ):
        raise ValueError("authoring reuse execution policy is incomplete or invalid")
    expected_runtime = {"image": config["image"], "manifest": config["manifest"]}
    # Runtime launchers belong to the producing host, not the reader's PATH.
    # Their archived bytes are evidence only and are never executed.
    launchers = [artifact for artifact in runtime_files if artifact.get("kind") == "launcher"]
    other_runtime = [artifact for artifact in runtime_files if artifact.get("kind") != "launcher"]
    if (
        {artifact.get("kind"): artifact.get("path") for artifact in other_runtime}
        != expected_runtime
        or len(other_runtime) != len(expected_runtime)
        or len(launchers) > 1
    ):
        raise ValueError("authoring reuse runtime identity is incomplete or changed")
    for artifact in launchers:
        producer = Path(artifact["path"])
        path = Path(artifact.get("archive_path", ""))
        producer_stat = artifact.get("producer_stat")
        if (
            not producer.is_absolute()
            or ".." in producer.parts
            or not path.is_relative_to(root / "check-reuse")
            or not isinstance(producer_stat, list)
            or len(producer_stat) != 6
            or any(type(value) is not int for value in producer_stat)
        ):
            raise ValueError("authoring launcher archive binding is incomplete or unsafe")
        _private_directory(root)
        _private_directory(root / "check-reuse")
        digest, _ = _launcher_digest(path, private=True)
        if digest != artifact["sha256"]:
            raise ValueError("authoring launcher archive digest mismatch")
    for artifact in binding["checker_sources"] + other_runtime:
        path = Path(artifact["path"])
        if (
            not path.is_absolute()
            or path.resolve(strict=True) != path
            or not stat.S_ISREG(path.lstat().st_mode)
        ):
            raise ValueError("authoring reuse identity path is not plain absolute")
        if lean._runtime_file_digest(path) != artifact["sha256"]:
            raise ValueError("authoring reuse source/runtime identity changed")
    names = set()
    obligations = reuse.get("obligations")
    if not isinstance(obligations, list):
        raise ValueError("authoring reuse requires explicit obligation events")
    expected_names = {"target"}
    if report.get("checks", {}).get("wellformed", {}).get("status") == "pass":
        if candidate.get("reference_proof"):
            expected_names.add("reference_proof")
        witness = _input(candidate, "hypothesis_witness")
        if witness["public"]["statement"] and witness["proof"]:
            expected_names.add("hypothesis_witness")
        tests = candidate.get("bounded_tests", [])
        if isinstance(tests, list) and len(tests) <= 32:
            expected_names.update(
                f"bounded_tests[{index}]"
                for index, test in enumerate(tests)
                if isinstance(test, dict)
                and isinstance(test.get("expected"), bool)
                and isinstance(test.get("proposition"), str)
            )
    for event in obligations:
        if (
            not isinstance(event, dict)
            or type(event.get("cache_hit")) is not bool
            or type(event.get("retained")) is not bool
            or type(event.get("fresh_kernel_replayed")) is not bool
        ):
            raise ValueError("invalid authoring reuse event flags")
        name = event["name"]
        if name in names:
            raise ValueError("duplicate authoring obligation evidence")
        names.add(name)
        expected_binding = {**binding, "obligation_sha256": lean._digest(_input(candidate, name))}
        if event.get("cache_key") != lean._digest(expected_binding):
            raise ValueError("authoring obligation input mismatch")
        if not event.get("retained"):
            if event.get("cache_hit"):
                raise ValueError("unretained authoring reuse")
            if event.get("fresh_kernel_replayed"):
                raise ValueError("unretained obligation claims fresh successful replay")
            if _reported_row(report, name).get("status") == "pass":
                raise ValueError("successful authoring obligation has no retained original receipt")
            continue
        path = Path(event["original_receipt_path"])
        if not path.is_relative_to(root / "check-reuse"):
            raise ValueError("authoring original receipt escapes attempt")
        receipt, _, _ = _read(path, event["original_receipt_sha256"])
        if (
            receipt.get("schema") != "lean-authoring-obligation-v1"
            or receipt.get("binding") != expected_binding
            or receipt.get("cache_key") != event["cache_key"]
            or receipt.get("input") != _input(candidate, name)
            or receipt.get("fresh_kernel_replayed") is not True
            or not _successful(name, receipt.get("result", {}))
            or event.get("fresh_kernel_replayed") is not (not event.get("cache_hit"))
        ):
            raise ValueError("invalid original successful authoring receipt")
        result = _reused(receipt["result"]) if event["cache_hit"] else receipt["result"]
        if name == "target":
            if any(
                report.get("checks", {}).get(key) != value
                for key, value in result["checks"].items()
            ):
                raise ValueError("authoring target result differs from original provenance")
        else:
            row = dict(lean._obligation_result(result))
            if name == "hypothesis_witness":
                row.update(
                    obligation=_input(candidate, name)["public"]["statement"],
                    relationship_to_target="requires_independent_review",
                )
                actual = report.get("checks", {}).get(name)
            elif name.startswith("bounded_tests["):
                index = int(name[14:-1])
                test = candidate["bounded_tests"][index]
                row.update(
                    name=test.get("name", ""),
                    proposition=test["proposition"],
                    expected=test["expected"],
                )
                actual = _reported_row(report, name)
            else:
                actual = report.get("checks", {}).get(name)
            if actual != row:
                raise ValueError("authoring obligation result differs from original provenance")
    if names != expected_names:
        raise ValueError("authoring reuse obligation evidence is incomplete")
    return enumerate_bound_receipts(report)
