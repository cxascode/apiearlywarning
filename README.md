# API Early Warning (CX as Code)

Genesys [Platform API](https://developer.genesys.cloud/) production changes often. The [terraform-provider-genesyscloud](https://github.com/MyPureCloud/terraform-provider-genesyscloud) only uses part of that surface—what’s listed in each resource’s `apis.md`—and releases on its own cadence.

This repo runs a **daily GitHub Actions check**: did production change in a way that affects **API calls CX as Code already makes**? If yes, the workflow fails with details. If not, it archives swagger and exits green.

It’s a maintainer tripwire, not a substitute for release notes or provider upgrades.

## Why

The public swagger is enormous; most edits don’t touch Terraform. We only watch endpoints harvested from the provider’s `apis.md` files (under `examples/`), strip cosmetic swagger noise, and diff real contract shape: parameters, bodies, types, required fields.

We also fingerprint the **latest provider release** so new `apis.md` lines can join the watch list without false alarms. We don’t diff the whole spec or copy Genesys’s SDK rules (optional query param = SDK major). That pipeline is for client libraries; this one is for **HTTP risk on consumed routes**.

## Each day (14:00 UTC)

1. Fetch production swagger and record Genesys build id (S3 metadata + [`/api/v2/health/check`](https://api.mypurecloud.com/api/v2/health/check)—same `Build-Version` as [Developer Center versioning](https://developer.genesys.cloud/platform/api/versioning), e.g. `11087`).
2. Fingerprint the latest provider release `apis.md` set.
3. If both match last run → zip swagger, update `data/monitor_state.json`, done (~seconds).
4. If either changed → compare watched endpoints to the committed baseline. Drift on a consumed route → **fail** and write a report. Build bumps (e.g. `11087 → 11088`) are called out with a link to Genesys compare and a check against the prior S3 snapshot.

Preview swagger and unrelated spec changes are out of scope. Green does not mean “Genesys changed nothing anywhere.”

## When it goes red

Read the workflow log and `reports/latest-drift.txt`. Plan provider/SDK work or a conscious API acceptance.

Use workflow **Refresh baseline** (or local `--write-baseline`) only **after** you mean to adopt the new contract—not to silence CI.

## Automation

[`.github/workflows/platform-api-drift.yml`](.github/workflows/platform-api-drift.yml): daily cron, manual run (optional **force analysis**), manual **Refresh baseline**.

Artifacts: `platform-api-swagger-YYYYMMDD.zip` (swagger + metadata). Scheduled runs may commit `data/` when state or auto-extended baselines change.

## Local

```bash
# After accepting API changes
python3 scripts/check_platform_api_drift.py \
  --provider-dir /path/to/terraform-provider-genesyscloud \
  --write-baseline

# Same as CI
python3 scripts/check_platform_api_drift.py \
  --monitor \
  --provider-release v1.89.0 \
  --provider-dir /path/to/terraform-provider-genesyscloud \
  --swagger-zip artifacts/swagger-$(date -u +%Y%m%d).zip \
  --auto-extend-harvest
```

Exit `1` = drift on a watched endpoint; `0` = no drift (including unchanged skip).

## `data/`

- **`monitor_state.json`** — Yesterday’s swagger hash, build version, provider fingerprints.
- **`platform_api_baseline.json`** — Per-endpoint digests.
- **`platform_api_contracts.json.gz`** — Normalized contracts for field-level diffs.

Committed on purpose; refresh baselines only when you accept the new API picture.