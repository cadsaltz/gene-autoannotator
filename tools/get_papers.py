import argparse
from collections import Counter
import csv
import json
import logging
import os
import re
from pathlib import Path

from autoannotation import batch_parse
from autoannotation import gene_names
from autoannotation import http_
from autoannotation import metadata
from autoannotation import organisms
from autoannotation import targets
from autoannotation.pmc import (
    PmcPaperManager,
    DEFAULT_MAX_PAPERS,
    DEFAULT_MAX_RANK,
    DEFAULT_MIN_PAPERS,
    DEFAULT_MIN_SCORE,
    DEFAULT_TARGET_RELEVANCE,
)

# Batch ranking stays well under NCBI's 10 req/s API-key limit.
BATCH_COOLDOWN_SECONDS = 0.25
RANKING_CSV_FIELDS = (
    "locus",
    "name",
    "paper_count",
    "locus_papers",
    "name_papers",
    "name_only_papers",
    "total_cumulative_relevance",
    "score_sum",
    "error",
)
_LOCUS_LIKE_NAME = re.compile(
    r"(?i)^(?:tb927\.\d+\.\d+|tb\d{2}\.|tb\d+\.\S+)$"
)
_TBRUCEI_LOCUS = re.compile(r"(?i)^tb927\.(\d+)\.(\d+)$")
_TBRUCEI_OLD_LOCUS = re.compile(r"(?i)^tb(\d{2})\.[\w.]+$")
log = logging.getLogger(__name__)

# Diagnostic CLI for literature retrieval and ranking. Use this before changing
# relevance weights or organism patterns because it shows why papers would be
# selected without spending time on LLM inference.

def summarize_ranked_records(records):
    scores = [record.score for record in records]
    retrieval_sources = Counter(
        source
        for record in records
        for source in record.retrieval_sources
    )
    warnings = Counter(
        warning
        for record in records
        for warning in record.warnings
    )

    if not scores:
        score_summary = {
            "min": 0.0,
            "max": 0.0,
            "mean": 0.0,
            "median": 0.0,
            "above_0_75": 0,
            "above_0_50": 0,
            "above_0_25": 0,
            "below_0_10": 0,
        }
    else:
        sorted_scores = sorted(scores)
        middle = len(sorted_scores) // 2
        if len(sorted_scores) % 2 == 0:
            median = (sorted_scores[middle - 1] + sorted_scores[middle]) / 2
        else:
            median = sorted_scores[middle]

        score_summary = {
            "min": round(min(scores), 3),
            "max": round(max(scores), 3),
            "mean": round(sum(scores) / len(scores), 3),
            "median": round(median, 3),
            "above_0_75": sum(score >= 0.75 for score in scores),
            "above_0_50": sum(score >= 0.50 for score in scores),
            "above_0_25": sum(score >= 0.25 for score in scores),
            "below_0_10": sum(score < 0.10 for score in scores),
        }

    return {
        "total": len(records),
        "retrieval_sources": dict(retrieval_sources),
        "warnings": dict(warnings),
        "score": score_summary,
    }

def relevance_record_to_dict(record):
    return {
        "pmc_id": record.pmc_id,
        "pmid": record.pmid,
        "score": record.score,
        "retrieval_sources": record.retrieval_sources,
        "title": record.title,
        "year": record.year,
        "section_hits": record.section_hits,
        "evidence_flags": record.evidence_flags,
        "score_components": record.score_components,
        "warnings": record.warnings,
    }

def format_record(record):
    sources = ",".join(record.retrieval_sources) or "unknown"
    warnings = ",".join(record.warnings) or "none"
    top_components = sorted(
        record.score_components.items(),
        key=lambda item: abs(item[1]),
        reverse=True,
    )[:5]
    components = ", ".join(f"{key}={value:+.3f}" for key, value in top_components)

    return "\n".join([
        f"PMC{record.pmc_id} | PMID {record.pmid or 'unknown'} | score {record.score:.3f}",
        f"  year: {record.year or 'unknown'} | sources: {sources} | warnings: {warnings}",
        f"  title: {record.title or '[missing title]'}",
        f"  top components: {components or 'none'}",
    ])

