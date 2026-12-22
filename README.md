# API Early Warning (CX as Code)

Production [Genesys Cloud Platform API](https://developer.genesys.cloud/) changes all the time. New endpoints appear, models gain fields, and occasionally something shifts in a way that can break callers. The [terraform-provider-genesyscloud](https://github.com/MyPureCloud/terraform-provider-genesyscloud) only touches part of that surface—what the maintainers have wired up and listed in each resource’s `apis.md`. Provider releases also ship on their own schedule, usually after the API has already moved.

API Early Warning is a small daily check in GitHub Actions. It answers a practical question: **did production change under any Platform API call that CX as Code already relies on?** If yes, the workflow fails and points you at what changed. If not, it finishes quietly and saves another swagger snapshot for the record.

This is not a replacement for reading Genesys release notes or upgrading the provider. It is a tripwire aimed at people who maintain CX as Code—so surprises show up in CI before they show up in someone’s apply or in a customer environment.

## Why bother?

Genesys publishes swagger often. Each production deploy gets a numeric build id (for example `11087`), the same ids you see on the [Platform API versioning](https://developer.genesys.cloud/platform/api/versioning) page. Most edits in that giant spec never touch Terraform. Documentation tweaks, new endpoints you do not use yet, and preview-only surface area should not wake anyone up.

So we narrow the lens to what the provider already documents as consumed: every `GET /api/v2/...` style line in `apis.md` under the provider’s `examples/` tree. That list is the same inventory the provider’s tooling builds from real SDK usage. We compare live production swagger against a saved baseline **only for those operations**, and we ignore cosmetic differences (descriptions, `operationId`, and most vendor extensions).

We also watch the **latest provider release** on GitHub. When a new release adds `apis.md` lines, we can extend the baseline for newly documented endpoints without treating the whole world as new. We do not chase older provider versions—only what is current.

Genesys’s own SDK repo diffs the **entire** swagger and bumps client library versions aggressively (for example, a new optional query parameter can be a breaking SDK change). That is the right model for generated clients. Our model is narrower: **HTTP contract risk for endpoints Terraform already calls.**

## A normal day

Once a day (14:00 UTC), plus whenever you run the workflow by hand:

1. Download today’s production swagger (the same URL the ecosystem uses: `api.mypurecloud.com/api/v2/docs/swagger`, which lands on S3 as `publicapi-v2-latest.json`).
2. Read the Genesys build id from S3 metadata and cross-check it against `/api/v2/health/check`—the same `Build-Version` that appears in SDK release notes.
3. Resolve the latest `terraform-provider-genesyscloud` release and fingerprint its `apis.md` files.
4. Compare those fingerprints to what we stored last time in `data/monitor_state.json`.

If swagger **and** provider inventory are both unchanged, the job is done in seconds: archive swagger in a zip artifact, update fingerprints, exit green. No deep diff.

If either side moved, we run a real comparison: normalized request/response shapes and parameters for each watched endpoint. Removed operations or meaningful schema changes produce a human-readable report and a **failed** workflow. When the Genesys **build number** steps (say `11087` → `11088`), the report also calls that out, links to Developer Center compare, and checks that the previous build’s snapshot on S3 still matches what we recorded.

Quiet days stay quiet. Interesting days fail loud on purpose.

## What counts as a change?

We care about things that can break callers: parameters added or removed, required flags flipped, property types or enums shifting, models disappearing from an operation you already use. We resolve Swagger `$ref` chains so the comparison is about structure, not raw JSON noise.

We do **not** monitor preview swagger, the full SDK preprocessing pipeline, or parts of the spec the provider has never listed in `apis.md`. A green run here does not mean “Genesys changed nothing anywhere”—only that consumed endpoints still match the baseline you accepted.

## When GitHub turns red

Read the workflow log. If analysis ran, there is a `reports/latest-drift.txt` artifact with endpoint-level detail.

A failure means production diverged from the committed baseline on something CX as Code already consumes. Typical responses:

- Investigate whether the provider or SDK needs an update for the new contract.
- Compare with Genesys’s versioning page if the build id jumped.
- Plan provider work; do **not** silence the alarm by refreshing the baseline until you have deliberately accepted the API change and shipped support.

To **accept** a new production contract after provider work (or a conscious decision that the drift is harmless), run the workflow manually with **Refresh baseline**, or locally use `--write-baseline`. That rewrites the saved contracts and resets fingerprints. Refreshing baseline without understanding the drift defeats the purpose of the check.

Green and fast usually means “nothing moved since yesterday.” Green after analysis means something changed in swagger or provider inventory, but not on your watched endpoints—still worth a glance at logs if Genesys shipped a new build.

## Automation details

Workflow file: [`.github/workflows/platform-api-drift.yml`](.github/workflows/platform-api-drift.yml)

- **Schedule:** daily cron.
- **Manual run:** same as daily; you can enable **force analysis** to run the diff even when fingerprints match (useful for testing).
- **Refresh baseline:** manual only, after you mean to adopt the current API picture.

Each run can upload `platform-api-swagger-YYYYMMDD.zip` (swagger plus metadata: sha256, capture time, build version from S3 and health check). Scheduled success may commit updates under `data/` when fingerprints or auto-extended baselines change.

Build ids do not live inside `swagger.json` (`info.version` is always `v2`). We take them from S3 object metadata and health check, and store them in monitor state and artifact metadata.

## Running it locally

Initialize or refresh the baseline after you accept API changes:

```bash
python3 scripts/check_platform_api_drift.py \
  --provider-dir /path/to/terraform-provider-genesyscloud \
  --write-baseline
```

Same path as CI for a monitor-style run:

```bash
python3 scripts/check_platform_api_drift.py \
  --monitor \
  --provider-release v1.89.0 \
  --provider-dir /path/to/terraform-provider-genesyscloud \
  --swagger-zip artifacts/swagger-$(date -u +%Y%m%d).zip \
  --auto-extend-harvest
```

Exit code `1` means drift on a consumed endpoint; `0` means no drift (including “unchanged, skipped analysis”). Useful flags: `--force-analysis`, `--swagger-url`, `--health-check-url`.

## What’s in `data/`

- **`monitor_state.json`** — Last seen swagger hash, Genesys build version, health-check fields, and provider release fingerprints. This is what “yesterday” means for the daily compare.
- **`platform_api_baseline.json`** — One digest per watched endpoint, plus capture metadata.
- **`platform_api_contracts.json.gz`** — Full normalized contracts used to produce field-level diffs in reports.

Those files are meant to be committed. The daily job updates monitor state when something changes; you refresh baselines only when you choose to.