#!/usr/bin/env python3
"""Build a locus,name list for Trypanosoma brucei TREU927.

Uses NCBI RefSeq feature table GCF_000002445.2 (no E-utilities) plus UniProt
gene symbols when they are distinct from locus IDs. This is a one-time catalog
download, not the PubMed ranking run.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import re
import sys
from pathlib import Path
from urllib.request import urlopen

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.get_papers import extract_uniprot_gene_name, normalize_tbrucei_locus

NCBI_FEATURE_TABLE_URL = (
    "https://ftp.ncbi.nlm.nih.gov/genomes/refseq/protozoa/Trypanosoma_brucei/"
    "latest_assembly_versions/GCF_000002445.2_ASM244v1/"
    "GCF_000002445.2_ASM244v1_feature_table.txt.gz"
)
UNIPROT_STREAM_URL = (
    "https://rest.uniprot.org/uniprotkb/stream"
    "?query=%28proteome%3AUP000008524%29"
    "&format=tsv&fields=accession,gene_names"
)
_OLD_LOCUS_TAG = re.compile(r"old_locus_tag=([^;]+)")

PROTEIN_CLASSES = frozenset({"protein_coding", "pseudogene"})


def _download(url):
    with urlopen(url, timeout=120) as response:
        return response.read()


def parse_ncbi_feature_table(text, *, classes=None):
    genes = []
    seen = set()
    for raw_line in text.splitlines():
        if not raw_line or raw_line.startswith("#"):
            continue
        fields = raw_line.split("\t")
        if len(fields) < 17 or fields[0] != "gene":
            continue
        feature_class = fields[1]
        if classes is not None and feature_class not in classes:
            continue
        attributes = fields[19] if len(fields) > 19 else ""
        old_match = _OLD_LOCUS_TAG.search(attributes)
        locus = normalize_tbrucei_locus(old_match.group(1) if old_match else fields[16])
        if locus is None:
            locus = normalize_tbrucei_locus(fields[16])
        if locus is None or locus in seen:
            continue
        seen.add(locus)
        symbol = (fields[14] or "").strip()
        name = None
        if symbol and normalize_tbrucei_locus(symbol) is None:
            name = symbol
        genes.append({"locus": locus, "name": name, "class": feature_class})
    return genes


def parse_uniprot_name_map(text):
    names = {}
    handle = io.StringIO(text)
    reader = csv.DictReader(handle, delimiter="\t")
    for row in reader:
        gene_names = row.get("Gene Names") or row.get("gene_names") or ""
        extracted = extract_uniprot_gene_name(gene_names)
        if not extracted:
            continue
        for token in str(gene_names).split():
            locus = normalize_tbrucei_locus(token)
            if locus and locus not in names:
                names[locus] = extracted
    return names


def build_gene_rows(feature_table_text, uniprot_text=None, *, include_all_genes=True):
    classes = None if include_all_genes else PROTEIN_CLASSES
    genes = parse_ncbi_feature_table(feature_table_text, classes=classes)
    names = parse_uniprot_name_map(uniprot_text) if uniprot_text else {}
    rows = []
    named = 0
    for gene in genes:
        name = gene["name"] or names.get(gene["locus"])
        if name:
            named += 1
        rows.append({"locus": gene["locus"], "name": name or ""})
    return rows, named


def write_gene_list(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=("locus", "name"))
        writer.writeheader()
        writer.writerows(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        default="data/tbrucei_treu927_genes.csv",
        help="Output CSV path (locus,name)",
    )
    parser.add_argument(
        "--protein-coding-only",
        action="store_true",
        help="Keep protein_coding and pseudogene rows only",
    )
    parser.add_argument(
        "--skip-uniprot",
        action="store_true",
        help="Do not overlay UniProt gene symbols",
    )
    args = parser.parse_args(argv)

    print(f"Downloading NCBI feature table from {NCBI_FEATURE_TABLE_URL}")
    feature_bytes = _download(NCBI_FEATURE_TABLE_URL)
    feature_text = gzip.decompress(feature_bytes).decode("utf8")

    uniprot_text = None
    if not args.skip_uniprot:
        print("Downloading UniProt TREU927 gene names")
        uniprot_text = _download(UNIPROT_STREAM_URL).decode("utf8")

    rows, named = build_gene_rows(
        feature_text,
        uniprot_text,
        include_all_genes=not args.protein_coding_only,
    )
    write_gene_list(args.output, rows)
    print(f"Wrote {len(rows)} genes ({named} with names) to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
