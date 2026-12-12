#!/usr/bin/env bash
# deploy/scripts/download_go_basic_obo.sh -- writes data/go-basic.obo at the repo root.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
mkdir -p data
curl -L -o data/go-basic.obo http://purl.obolibrary.org/obo/go/go-basic.obo
echo "Wrote data/go-basic.obo"
