import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from papers_to_proof_problems.providers import transport
from papers_to_proof_problems.providers.client import LLMClient


def test_openai_reasoning_budget_and_effort_are_explicit(monkeypatch):
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="ok"))]
    )
    monkeypatch.setattr("openai.OpenAI", lambda: client)
    result = transport._call_openai("prompt", "gpt-6.1-sol", 65536, 0.2, "high")
    assert result.finished and result.text == "ok"
    assert client.chat.completions.create.call_args.kwargs == {
        "model": "gpt-6.1-sol",
        "messages": [{"role": "user", "content": "prompt"}],
        "max_completion_tokens": 65536,
        "reasoning_effort": "high",
    }


def test_gemini_budget_thinking_and_pdf_are_preserved(tmp_path, monkeypatch):
    client = MagicMock()
    client.models.generate_content.return_value = SimpleNamespace(
        candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="MAX_TOKENS"))],
        text="partial",
    )
    monkeypatch.setattr("google.genai.Client", lambda **kwargs: client)
    path = tmp_path / "paper.pdf"
    path.write_bytes(b"%PDF-fixture")
    result = transport._call_gemini("prompt", "gemini-3.8-flash", 65536, 0.2, "medium", str(path))
    assert not result.finished
    request = client.models.generate_content.call_args.kwargs
    assert request["model"] == "gemini-3.8-flash"
    assert request["config"].max_output_tokens == 65536
    assert request["config"].thinking_config.thinking_level.value == "MEDIUM"
    assert request["contents"][0].inline_data.data == b"%PDF-fixture"


def test_transient_transport_retry_does_not_sleep_after_last_failure(monkeypatch):
    dispatch = MagicMock(side_effect=[RuntimeError("temporary"), transport.LLMResponse("ok", True)])
    sleep = MagicMock()
    monkeypatch.setattr(transport, "_dispatch", dispatch)
    monkeypatch.setattr(transport.time, "sleep", sleep)
    assert transport.call_llm("q", "openai", "model", max_retries=2).text == "ok"
    assert dispatch.call_count == 2 and sleep.call_count == 1


def test_json_repair_preserves_math_and_fences():
    assert LLMClient.extract_json('```json\n{"proof":"Use \\alpha"}\n```') == {
        "proof": "Use \\alpha"
    }


def test_full_read_bound_is_not_silent_truncation(monkeypatch):
    from papers_to_proof_problems.providers import client

    monkeypatch.setattr(client, "MAX_PAPER_CHARS", 3)
    with pytest.raises(ValueError, match="full-read"):
        client.check_paper_length("too long")


def test_schema_failure_is_reported_without_a_success(monkeypatch):
    from papers_to_proof_problems.questions.schemas import SyntheticQuestion

    monkeypatch.setattr(LLMClient, "_sync_call", lambda self, prompt: "{}")
    with pytest.raises(RuntimeError, match="schema|validation"):
        asyncio.run(LLMClient().call("prompt", schema=SyntheticQuestion, max_retries=0))
