import json

import pandas as pd

from autoannotation.autoannotation import sections_with_evidence


def _df(responses):
    return pd.DataFrame({
        "PmcId": [f"PMC{i}" for i in range(len(responses))],
        "PMID": [str(i) for i in range(len(responses))],
        "Response": [json.dumps(r) for r in responses],
    })


EMPTY = {"gene_id": "TcYC6_0013480", "name": "Aurora kinase 1", "function": None,
         "functional_category": None, "drug_susc_impact": None, "essential_in_vitro": None}
FULL = dict(EMPTY, function="Mitotic kinase.", functional_category=["cell cycle"])


def test_empty_sections_are_left_out_of_aggregation():
    # Regression: 142 mostly-empty sections overflowed gemma3:27b's context.
    out = sections_with_evidence(_df([EMPTY, FULL, EMPTY, EMPTY]))
    assert list(out["PmcId"]) == ["PMC1"]


def test_all_empty_keeps_one_so_a_no_evidence_annotation_is_still_made():
    out = sections_with_evidence(_df([EMPTY, EMPTY, EMPTY]))
    assert len(out) == 1


def test_identity_fields_alone_do_not_count_as_evidence():
    only_identity = {"gene_id": "Rv0001", "rv_id": "Rv0001", "name": "dnaA"}
    out = sections_with_evidence(_df([only_identity, FULL]))
    assert list(out["PmcId"]) == ["PMC1"]


def test_empty_frame_passes_through():
    assert len(sections_with_evidence(_df([]))) == 0


def test_evidence_context_keeps_the_no_information_signal():
    from autoannotation.autoannotation import section_evidence_context

    analyzed = _df([EMPTY, FULL, EMPTY, EMPTY])
    analyzed.loc[:, "PmcId"] = ["PMC10", "PMC10", "PMC20", "PMC30"]
    text = section_evidence_context(analyzed, sections_with_evidence(analyzed))
    assert "Paper sections analyzed: 4; sections with any information about this gene: 1" in text
    assert "PMC20, PMC30" in text and "PMC10," not in text


def test_evidence_context_when_nothing_was_found():
    from autoannotation.autoannotation import section_evidence_context

    analyzed = _df([EMPTY, EMPTY])
    text = section_evidence_context(analyzed, sections_with_evidence(analyzed))
    assert "sections with any information about this gene: 0" in text
    assert "No analyzed section contained target information" in text
