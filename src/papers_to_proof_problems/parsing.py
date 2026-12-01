"""Complete PDF-to-Markdown transcription with bounded continuations."""

from pathlib import Path
from typing import Tuple

from papers_to_proof_problems.models import ModelConfig
from papers_to_proof_problems.providers.transport import call_llm
from papers_to_proof_problems.storage import write_text


def parse_pdf(path: Path, output: Path, config: ModelConfig, max_continuations: int = 5) -> dict:
    """Only promote a nonempty, completed parse to paper.md; preserve failed partials."""
    markdown, finished = _call_with_continuation(
        backend=config.backend,
        model_name=config.model,
        max_tokens=config.max_tokens,
        max_continuations=max_continuations,
        pdf_path=str(path),
        initial_prompt=PARSE_PROMPT,
        thinking_level=config.effort,
        temperature=config.temperature,
    )
    if not markdown.strip():
        text = _extract_pdf_text(path)
        if text.strip():
            response = call_llm(
                PARSE_PROMPT + "\n\nHere is the extracted paper text:\n\n" + text,
                backend=config.backend,
                model_name=config.model,
                max_tokens=config.max_tokens,
                reasoning_effort=config.effort,
                temperature=config.temperature,
            )
            markdown, finished = response.text, response.finished
    if not markdown.strip() or not finished:
        if markdown:
            write_text(output.with_name("paper.partial.md"), markdown)
        raise ValueError(
            "PDF transcription was empty or incomplete; complete Markdown was not saved"
        )
    write_text(output, markdown)
    output.with_name("paper.partial.md").unlink(missing_ok=True)
    return {"markdown": markdown, "complete": True, "char_count": len(markdown)}


PARSE_PROMPT = """\
Convert this PDF paper into clean Markdown. Follow these rules:

1. Preserve the full structure: title, authors, abstract, sections, subsections, references.
2. Render all math equations using LaTeX delimiters: inline $...$ and display $$...$$.
3. Convert tables to Markdown tables.
4. For every figure/image, insert a placeholder: ![Figure N: <caption>](figures/figure_N.png)
   with a brief description in an HTML comment below: <!-- Figure N description: ... -->
5. Preserve numbered/bulleted lists.
6. Preserve all theorem, lemma, proposition, corollary, definition, and proof environments
   with their exact mathematical content. This is critical.
7. Do NOT add any commentary or summary — only reproduce the paper content.
"""

CONTINUE_PROMPT = """\
You were converting a PDF paper to Markdown but your output was cut off.
Here is what you generated so far (DO NOT repeat any of this):

<partial_markdown>
{partial_tail}
</partial_markdown>

Continue the Markdown conversion from EXACTLY where you left off.
Do NOT repeat any content. Do NOT add preamble. Just continue the Markdown.
"""

CONTINUATION_TAIL_CHARS = 4000


def _extract_pdf_text(pdf_path: Path) -> str:
    """Extract PDF text for non-native backends or native-parser fallback."""
    from pypdf import PdfReader

    with open(pdf_path, "rb") as f:
        reader = PdfReader(f)
        return "\n".join(text for page in reader.pages if (text := page.extract_text()))


def _call_with_continuation(
    backend: str,
    model_name: str,
    max_tokens: int,
    max_continuations: int,
    pdf_path: str,
    initial_prompt: str,
    thinking_level: str,
    temperature: float = 0.2,
) -> Tuple[str, bool]:
    """Call LLM with automatic continuation on truncation.

    Returns (full_markdown, finished).
    """
    response = call_llm(
        initial_prompt,
        backend=backend,
        model_name=model_name,
        max_tokens=max_tokens,
        pdf_path=pdf_path,
        reasoning_effort=thinking_level,
        temperature=temperature,
    )

    accumulated = response.text
    continuations = 0

    while not response.finished and continuations < max_continuations:
        continuations += 1
        tail = accumulated[-CONTINUATION_TAIL_CHARS:]
        cont_prompt = CONTINUE_PROMPT.format(partial_tail=tail)

        response = call_llm(
            cont_prompt,
            backend=backend,
            model_name=model_name,
            max_tokens=max_tokens,
            pdf_path=pdf_path,
            reasoning_effort=thinking_level,
            temperature=temperature,
        )
        accumulated += response.text

    return accumulated, response.finished
