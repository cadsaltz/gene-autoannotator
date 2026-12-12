# Gene Autoannotator

Work-in-progress tooling for generating literature-backed gene annotation drafts. The project combines a Python annotation pipeline, local file-backed organism profiles, a FastAPI job queue, a Next.js review UI, and comparison scripts for benchmarking generated JSON against trusted annotations.

Generated annotations are curator aids, not curated truth. The pipeline tries to expose evidence, paper selection, unknown fields, and limitations so a human can review the result.

## What It Does

1. Resolve a local saved or custom/ad hoc organism profile.
2. Resolve an annotation target from a supplied gene name, locus, or both.
3. Resolve a gene name from a supplied value, profile table, local cache, NCBI Gene, UniProt, or locus fallback.
4. Query PubMed Central by locus and, when available, gene name.
5. Download/cache PMC XML and extract abstract, results, and discussion text.
6. Score and select papers with organism/gene relevance rules.
7. Ask three Ollama models for section-level JSON summaries.
8. Ask a consensus model to reconcile each section.
9. Filter malformed or wrong-locus JSON.
10. Ask an aggregation model for the final gene-level annotation.
11. Attach metadata about paper selection, quality flags, field coverage, timings, and gene-name provenance.

Main generated fields are `gene_id`, `name`, `function`, `functional_category`, `drug_susc_impact`, `infection_impact`, `essential_in_vitro`, `essential_in_vivo`, `annotation_notes`, and `annotation_metadata`.

## Repo Map

Prod annotation pipeline (top-level so Docker, Slurm, and systemd paths stay stable):

- `autoannotation/`: core Python pipeline, organism profiles, PMC retrieval, LLM prompts, metadata, and CLI.
- `goresolve/`: GO term resolution for generated functions.
- `backend/`: FastAPI control plane, SQLite job queue, local JSON organism profiles, optional MongoDB annotation history/search, and pull-based worker API.
- `frontend/`: Next.js UI for job submission, profile management, queue monitoring, and direct MongoDB annotation search/review.
- `dispatcher/`: SCRI/scrontab entry point that peeks at backend queue depth and submits at most one Slurm worker-run at a time.
- `worker/`: Pull-based annotation compute in persistent `serve`, one-shot `run`, and local `bench` modes.
- `shared/`: contracts and helpers shared by backend and worker.
- `deploy/`: Docker images, Compose stack, Slurm/systemd units, ops scripts (`deploy/scripts/`), and worker-bench batches (`deploy/batches/`).
- `data/profiles/`: organism profile JSON. `data/reference/` holds reference tables; `data/tbrucei/` holds the TREU927 gene list and paper ranking.
- `tests/`: mostly deterministic unit/API tests; some model-style tests require local model dependencies.

Related tools and research (not part of the prod pipeline):

- `tools/`: standalone programs that use the pipeline; see [`tools/README.md`](tools/README.md).
- `experiments/`: paper experiments (runners, configs, fixtures, analysis).
- `docs/`: deployment guides, batch formats, and `docs/design/` (historical plans/specs).

Local runtime output (gitignored): `gen_json/` (generated annotations; also the Slurm worker-run default), `.cache/`, `bench_out*/`.

## Web Architecture

One backend owns the durable SQLite queue. It is a control plane only and never
runs production annotation jobs in-process or opens connections to compute
hosts. Persistent laptop workers use `python -m worker serve`; the SCRI
dispatcher periodically peeks at queue depth and submits **at most one** Slurm
allocation at a time. That allocation Apptainer-execs `python -m worker run`,
draining up to `DISPATCHER_MAX_JOBS_PER_WORKER` queued jobs (with concurrent
slots tuned in `worker.run.env`) before exiting. Both worker types initiate
outbound connections and atomically claim from the same backend queue.

The Next.js frontend proxies job and fleet requests to FastAPI. FastAPI writes
completed annotations to MongoDB, while Next.js server routes read MongoDB for
annotation search/review. MongoDB is not the job queue, and organism profiles
remain local JSON files. See
[`docs/deploy-cloud-backend-hpc-dispatcher.md`](docs/deploy-cloud-backend-hpc-dispatcher.md)
for the cloud frontend/backend, MongoDB, SCRI dispatcher, optional laptop, and
rollback deployment path. The production Compose stack (Caddy, split env
files, staging, migration from the Pi stack, update cron) is documented in
[`deploy/README.md`](deploy/README.md). Runbooks:
[launch day](deploy/docs/launch-runbook.md) (with the deployment smoke test,
`deploy/scripts/smoke_test.py`), [data inventory, retention, and
secrets](deploy/docs/data-inventory.md), and [abuse](deploy/docs/abuse-runbook.md).

