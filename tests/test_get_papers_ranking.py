import json
from pathlib import Path

import pytest

from tools import get_papers
from autoannotation.pmc import RelevanceRecord


def _record(pmc_id, score):
    return RelevanceRecord(
        pmc_id=str(pmc_id),
        pmid=None,
        score=score,
        retrieval_sources=["locus"],
        title=f"Paper {pmc_id}",
        year=2020,
        section_hits={},
        evidence_flags={},
        score_components={},
        warnings=[],
    )


def test_load_locus_name_entries_from_two_column_csv(tmp_path):
    path = tmp_path / "genes.csv"
    path.write_text("locus,name\nTb927.1.100,pgk\nTb927.1.110,\n", encoding="utf8")

    entries = get_papers.load_locus_name_entries(path)

    assert entries == [
        {"locus": "Tb927.1.100", "name": "pgk"},
        {"locus": "Tb927.1.110", "name": None},
    ]


def test_rank_rows_sorts_by_paper_count_then_locus():
    rows = [
        {"locus": "Tb927.1.200", "name": "b", "paper_count": 3},
        {"locus": "Tb927.1.110", "name": "a", "paper_count": 10},
        {"locus": "Tb927.1.100", "name": "c", "paper_count": 10},
    ]

    ranked = get_papers.rank_gene_rows(rows)

    assert [row["locus"] for row in ranked] == [
        "Tb927.1.100",
        "Tb927.1.110",
        "Tb927.1.200",
    ]


def test_total_cumulative_relevance_includes_all_papers_not_capped_at_nine():
    records = [_record(index, 0.8) for index in range(25)]

    total = get_papers.total_cumulative_relevance(records)

    assert total > 9.0
    assert total == pytest.approx(get_papers.total_cumulative_relevance(records))


def test_summarize_pmc_sources_splits_locus_and_name_hits():
    sources = {
        "1": {"locus"},
        "2": {"name"},
        "3": {"locus", "name"},
    }

    summary = get_papers.summarize_pmc_sources(sources)

    assert summary == {
        "paper_count": 3,
        "locus_papers": 2,
        "name_papers": 2,
        "name_only_papers": 1,
    }


def test_checkpoint_skips_completed_loci(tmp_path):
    checkpoint = tmp_path / "done.jsonl"
    checkpoint.write_text(
        json.dumps({"locus": "Tb927.1.100", "paper_count": 4}) + "\n",
        encoding="utf8",
    )

    done = get_papers.load_completed_loci(checkpoint)

    assert done == {"Tb927.1.100"}


def test_write_ranking_csv_includes_requested_columns(tmp_path):
    path = tmp_path / "rank.csv"
    rows = [
        {
            "locus": "Tb927.1.100",
            "name": "pgk",
            "paper_count": 4,
            "locus_papers": 3,
            "name_papers": 2,
            "name_only_papers": 1,
            "total_cumulative_relevance": 12.5,
            "score_sum": 3.2,
        }
    ]

    get_papers.write_ranking_csv(path, rows)
    text = path.read_text(encoding="utf8")

    assert "locus,name,paper_count" in text
    assert "total_cumulative_relevance" in text
    assert "Tb927.1.100,pgk,4" in text


def test_extract_uniprot_gene_name_ignores_locus_tokens():
    assert get_papers.extract_uniprot_gene_name("REL1 MP52 Tb09.160.2970") == "REL1"
    assert get_papers.extract_uniprot_gene_name("Tb927.7.4160") is None
    assert get_papers.extract_uniprot_gene_name("ELO3 Tb07.5F10.400 Tb927.7.4160") == "ELO3"


def test_normalize_tbrucei_locus():
    assert get_papers.normalize_tbrucei_locus("TB927.1.05") == "Tb927.1.05"
    assert get_papers.normalize_tbrucei_locus("Tb927.1.100") == "Tb927.1.100"
    assert get_papers.normalize_tbrucei_locus("Tb09.354.0020") == "Tb09.354.0020"
    assert get_papers.normalize_tbrucei_locus("Tb10.6k15.0990") == "Tb10.6k15.0990"
    assert get_papers.normalize_tbrucei_locus("not-a-locus") is None
    assert get_papers.normalize_tbrucei_locus("TB927_01.rRNA.1") is None