def print_summary(summary):
    print(f"Count: {summary['total']}")
    print("Retrieval sources:")
    for source, count in sorted(summary["retrieval_sources"].items()):
        print(f"  {source}: {count}")

    score = summary["score"]
    print("Score distribution:")
    print(f"  min/max: {score['min']:.3f}/{score['max']:.3f}")
    print(f"  mean/median: {score['mean']:.3f}/{score['median']:.3f}")
    print(f"  >=0.75: {score['above_0_75']}")
    print(f"  >=0.50: {score['above_0_50']}")
    print(f"  >=0.25: {score['above_0_25']}")
    print(f"  <0.10: {score['below_0_10']}")

    if summary["warnings"]:
        print("Warnings:")
        for warning, count in sorted(summary["warnings"].items()):
            print(f"  {warning}: {count}")

def load_locus_name_entries(path):
    text = Path(path).read_text(encoding="utf8")
    parsed = batch_parse.parse_batch_text(text)
    entries = []
    for item in parsed:
        if "locus" in item or "name" in item:
            entries.append({
                "locus": item.get("locus"),
                "name": item.get("name") or None,
            })
        else:
            entries.append({
                "locus": item.get("input"),
                "name": None,
            })
    return entries


def rank_gene_rows(rows):
    return sorted(
        rows,
        key=lambda row: (-int(row.get("paper_count") or 0), str(row.get("locus") or "")),
    )


def total_cumulative_relevance(records):
    return metadata.compute_cumulative_relevance(records)


def summarize_pmc_sources(sources):
    paper_count = len(sources)
    locus_papers = sum(1 for tags in sources.values() if "locus" in tags)
    name_papers = sum(1 for tags in sources.values() if "name" in tags)
    name_only_papers = sum(1 for tags in sources.values() if set(tags) == {"name"})
    return {
        "paper_count": paper_count,
        "locus_papers": locus_papers,
        "name_papers": name_papers,
        "name_only_papers": name_only_papers,
    }


