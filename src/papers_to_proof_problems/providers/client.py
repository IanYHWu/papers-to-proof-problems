from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ValidationError

from papers_to_proof_problems.providers.transport import call_llm

logger = logging.getLogger(__name__)

MAX_PAPER_CHARS = 3_000_000


class LLMClient:
    """
    Async structured model client with explicit provider, token budget, and validation.
    """

    def __init__(
        self,
        backend: str = "gemini",
        model: str = "gemini-3.8-flash",
        temperature: float = 0.0,
        max_tokens: int = 65536,
        thinking_level: str | None = "medium",
    ):
        self.backend = backend
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.thinking_level = thinking_level

    # ----- JSON extraction -------------------------------------------------

    @staticmethod
    def _fix_latex_backslashes(text: str) -> str:
        r"""Escape unescaped LaTeX backslashes inside JSON string values."""
        out: list[str] = []
        i = 0
        n = len(text)
        in_string = False

        while i < n:
            ch = text[i]

            if not in_string:
                out.append(ch)
                if ch == '"':
                    in_string = True
                i += 1
                continue

            if ch != "\\":
                out.append(ch)
                if ch == '"':
                    in_string = False
                i += 1
                continue

            if i + 1 >= n:
                out.append("\\\\")
                i += 1
                continue

            nxt = text[i + 1]

            if nxt in ('"', "\\", "/"):
                out.append(ch)
                out.append(nxt)
                i += 2
                continue

            if nxt == "u":
                if i + 5 < n and all(c in "0123456789abcdefABCDEF" for c in text[i + 2 : i + 6]):
                    out.append(text[i : i + 6])
                    i += 6
                    continue
                out.append("\\\\")
                i += 1
                continue

            if nxt in ("b", "f", "n", "r", "t"):
                if i + 2 < n and text[i + 2].isalpha():
                    out.append("\\\\")
                    i += 1
                else:
                    out.append(ch)
                    out.append(nxt)
                    i += 2
                continue

            out.append("\\\\")
            i += 1

        return "".join(out)

    @staticmethod
    def extract_json(text: str) -> dict:
        """Parse JSON from text, stripping optional markdown fences."""
        m = re.search(r"```(?:json)?\s*\n?(.*?)\n?\s*```", text, re.DOTALL)
        if m:
            text = m.group(1)
        text = text.strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            fixed = LLMClient._fix_latex_backslashes(text)
            return json.loads(fixed)

    # ----- core call --------------------------------------------------------

    def _sync_call(self, prompt: str) -> str:
        response = call_llm(
            text=prompt,
            backend=self.backend,
            model_name=self.model,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            reasoning_effort=self.thinking_level,
        )
        if not response.finished:
            raise RuntimeError("Structured model response was truncated")
        if not response.text:
            raise RuntimeError("Empty response from model")
        return response.text

    async def call(
        self,
        prompt: str,
        max_retries: int = 2,
        schema: type[BaseModel] | None = None,
    ) -> dict:
        """
        Send prompt, parse JSON response. Retries on failure.

        """
        current_prompt = prompt
        last_error: Exception | None = None

        for attempt in range(1 + max_retries):
            try:
                text = await asyncio.to_thread(self._sync_call, current_prompt)
                data = self.extract_json(text)

                if schema is not None:
                    schema.model_validate(data)

                return data
            except json.JSONDecodeError as exc:
                last_error = exc
                logger.warning(
                    "JSON parse failed (attempt %d/%d): %s",
                    attempt + 1,
                    1 + max_retries,
                    exc,
                )
                if attempt < max_retries:
                    current_prompt = (
                        prompt + "\n\nYour previous response was not valid JSON. "
                        "Return ONLY a JSON object with no markdown formatting."
                    )
                    await asyncio.sleep(2**attempt)
            except ValidationError as exc:
                last_error = exc
                errors = exc.errors()
                error_summary = "\n".join(
                    f"  - {e['loc']}: {e['msg']} (got {e['input']!r})" for e in errors[:10]
                )
                logger.warning(
                    "Schema validation failed (attempt %d/%d):\n%s",
                    attempt + 1,
                    1 + max_retries,
                    error_summary,
                )
                if attempt < max_retries:
                    current_prompt = (
                        prompt
                        + "\n\nYour previous response had schema validation errors:\n"
                        + error_summary
                        + "\n\nPlease fix these fields and return the corrected JSON."
                    )
                    await asyncio.sleep(2**attempt)
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "API call failed (attempt %d/%d): %s",
                    attempt + 1,
                    1 + max_retries,
                    exc,
                )
                if attempt < max_retries:
                    await asyncio.sleep(2**attempt)

        raise RuntimeError(
            f"LLM call failed after {1 + max_retries} attempts: {last_error}"
        ) from last_error

    async def call_text(
        self,
        prompt: str,
        max_retries: int = 2,
    ) -> str:
        """Send prompt and return raw text, retrying on API failures."""
        last_error: Exception | None = None

        for attempt in range(1 + max_retries):
            try:
                text = await asyncio.to_thread(self._sync_call, prompt)
                if not text:
                    raise RuntimeError("Empty response from LLM")
                return text
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Text call failed (attempt %d/%d): %s",
                    attempt + 1,
                    1 + max_retries,
                    exc,
                )
                if attempt < max_retries:
                    await asyncio.sleep(2**attempt)

        raise RuntimeError(
            f"LLM text call failed after {1 + max_retries} attempts: {last_error}"
        ) from last_error


def load_prompt(filename: str, prompts_dir: Optional[Path] = None) -> str:
    """Load a prompt template from the prompts/ directory."""
    if prompts_dir is None:
        prompts_dir = Path(__file__).parent.parent / "graph" / "prompts"
    return (prompts_dir / filename).read_text()


def fill_template(template: str, **kwargs: str) -> str:
    """Replace {{KEY}} placeholders in template."""
    for key, value in kwargs.items():
        template = template.replace("{{" + key + "}}", value)
    return template


def check_paper_length(paper: str) -> str:
    """Refuse a paper exceeding the full-read context limit."""
    if len(paper) > MAX_PAPER_CHARS:
        raise ValueError(f"Paper exceeds full-read bound of {MAX_PAPER_CHARS} characters")
    return paper
