import json

from autoannotation import organisms
from autoannotation.llms import LlmHandler


def _stamped(gene_id, name):
    return json.dumps({
        "gene_id": gene_id,
        "name": name,
        "function": "Mitotic kinase.",
        "functional_category": None,
    })


def test_supplied_name_with_spaces_passes_when_gene_is_expected():
    # Regression: tcruzi-y jobs named "Aurora kinase 1" / "Polo-like kinase"
    # had every section rejected, so aggregation never ran.
    profile = organisms.resolve_profile("tcruzi-y")
    for name in ("Aurora kinase 1", "Polo-like kinase"):
        assert LlmHandler.json_regex_filter(
            _stamped("TcYC6_0047790", name),
            organism_profile=profile,
            expected_gene="TcYC6_0047790",
        )


def test_expected_gene_still_rejects_wrong_locus_and_empty_name():
    profile = organisms.resolve_profile("tcruzi-y")
    assert not LlmHandler.json_regex_filter(
        _stamped("TcYC6_0000001", "Aurora kinase 1"),
        organism_profile=profile,
        expected_gene="TcYC6_0047790",
    )
    assert not LlmHandler.json_regex_filter(
        _stamped("TcYC6_0047790", "  "),
        organism_profile=profile,
        expected_gene="TcYC6_0047790",
    )


def test_name_only_jobs_keep_symbol_pattern_for_model_names():
    profile = organisms.resolve_profile("tcruzi-y")
    assert LlmHandler.json_regex_filter(
        _stamped("TcYC6_0047790", "PLK"), organism_profile=profile,
    )
    assert not LlmHandler.json_regex_filter(
        _stamped("TcYC6_0047790", "made up words"), organism_profile=profile,
    )