def load_completed_loci(checkpoint_path):
    path = Path(checkpoint_path)
    if not path.exists():
        return set()
    done = set()
    with path.open(encoding="utf8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            payload = json.loads(line)
            locus = payload.get("locus")
            if locus:
                done.add(locus)
    return done


def append_checkpoint_row(checkpoint_path, row):
    path = Path(checkpoint_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


def load_checkpoint_rows(checkpoint_path):
    path = Path(checkpoint_path)
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def write_ranking_csv(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=RANKING_CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rank_gene_rows(rows):
            writer.writerow({
                field: "" if row.get(field) is None else row.get(field)
                for field in RANKING_CSV_FIELDS
            })


def extract_uniprot_gene_name(gene_names_value):
    if not gene_names_value:
        return None
    for token in str(gene_names_value).split():
        if _LOCUS_LIKE_NAME.match(token):
            continue
        return token
    return None


def normalize_tbrucei_locus(value):
    if not value:
        return None
    text = str(value).strip()
    match = _TBRUCEI_LOCUS.fullmatch(text)
    if match:
        return f"Tb927.{match.group(1)}.{match.group(2)}"
    if "rRNA" in text or "snoRNA" in text:
        return None
    old = _TBRUCEI_OLD_LOCUS.fullmatch(text)
    if old:
        return "Tb" + text[2:]
    return None


def configure_batch_ncbi_throttle(cooldown_seconds=BATCH_COOLDOWN_SECONDS):
    key = http_.resolve_ncbi_api_key()
    if not key:
        raise SystemExit(
            "NCBI_API_KEY is required for batch ranking. "
            "Set it in worker.env or export NCBI_API_KEY before running."
        )
    os.environ.setdefault("AUTOANNOTATION_HTTP_COOLDOWN_SEC", str(cooldown_seconds))
    return key


def rank_one_gene(manager, locus, name, score_relevance=False):
    search_name = name if name and name != locus else None
    sources = manager.get_pmc_id_sources(locus, search_name)
    row = {
        "locus": locus,
        "name": name or "",
        **summarize_pmc_sources(sources),
        "total_cumulative_relevance": None,
        "score_sum": None,
        "error": None,
    }
    if not score_relevance:
        return row

    records = [
        manager.score_paper_relevance(pmc_id, locus, search_name, tags)
        for pmc_id, tags in sources.items()
    ]
    records = sorted(records, key=lambda record: record.score, reverse=True)
    row["total_cumulative_relevance"] = round(total_cumulative_relevance(records), 3)
    row["score_sum"] = round(sum(record.score for record in records), 3)
    return row


def run_batch_ranking(
    *,
    genes_file,
    rank_out,
    profile_id,
    cache_dir,
    checkpoint_path=None,
    score_relevance=False,
    limit=None,
    cooldown_seconds=BATCH_COOLDOWN_SECONDS,
):
    configure_batch_ncbi_throttle(cooldown_seconds)
    logging.getLogger("autoannotation.pmc").setLevel(logging.INFO)
    logging.getLogger("autoannotation.http_").setLevel(logging.INFO)
    profile = organisms.resolve_profile(profile_id)
    manager = PmcPaperManager(cache_dir, organism_profile=profile)
    entries = load_locus_name_entries(genes_file)
    if limit is not None:
        entries = entries[:limit]

    checkpoint_path = Path(checkpoint_path) if checkpoint_path else Path(str(rank_out) + ".checkpoint.jsonl")
    completed = load_completed_loci(checkpoint_path)
    rows = load_checkpoint_rows(checkpoint_path)
    pending = [entry for entry in entries if entry.get("locus") not in completed]
    log.info(
        "Batch ranking %s genes (%s already checkpointed, %s pending) at <= %.2f req/s",
        len(entries),
        len(completed),
        len(pending),
        1.0 / cooldown_seconds if cooldown_seconds else float("inf"),
    )

    for index, entry in enumerate(pending, start=1):
        locus = entry.get("locus")
        name = entry.get("name")
        try:
            row = rank_one_gene(manager, locus, name, score_relevance=score_relevance)
        except Exception as exc:
            log.exception("Failed ranking %s; will retry on resume", locus)
            print(f"ERROR {locus}: {exc}", flush=True)
            continue
        rows.append(row)
        append_checkpoint_row(checkpoint_path, row)
        print(
            f"[{index}/{len(pending)}] {locus}\t{name or ''}\tpapers={row['paper_count']}"
            f"\tlocus={row['locus_papers']}\tname={row['name_papers']}"
            f"\tname_only={row['name_only_papers']}",
            flush=True,
        )
        if index % 25 == 0:
            write_ranking_csv(rank_out, rows)

    write_ranking_csv(rank_out, rows)
    print(f"Wrote ranking for {len(rows)} genes to {rank_out}", flush=True)
    return rows


def _resolve_target_from_args(args, parser):
    locus = args.locus or args.gene
    if args.profile and args.organism:
        parser.error("use either --profile or --organism, not both")
    profile = args.profile
    if profile is None and args.organism is None:
        profile = "mtb-h37rv"
    try:
        target = targets.resolve_annotation_target(
            profile_identifier=profile,
            organism_identifier=args.organism,
            strain_identifier=args.strain,
            locus=locus,
            name=args.name,
            gene_name_cache_dir=args.gene_name_cache,
            allow_online_name_lookup=not args.no_online_name_lookup,
        )
    except ValueError as exc:
        parser.error(str(exc))

    gene_name_source = target.gene_name_source
    gene_name_source_detail = target.gene_name_source_detail
    gene_name_confidence = target.gene_name_confidence
    gene_name_aliases = target.gene_name_aliases
    gene_name_candidates = target.gene_name_candidates
    gene_name_warnings = target.gene_name_warnings
    resolved_name = target.resolved_name

    if target.submitted_name is not None:
        gene_name_source = gene_name_source or "supplied"
        gene_name_source_detail = gene_name_source_detail or "supplied argument"
        gene_name_confidence = gene_name_confidence or "curator_supplied"
        if args.cache_supplied_name and target.resolved_locus is not None and resolved_name:
            gene_names.cache_supplied_gene_name(
                target.profile,
                target.resolved_locus,
                resolved_name,
                cache_dir=args.gene_name_cache,
            )
    elif args.refresh_gene_name_cache and target.resolved_locus is not None:
        lookup_result = gene_names.resolve_gene_name(
            target.profile,
            target.resolved_locus,
            cache_dir=args.gene_name_cache,
            allow_online_lookup=not args.no_online_name_lookup,
            refresh_cache=True,
        )
        resolved_name = lookup_result.gene_name
        gene_name_source = lookup_result.source
        gene_name_source_detail = lookup_result.source_detail
        gene_name_confidence = lookup_result.confidence
        gene_name_aliases = list(lookup_result.aliases)
        gene_name_candidates = list(lookup_result.candidates)
        gene_name_warnings = list(lookup_result.warnings)

    return {
        "target": target,
        "gene": target.resolved_locus,
        "name": resolved_name,
        "gene_name_source": gene_name_source,
        "gene_name_source_detail": gene_name_source_detail,
        "gene_name_confidence": gene_name_confidence,
        "gene_name_aliases": gene_name_aliases,
        "gene_name_candidates": gene_name_candidates,
        "gene_name_warnings": gene_name_warnings,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Fetch and rank PMC papers for a gene target"
    )
    parser.add_argument("gene", nargs="?", help="Legacy gene locus shorthand (e.g. Rv0001)")
    parser.add_argument("--profile", help="Configured organism profile, e.g. mtb-h37rv")
    parser.add_argument("--organism", help="Organism/species name or synonym")
    parser.add_argument("--strain", help="Optional strain/isolate/reference name or synonym")
    parser.add_argument("--locus", help="Gene locus to fetch papers for")
    parser.add_argument("--name", help="Optional gene name/symbol for name-based retrieval")
    parser.add_argument("--cache", default="./.cache")
    parser.add_argument(
        "--gene-name-cache",
        default=gene_names.DEFAULT_GENE_NAME_CACHE_DIR,
        help="Directory for cached locus-to-gene-name records",
    )
    parser.add_argument(
        "--no-online-name-lookup",
        action="store_true",
        help="Disable NCBI/UniProt gene-name lookup before paper retrieval",
    )
    parser.add_argument(
        "--refresh-gene-name-cache",
        action="store_true",
        help="Ignore cached online gene-name records and refresh from online sources",
    )
    parser.add_argument(
        "--cache-supplied-name",
        action="store_true",
        help="Write --name into the gene-name cache as a manual curated record",
    )
    parser.add_argument("--top", type=int, default=10, help="Number of top ranked papers to print")
    parser.add_argument("--bottom", type=int, default=5, help="Number of bottom ranked papers to print")
    parser.add_argument("--target-relevance", type=float, default=DEFAULT_TARGET_RELEVANCE)
    parser.add_argument("--min-score", type=float, default=DEFAULT_MIN_SCORE)
    parser.add_argument("--min-papers", type=int, default=DEFAULT_MIN_PAPERS)
    parser.add_argument("--max-papers", type=int, default=DEFAULT_MAX_PAPERS)
    parser.add_argument("--max-rank", type=int, default=DEFAULT_MAX_RANK)
    parser.add_argument("--json-out", help="Optional path for full ranked relevance JSON")
    parser.add_argument(
        "--genes-file",
        help="CSV/TSV of locus,name pairs to rank with the production paper search",
    )
    parser.add_argument("--rank-out", help="CSV path for batch ranking output")
    parser.add_argument(
        "--checkpoint",
        help="JSONL checkpoint path for resume (default: <rank-out>.checkpoint.jsonl)",
    )
    parser.add_argument(
        "--score-relevance",
        action="store_true",
        help=(
            "Download and score every retrieved paper, then report total "
            "cumulative relevance of all n papers. Default batch mode is "
            "search counts only."
        ),
    )
    parser.add_argument("--limit", type=int, help="Rank only the first N genes from --genes-file")
    parser.add_argument(
        "--cooldown",
        type=float,
        default=BATCH_COOLDOWN_SECONDS,
        help="Seconds between NCBI requests (default 0.25 = 4 req/s)",
    )

    args = parser.parse_args(argv)
    if args.genes_file:
        if not args.rank_out:
            parser.error("--rank-out is required with --genes-file")
        profile_id = args.profile
        if profile_id is None and args.organism is None:
            parser.error("batch ranking requires --profile (e.g. tbrucei-treu927)")
        if args.organism and not profile_id:
            parser.error("batch ranking requires --profile rather than --organism")
        return run_batch_ranking(
            genes_file=args.genes_file,
            rank_out=args.rank_out,
            profile_id=profile_id,
            cache_dir=args.cache,
            checkpoint_path=args.checkpoint,
            score_relevance=args.score_relevance,
            limit=args.limit,
            cooldown_seconds=args.cooldown,
        )

    context = _resolve_target_from_args(args, parser)
    target = context["target"]
    gene = context["gene"]
    name = context["name"]

    manager = PmcPaperManager(args.cache, organism_profile=target.profile)
    ranked_records = manager.get_ranked_papers(gene, name)
    summary = summarize_ranked_records(ranked_records)
    selection = manager.select_relevance_records(
        ranked_records,
        target_relevance=args.target_relevance,
        min_score=args.min_score,
        max_rank=args.max_rank,
        min_papers=args.min_papers,
        max_papers=args.max_papers,
    )
    selected = selection.selected_records
    cumulative = selection.cumulative_relevance

    print(f"\n\nProfile: {target.profile.profile_id}")
    print(f"Organism: {target.profile.canonical_name}")
    print(f"Gene: {gene}")
    print(f"Name: {name}")
    print(f"Name source: {context['gene_name_source']}")
    if context["gene_name_source_detail"]:
        print(f"Name source detail: {context['gene_name_source_detail']}")
    if context["gene_name_candidates"]:
        print("Name candidates:", ", ".join(context["gene_name_candidates"]))
    print_summary(summary)

    print(f"\nTop {args.top} PMC papers by relevance:")
    for record in ranked_records[:args.top]:
        print(format_record(record))

    print(f"\nBottom {args.bottom} PMC papers by relevance:")
    for record in ranked_records[-args.bottom:]:
        print(format_record(record))

    print("\nCumulative relevance simulation:")
    print(f"  selection mode: {selection.selection_mode}")
    print(f"  eligible papers: {selection.eligible_count}")
    print(f"  target relevance: {args.target_relevance:.3f}")
    print(f"  min papers: {args.min_papers}")
    print(f"  max papers: {args.max_papers}")
    print(f"  min score: {args.min_score:.3f}")
    print(f"  max rank: {args.max_rank}")
    print(f"  selected papers: {len(selected)}")
    print(f"  cumulative relevance: {cumulative:.3f}")
    print("  selected PMC IDs:", ", ".join(f"PMC{record.pmc_id}" for record in selected))

    if args.json_out:
        with open(args.json_out, "w", encoding="utf8") as output_file:
            # JSON output keeps full per-paper evidence so ranking changes can
            # be compared across runs or reviewed without scraping console text.
            json.dump(
                {
                    "gene": gene,
                    "name": name,
                    "gene_name_source": context["gene_name_source"],
                    "gene_name_source_detail": context["gene_name_source_detail"],
                    "gene_name_candidates": context["gene_name_candidates"],
                    "gene_name_confidence": context["gene_name_confidence"],
                    "gene_name_aliases": context["gene_name_aliases"],
                    "gene_name_warnings": context["gene_name_warnings"],
                    **target.to_preflight_dict(),
                    "summary": summary,
                    "ranked_records": [
                        relevance_record_to_dict(record)
                        for record in ranked_records
                    ],
                },
                output_file,
                indent=2,
            )
        print(f"\nWrote ranked relevance data to {args.json_out}")

    return {
        "gene": gene,
        "name": name,
        "primary_identifier": target.primary_identifier,
        "gene_name_source": context["gene_name_source"],
        "gene_name_source_detail": context["gene_name_source_detail"],
        "gene_name_candidates": context["gene_name_candidates"],
        "profile_id": target.profile.profile_id,
        "canonical_name": target.profile.canonical_name,
        "species_name": target.profile.species_name,
        "strain": target.profile.strain,
        "summary": summary,
        "ranked_records": ranked_records,
        "selection": selection,
    }

if __name__ == "__main__":
    main()