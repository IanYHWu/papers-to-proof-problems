"""Container launch, Pi protocol, and bounded untrusted artifact controls."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from papers_to_proof_problems.lean import pi
from papers_to_proof_problems.lean.config import ASSETS
from papers_to_proof_problems.lean.sandbox import Sandbox
from papers_to_proof_problems.lean.sources import encoded
from papers_to_proof_problems.lean.submission import read_json_file, read_submission


@pytest.fixture
def sandbox(tmp_path, monkeypatch, lean_execution):
    image = tmp_path / "solver.sif"
    image.touch()
    workspace = tmp_path / "public"
    workspace.mkdir()
    monkeypatch.setattr(
        "papers_to_proof_problems.lean.sandbox.shutil.which", lambda _: "/usr/bin/true"
    )
    return Sandbox(
        image,
        workspace,
        sorted(os.sched_getaffinity(0))[:1],
        time.monotonic() + 10,
        cpus_required=1,
    )


def test_container_launch_has_only_public_binds_and_clean_environment(sandbox, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "secret-to-withhold")
    monkeypatch.setenv("APPTAINER_BIND", "/:/host")
    monkeypatch.setenv("LD_PRELOAD", "/secret/library.so")
    command = sandbox.command()
    assert all(
        flag in command
        for flag in ("--userns", "--containall", "--cleanenv", "--no-home", "--no-eval")
    )
    assert command[command.index("--network") + 1] == "none"
    assert command[command.index("--drop-caps") + 1] == "ALL"
    binds = [command[i + 1] for i, word in enumerate(command) if word == "--bind"]
    assert len(binds) == 2 and str(sandbox.workspace) + ":/app:rw" in binds
    assert "--memory" in command and "--pids-limit" in command
    assert not {"OPENAI_API_KEY", "APPTAINER_BIND", "LD_PRELOAD"} & sandbox._environment().keys()


def test_sandbox_honors_requested_cpu_width_and_rejects_extra_tools(sandbox, monkeypatch):
    observed = []

    def capture(command, **kwargs):
        observed.append(command[command.index("--cpu-list") + 1])
        assert "secret" not in json.dumps(kwargs["environment"])
        return 0, encoded({"content": [{"type": "text", "text": "ok"}], "details": {}}), b"", False

    monkeypatch.setattr("papers_to_proof_problems.lean.sandbox._capture", capture)
    assert sandbox.execute("read", {"path": "/app/instance.json"})["content"][0]["text"] == "ok"
    assert observed == [str(sandbox.cpu_ids[0])]
    for tool, arguments in (
        ("evaluate", {}),
        ("web_search", {}),
        ("bash", {"command": "x", "timeout": float("nan")}),
    ):
        with pytest.raises(ValueError):
            sandbox.execute(tool, arguments)


@pytest.mark.parametrize("kind", ["symlink", "fifo", "duplicate", "nonfinite", "extra", "not_by"])
def test_untrusted_submissions_are_bounded_plain_strict_json(tmp_path, kind):
    target = tmp_path / "submission.json"
    if kind == "symlink":
        other = tmp_path / "other"
        other.write_text("{}")
        target.symlink_to(other)
    elif kind == "fifo":
        os.mkfifo(target)
    else:
        payload = {
            "duplicate": '{"nl_proof":"x","nl_proof":"y","lean_proof":"by trivial"}',
            "nonfinite": '{"nl_proof":NaN,"lean_proof":"by trivial"}',
            "extra": '{"nl_proof":"x","lean_proof":"by trivial","axiom":"bad"}',
            "not_by": '{"nl_proof":"x","lean_proof":"True.intro"}',
        }[kind]
        target.write_text(payload)
    started = time.monotonic()
    with pytest.raises(ValueError):
        read_submission(target)
    if kind in {"symlink", "fifo"}:
        with pytest.raises(ValueError):
            read_json_file(target, max_bytes=65536)
    assert time.monotonic() - started < 1


def test_pi_profiles_keep_luna_search_and_sol_rescue_bounded():
    settings = SimpleNamespace(
        solver_seconds=900,
        rescue_seconds=1800,
        output_tokens=256000,
        per_request_output_tokens=32768,
    )
    for rescue, model, effort in ((False, "gpt-6-luna", "high"), (True, "gpt-6.1-sol", "xhigh")):
        config = pi.driver_config(settings, "public task", Path("/trusted"), rescue=rescue)
        assert config["model"] == model and config["reasoning"] == effort
        assert config["authoring"] is False and config["private_evaluation"] is False
        assert config["budget"]["output_tokens"] == 256000
        assert "OPENAI_API_KEY" == config["api_key_env"]


@pytest.mark.parametrize(
    "tool,expected", [("read", None), ("evaluate", "pi_controller_or_sandbox_failure")]
)
def test_pi_jsonl_bridge_routes_only_allowed_tools_and_redacts_split_secrets(
    tmp_path, tool, expected
):
    key = "split-credential-value"
    script = (
        "import sys,json,time\n"
        f"sys.stderr.write({key[:8]!r});sys.stderr.flush();time.sleep(.03)\n"
        f"sys.stderr.write({key[8:]!r});sys.stderr.flush()\n"
        f"print(json.dumps(dict(kind='tool_request',id='c1',tool={tool!r},arguments=dict(path='/app/instance.json'))),flush=True)\n"
        "reply=json.loads(sys.stdin.readline())\n"
        "assert reply['kind']=='tool_result' and reply['id']=='c1'\n"
        "print(json.dumps(dict(kind='result',status='completed')),flush=True)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    calls = []

    def execute(tool, arguments):
        calls.append(tool)
        return {"content": [{"type": "text", "text": "packet"}], "details": {}}

    result, error = pi._bridge(
        process, SimpleNamespace(execute=execute), tmp_path, time.monotonic() + 5, key
    )
    assert error == expected
    if expected is None:
        assert result["status"] == "completed" and calls == ["read"]
    else:
        assert result is None and calls == []
    assert key not in (tmp_path / "stderr.log").read_text()
    assert "[REDACTED]" in (tmp_path / "stderr.log").read_text()


@pytest.fixture
def pi_installation(tmp_path):
    for name in pi.PI_FILES:
        (tmp_path / name).write_bytes((ASSETS / "pi" / name).read_bytes())
    for package, version in (
        ("@earendil-works/pi-ai", "1.4.0"),
        ("@earendil-works/pi-coding-agent", "1.4.0"),
        ("typebox", "1.3.27"),
    ):
        path = tmp_path / "node_modules" / package
        path.mkdir(parents=True)
        (path / "package.json").write_text(json.dumps({"version": version}))
    return tmp_path


def test_pinned_pi_identity_binds_actual_sdk_code(pi_installation):
    tmp_path = pi_installation
    before = pi.pi_identity(tmp_path)
    code = tmp_path / "node_modules/typebox/index.js"
    code.write_text("// changed SDK code")
    assert pi.pi_identity(tmp_path) != before
    code.unlink()
    code.symlink_to("/etc/passwd")
    with pytest.raises(ValueError, match="escapes"):
        pi.pi_identity(tmp_path)


@pytest.mark.parametrize("negative_status", ["fail", "unknown"])
def test_execution_controls_require_real_pass_and_definitive_placeholder_rejection(
    monkeypatch, negative_status, lean_execution
):
    from papers_to_proof_problems.lean.config import execution_controls

    def checker(public, proof, **kwargs):
        if "sorry" in proof:
            return {"valid": False, "status": negative_status}
        return {"valid": True, "status": "pass", "checks": {"proof": {"kernel_replayed": True}}}

    monkeypatch.setattr("papers_to_proof_problems.lean.runtime.check_proof", checker)
    settings = SimpleNamespace(cpus=1)
    if negative_status == "unknown":
        with pytest.raises(ValueError, match="controls failed"):
            execution_controls(settings, object(), formalize_only=True)
    else:
        assert execution_controls(settings, object(), formalize_only=True) == {
            "positive_kernel_replay": "pass",
            "placeholder_rejected": "pass",
        }


def test_file_digest_reuse_never_masks_runtime_asset_replacement(tmp_path, monkeypatch):
    import hashlib

    from papers_to_proof_problems.lean import sources
    from papers_to_proof_problems.lean.runtime import ENVIRONMENT, LeanConfig, LeanRuntime

    image, manifest = tmp_path / "checker.sif", tmp_path / "environment.json"
    image.write_bytes(b"fake-image")
    calls = []
    original = hashlib.file_digest

    def measured(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(sources.hashlib, "file_digest", measured)
    first = sources.sha256_file(image, cache=True)
    assert sources.sha256_file(image, cache=True) == first and len(calls) == 1
    checker = hashlib.sha256()
    for path in sorted((ASSETS / "checker").glob("*.lean")):
        checker.update(path.name.encode() + b"\0" + path.read_bytes())
    manifest.write_bytes(
        encoded({**ENVIRONMENT, "image_sha256": first, "checker_sha256": checker.hexdigest()})
    )
    engine = LeanRuntime(LeanConfig(image=image, manifest=manifest))
    assert engine.identity["image_sha256"] == first
    before = len(calls)
    image.write_bytes(b"evil-image")  # same length, different metadata/content
    assert sources.sha256_file(image, cache=True) != first and len(calls) == before + 1
    with pytest.raises(RuntimeError, match="assets changed"):
        _ = engine.identity


@pytest.mark.parametrize("kind", ["package_directory", "module_root", "unhashed_file"])
def test_pi_identity_rejects_unhashed_aliases(pi_installation, kind):
    root = pi_installation
    modules = root / "node_modules"
    if kind == "module_root":
        target = root / "linked_modules"
        modules.rename(target)
        modules.symlink_to(target, target_is_directory=True)
    elif kind == "package_directory":
        package = modules / "typebox"
        target = root / "linked_typebox"
        package.rename(target)
        package.symlink_to(target, target_is_directory=True)
    else:
        target = root / "unhashed.js"
        target.write_text("// outside the hashed SDK tree")
        (modules / "typebox/index.js").symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        pi.pi_identity(root)


def test_pi_identity_allows_npm_file_links_with_hashed_targets(pi_installation):
    modules = pi_installation / "node_modules"
    code = modules / "typebox/index.js"
    code.write_text("// original SDK code")
    (modules / ".bin").mkdir()
    (modules / ".bin/example").symlink_to("../typebox/index.js")
    before = pi.pi_identity(pi_installation)
    code.write_text("// revised SDK code")
    assert pi.pi_identity(pi_installation) != before


def test_checker_guard_locks_affinity_and_resource_limits(lean_execution):
    script = """
import errno,json,os,resource,runpy,sys
guard=runpy.run_path(sys.argv[1])
original=sorted(os.sched_getaffinity(0))
os.sched_setaffinity(0,original[:1])
guard['_restrict']({'memory_bytes': 256*1024**2, 'pids':256,
                    'open_files':64, 'file_size_bytes':1024**2})
try:
    os.sched_setaffinity(0,original)
except OSError as error:
    assert error.errno == errno.EPERM
else:
    raise AssertionError('checker affinity could be expanded')
assert resource.getrlimit(resource.RLIMIT_NPROC)[1] <= 256
assert resource.getrlimit(resource.RLIMIT_NOFILE)[1] <= 64
print('guard passed')
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(ASSETS / "sandbox_worker.py")],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert result.stdout.strip() == "guard passed"
