"""Lean changes must not invalidate unrelated NL run checkpoints."""

from papers_to_proof_problems import storage


def test_execution_fixture_skips_when_linux_capabilities_are_absent(request, monkeypatch):
    import os

    import pytest

    monkeypatch.delattr(os, "sched_getaffinity", raising=False)
    with pytest.raises(pytest.skip.Exception):
        request.getfixturevalue("lean_execution")


def test_nl_identity_ignores_optional_lean_but_tracks_nl_implementation(tmp_path, monkeypatch):
    package = tmp_path / "package"
    package.mkdir()
    core = package / "pipeline.py"
    core.write_text("# original NL implementation")
    lean = package / "lean"
    lean.mkdir()
    optional = lean / "pipeline.py"
    optional.write_text("# initial Lean implementation")
    monkeypatch.setattr(storage, "__file__", str(package / "storage.py"))
    before = storage.implementation_hash()
    optional.write_text("# revised optional Lean implementation")
    assert storage.implementation_hash() == before
    core.write_text("# changed NL implementation")
    assert storage.implementation_hash() != before
