#!/usr/bin/env bash
# Rank T. brucei TREU927 genes by production PMC search hit counts.
# Search-only by default. Do not pass --score-relevance for the full 11k run.
set -euo pipefail

REPO="${REPO:-/home/caden/sch/gene-autoannotator}"
PYTHON="${PYTHON:-/home/caden/venv/bin/python}"
GENES="${GENES:-$REPO/data/tbrucei_treu927_genes.csv}"
OUT_DIR="${OUT_DIR:-$REPO/data/tbrucei_paper_ranking}"
OUT="${OUT:-$OUT_DIR/tbrucei_paper_ranking.csv}"
CHECKPOINT="${CHECKPOINT:-$OUT.checkpoint.jsonl}"
COOLDOWN="${COOLDOWN:-0.25}"
LIMIT_ARGS=()
if [[ -n "${LIMIT:-}" ]]; then
  LIMIT_ARGS=(--limit "$LIMIT")
fi

cd "$REPO"
mkdir -p "$OUT_DIR"

if [[ -f "$REPO/worker.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$REPO/worker.env"
  set +a
fi

if [[ -z "${NCBI_API_KEY:-}" && -z "${ENTREZ_API_KEY:-}" ]]; then
  echo "NCBI_API_KEY is not set. Refusing to start." >&2
  exit 1
fi

echo "Using $PYTHON"
echo "Genes: $GENES"
echo "Output: $OUT"
echo "Checkpoint: $CHECKPOINT"
echo "Cooldown: ${COOLDOWN}s"
"$PYTHON" -c "from autoannotation.http_ import resolve_ncbi_api_key; assert resolve_ncbi_api_key(), 'NCBI API key not visible to Python'"

exec "$PYTHON" -m tools.get_papers \
  --profile tbrucei-treu927 \
  --genes-file "$GENES" \
  --rank-out "$OUT" \
  --checkpoint "$CHECKPOINT" \
  --cache "$REPO/.cache" \
  --cooldown "$COOLDOWN" \
  "${LIMIT_ARGS[@]}" \
  "$@"
