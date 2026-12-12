# tools/

Programs related to the annotation pipeline that are **not** part of the prod
pipeline (frontend → backend → dispatcher → worker). Run them from the repo
root as modules so `autoannotation` and friends are importable:

| Tool | What it does | Run |
|---|---|---|
| `get_papers.py` | Paper retrieval/ranking diagnostic (no LLM); batch ranking mode for gene lists | `python -m tools.get_papers --profile mtb-h37rv --locus Rv0001` |
| `run_pipeline.py` | MTB benchmark harness; appends scores to `pipeline_scores.jsonl` | `python -m tools.run_pipeline` |
| `compareannotations/` | Score generated vs trusted annotation JSON | `python -m tools.compareannotations trusted.json generated.json` |
| `annotationxlsx/` | Write generated annotations + TriTrypDB sheets into one `.xlsx` | `python -m tools.annotationxlsx json --input results.zip --workbook out.xlsx` |
| `orthologs/` | Ortholog retrieval diagnostics (no LLM) | `python -m tools.orthologs.ortholog_paper_counts Rv0001` |
| `tbrucei/` | Build the TREU927 gene list, rank genes by paper count, build the ≥10-paper bench batch | `python -m tools.tbrucei.build_gene_list`, `tools/tbrucei/run_paper_ranking.sh` |

Ops scripts for deployments (smoke test, GO ontology download, Mongo
redaction, memory profiling) live in `deploy/scripts/`.