## Dependencies

Runtime assumptions:

- Python 3.11+ recommended.
- Node.js/npm for the frontend.
- Internet access to NCBI Entrez/PubMed Central and optional UniProt lookup.
- Ollama on each annotation worker (or on the local machine for CLI/comparison workflows) with the configured models available.
- SQLite for job queue state.
- MongoDB optional, used by the backend for annotation history writes and by the Next.js server for annotation search/review reads. Organism profiles are local JSON files (`data/profiles` / `PROFILES_DIR`), not MongoDB.

Python install:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-web.txt
pip install pandas cloudscraper
```

The pinned requirement files may need cleanup as the project settles.

Frontend install:

```bash
cd frontend
npm install
cp .env.example .env.local
```

Ollama defaults (production extraction is gemma4:12b alone; consensus is skipped):

```bash
ollama pull gemma4:12b
ollama pull gemma3:27b
```

For smaller annotation models:

```bash
export AUTOANNOTATION_MODEL_MODE=lite
ollama pull mistral:7b-instruct
ollama pull llama3.2:3b
ollama pull gemma3:4b
ollama pull phi3:3.8b
```

## Configuration

Useful environment variables:

- `AUTOANNOTATION_MODEL_MODE=performance|lite`
- `AUTOANNOTATION_SUMMARY_MODELS=gemma4:12b` (comma-separated; one model skips section consensus)
- `AUTOANNOTATION_CONSENSUS_MODEL=model`
- `AUTOANNOTATION_AGGREGATION_MODEL=model`
- `AUTOANNOTATION_OLLAMA_KEEP_ALIVE=-1` (or `forever`) keeps models loaded indefinitely; `0` (default outside bench) unloads after each call; `5m` keeps warm for five minutes.
- `OLLAMA_HOST=http://host:11434` when Ollama is not local.
- `MONGO_URI` or `MONGODB_URI` to enable annotation history/search. Set it for the FastAPI backend so completed jobs can be saved, and set it in `frontend/.env.local` so Next.js can read stored annotations directly.
- `PROFILES_DIR=data/profiles` for local organism profile JSON storage (default).
- `BACKEND_URL=https://api.example.org` for workers and the dispatcher.
- `BACKEND_API_BASE_URL=http://127.0.0.1:8000` for Next.js proxy/server calls.
- `CORS_ORIGINS` and `CORS_ORIGIN_REGEX` for FastAPI browser access.
- `GO_BASIC_OBO_PATH=data/go-basic.obo` for richer functional-category comparison.

Local/generated assets:

- `.cache/` stores PMC text, parsed sections, LLM responses, and gene-name cache records.
- `gen_json/` stores generated annotation JSON.
- `backend/jobs.sqlite3` stores queued/completed web jobs and is ignored by git.
- `frontend/.env.local` stores Next.js server configuration such as `MONGO_URI` for annotation reads and is ignored by git.
- `data/reference/Mycobacterium_tuberculosis_H37Rv_txt_v5.txt` is the MTB annotation table used for gene-name fixtures.
- `pipeline_scores.jsonl`, `completed_genes.txt`, and `error_log.txt` are local `tools/run_pipeline.py` run artifacts (gitignored).
- `creds/` remains gitignored for any local secrets; it is not required by the benchmark harness.

## Usage

Validate a profile/locus:

```bash
python -m autoannotation.validate --profile mtb-h37rv --locus Rv0001
python -m autoannotation.validate --organism "Trypanosoma cruzi" --strain "CL Brener" --locus TcCLB.503799.4
```

Look up the top KEGG SSDB ortholog for a target gene (same profile/locus resolution as jobs):

```bash
python -m autoannotation.ortholog_lookup --profile mtb-h37rv --locus Rv3407
python -m autoannotation.ortholog_lookup mtb-h37rv Rv3407
```

The profile must define `kegg_organism_code` (e.g. `mtu` for MTB H37Rv). Results are cached under `.cache/orthologs/`.

Annotation targets require a profile or organism plus either a gene name or a
locus. Supplying both improves validation and retrieval; name-only submissions
can proceed when the name becomes the primary identifier or can be resolved to a
locus.

Inspect paper retrieval/ranking:

```bash
python -m tools.get_papers --profile mtb-h37rv --locus Rv0001 --json-out papers_Rv0001.json
```

Generate one annotation from the CLI:

```bash
python -m autoannotation --profile mtb-h37rv --locus Rv0001
python -m autoannotation --profile tcruzi-clbrener --locus TcCLB.503799.4 --name TcUBP1
```

Run the backend (copy `backend.env.example` to `.env` first if you need
worker tokens, MongoDB, or other backend settings):

