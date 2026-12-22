# API Early Warning (CX as Code)

Daily check that the [Genesys Cloud Platform API](https://developer.genesys.cloud/) swagger has not changed in ways that affect endpoints the [terraform-provider-genesyscloud](https://github.com/MyPureCloud/terraform-provider-genesyscloud) already consumes via the Go SDK.

## Two moving targets

| Target | Speed | What we track |
|--------|--------|----------------|
| **Platform API swagger** | Changes often | Genesys **build version** (e.g. `11087`, same id as [Developer Center versioning](https://developer.genesys.cloud/platform/api/versioning)) plus SHA-256 of canonical `swagger.json` in `data/monitor_state.json` |
| **CX as Code provider** | Release cadence | Latest GitHub **release** tag plus SHA-256 of all `apis.md` files in that release tarball |

When **both** fingerprints match the last run, the job fetches swagger (for the daily zip artifact), writes `monitor_state.json`, and **exits success without contract analysis**.

When either changes:

- **Swagger only** — diff watched contracts against the committed baseline (no provider tarball download if the release tag is unchanged).
- **New provider release** — download that release’s source tarball once, re-harvest `apis.md`, auto-extend the baseline for newly documented endpoints, then diff if swagger also changed.

Only the latest provider release matters; older releases are not compared.

## What it watches

The harvest list is every `METHOD /api/v2/...` line in the provider’s `apis.md` files under `examples/` (the same inventory maintained by the provider’s `apidocs` tool from proxy/SDK usage). Changes elsewhere in the public swagger are ignored.

For each watched operation the checker compares a normalized contract:

- HTTP parameters (name, location, required, schema/types)
- Request and response body schemas (properties added/removed, required sets, type/format/enum changes)
- Resolved Swagger 2.0 `#/definitions/` references

Cosmetic swagger fields (descriptions, `operationId`, most `x-inin-*` extensions) are stripped so you are not alerted for documentation-only edits.

## GitHub Actions

Workflow: [`.github/workflows/platform-api-drift.yml`](.github/workflows/platform-api-drift.yml)

| Trigger | Behavior |
|--------|----------|
| Daily cron (14:00 UTC) | Hash swagger + latest provider release; zip swagger to an artifact every run; analyze only when a hash changed; **fail** on contract drift. |
| `workflow_dispatch` | Same as daily (optional **force analysis**). |
| `workflow_dispatch` + **Refresh baseline** | Fetch latest release, rewrite baseline from live swagger, reset monitor fingerprints. |

**Artifacts:** `platform-api-swagger-<run_id>` contains `platform-api-swagger-YYYYMMDD.zip` (`swagger.json` + `metadata.json` with sha256, capture time, S3 publish metadata, and `/api/v2/health/check` fields including `platform_api_implementation_version`). Retention is 400 days for historical comparison.

Build versions are **not** in `swagger.json` (`info.version` is always `v2`). Each run records build **11087** from two sources and requires them to agree: S3 metadata on the swagger redirect (`x-amz-meta-pubapi-build-version`) and `Build-Version` from `GET /api/v2/health/check` (same source Genesys SDK release notes use). Historical snapshots live on S3 as `publicapi-v2-<build>.json`. When the build number changes, the drift report adds a **11087 → 11088** section, links to [Developer Center versioning](https://developer.genesys.cloud/platform/api/versioning), and verifies the prior build’s S3 object against the last recorded swagger sha256.

Scheduled runs commit `data/monitor_state.json` (and baseline files when auto-extended for new `apis.md` endpoints).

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

Exit code `1` means contract drift on a consumed endpoint; `0` means no drift (including “nothing changed, skipped analysis”).

## Committed data

| File | Purpose |
|------|---------|
| `data/monitor_state.json` | Last seen swagger sha256, Genesys build version, and provider release fingerprints |
| `data/platform_api_baseline.json` | Digest index per watched endpoint |
| `data/platform_api_contracts.json.gz` | Normalized contracts for field-level diffs (~1 MB gzip) |

Refresh baseline files manually via workflow **Refresh baseline** after you ship provider support for an API change.