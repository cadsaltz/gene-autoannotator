# Usage

Operator-facing how-to for tools in this repo. Package READMEs cover design details; this file is for day-to-day commands. Flags and defaults below were taken from the current CLI/`argparse` code (not the README).

## Contents

1. [Web architecture (how the pieces fit)](#web-architecture-how-the-pieces-fit)
2. [Shared prerequisites](#shared-prerequisites)
3. [autoannotation (CLI annotator)](#autoannotation-cli-annotator)
4. [get_papers](#get_papers)
5. [validate](#validate)
6. [ortholog_lookup](#ortholog_lookup)
7. [compareannotations](#compareannotations)
8. [annotationxlsx](#annotationxlsx-comparison-spreadsheets)
9. [goresolve (GO term resolution)](#goresolve-go-term-resolution)
10. [Backend (public job queue)](#backend-public-job-queue)
11. [Passwordless accounts](#passwordless-accounts)
12. [Worker (`serve` / `run` / `bench`)](#worker-serve--run--bench)
13. [Dispatcher + Slurm (HPC)](#dispatcher--slurm-hpc)
14. [Frontend](#frontend)
15. [End-to-end setup recipes](#end-to-end-setup-recipes)
16. [Advanced / scripts](#advanced--scripts)

---

## Web architecture (how the pieces fit)

One **public backend** owns the durable job queue. Compute never receives inbound
connections from the cloud: every worker and the HPC dispatcher **pull** over
HTTPS. Spare laptops and SCRI Slurm allocations compete for the **same** queue
via atomic claim (only one winner per job).

```text
Readers → Frontend → Backend (SQLite queue + worker API + profiles)
                           ↑
              outbound HTTPS only (claim / heartbeat / progress / complete)
                           │
          ┌────────────────┴────────────────┐
          ▼                                 ▼
   laptop `worker serve`            HPC Dispatcher (scrontab)
   (continuous pull)                      │
                                   sbatch worker-run.sbatch (≤1)
                                          ▼
                                 Apptainer `worker run`
                                 (drain up to N jobs → exit)
```

| Role | What it is | Where it runs |
|------|------------|---------------|
| **Frontend** | Next.js UI | Public / cloud host |
| **Backend** | FastAPI control plane (formerly “coordinator”) | Cloud host with the frontend |
| **Dispatcher** | Peek queue depth + `sbatch` launcher | SCRI (shared FS + `scrontab`) |
| **Worker serve** | Long-lived claim loop | Spare laptop / always-on box |
| **Worker run** | Bounded queue drain (up to N jobs) + exit | Inside a Slurm GPU allocation |
| **Worker bench** | Local JSONL batch (**no** backend) | Laptop / HPC bench scripts |

**Pull-only:** the backend never dials SCRI or laptops. No port-forward into the
hospital network is required for compute.

**MongoDB** stores completed annotation documents for search/review. It is **not**
the live job queue.

Deeper deploy notes: `docs/deploy-cloud-backend-hpc-dispatcher.md`.  
Design: `docs/design/specs/2026-08-24-cloud-backend-hpc-dispatcher-design.md`.  
Rollback tag (pre-redesign stack): `pre-cloud-hpc-redesign-2026-08-24`.

### How Slurm fits (plain English)

Slurm is a **batch scheduler**. You do not “SSH into a GPU and leave a daemon
running.” You submit a short script with `sbatch`; Slurm finds a free node,
runs the script, then frees the node when the script exits.

In this stack:

1. A user (or the UI) submits a job → it sits **`queued`** on the public backend.
2. Every few minutes, **`deploy/scripts/dispatcher-once.sh`** runs on the SCRI
   login node (via `scrontab`) and calls `python -m dispatcher once`.
3. The dispatcher asks the backend “how many queued?” (`GET /jobs/queue-summary`).
4. It asks Slurm “how many of *my* `gene-autoannotator-run` jobs are already
   pending/running?” (`squeue`).
5. **Single-worker rule:** if `queued > 0` and **no** matching Slurm job is
   inflight, it submits **at most one** allocation with
   `sbatch deploy/slurm/worker-run.sbatch`. If a run is already pending or
   running, it launches **zero** on this pass.
6. That allocation runs Apptainer via `deploy/scripts/run-worker-run.sh` →
   `worker run` (bounded drain). The dispatcher exports
   `WORKER_RUN_MAX_JOBS` from `DISPATCHER_MAX_JOBS_PER_WORKER`; the worker
   claims and completes up to that many jobs, using **`WORKER_MAX_SLOTS`**
   concurrent annotation subprocesses inside the allocation (not multiple Slurm
   jobs). When the queue empties or the cap is reached, it deregisters and exits.
7. The next dispatcher tick may start **another** single allocation if jobs
   remain queued and `squeue` is clear.

The dispatcher does **not** claim jobs and does **not** run annotations. It only
launches workers. Do **not** hand-start parallel `worker run` or extra `sbatch`
jobs on HPC — use the dispatcher and tune concurrency in `worker.run.env`.
Claiming uses the same API laptop `serve` uses, so both fleets can run together
safely.

---

## Shared prerequisites

```bash
cd /path/to/gene-autoannotator
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Web stack (backend + worker + dispatcher HTTP deps):
pip install -r requirements-web.txt
```

Common runtime needs:

- **Ollama** for annotation / goresolve LLM steps (`OLLAMA_HOST` if not local).
- **Internet** for NCBI PMC / optional UniProt / KEGG ortholog lookup.
- **`.cache/`** for PMC text, gene-name cache, ortholog cache.
- **`gen_json/`** default output for CLI annotations.
- **`data/profiles/`** local organism profile JSON (or `PROFILES_DIR`).

Targets need a **profile or organism**, plus a **locus and/or name**. Prefer both when you have them.

Useful shared env vars (annotation models / hosts):

| Variable | Purpose |
|----------|---------|
| `AUTOANNOTATION_MODEL_MODE` | `performance` or `lite` |
| `AUTOANNOTATION_SUMMARY_MODELS` | Comma-separated extractor models |
| `AUTOANNOTATION_CONSENSUS_MODEL` | Consensus model |
| `AUTOANNOTATION_AGGREGATION_MODEL` | Aggregation model |
| `AUTOANNOTATION_SECTION_EXCERPT_MAX_CHARS` | Pass-through ceiling and max size per excerpt part (default 6000); see [Tiered section excerpts](#tiered-section-excerpts) |
| `AUTOANNOTATION_OLLAMA_KEEP_ALIVE` | e.g. `-1` / `forever`, `0`, `5m` |
| `OLLAMA_HOST` | Ollama base URL |
| `NCBI_API_KEY` | Optional NCBI rate-limit key |
| `GO_BASIC_OBO_PATH` | GO OBO path (goresolve / richer compare) |
| `PROFILES_DIR` | Local profile JSON dir (default `data/profiles`) |

---

## autoannotation (CLI annotator)

Runs the full literature → LLM annotation pipeline for one gene and writes JSON under `--output-dir`.

```bash
python -m autoannotation --profile mtb-h37rv --locus Rv0001
python -m autoannotation --profile tcruzi-clbrener --locus TcCLB.503799.4 --name TcUBP1
python -m autoannotation --organism "Trypanosoma cruzi" --strain "CL Brener" --locus TcCLB.503799.4
# Legacy MTB shorthand (positional locus only):
python -m autoannotation Rv0001
```

### Useful flags

| Flag | Purpose | Default |
|------|---------|---------|
| `gene` (positional) | Legacy MTB locus shorthand | — |
| `--profile` | Saved profile id (e.g. `mtb-h37rv`) | — |
| `--organism` | Species name/synonym (ad hoc profile) | — |
| `--strain` | Strain/isolate with `--organism` | — |
| `--locus` | Gene locus | — |
| `--name` | Gene name/symbol for retrieval + prompts | — |
| `-c` / `--cache-dir` | PMC / paper cache | `./.cache` |
| `--gene-name-cache` | Locus→name cache dir | `.cache/gene_names` |
| `--no-online-name-lookup` | Skip NCBI/UniProt name lookup | off |
| `--refresh-gene-name-cache` | Ignore cached online name records | off |
| `--cache-supplied-name` | Persist `--name` as manual cache record | off |
| `--output-dir` | Annotation JSON output directory | `gen_json` |

---

## get_papers

Fetches and ranks PMC papers for a target **without** running LLM annotation. Use to debug relevance / selection.

```bash
python -m tools.get_papers --profile mtb-h37rv --locus Rv0001
python -m tools.get_papers --profile mtb-h37rv --locus Rv0001 --json-out papers_Rv0001.json
python -m tools.get_papers --profile tcruzi-clbrener --locus TcCLB.503799.4 --name TcUBP1 --top 15
```

### Useful flags

| Flag | Purpose | Default |
|------|---------|---------|
| `gene` (positional) | Legacy locus shorthand | — |
| `--profile` / `--organism` / `--strain` / `--locus` / `--name` | Same target resolution as annotator | — |
| `--cache` | Paper cache directory | `./.cache` |
| `--gene-name-cache` | Locus→name cache | `.cache/gene_names` |
| `--no-online-name-lookup` | Skip online name lookup | off |
| `--refresh-gene-name-cache` | Refresh online name cache | off |
| `--cache-supplied-name` | Persist `--name` into cache | off |
| `--top` | Top ranked papers to print | `10` |
| `--bottom` | Bottom ranked papers to print | `5` |
| `--target-relevance` | Selection cumulative-relevance target | `9.0` |
| `--min-score` | Min paper score for selection | `0.1` |
| `--min-papers` | Min papers to keep | `5` |
| `--max-papers` | Max papers to keep | `20` |
| `--max-rank` | Max rank considered | `20` |
| `--json-out` | Write full ranked relevance JSON | — |

---

## validate

Lightweight profile/locus preflight (same idea as API `POST /validate`).

```bash
python -m autoannotation.validate --profile mtb-h37rv --locus Rv0001
python -m autoannotation.validate mtb-h37rv Rv0001
python -m autoannotation.validate --organism "Trypanosoma cruzi" --strain "CL Brener" --locus TcCLB.503799.4
```

### Useful flags

| Flag | Purpose |
|------|---------|
| `identifier` / `positional_locus` | Shorthand: `PROFILE LOCUS` |
| `--profile` | Saved profile id |
| `--organism` / `--strain` | Ad hoc organism (+ optional strain) |
| `--locus` | Gene locus (required via flag or positional) |

Do not mix positional `identifier` with `--profile`/`--organism`, or `--profile` with `--organism`.

---

## ortholog_lookup

Looks up the top KEGG SSDB ortholog for a target (same profile/locus resolution as jobs). Profile needs `kegg_organism_code`. Results cache under `.cache/orthologs/`.

```bash
python -m autoannotation.ortholog_lookup --profile mtb-h37rv --locus Rv3407
python -m autoannotation.ortholog_lookup mtb-h37rv Rv3407
```

### Useful flags

| Flag | Purpose | Default |
|------|---------|---------|
| `identifier` / `positional_locus` | Shorthand: `PROFILE LOCUS` | — |
| `--profile` / `--organism` / `--strain` / `--locus` | Target resolution | — |
| `-c` / `--cache-dir` | Cache for KEGG SSDB responses | `./.cache` |

Exit code `0` if a top hit was found, `1` otherwise.

---

## compareannotations

Scores a generated annotation JSON against a trusted reference.

```bash
python -m tools.compareannotations trust_json/trust_Rv0001.json gen_json/gen_Rv0001.json
python -m tools.compareannotations -v path/to/trusted.json path/to/generated.json
```

### Useful flags

| Flag | Purpose |
|------|---------|
| `trusted` | Path to trusted JSON |
| `generated` | Path to generated JSON |
| `-v` / `--verbose` | Per-step debug logging |

Needs local ML / optional Ollama for some scorers; set `GO_BASIC_OBO_PATH` for richer functional-category comparison.

---

## annotationxlsx (comparison spreadsheets)

Write generated annotations and TriTrypDB records into one `.xlsx` with identical columns so a curator can compare row by row.

```bash
python -m tools.annotationxlsx json --input ~/Downloads/tbrucei-treu927-ge10-results_20261022.zip \
  --workbook ~/Downloads/tbrucei_annotation_comparison.xlsx

python -m tools.annotationxlsx veupath --workbook ~/Downloads/tbrucei_annotation_comparison.xlsx
```

`--workbook` is optional (default `annotation_comparison.xlsx` in the current directory). If the file exists, the named sheet is replaced and other sheets are left alone.

### Useful flags

| Flag | Subcommand | Purpose | Default |
|------|------------|---------|---------|
| `--input` | `json` | JSON file, directory, or zip | required |
| `--workbook` | both | `.xlsx` to create or append | `annotation_comparison.xlsx` |
| `--sheet` | both | Sheet name to write | `generated` / `veupathdb` |
| `--zip` | `veupath` | Results zip if no generated sheet | newest `~/Downloads/tbrucei*.zip` |
| `--order-from-sheet` | `veupath` | Sheet whose `gene_id` column sets row order | `generated` |

Columns: `gene_id`, `name`, `function`, `functional_category`, `drug_susc_impact`, `infection_impact`, `go_terms`. VEuPathDB fills `name` (gene symbol), `function` (product description), and `go_terms`; other biology fields stay empty.

Needs network access to `https://tritrypdb.org` for `veupath`. `.xls` paths are rejected.

---

## goresolve (GO term resolution)

Maps free-text `function` and/or `functional_category` from an annotation to Gene Ontology terms. Use the CLI below for one-off runs, or enable it on annotation jobs via the profile flag described in **Pipeline integration**.

### Pipeline integration (annotation jobs)

GO resolution is **opt-in per organism profile** (`go_resolution_enabled`, default **off**). In the profile editor, enable **Resolve GO terms after aggregation** (runs after target and ortholog aggregation using the job’s summary models; free-text categories are still extracted).

When enabled on a job:

- **Target pass** — after aggregation, resolves `function` / `functional_category` into top-level `go_terms`; provenance in `annotation_metadata.go_resolution`.
- **Ortholog pass** — when an ortholog fallback runs, resolves ortholog text separately into `annotation_metadata.ortholog_go_terms` (target `go_terms` are not overwritten); provenance in `annotation_metadata.ortholog_go_resolution`.
- **Requirements** — workers need `data/go-basic.obo` (or `GO_BASIC_OBO_PATH`) plus Ollama with the job’s summary models available.
- **Soft-fail** — resolver errors do not fail the job; `go_terms` / `ortholog_go_terms` stay empty and metadata records `method: error` with an `error` string.
- **Empty text** — both function and categories empty → `skipped_no_text`, no embedding/LLM work.

When the flag is off, the pipeline skips GO resolution entirely (no `go_terms` keys added).

### One-time setup

```bash
cd /path/to/gene-autoannotator
source .venv/bin/activate   # or your project venv

# Full Gene Ontology (~50 MB) — required for real runs
./deploy/scripts/download_go_basic_obo.sh
# writes data/go-basic.obo

# Ollama must be running for LLM ranking (server pin: 0.33.1)
ollama serve
ollama pull qwen3:8b
# optional second model for majority voting:
# ollama pull gemma3:4b
```

First real run also downloads the embedding model `sentence-transformers/all-MiniLM-L6-v2` (unless you use `--fake-embeddings`).

### Real test from a past annotation JSON

`--from-json` reads `function` and `functional_category` from the file:

```bash
python -m goresolve \
  --from-json gen_json/tcruzi-clbrener/gen_TcCLB.503799.4.json \
  --obo data/go-basic.obo \
  --model qwen3:8b
```

Save output:

```bash
python -m goresolve \
  --from-json path/to/annotation.json \
  --obo data/go-basic.obo \
  --model qwen3:8b \
  > /tmp/goresolve_out.json
```

### Paste fields by hand

```bash
python -m goresolve \
  --obo data/go-basic.obo \
  --category Mitosis \
  --category "Cell cycle" \
  --category Cytokinesis \
  --function "involved in mitotic spindle assembling and chromosome segregation" \
  --model qwen3:8b
```

### Multi-model (wisdom-of-crowds)

Pass `--model` more than once. Each model independently picks GO IDs from the **same shortlist**; the resolver keeps IDs that reach majority (`ceil(n/2)`). This mirrors the annotation pipeline’s multi-extractor consensus, applied only to GO ranking.

```bash
python -m goresolve \
  --from-json gen_json/tcruzi-clbrener/gen_TcCLB.503799.4.json \
  --obo data/go-basic.obo \
  --model qwen3:8b \
  --model gemma3:4b
```

Single `--model` is fine for a quick real test. Multi-model is for checking agreement / robustness. If no `--model` is given, the CLI uses `qwen3:8b`.

### Behavior notes

- **`queries`** — PMID/PMC tokens are stripped before retrieval and ranking.
- **Categories** — long category lists are soft-capped so sprawl does not dominate the shortlist.
- **Hierarchy** — after majority voting, a parent GO term may be dropped when a more specific descendant also wins.

### Eval retest

After resolver fixes, re-run the same fixtures used in the Aug 2026 eval (three models, same shortlist):

```bash
python -m goresolve --from-json bench_out/annotations/tcruzi-clbrener/gen_TcCLB.507521.110.json \
  --obo data/go-basic.obo --model qwen3:14b --model gemma3:12b --model mistral-nemo:12b

python -m goresolve --from-json gen_json/gen_Rv3418c.json \
  --obo data/go-basic.obo --model qwen3:14b --model gemma3:12b --model mistral-nemo:12b

python -m goresolve --from-json gen_json/gen_Rv0969.json \
  --obo data/go-basic.obo --model qwen3:14b --model gemma3:12b --model mistral-nemo:12b

python -m goresolve --from-json bench_out/annotations/tcruzi-clbrener/gen_TcCLB.511139.40.json \
  --obo data/go-basic.obo --model qwen3:14b --model gemma3:12b --model mistral-nemo:12b
```

Expected improvements vs prior eval JSON: no PMIDs in `queries`; fewer parent+child pairs in `go_terms`; fewer unsupported exact nouns (e.g. `detoxification` when function is chaperone-only).

### What the JSON output means

| Field | Meaning |
|-------|---------|
| `go_terms` | Final GO terms (id, name, aspect, confidence, method, sources) |
| `method` | e.g. `rag_llm_majority`, `exact_only`, `skipped_no_text`, `no_candidates` |
| `queries` | Text searched (from categories + function) |
| `shortlist` | Candidate GO terms from exact/alias/embedding retrieval (LLM may only pick from these) |
| `votes` | Per-model ID lists before majority merge |

If both `function` and `functional_category` are empty/null → `method: skipped_no_text`, empty `go_terms` (no embedding/LLM work).

### Offline smoke check (not a real GO test)

Uses the tiny fixture ontology; no Ollama / full OBO needed:

```bash
python -m goresolve \
  --obo tests/fixtures/go/mini.obo \
  --category Cytokinesis \
  --fake-embeddings \
  --exact-only
```

### Useful flags

| Flag | Purpose | Default |
|------|---------|---------|
| `--from-json PATH` | Load `function` + `functional_category` from annotation JSON | — |
| `--function TEXT` | Function prose | — |
| `--category TEXT` | Repeatable category labels | — |
| `--obo PATH` | Ontology file | `data/go-basic.obo` or `GO_BASIC_OBO_PATH` |
| `--model NAME` | Repeatable Ollama ranker model(s) | `qwen3:8b` if omitted |
| `--exact-only` | Skip LLM; return exact/alias hits only | off |
| `--fake-embeddings` | Deterministic fake embedder (offline demos) | off |
| `--top-k N` | Max shortlist size | `25` |
| `--min-cosine F` | Embedding similarity floor | `0.35` |
| `--embed-model NAME` | Sentence-transformers model for retrieval | `sentence-transformers/all-MiniLM-L6-v2` |

More design notes: `goresolve/README.md`.

---

## Backend (public job queue)

FastAPI control plane: job queue, local profiles, worker claim/progress APIs.
It does **not** run annotations in-process; workers do.

```bash
cp backend.env.example .env   # edit token / public URL / Mongo as needed
uvicorn backend.api:app --host 0.0.0.0 --port 8000
```

Health check: `curl http://127.0.0.1:8000/healthz` (public liveness; the
detailed `/health` and `/backend-info` require an admin session)

Compose (frontend + backend):

```bash
deploy/scripts/preflight-env.sh   # OK/MISSING per required .env variable; never prints values
docker compose -f deploy/compose/docker-compose.backend.yml up -d --build
```

Run the preflight before every build or redeploy: both images read settings
only from the root `.env` (the frontend image no longer bakes
`frontend/.env.local`), and it exits non-zero if a required variable is missing.
The backend image installs only `requirements-backend.txt` and serves as uid
10001 (its entrypoint chowns the existing volumes on start); use
`docker compose exec -u app backend ...` for one-off commands. See
`backend/README.md` § Docker Compose.

### Key env vars (`backend.env.example` → `.env`)

| Variable | Purpose | Default / notes |
|----------|---------|-----------------|
| `WORKER_API_TOKEN` | Bearer token for worker routes + `GET /jobs/queue-summary` | **If unset, those routes are unauthenticated** |
| `BACKEND_PUBLIC_URL` | Advertised public URL (`GET /backend-info`) | set on public hosts |
| `WORKER_CAPACITY_REQUIRED` | Reject `POST /jobs` while no worker has a free slot | default **on** for `backend.api:app`; set **`0` for HPC-only** (otherwise dispatcher never starts because nothing can queue) |
| `LEASE_SECONDS` | Claim lease before reaper may requeue; renewed by progress **and** heartbeats | `21600` (6h) |
| `MAX_ATTEMPTS` | Retries before permanent fail | `3` |
| `WORKER_OFFLINE_SECONDS` | Heartbeat window for “offline” | `60` |
| `MONGO_URI` | Annotation history writes | optional |
| `PROFILES_DIR` | Local profile JSON | `data/profiles` |
| `EMAIL_BACKEND` | OTP delivery: `console` (log) or `resend` | `console` |
| `RESEND_API_KEY` / `EMAIL_FROM` | Required when `EMAIL_BACKEND=resend` | — |
| `SESSION_COOKIE_SECURE` | Set `1` only behind HTTPS. Use `0` for plain HTTP LAN/dev or the browser drops `ga_session` after verify | `0` |
| `REQUIRE_WORKER_API_TOKEN` | Fail closed if `WORKER_API_TOKEN` is unset | `0` (dev); **`1` on public hosts** |

API catalog: `backend/README.md`. Reader accounts use email OTP (see below).
Workers and the dispatcher still use the Bearer token, not the session cookie.

### Edge gate on public hosts

Set `REQUIRE_WORKER_API_TOKEN=1` and a strong `WORKER_API_TOKEN` on any
internet-facing API host. Optionally add a reverse-proxy gate (VPN, Cloudflare
Access, IP allowlist) for defense in depth.

---

## Passwordless accounts

Paper readers sign in with a **6-digit email code** (not magic links).

1. Set `EMAIL_BACKEND=console` for local dev — codes print in the uvicorn process
   logs when someone requests signup/login.
2. For real email: `EMAIL_BACKEND=resend`, `RESEND_API_KEY`, `EMAIL_FROM`, and a
   verified sending domain in [Resend](https://resend.com).
3. Open `/signup` (or `/login`), submit email, enter the code on `/auth/verify`.
4. Workbench routes (`/jobs`, `/profiles`, `/annotations`, `/fleet`, and matching
   API paths) require the `ga_session` HttpOnly cookie set by `POST /auth/verify`.

Copy auth-related keys from `backend.env.example` into backend `.env`.

To change a role or status from the server shell (including recovering admin
access), use the management CLI, e.g.
`python -m backend.manage set-role EMAIL admin`. See "Account management CLI"
in `backend/README.md`.

### Manual smoke checklist

Run automated API coverage first:

```bash
EMAIL_BACKEND=console pytest tests/test_backend_auth_api.py -v
```

| Check | Status |
|-------|--------|
| Signup → enter OTP → `GET /auth/me` returns user | ✅ covered by pytest |
| Wrong OTP → 401 | ✅ covered by pytest |
| 5 failed attempts invalidate code | ☐ manual (or add test later) |
| Logout clears cookie / `GET /auth/me` → 401 | ✅ covered by pytest |
| Unauthenticated `POST /jobs` → 401 | ✅ covered by pytest |
| Unauthenticated `/jobs` page → redirect `/login` | ☐ **UI — human tester** |
| Worker claim still needs Bearer token, not session cookie | ☐ manual (worker integration) |
| `REQUIRE_WORKER_API_TOKEN=1` without token → 503 on `GET /jobs/queue-summary` | ☐ manual |

---

## Worker (`serve` / `run` / `bench`)

```bash
python -m worker serve …              # continuous pull from backend (laptops)
python -m worker run                  # bounded drain; Slurm allocations use this
python -m worker run --claim-one      # manual single-job drain
python -m worker run --claim-max N    # explicit cap (else WORKER_RUN_MAX_JOBS)
python -m worker bench …              # local JSONL batch; no backend
```

`python -m worker` with no subcommand defaults to **serve**. First run may prompt
and write `worker.env` (see `worker.env.example`). Set `BACKEND_URL` and
`WORKER_API_TOKEN`.

### serve (spare laptop / always-on)

```bash
BACKEND_URL=https://api.example.org \
WORKER_API_TOKEN=dev-token \
python -m worker serve

# or CLI overrides (also persist into worker.env):
python -m worker serve \
  --backend-url http://127.0.0.1:8000 \
  --token dev-token \
  --memory-gb 24
```

| Flag | Purpose | Notes |
|------|---------|-------|
| `--backend-url` | Backend base URL | Else `BACKEND_URL` / `worker.env` |
| `--token` | `WORKER_API_TOKEN` | Else env / `worker.env` |
| `--memory-gb` | Model memory budget (GB) for Ollama weights/KV | Sets `WORKER_MODEL_MEMORY_BUDGET_GB`; does **not** set job slots |
| `--no-dashboard` | Disable live TTY dashboard | Dashboard is on when stdout is a TTY |

With the dashboard on, verbose logs go to `worker-serve.log` (or `WORKER_LOG_FILE`).
Managed `ollama serve` logs tee to `ollama-server-<port>.log`. Offline:
`python -m worker.fleet.diagnose_ollama_log ollama-server-11434.log`.

Managed fleet sets each `ollama serve` child's `OLLAMA_CONTEXT_LENGTH` to **`OLLAMA_FLEET_SLOT_CTX × OLLAMA_FLEET_PARALLEL`** (default slot **8192**) so each parallel lane keeps a full prompt window. Ollama splits total context across parallel slots; without slot×parallel sizing, `parallel=2` and `-c 8192` yields ~4096/slot and truncates long extraction prompts. **`OLLAMA_FLEET_SLOT_CTX` is the operator knob**; total context is derived, not overridden via `OLLAMA_CONTEXT_LENGTH` in `worker.env`. When **`AUTOANNOTATION_SECTION_CHUNKING=false`**, sections bypass the tiered router and are sent whole — Ollama still truncates prompts that exceed per-slot context (see [Tiered section excerpts](#tiered-section-excerpts)). Larger context may spill weights/KV to system RAM when VRAM is tight (slower, but jobs should complete).

### run (Slurm bounded drain)

Used by `deploy/slurm/worker-run.sbatch` → `deploy/scripts/run-worker-run.sh`
(Apptainer) → `worker-run-entrypoint.sh` → `python -m worker run`. Typical flow
inside one allocation:

1. Register with an ephemeral name (Slurm job id in the worker name).
2. Claim the first job; provision local Ollama fleet / router once for the
   allocation.
3. Annotate with up to **`WORKER_MAX_SLOTS`** concurrent subprocesses; heartbeat
   + progress keep leases fresh.
4. When a slot frees, claim another job until the queue is empty or
   **`WORKER_RUN_MAX_JOBS`** (from `DISPATCHER_MAX_JOBS_PER_WORKER`) is reached.
5. `complete` or `fail` each job; deregister; exit.

```bash
# Manual bounded drain (same as Slurm default when WORKER_RUN_MAX_JOBS is set):
export WORKER_RUN_MAX_JOBS=500
python -m worker run

# Single job only:
python -m worker run --claim-one

# Explicit cap:
python -m worker run --claim-max 50

# Pre-materialized job file (no claim loop):
python -m worker run --job-file /path/to/job.json

# Apptainer dry-run (login/compute host with apptainer):
deploy/scripts/run-worker-run.sh \
  --image /path/to/gene-autoannotator-worker.sif \
  --env-file deploy/docker/worker.run.env.example \
  --models-dir ./models \
  --output-dir ./gen_json \
  --dry-run
```

Requires `BACKEND_URL` and `WORKER_API_TOKEN` in the
worker env file (`WORKER_RUN_ENV_FILE` / `--env-file`). Tune parallel annotation
**inside one allocation** with `WORKER_MAX_SLOTS`, `OLLAMA_FLEET_SERVERS`, and
`OLLAMA_FLEET_PARALLEL` in `worker.run.env` — not by launching multiple Slurm
jobs.

`GAA_REPO_ROOT` must be set when launched via the sample sbatch (dispatcher
exports it). Set `WORKER_IMAGE` and `WORKER_RUN_ENV_FILE` in `dispatcher.env`
so the sbatch child can launch Apptainer.

### Bench options

```bash
python -m worker bench \
  --jobs tests/fixtures/batch_tcruzi_100.jsonl \
  --slots 2 \
  --cache cold \
  --output-dir gen_json \
  --report reports/bench.json
```

| Flag | Purpose | Default |
|------|---------|---------|
| `--jobs` | **Required.** JSONL of `AnnotationJobRequest` per line | — |
| `--slots` | Concurrent worker slots override | sized / env |
| `--cache` | `cold` or `warm` | `cold` |
| `--report` | Bench report JSON path | `reports/<timestamp>.json` |
| `--output-dir` | Annotation JSON output dir (local disk) | — |
| `--keep-alive` | Ollama `keep_alive` for LLM calls | Uses persisted `OLLAMA_FLEET_KEEP_ALIVE` when omitted |
| `--configure-fleet` | Prompt for Ollama fleet settings | off |
| `--no-dashboard` | Linear logs instead of TTY dashboard | off |
| `--log-file` | Verbose log path | under `--output-dir` when dashboard active |

Model residency uses env-authoritative caps:

- **`OLLAMA_MAX_LOADED_MODELS`** — write-if-missing on first ensure.
- **`OLLAMA_FLEET_KEEP_ALIVE`** — write-if-missing default `0`.

HPC bench (Docker + Slurm, not the dispatcher path): `docs/deploy-worker-bench-hpc.md`.

### Worker env (`worker.env.example`)

`worker.env` at the **repo root** is the source of truth (`WORKER_ENV_FILE`).

| Variable | Purpose |
|----------|---------|
| `BACKEND_URL` | Backend base URL |
| `WORKER_API_TOKEN` | Auth token |
| `WORKER_MODEL_MEMORY_BUDGET_GB` | Cap for model weights / KV (GB). `-1` / omit = machine max |
| `WORKER_MAX_SLOTS` | Concurrent annotation subprocess cap (`serve` / `bench`) |
| `OLLAMA_FLEET_SERVERS` / `OLLAMA_FLEET_PARALLEL` | Homogeneous Ollama fleet shape |
| `OLLAMA_FLEET_KEEP_ALIVE` | Write-if-missing default `0`; never overridden by VRAM tier. Copied to `AUTOANNOTATION_OLLAMA_KEEP_ALIVE` for jobs. Bench `--keep-alive` persists the override to `worker.env`. |
| `OLLAMA_MAX_LOADED_MODELS` | Write-if-missing: model count when tier is `warm_stack`, else `1`; never tier-overwritten. |
| `AUTOANNOTATION_SECTION_CHUNKING` | Write-if-missing default `true`. `false` = legacy bypass (full sections, no tiered excerpts); Ollama may still truncate when prompt exceeds slot context. |
| `AUTOANNOTATION_SECTION_EXCERPT_MAX_CHARS` | **`max`** — pass-through ceiling and max chars per chunk/grep part (default `6000`). |
| `AUTOANNOTATION_SECTION_RETRIEVAL_THRESHOLD_CHARS` | At or above this length → gene-centric grep tier; between `max` and this → structural chunk (default `20000`; must be **>** `max`). |
| `WORKER_DASHBOARD_OLLAMA_PS` | `1` (default) = dashboard IN MEM sizes from `/api/ps`; `0` = in-flight dots only (no HTTP). |
| `WORKER_DASHBOARD_OLLAMA_PS_INTERVAL_SEC` | Min seconds between `/api/ps` probes (default `5`). UI refresh stays faster; in-flight overlays every frame. |
| `ANNOTATION_MEMORY_BUDGET_GB` | **Legacy alias** — read once and migrated to `WORKER_MODEL_MEMORY_BUDGET_GB` on persist |
| `JOB_MEMORY_ESTIMATE_GB` / `WORKER_MEMORY_HEADROOM_GB` | Legacy fallback slot math when fleet keys are absent |
| `WORKER_CACHE_DIR` / `WORKER_OUTPUT_DIR` | Cache / output overrides |

Design / fleet details: `worker/README.md`.

### Tiered section excerpts

Large abstract/results/discussion sections are routed through three tiers before each extractor call. Three env knobs in `worker.env` control the router (same keys for production annotation and paper experiments):

| Variable | Default | Role |
|----------|---------|------|
| `AUTOANNOTATION_SECTION_CHUNKING` | `true` | Master switch; `false` = send full section always (legacy bypass) |
| `AUTOANNOTATION_SECTION_EXCERPT_MAX_CHARS` | `6000` | **`max`** — pass-through ceiling; max size of every excerpt part |
| `AUTOANNOTATION_SECTION_RETRIEVAL_THRESHOLD_CHARS` | `20000` | At or above this length → grep tier; between `max` and this → structural chunk |

**Decision tree** (for each section):

```
if AUTOANNOTATION_SECTION_CHUNKING is false:
    send full section (legacy)

if len(section) <= max:
    tier 1 — pass-through (single excerpt, full text)

if len(section) < retrieval_threshold:
    tier 2 — structural chunk (paragraph → sentence → hard truncate; each part ≤ max)

else:
    tier 3 — gene-centric grep windows around keyword hits (each part ≤ max)
    (no hits → fall back to tier 2)
```

**Examples** with `max=6000`, `retrieval_threshold=20000`:

| Section length | Tier | Result |
|----------------|------|--------|
| 4 000 | pass | `results` (full text) |
| 15 000 | chunk | `results#1`, `results#2`, … (each ≤ 6000) |
| 35 000 | grep | `results#grep…` (gene-centric windows, each ≤ 6000) |

To disable grep without a separate flag, set `AUTOANNOTATION_SECTION_RETRIEVAL_THRESHOLD_CHARS` very high (e.g. `999999999`). Config loader rejects `retrieval_threshold ≤ max`.

**Example `worker.env` block:**

```bash
AUTOANNOTATION_SECTION_CHUNKING=true
AUTOANNOTATION_SECTION_EXCERPT_MAX_CHARS=6000
AUTOANNOTATION_SECTION_RETRIEVAL_THRESHOLD_CHARS=20000
```

Grep window size, merge gap, and preamble behavior are **internal constants** (not env knobs); tweak in `autoannotation/section_grep_retrieval.py` if grep quality needs tuning.

Paper experiment runners (`experiments/paper/runners/run_bias_1_vs_3.py`, etc.) load the same `worker.env` at startup via `load_worker_env_into_process()` (override path with `WORKER_ENV_FILE`), so biology trials use the same tier thresholds as production workers.

---

## Dispatcher + Slurm (HPC)

The dispatcher is a **short-lived** login-node program: peek → maybe `sbatch`
**one** worker-run → exit. It is **not** a second job queue, **not** a nested
Slurm parent, and **not** a second job queue on the backend. Operators should **not**
hand-start parallel `worker run` or extra `sbatch` allocations — the dispatcher
owns Slurm launches.

### Env files (setup once on shared SCRI path)

```bash
cp dispatcher.env.example dispatcher.env          # edit paths + token
cp deploy/docker/worker.run.env.example worker.run.env
chmod 600 dispatcher.env worker.run.env
```

`deploy/scripts/dispatcher-once.sh` sources `dispatcher.env` (or
`DISPATCHER_ENV_FILE`). The sbatch child reads `WORKER_RUN_ENV_FILE` for backend
URL/token and fleet/concurrency knobs.

### One manual pass

```bash
./deploy/scripts/dispatcher-once.sh
# → prints: Submitted 0 or 1 worker job(s).
```

Equivalent without the wrapper (after copying and editing `dispatcher.env`):

```bash
set -a && . ./dispatcher.env && set +a
python -m dispatcher once
```

### What one pass does

1. `GET {BACKEND_URL}/jobs/queue-summary` with bearer token → `queued` count.
2. `squeue --user $USER --name gene-autoannotator-run` → `inflight` count.
3. **Single-worker rule:** `to_launch = 1` only when `queued > 0` and
   `inflight == 0`; otherwise `0`.
4. When launching: `sbatch --export=ALL,GAA_REPO_ROOT=<repo>,WORKER_RUN_MAX_JOBS=<N>`
   where `<N>` comes from `DISPATCHER_MAX_JOBS_PER_WORKER` (default `500`).

Keep the job name in the sbatch script as **`gene-autoannotator-run`** — that is
how the dispatcher counts in-flight work.

### Chunk size vs concurrency

| Knob | File | Meaning |
|------|------|---------|
| `DISPATCHER_MAX_JOBS_PER_WORKER` | `dispatcher.env` | Max jobs **one Slurm allocation** may drain before exiting; exported as `WORKER_RUN_MAX_JOBS` |
| `WORKER_MAX_SLOTS` | `worker.run.env` | Concurrent annotation subprocesses **inside** that allocation |
| `OLLAMA_FLEET_SERVERS` | `worker.run.env` | Homogeneous `ollama serve` processes (typically **match GPU count**) |
| `OLLAMA_FLEET_PARALLEL` | `worker.run.env` | `OLLAMA_NUM_PARALLEL` per server (LLM lanes per GPU) |

Example: `DISPATCHER_MAX_JOBS_PER_WORKER=500`, `WORKER_MAX_SLOTS=4`, one GPU →
one allocation may process up to 500 jobs four at a time, then exit; the next
dispatcher tick starts another allocation if the queue still has work.

`DISPATCHER_MAX_INFLIGHT` remains in `dispatcher.env` for backward compatibility
but the effective Slurm cap is **always 1** — do not treat it as a multi-worker
knob.

### Customize `deploy/slurm/worker-run.sbatch`

The sample mirrors the proven SCRI GPU job shape (`gpu-core`, `ma_lab_main`,
32 CPU, 480g). **Edit `#SBATCH --gpus`** to match your node, and set
**`OLLAMA_FLEET_SERVERS`** in `worker.run.env` to the same GPU count.

Body (unchanged):

```bash
"${GAA_REPO_ROOT}/deploy/scripts/run-worker-run.sh" \
  --image "${WORKER_IMAGE}" \
  --env-file "${WORKER_RUN_ENV_FILE}" \
  --models-dir "${WORKER_MODELS_DIR}" \
  --cache-dir "${WORKER_CACHE_DIR}" \
  --output-dir "${WORKER_OUTPUT_DIR}"
```

`GAA_REPO_ROOT` is required because Slurm often runs a **spooled copy** of the
script, so `BASH_SOURCE` would point at the spool directory, not the repo.

### scrontab (periodic)

```cron
*/5 * * * * /shared/gene-autoannotator/deploy/scripts/dispatcher-once.sh >> /shared/gene-autoannotator/dispatcher.log 2>&1
```

Keep the interval longer than a typical dispatcher pass so runs do not overlap.
Confirm with your site’s `scrontab` list/edit commands.

To keep the checkout and the worker SIF current, add
`deploy/scripts/hpc-update.sh` as a second (daily) entry; see
`deploy/README.md` § HPC updates.

### If your lead already has a working Slurm test script

**Yes — use it as the site template for `#SBATCH` headers / Apptainer invocation.**
Our dispatcher stays generic (`sbatch` + env). The sample child already follows
the SCRI Apptainer job shape; keep `#SBATCH --job-name=gene-autoannotator-run`
(or change `SLURM_JOB_NAME` in `dispatcher/loop.py` to match — they must agree).

### Dispatcher env checklist

See `dispatcher.env.example`. Required keys:

| Variable | Required | Purpose |
|----------|----------|---------|
| `BACKEND_URL` | yes | Public backend base URL |
| `WORKER_API_TOKEN` | yes | Same token as backend (dispatcher peek auth) |
| `DISPATCHER_SBATCH_SCRIPT` | yes | Absolute path to the sbatch file |
| `DISPATCHER_MAX_JOBS_PER_WORKER` | recommended | Chunk size per allocation (→ `WORKER_RUN_MAX_JOBS`) |
| `DISPATCHER_MAX_INFLIGHT` | yes (legacy) | Kept for config compat; effective cap is 1 |
| `WORKER_IMAGE` | yes (for sample sbatch) | SIF path or image ref for Apptainer |
| `WORKER_RUN_ENV_FILE` | yes (for sample sbatch) | Private `worker.run.env` (backend + fleet knobs) |

More: `docs/deploy-cloud-backend-hpc-dispatcher.md` §3.

---

## Frontend

Next.js UI for jobs, profiles, fleet health, and Mongo-backed annotation search.

```bash
cd frontend
cp .env.example .env.local   # BACKEND_API_BASE_URL / MONGO_URI
npm install
npm run dev                  # http://localhost:3000 (binds 0.0.0.0)
```

Browser calls go through same-origin `/api/backend` → FastAPI. Set
`BACKEND_API_BASE_URL` in `.env.local`. Set
`MONGO_URI` in `.env.local` for annotation search/review (server-side only).

### npm scripts

| Script | Command | Purpose |
|--------|---------|---------|
| `npm run dev` | `next dev --hostname 0.0.0.0` | Dev server |
| `npm run build` | `next build` | Production build |
| `npm run start` | `next start --hostname 0.0.0.0` | Serve production build locally (warns about `output: "standalone"`; the Docker image runs `node server.js`) |
| `npm run lint` | `eslint` | Lint |
| `npm run test` | `node --test` | Lightweight tests |

Pages: `/` usage, `/jobs` queue, `/profiles` local profiles, `/annotations` Mongo
search/review. Fleet tiles: backend health + connected workers. More:
`frontend/README.md`.

---

## End-to-end setup recipes

### A. Laptop-only (dev / dual-fleet without Slurm)

```bash
# Terminal 1 — backend
cp backend.env.example .env
# set WORKER_API_TOKEN=dev-token ; WORKER_CAPACITY_REQUIRED can stay default
uvicorn backend.api:app --host 0.0.0.0 --port 8000

# Terminal 2 — worker
BACKEND_URL=http://127.0.0.1:8000 WORKER_API_TOKEN=dev-token \
  python -m worker serve

# Terminal 3 — frontend
cd frontend && cp .env.example .env.local && npm run dev
```

Submit a job from `/jobs` after signing in (signup → OTP from backend logs → verify).
Direct API calls need the `ga_session` cookie from `POST /auth/verify`.

### B. Cloud UI + SCRI dispatcher (production shape)

Three runtime pieces — start them in this order:

1. **Frontend** (cloud or dev): `cd frontend && npm run dev` (or Compose).
2. **Backend** (cloud): compose or `uvicorn backend.api:app`; set
   `WORKER_CAPACITY_REQUIRED=0`, `WORKER_API_TOKEN`, `BACKEND_PUBLIC_URL`,
   `MONGO_URI`, CORS to the public UI.
3. **Dispatcher** (SCRI login node): clone repo on shared FS; login-node venv;
   build/copy worker SIF; `cp dispatcher.env.example dispatcher.env` and
   `cp deploy/docker/worker.run.env.example worker.run.env`; edit GPU count in
   `worker-run.sbatch` (`#SBATCH --gpus`) and `OLLAMA_FLEET_SERVERS`; run one
   `deploy/scripts/dispatcher-once.sh` by hand; install `scrontab`.

Optional **laptop worker:** `BACKEND_URL=https://… WORKER_API_TOKEN=… python -m worker serve`.

Verify: job stays `queued` with no Slurm run → next dispatcher pass submits
**at most one** `gene-autoannotator-run` → Apptainer drains jobs (up to
`DISPATCHER_MAX_JOBS_PER_WORKER`) → UI shows progress → allocation exits →
next tick may submit again if queue remains.

### C. Dispatcher dry-run without real Slurm

```bash
export BACKEND_URL=http://127.0.0.1:8000
export WORKER_API_TOKEN=dev-token
export DISPATCHER_MAX_INFLIGHT=1
export DISPATCHER_MAX_JOBS_PER_WORKER=500
export DISPATCHER_SBATCH_SCRIPT=/bin/true   # or a local echo wrapper
# Note: python -m dispatcher once also calls squeue; unit tests mock both.
python -m dispatcher once
```

For real SCRI validation, prefer a one-line wrapper that logs argv instead of
`/bin/true`, then graduate to the real sbatch file.

---

## Advanced / scripts

### `tools/run_pipeline.py`

Manual MTB benchmark harness: fixed gene list, compare vs trusted JSON, append scores to `pipeline_scores.jsonl`. No credentials or Google client libraries required. Not the normal app entry point.

```bash
python -m tools.run_pipeline 2>&1 | tee log.txt
```

### `python -m worker.job_main`

Internal: run **one** annotation job in an isolated subprocess (used by the worker runtime).

```bash
python -m worker.job_main --request-file /path/to/AnnotationJobRequest.json
```

| Flag | Purpose |
|------|---------|
| `--request-file` | **Required.** Path to JSON `AnnotationJobRequest` |

### `deploy/scripts/download_go_basic_obo.sh`

Downloads full GO basic OBO to `data/go-basic.obo`.

```bash
./deploy/scripts/download_go_basic_obo.sh
```

### `deploy/scripts/profile_job_memory.py`

Samples host memory while a real backend job runs (sizing aid).

```bash
python deploy/scripts/profile_job_memory.py \
  --backend-url http://127.0.0.1:8000 \
  --token "$WORKER_API_TOKEN" \
  --profile mtb-h37rv \
  --locus Rv1734c
```

| Flag | Purpose | Default |
|------|---------|---------|
| `--backend-url` | Backend URL | `http://127.0.0.1:8000` |
| `--token` | Worker API token | `$WORKER_API_TOKEN` |
| `--profile` | Profile id | `mtb-h37rv` |
| `--locus` | Gene locus | `Rv1734c` |
| `--interval-sec` | Sample interval | `2.0` |
| `--baseline-sec` | Pre-job baseline window | `10.0` |
| `--safety-factor` | Headroom factor in report | `0.20` |
| `--output-dir` | Report output dir | `.cache/memory_profiles` |
| `--recover-log` | Rebuild report from existing `memory.log` (no new job) | — |
| `--job-id` | Job id when recovering | — |

### `tools/orthologs/investigate_ortholog_pipeline.py`

Diagnostic: ortholog vs target PubMed retrieval (no LLM). Hard-coded MTB gene list; run with no args:

```bash
python tools/orthologs/investigate_ortholog_pipeline.py
```

### `tools/orthologs/ortholog_paper_counts.py`

Lightweight ortholog vs target raw PMC hit counts (hits NCBI). Optional positional loci; default MTB set if none given:

```bash
python tools/orthologs/ortholog_paper_counts.py
python tools/orthologs/ortholog_paper_counts.py Rv0001 Rv3407
```
