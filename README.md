# API Early Warning (CX as Code)

Genesys [Platform API](https://developer.genesys.cloud/) production changes often. The [terraform-provider-genesyscloud](https://github.com/MyPureCloud/terraform-provider-genesyscloud) only uses part of that surface—what’s listed in each resource’s `apis.md`—and releases on its own cadence.

This repo runs a **daily GitHub Actions check**: did production change in a way that affects **API calls CX as Code already makes**? If yes, the workflow fails with details. If not, it archives swagger and exits green.

It’s a maintainer tripwire, not a substitute for release notes or provider upgrades.

## Why API drift hurts CX as Code

CX as Code is Terraform talking to Genesys through the official provider, which is built on the Platform API Go SDK. Users pin a **provider version** in their stacks; they do not pin a Genesys API build id. When production moves first, you get a gap:

- **Applies and reads start failing** — required fields, renamed properties, stricter validation, or removed operations show up as 4xx errors on resources the provider already manages.
- **Plans look fine until they aren’t** — HCL can be unchanged while the live contract shifted; failures appear on the next create, update, or read during refresh.
- **Upgrades become guesswork** — without a precise diff on *your* consumed routes, teams discover breakage from issues, not from a daily signal ahead of provider releases.
- **Provider releases lag** — a fix usually means a new provider (and SDK) cut that encodes the new contract; early notice buys time to test, patch, or communicate.

Genesys can add API surface without breaking you; this check only fires when something changed on a route the provider already documents as in use.

## What we compare (and ignore)

The public swagger is huge; we only watch `apis.md` harvest under the provider’s `examples/`, strip cosmetic swagger noise, and diff parameters, bodies, types, and required fields. We fingerprint the **latest provider release** so new documented endpoints join the watch list cleanly. We don’t mirror full-spec or SDK semver diff rules—that’s for client libraries, not Terraform HTTP behavior.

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