"""Public manifest and run configuration. Retired task names are rejected."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Paper(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paper_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,119}$")
    title: str = Field(min_length=1)
    authors: list[str] = Field(min_length=1)
    conference: str = Field(min_length=1)
    year: int = Field(ge=1900, le=2200)
    source_url: str
    pdf_urls: list[str] = Field(default_factory=list)
    pdf_path: Path | None = None
    markdown_path: Path | None = None
    accepted_list_url: str | None = None

    @field_validator("title", "conference")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Must not be blank")
        return value.strip()

    @field_validator("authors")
    @classmethod
    def valid_authors(cls, value):
        if any(not a.strip() for a in value):
            raise ValueError("Author names must not be blank")
        return [a.strip() for a in value]

    @field_validator("source_url", "accepted_list_url")
    @classmethod
    def http_url(cls, value):
        if value is not None:
            url = urlparse(value)
            if (
                url.scheme not in {"http", "https"}
                or not url.netloc
                or url.username
                or url.password
            ):
                raise ValueError("Expected an HTTP(S) source URL without credentials")
        return value

    @field_validator("pdf_urls")
    @classmethod
    def pdf_http_urls(cls, values):
        return [cls.http_url(value) for value in values]


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    papers: list[Paper] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({p.paper_id for p in self.papers}) != len(self.papers):
            raise ValueError("paper_id must be unique across the manifest")
        return self

    @classmethod
    def load(cls, path: Path):
        result = cls.model_validate_json(path.read_text())
        for paper in result.papers:
            for key in ["pdf_path", "markdown_path"]:
                value = getattr(paper, key)
                if value is not None:
                    absolute = (path.parent / value).resolve()
                    if not absolute.is_file():
                        raise ValueError(f"Missing local input: {absolute}")
                    setattr(paper, key, absolute)
        return result


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    backend: Literal["gemini", "openai"]
    model: str = Field(min_length=1)
    effort: str | None = "medium"
    max_tokens: int = Field(default=65536, ge=1)
    temperature: float = Field(default=0.2, ge=0, le=2)


class PipelineConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tasks: tuple[Literal["proof_writing", "proof_strategy"], ...] = ("proof_writing",)
    questions_per_paper: int = Field(default=5, ge=1)
    target_per_conference: int | None = Field(default=None, ge=1)
    paper_concurrency: int = Field(default=2, ge=1)
    seed: int = 0
    max_continuations: int = Field(default=5, ge=0)
    max_cycle_repair_rounds: int = Field(default=3, ge=0)
    recover_context: bool = True
    lean_topic_filter: bool = False
    mathlib_root: Path | None = None
    parsing: ModelConfig = ModelConfig(backend="gemini", model="gemini-3.8-flash")
    extraction: ModelConfig = ModelConfig(
        backend="gemini", model="gemini-3.8-flash", temperature=0.0
    )
    questions: ModelConfig = ModelConfig(backend="openai", model="gpt-6.1-sol", effort="high")

    @model_validator(mode="after")
    def valid_options(self):
        if not self.tasks or len(set(self.tasks)) != len(self.tasks):
            raise ValueError("Choose one or both distinct supported tasks")
        if self.lean_topic_filter and self.mathlib_root is None:
            raise ValueError("--lean-topic-filter requires --mathlib-root")
        if self.mathlib_root is not None and not self.lean_topic_filter:
            raise ValueError("Enable --lean-topic-filter when supplying --mathlib-root")
        return self


def source_key(paper: Paper) -> str:
    """Filesystem-safe, stable paper ID for a discovered conference record."""
    from papers_to_proof_problems.storage import digest

    prefix = re.sub(r"[^a-z0-9]+", "_", paper.conference.lower()).strip("_")
    return f"{prefix[:60]}_{digest(paper.title)[:12]}"
