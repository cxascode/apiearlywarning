# API Early Warning (CX as Code)

Genesys Cloud’s [Platform API](https://developer.genesys.cloud/) changes frequently: new resources, new fields, and occasional contract shifts on existing operations. The [terraform-provider-genesyscloud](https://github.com/MyPureCloud/terraform-provider-genesyscloud) only covers a subset of that surface, documented in per-resource `apis.md` files and implemented via the Go SDK. Provider releases trail live production API deployments.

This repository runs a **daily automated watch** on production swagger and the **latest provider release**, and **fails** when the live API contract drifts on an endpoint the provider already documents as consumed—giving CX as Code maintainers an early signal before users hit runtime or upgrade surprises.

## Why we do this

| Problem | What this repo does |
|--------|----------------------|
| Platform API deploys often (Genesys build ids like `11087` on the [versioning page](https://developer.genesys.cloud/platform/api/versioning)) | Detect when **production** swagger changes and record the build transition |
| The public swagger is huge; most changes don’t affect Terraform | Diff only operations listed in the provider’s **`apis.md`** harvest |
| Provider releases are periodic; `apis.md` grows on each release | Track the **latest GitHub release** inventory separately from swagger |
| Docs-only swagger edits shouldn’t page people | Strip cosmetic fields before comparing contracts |
| You need evidence, not just “something changed” | Keep daily swagger zips, build metadata, and field-level drift reports |

We intentionally **do not** mirror the Genesys SDK pipeline: no full-spec diff, no “SDK versioning” rules (optional query params as major bumps), no `swaggerpreview` merge, and no preprocessed swagger used for codegen. Those tools optimize **client library semver**. This project optimizes **“will this break what CX as Code already calls over HTTP?”**

## Goals

1. **Early warning** — Know within a day when production API contracts move under consumed endpoints.
2. **Precision** — Alert only on watched endpoints and meaningful schema/parameter changes.
3. **Traceability** — Tie each run to Genesys build version (S3 + health/check), swagger sha256, and provider release fingerprints.
4. **Low noise on quiet days** — If nothing moved, fetch swagger for archival, update fingerprints, skip heavy analysis.

## How it works (overview)

Two independent fingerprints gate whether full contract analysis runs:

| Target | Speed | What we track |
|--------|--------|----------------|
| **Platform API swagger** | Changes often | Genesys **build version** (e.g. `11087`) plus SHA-256 of canonical `swagger.json` in `data/monitor_state.json` |
| **CX as Code provider** | Release cadence | Latest GitHub **release** tag plus SHA-256 of all `apis.md` files in that release tarball |

When **both** match the last run, the job fetches swagger (daily zip artifact), updates `monitor_state.json`, and **exits success** without contract analysis.

When either changes:

- **Swagger only** — Diff watched contracts against the committed baseline (skip provider tarball download if inventory unchanged).
- **New provider release** — Download that release’s source once, re-harvest `apis.md`, auto-extend the baseline for newly documented endpoints, then diff if swagger also changed.

Only the **latest** provider release matters.

### Build version identity

Build numbers are **not** in `swagger.json` (`info.version` stays `v2`). Each run records the Genesys build from:

- S3 metadata on the swagger redirect (`x-amz-meta-pubapi-build-version`, etc.)
- `Build-Version` from `GET /api/v2/health/check` (same source as SDK release notes)

We set `platform_api_version_sources_agree` when both match; a mismatch prints a warning. Historical snapshots live on S3 as `publicapi-v2-<build>.json`. When the build increments, the drift report includes a **11087 → 11088** section, a link to Developer Center compare, and verification that the prior build’s S3 object matches the last recorded swagger sha256.

### What we watch

The harvest list is every `METHOD /api/v2/...` line in the provider’s `apis.md` files under `examples/` (the inventory maintained by the provider’s `apidocs` tool from proxy/SDK usage). Changes elsewhere in public swagger are ignored.

For each watched operation we compare a **normalized contract**:

- HTTP parameters (name, location, required, schema/types)
- Request and response body schemas (properties added/removed, required sets, type/format/enum changes)
- Resolved Swagger 2.0 `#/definitions/` references

Cosmetic fields (descriptions, `operationId`, most `x-inin-*` extensions) are stripped.

## GitHub Actions

Workflow: [`.github/workflows/platform-api-drift.yml`](.github/workflows/platform-api-drift.yml)

| Trigger | Behavior |
|--------|----------|
| Daily cron (14:00 UTC) | Hash swagger + latest provider release; zip swagger every run; analyze only when fingerprints changed; **fail** on contract drift. |
| `workflow_dispatch` | Same as daily (optional **force analysis**). |
| `workflow_dispatch` + **Refresh baseline** | Fetch latest release, rewrite baseline from live swagger, reset monitor fingerprints. |

**Artifacts:** `platform-api-swagger-<run_id>` → `platform-api-swagger-YYYYMMDD.zip` (`swagger.json` + `metadata.json`: sha256, capture time, S3 and health/check metadata). Repository artifact retention may cap below 400 days.

Scheduled runs **commit** `data/monitor_state.json` (and baseline files when auto-extended for new `apis.md` endpoints).

## When the job fails (and what to do)

| Outcome | Meaning | Typical action |
|--------|---------|----------------|
| Green, fast finish | Swagger and provider inventory unchanged | None |
| Green, analysis ran | Build or provider moved but **no** drift on consumed contracts | Review build transition in logs; optional Developer Center compare |
| **Red** | Contract drift or removed endpoints on the harvest list | Read workflow log and `reports/latest-drift.txt`; fix provider/SDK or plan upgrade; use **Refresh baseline** only after you **accept** the new API and ship provider support |

Exit code `1` = contract drift on a consumed endpoint. Exit code `0` = no drift (including “unchanged, skipped analysis”).

## Local use

```bash
# One-time or after accepting API changes
python3 scripts/check_platform_api_drift.py \
  --provider-dir /path/to/terraform-provider-genesyscloud \
  --write-baseline

# Daily-style monitor (same as CI)
python3 scripts/check_platform_api_drift.py \
  --monitor \
  --provider-release v1.89.0 \
  --provider-dir /path/to/terraform-provider-genesyscloud \
  --swagger-zip artifacts/swagger-$(date -u +%Y%m%d).zip \
  --auto-extend-harvest
```

Optional: `--health-check-url` (defaults to production health/check), `--force-analysis`, `--swagger-url`.

## Committed data

| File | Purpose |
|------|---------|
| `data/monitor_state.json` | Last swagger sha256, Genesys build version, health/check fields, provider release fingerprints |
| `data/platform_api_baseline.json` | Digest index per watched endpoint (+ capture metadata) |
| `data/platform_api_contracts.json.gz` | Normalized contracts for field-level diffs (~1 MB gzip) |

After you intentionally accept API changes and update the provider, run workflow **Refresh baseline** (or local `--write-baseline`) so committed baselines match production again.