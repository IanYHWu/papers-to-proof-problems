import base64
import os
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

SUPPORTED_BACKENDS = ("gemini", "openai")


def call_llm(
    text: str,
    backend: str,
    model_name: str,
    max_tokens: int = 65536,
    temperature: float = 0.2,
    reasoning_effort: str | None = None,
    max_retries: int = 3,
    base_sleep: float = 2.0,
    pdf_path: str | None = None,
) -> "LLMResponse":
    """Call a supported provider; SDK imports and credentials are resolved lazily."""
    if backend not in SUPPORTED_BACKENDS:
        raise ValueError(f"Unsupported provider: {backend}")
    for attempt in range(max_retries):
        try:
            return _dispatch(
                text, backend, model_name, max_tokens, temperature, reasoning_effort, pdf_path
            )
        except Exception as exc:
            if getattr(exc, "status_code", None) in {400, 401, 403, 404}:
                raise
            if attempt + 1 == max_retries:
                raise
            time.sleep(base_sleep * 2**attempt + random.uniform(0, 1))
    raise ValueError("max_retries must be positive")


def _dispatch(
    text: str,
    backend: str,
    model_name: str,
    max_tokens: int,
    temperature: float,
    reasoning_effort: str | None = None,
    pdf_path: str | None = None,
) -> "LLMResponse":
    provider = {"openai": _call_openai, "gemini": _call_gemini}[backend]
    return provider(text, model_name, max_tokens, temperature, reasoning_effort, pdf_path)


@dataclass
class LLMResponse:
    """LLM response with completion status."""

    text: str
    finished: bool  # True if model stopped naturally, False if truncated by max_tokens

    def __str__(self):
        return self.text


def _read_pdf_base64(pdf_path: str) -> str:
    with open(pdf_path, "rb") as f:
        return base64.standard_b64encode(f.read()).decode("utf-8")


def _call_openai(
    text: str,
    model_name: str,
    max_tokens: int,
    temperature: float,
    reasoning_effort: Optional[str] = None,
    pdf_path: Optional[str] = None,
) -> LLMResponse:
    from openai import OpenAI

    client = OpenAI()

    if pdf_path:
        pdf_b64 = _read_pdf_base64(pdf_path)
        content = [
            {
                "type": "file",
                "file": {
                    "filename": Path(pdf_path).name,
                    "file_data": f"data:application/pdf;base64,{pdf_b64}",
                },
            },
            {"type": "text", "text": text},
        ]
    else:
        content = text

    # Reasoning models use max_completion_tokens and explicit effort.
    _NEW_API_PREFIXES = ("gpt-5", "gpt-6", "o1-", "o3-", "o4-")
    use_new_param = any(model_name.startswith(p) for p in _NEW_API_PREFIXES)
    token_kwargs = (
        {"max_completion_tokens": max_tokens} if use_new_param else {"max_tokens": max_tokens}
    )

    kwargs = {
        "model": model_name,
        "messages": [{"role": "user", "content": content}],
        **token_kwargs,
    }
    if reasoning_effort and use_new_param:
        kwargs["reasoning_effort"] = reasoning_effort
    else:
        kwargs["temperature"] = temperature

    resp = client.chat.completions.create(**kwargs)
    choice = resp.choices[0]
    finished = choice.finish_reason == "stop"
    return LLMResponse(text=choice.message.content, finished=finished)


def _call_gemini(
    text: str,
    model_name: str,
    max_tokens: int,
    temperature: float,
    reasoning_effort: Optional[str] = None,
    pdf_path: Optional[str] = None,
) -> LLMResponse:
    """Call Gemini through the current Google Gen AI SDK."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    config_kwargs = {
        "temperature": temperature,
        "max_output_tokens": max_tokens,
    }
    if reasoning_effort:
        config_kwargs["thinking_config"] = types.ThinkingConfig(
            thinking_level=reasoning_effort,
        )
    config = types.GenerateContentConfig(**config_kwargs)

    contents: str | list = text
    if pdf_path:
        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()
        contents = [
            types.Part.from_bytes(
                data=pdf_bytes,
                mime_type="application/pdf",
            ),
            text,
        ]
    resp = client.models.generate_content(
        model=model_name,
        contents=contents,
        config=config,
    )

    finished = False
    if resp.candidates:
        finish_reason = resp.candidates[0].finish_reason
        reason_name = getattr(finish_reason, "name", str(finish_reason))
        finished = reason_name == "STOP"
    return LLMResponse(text=resp.text or "", finished=finished)
