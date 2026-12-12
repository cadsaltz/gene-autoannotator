import os

import cloudscraper

from autoannotation import gene_names
from autoannotation.papers import PaperManager


def test_init_dir_tolerates_dir_created_by_another_job(tmp_path, monkeypatch):
    target = tmp_path / "abstracts"
    target.mkdir()
    # Simulate the race: our isdir check runs just before another job's makedirs.
    real_isdir = os.path.isdir
    calls = []

    def racy_isdir(path):
        calls.append(path)
        return False if len(calls) == 1 else real_isdir(path)

    monkeypatch.setattr(os.path, "isdir", racy_isdir)
    assert PaperManager.init_dir(str(target), "abstract dir") == str(target)


def test_prepare_cache_dir_creates_full_layout(tmp_path):
    root = tmp_path / "cache"
    PaperManager.prepare_cache_dir(str(root))
    for sub in ("abstracts", "discussion", "fulltxt", "methods", "parsed", "results"):
        assert (root / sub).is_dir()
    PaperManager.prepare_cache_dir(str(root))  # idempotent


def test_name_lookups_default_to_cloudscraper_session():
    assert isinstance(gene_names.NcbiGeneSource().session, cloudscraper.CloudScraper)
    assert isinstance(gene_names.UniProtSource().session, cloudscraper.CloudScraper)