```bash
cp backend.env.example .env   # optional; edit as needed
uvicorn backend.api:app --host 0.0.0.0 --port 8000
```

Run the frontend:

```bash
cd frontend
npm run dev
```

If developing through SSH port forwarding:

```bash
ssh -L 3000:127.0.0.1:3000 -L 8000:127.0.0.1:8000 user@server
```

Compare generated output to trusted JSON:

```bash
python -m tools.compareannotations trust_json/trust_Rv0001.json gen_json/gen_Rv0001.json
```

```bash
python -m tools.annotationxlsx json --input path/to/gen_json_or.zip --workbook comparison.xlsx
python -m tools.annotationxlsx veupath --workbook comparison.xlsx
```

Run tests:

```bash
pytest
cd frontend && npm test && npm run lint
```

Some comparison/model tests may need HuggingFace model downloads and local Ollama availability.

## Web API Summary

- `GET /healthz`: public liveness probe (`{"status": "ok"}`).
- `GET /health` (admin-only): job store, annotation store, profile store, queue, and process resource status. `GET /backend-info` is also admin-only.
- `GET /profiles`: local organism profiles (`PROFILES_DIR` / `data/profiles`).
- `POST /profiles`, `GET /profiles/{profile_id}`, `PUT /profiles/{profile_id}`, `DELETE /profiles/{profile_id}`: create, read, update, and delete local profile files.
- `POST /validate`: target preflight for a profile or ad hoc organism plus name, locus, or both. It returns the resolved profile, submitted/resolved identifiers, primary identifier, and warnings.
- `POST /jobs`: queue an annotation job after the same target preflight; the stored job request includes `target_preflight`. Returns 503 if no worker has an available slot, unless `WORKER_CAPACITY_REQUIRED=0`.
- `GET /jobs?order=queue|newest`: list job history and queue summary.
- `GET /jobs/queue-summary`: read-only queued count used by the SCRI dispatcher; it requires the worker token and does not claim or transition jobs.
- `DELETE /jobs/history`: clear completed/failed jobs only.
- `GET /jobs/{job_id}` and `/jobs/{job_id}/result`: job metadata/result.
- `GET /annotations/search?query=...`: FastAPI-compatible annotation search endpoint; the frontend now uses its own Next.js `/api/annotations/...` routes for Mongo reads.
- `GET /annotations/{annotation_id}` and `/versions`: FastAPI-compatible current annotation and older version endpoints; the frontend reads the same Mongo documents through Next.js routes.

## Current Limitations

- End-user account authentication is not implemented. Task 9's auth model is pending lead confirmation; `WORKER_API_TOKEN` protects worker endpoints when configured but is not user authentication.
- No user authorization, rate limiting, job cancellation, or queue size limits. Failed jobs have bounded retries, but there is no general operator retry UI.
- The backend queue is durable SQLite on one backend host, but the current deployment is not a horizontally replicated control plane. Multiple independent backend volumes would create multiple queues.
- Compute capacity depends on pull-based workers. Submissions return 503 when no connected worker reports an available slot; an HPC-only deploy, where workers exist only after the dispatcher reacts to a queued job, must set `WORKER_CAPACITY_REQUIRED=0`.
- Progress is worker-reported and phase/section based rather than a precise completion estimate.
- API request paths such as `cache_dir` and `output_dir` are trusted server paths.
- MongoDB is optional; if unavailable to FastAPI, jobs can complete but completed annotations will not be saved to MongoDB. Profile CRUD uses local files and does not require MongoDB. If MongoDB is unavailable to the Next.js server, annotation search/review will not work even if FastAPI is online.
- Literature parsing handles common top-level PMC/JATS sections and may miss nested or unusual section layouts.
- Relevance scoring is heuristic and should be tuned with `tools/get_papers.py` plus tests.
- LLM validation checks JSON shape and gene identity, not factual correctness.
- Comparison scoring is useful for benchmarking but depends on local ML/Ollama models and can be slow.
- Some local assets and credentials are intentionally not committed.

## Roadmap / WIP

Likely next improvements:

- More precise job progress from the backend, ideally per paper/section/model step.
- Passwordless accounts (Task 9) in progress — until they ship, use the edge gate in [USAGE.md — Edge gate until accounts are live](USAGE.md#edge-gate-until-accounts-are-live) (VPN / Cloudflare Access / allowlist plus `REQUIRE_WORKER_API_TOKEN`).
- Safer path handling and deployment guidance before exposing the API beyond trusted users.
- Better separation of fast unit tests from model/integration tests.
- Requirement-file cleanup once the runtime dependency set stabilizes.
- Ollama token usage included in metadata
