"""Extract figure metadata from paper markdown or PDF.

Primary method: parse Gemini-generated markdown for figure placeholders
and HTML-comment descriptions (works well for arXiv papers with vector graphics).

Fallback: PyMuPDF raster image extraction (for PDFs with embedded images).

Produces a figures.json manifest:
  [{"id": "fig_1", "caption": "...", "description": "...",
    "section_ref": "Section 3", "context_before": "...", "context_after": "..."}]
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from papers_to_proof_problems.storage import write_json

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Markdown-based extraction (primary — uses Gemini P2 output)
# ---------------------------------------------------------------------------


def extract_figures_from_markdown(md_path: str | Path) -> list[dict]:
    """Parse figure info from paper.md.

    Handles two formats:
    1. Gemini image placeholders:
         ![Figure N: <caption>](figures/figure_N.png)
         <!-- Figure N description: <rich description> -->
    2. Inline text references (when Gemini didn't insert placeholders):
         ...as shown in Fig. 1...
       In this case, extracts the surrounding sentence as context.
    """
    md_path = Path(md_path)
    if not md_path.exists():
        return []

    text = md_path.read_text(encoding="utf-8")
    lines = text.split("\n")

    # --- Method 1: Gemini image placeholders ---
    caption_pattern = re.compile(r"!\[(?:Figure|Fig\.?)\s*(\d+)\s*:\s*(.*?)\]\(.*?\)")
    desc_pattern = re.compile(
        r"<!--\s*(?:Figure|Fig\.?)\s*(\d+)\s+description:\s*(.*?)-->",
        re.DOTALL,
    )

    captions: dict[str, str] = {}
    caption_line_idx: dict[str, int] = {}
    for i, line in enumerate(lines):
        m = caption_pattern.search(line)
        if m:
            fig_num = m.group(1)
            captions[fig_num] = m.group(2).strip()
            caption_line_idx[fig_num] = i

    descriptions: dict[str, str] = {}
    for m in desc_pattern.finditer(text):
        descriptions[m.group(1)] = m.group(2).strip()

    # Section headers for context
    section_pattern = re.compile(r"^(#{1,4})\s+(.+)$", re.MULTILINE)
    section_positions: list[tuple[int, str]] = []
    for m in section_pattern.finditer(text):
        section_positions.append((m.start(), m.group(2).strip()))

    def _find_section(line_idx: int) -> str:
        char_pos = sum(len(lines[j]) + 1 for j in range(line_idx))
        for pos, sec_title in reversed(section_positions):
            if pos < char_pos:
                return sec_title
        return ""

    # If we found placeholders, use them (richer data)
    if captions:
        figures = []
        for fig_num in sorted(captions.keys(), key=int):
            line_idx = caption_line_idx[fig_num]
            ctx_before = " ".join(lines[max(0, line_idx - 3) : line_idx]).strip()[:300]
            ctx_after = " ".join(lines[line_idx + 1 : min(len(lines), line_idx + 4)]).strip()[:300]

            figures.append(
                {
                    "id": f"fig_{fig_num}",
                    "caption": captions[fig_num],
                    "description": descriptions.get(fig_num, ""),
                    "section_ref": _find_section(line_idx),
                    "context_before": ctx_before,
                    "context_after": ctx_after,
                }
            )
        return figures

    # --- Method 2: Inline text references (Fig. N / Figure N) ---
    # Find all unique figure numbers mentioned in text
    inline_pattern = re.compile(
        r"(?:Figure|Fig\.?)\s*(\d+)(?:\s*[a-z])?",
        re.IGNORECASE,
    )
    seen_figs: dict[str, int] = {}  # fig_num -> first line index
    for i, line in enumerate(lines):
        for m in inline_pattern.finditer(line):
            fig_num = m.group(1)
            if fig_num not in seen_figs:
                seen_figs[fig_num] = i

    if not seen_figs:
        return []

    figures = []
    for fig_num in sorted(seen_figs.keys(), key=int):
        line_idx = seen_figs[fig_num]
        # Extract the sentence containing the figure reference as caption
        ref_line = lines[line_idx].strip()
        # Try to extract just the sentence around the figure ref
        sentences = re.split(r"(?<=[.!?])\s+", ref_line)
        caption = ""
        for sent in sentences:
            if re.search(rf"(?:Figure|Fig\.?)\s*{fig_num}", sent, re.IGNORECASE):
                caption = sent.strip()[:300]
                break
        if not caption:
            caption = ref_line[:300]

        ctx_before = " ".join(lines[max(0, line_idx - 2) : line_idx]).strip()[:300]
        ctx_after = " ".join(lines[line_idx + 1 : min(len(lines), line_idx + 3)]).strip()[:300]

        figures.append(
            {
                "id": f"fig_{fig_num}",
                "caption": caption,
                "description": "",
                "section_ref": _find_section(line_idx),
                "context_before": ctx_before,
                "context_after": ctx_after,
            }
        )

    return figures


# ---------------------------------------------------------------------------
# PDF-based extraction (fallback — for PDFs with raster images)
# ---------------------------------------------------------------------------


def _find_caption(page_text: str, fig_num: int) -> str:
    """Find caption text for Figure N in the page text."""
    patterns = [
        rf"(?:Figure|Fig\.?)\s*{fig_num}\s*[:.]\s*(.*?)(?:\n\n|\Z)",
        rf"(?:Figure|Fig\.?)\s*{fig_num}\s*[:.]\s*(.*?)(?:\n(?:Figure|Fig\.?)\s*\d|\Z)",
    ]
    for pattern in patterns:
        m = re.search(pattern, page_text, re.DOTALL | re.IGNORECASE)
        if m:
            caption = m.group(1).strip()
            caption = caption.split("\n\n")[0].strip()
            return caption[:500]
    return ""


def _find_section_ref(page_text: str) -> str:
    """Find the most recent section header on the page."""
    patterns = [
        r"(?:Section|Sec\.?)\s+(\d+(?:\.\d+)*)",
        r"^(\d+(?:\.\d+)*)\s+[A-Z]",
        r"^#+\s+(.+)$",
    ]
    for pattern in patterns:
        matches = re.findall(pattern, page_text, re.MULTILINE)
        if matches:
            return f"Section {matches[-1]}" if matches[-1][0].isdigit() else matches[-1]
    return ""


def extract_figures_from_pdf(
    pdf_path: str | Path,
    output_dir: str | Path,
    *,
    min_size: int = 5000,
    max_figures: int = 50,
) -> list[dict]:
    """Extract raster images from a PDF using PyMuPDF."""
    try:
        import fitz  # PyMuPDF
    except ImportError:
        logger.warning("PyMuPDF (fitz) not installed. Skipping PDF figure extraction.")
        return []

    pdf_path = Path(pdf_path)
    output_dir = Path(output_dir)
    figures_dir = output_dir / "figures"
    figures_dir.mkdir(parents=True, exist_ok=True)

    if not pdf_path.exists():
        logger.warning("PDF not found: %s", pdf_path)
        return []

    doc = fitz.open(str(pdf_path))
    figures = []
    fig_count = 0

    for page_num in range(len(doc)):
        page = doc[page_num]
        page_text = page.get_text()
        images = page.get_images(full=True)

        for img_info in images:
            if fig_count >= max_figures:
                break

            xref = img_info[0]
            try:
                base_image = doc.extract_image(xref)
            except Exception:
                continue

            image_bytes = base_image.get("image")
            if not image_bytes or len(image_bytes) < min_size:
                continue

            fig_count += 1
            ext = base_image.get("ext", "png")
            fig_id = f"fig_{fig_count}"
            fig_filename = f"{fig_id}.{ext}"
            fig_path = figures_dir / fig_filename

            fig_path.write_bytes(image_bytes)

            caption = _find_caption(page_text, fig_count)
            section_ref = _find_section_ref(page_text)

            lines = page_text.split("\n")
            context_before = " ".join(lines[:3])[:200]
            context_after = " ".join(lines[-3:])[:200]

            figures.append(
                {
                    "id": fig_id,
                    "path": f"figures/{fig_filename}",
                    "caption": caption,
                    "description": "",
                    "section_ref": section_ref,
                    "context_before": context_before,
                    "context_after": context_after,
                }
            )

    doc.close()
    return figures


# ---------------------------------------------------------------------------
# Unified extraction: markdown first, PDF fallback
# ---------------------------------------------------------------------------


def extract_figures(
    pdf_path: str | Path,
    output_dir: str | Path,
    *,
    min_size: int = 5000,
    max_figures: int = 50,
) -> list[dict]:
    """Extract figures — tries markdown first, falls back to PDF.

    Returns list of figure metadata and saves figures.json manifest.
    """
    output_dir = Path(output_dir)

    # Try markdown-based extraction first (richer data)
    md_path = output_dir / "paper.md"
    figures = extract_figures_from_markdown(md_path)

    # Fall back to PDF extraction if markdown has no figures
    if not figures:
        figures = extract_figures_from_pdf(
            pdf_path,
            output_dir,
            min_size=min_size,
            max_figures=max_figures,
        )

    if figures:
        manifest_path = output_dir / "figures.json"
        write_json(manifest_path, figures)
        logger.info("Extracted %d figures -> %s", len(figures), manifest_path)

    return figures


def load_figures_manifest(paper_dir: str | Path) -> list[dict]:
    """Load figures.json manifest from a paper directory, if it exists."""
    manifest = Path(paper_dir) / "figures.json"
    if not manifest.exists():
        return []
    try:
        return json.loads(manifest.read_text())
    except Exception as e:
        logger.warning("Failed to load figures manifest: %s", e)
        return []
