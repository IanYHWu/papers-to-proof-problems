import asyncio

from papers_to_proof_problems.figures import extract_figures_from_markdown
from papers_to_proof_problems.graph.pipeline import build_dag
from papers_to_proof_problems.models import PipelineConfig
from papers_to_proof_problems.storage import Checkpoints


def test_figure_descriptions_remain_in_dag_extraction_context(tmp_path, client):
    path = tmp_path / "paper.md"
    path.write_text(
        "# Proof\n![Figure 1: A commuting diagram](figures/figure_1.png)\n"
        "<!-- Figure 1 description: The two compositions coincide. -->\n"
    )
    figures = extract_figures_from_markdown(path)
    assert figures[0]["description"] == "The two compositions coincide."
    asyncio.run(
        build_dag(
            path.read_text(),
            "https://example.org/paper",
            client,
            Checkpoints(tmp_path / "stages"),
            figures=figures,
        )
    )
    extraction = next(prompt for name, prompt in client.calls if name == "DAG")
    assert "A commuting diagram" in extraction
    assert "figure_refs" in extraction and "The two compositions coincide." in extraction


def test_stage_temperature_defaults_match_the_production_pipeline():
    config = PipelineConfig()
    assert config.parsing.temperature == 0.2
    assert config.extraction.temperature == 0.0
    assert config.questions.temperature == 0.2
