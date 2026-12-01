import asyncio
import json

import pytest

from papers_to_proof_problems.cli import main
from papers_to_proof_problems.models import Manifest, PipelineConfig
from papers_to_proof_problems.parsing import parse_pdf
from papers_to_proof_problems.providers.transport import LLMResponse
from papers_to_proof_problems.sources.catalog import parse_fpsac, parse_issac
from papers_to_proof_problems.sources.retrieve import author_matches, check_pdf, title_matches


def test_manifest_validates_ids_urls_local_paths_and_retired_tasks(tmp_path, local_manifest):
    data = local_manifest.model_dump(mode="json")
    data["papers"][0]["paper_id"] = "../escape"
    with pytest.raises(ValueError):
        Manifest.model_validate(data)
    for url in ["javascript:alert(1)", "https://user:password@example.org/private"]:
        data = local_manifest.model_dump(mode="json")
        data["papers"][0]["source_url"] = url
        with pytest.raises(ValueError):
            Manifest.model_validate(data)
    with pytest.raises(ValueError):
        PipelineConfig(tasks=("standalone_hard",))
    with pytest.raises(ValueError):
        PipelineConfig(lean_topic_filter=True)
    with pytest.raises(ValueError):
        PipelineConfig(mathlib_root=tmp_path)
    data = local_manifest.model_dump(mode="json")
    data["papers"].append(data["papers"][0])
    with pytest.raises(ValueError, match="unique"):
        Manifest.model_validate(data)


def test_official_catalog_parsers_handle_unclosed_tags_and_skip_software():
    html = '<DL><DT>[91B.0] <a href="ram.html">Arun Ram</a><DD>Tribute (26 pp.)</DL><DL><DT>[91B.1] <a href="1.html">A One and B Two</a><DD><I>The First Result</I> (12 pp.)<DT>[91B.2] Software Presentation <a href="2.html">C Three</a><DD><I>A Tool</I> (8 pp.)</DL>'
    records = parse_fpsac(html, "https://example.org/FPSAC2024/", 2024)
    assert len(records) == 1 and records[0]["authors"] == ["A One", "B Two"]
    assert records[0]["title"] == "The First Result"
    assert records[0]["pdf_urls"] == ["https://example.org/FPSAC2024/1.pdf"]
    records = parse_issac(
        '<ul class="acceptedpapers"><li><b>A One, B Two and C Three.</b><br>Finite polynomial identities</li></ul>',
        "https://example.org/accepted",
        2024,
    )
    assert records[0]["authors"] == ["A One", "B Two", "C Three"]


def test_pdf_identity_checks_keep_title_and_all_authors(local_manifest):
    paper = local_manifest.papers[0]
    check, _ = check_pdf(paper.pdf_path, paper.model_dump(mode="json"))
    assert check["title_verified"] and check["authors_verified"]
    bad = paper.model_dump(mode="json")
    bad["authors"] = ["A Differentauthor"]
    with pytest.raises(ValueError, match="author identity"):
        check_pdf(paper.pdf_path, bad)
    assert author_matches(
        ["Armin Weiß", "Christian Boehmer"], ["ARMIN W EISS", "Christian Böhmer1"]
    )
    assert not title_matches("An Algebraic Algorithm II", "An Algebraic Algorithm")


def test_truncated_parse_never_becomes_complete_and_empty_native_falls_back(
    tmp_path, local_manifest, monkeypatch
):
    from papers_to_proof_problems.models import ModelConfig

    config = ModelConfig(backend="gemini", model="fixture")
    output = tmp_path / "transcription/paper.md"
    monkeypatch.setattr(
        "papers_to_proof_problems.parsing._call_with_continuation",
        lambda **kwargs: ("partial", False),
    )
    with pytest.raises(ValueError, match="incomplete"):
        parse_pdf(local_manifest.papers[0].pdf_path, output, config)
    assert not output.exists()
    assert output.with_name("paper.partial.md").read_text() == "partial"
    monkeypatch.setattr(
        "papers_to_proof_problems.parsing._call_with_continuation", lambda **kwargs: ("", True)
    )
    monkeypatch.setattr(
        "papers_to_proof_problems.parsing.call_llm",
        lambda *args, **kwargs: LLMResponse("Full transcription", True),
    )
    result = parse_pdf(local_manifest.papers[0].pdf_path, output, config)
    assert result["complete"] and output.read_text() == "Full transcription"
    assert not output.with_name("paper.partial.md").exists()


def test_status_cli_needs_no_credentials(tmp_path, capsys):
    (tmp_path / "status.json").write_text(json.dumps({"selected": 3}))
    assert main(["status", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["selected"] == 3


def test_structured_truncation_fails_instead_of_parsing_partial_json(monkeypatch):
    from papers_to_proof_problems.providers.client import LLMClient

    monkeypatch.setattr(
        "papers_to_proof_problems.providers.client.call_llm",
        lambda **kwargs: LLMResponse('{"partial":true}', False),
    )
    with pytest.raises(RuntimeError, match="truncated"):
        asyncio.run(LLMClient().call("prompt", max_retries=0))
