#!/usr/bin/env python3
"""
Compare live Genesys Cloud Platform API swagger against a baseline for endpoints
CX as Code documents as consumed (provider apis.md).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SWAGGER_URL = "https://api.mypurecloud.com/api/v2/docs/swagger"
HEALTH_CHECK_URL = "https://api.mypurecloud.com/api/v2/health/check"
S3_VERSIONED_SWAGGER_URL = (
    "https://s3.dualstack.us-east-1.amazonaws.com/inin-prod-api/"
    "us-east-1/public-api-v2/swagger-schema/publicapi-v2-{build}.json"
)
DEVELOPER_CENTER_VERSIONING_URL = (
    "https://developer.genesys.cloud/platform/api/versioning"
)
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
APIS_MD_RE = re.compile(
    r"^\* \[(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) (/api/v2/[^\]]+)\]",
    re.MULTILINE,
)

# Fields that do not affect runtime contract for the Terraform provider / Go SDK.
STRIP_OPERATION_KEYS = frozenset(
    {
        "description",
        "summary",
        "operationId",
        "tags",
        "externalDocs",
        "x-inin-documentation",
        "x-inin-visibility",
        "x-inin-category",
        "x-inin-subcategory",
    }
)
STRIP_SCHEMA_KEYS = frozenset(
    {
        "description",
        "example",
        "title",
        "readOnly",
        "default",
    }
)


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str

    def key(self) -> str:
        return f"{self.method.upper()} {self.path}"


@dataclass(frozen=True)
class SwaggerProvenance:
    """Genesys publish metadata from the S3 object behind /api/v2/docs/swagger."""

    source_url: str
    build_version: int | None
    build_time: str | None
    deploy_time: str | None
    last_modified: str | None


@dataclass(frozen=True)
class PlatformApiHealth:
    """Build identity from GET /api/v2/health/check (used in SDK release notes)."""

    name: str | None
    build_version: int | None
    build_time: str | None
    implementation_version: str | None


def _header_get(headers: Any, name: str) -> str | None:
    value = headers.get(name)
    if value is None:
        return None
    text = value.strip()
    return text or None


def provenance_from_http_response(resp: Any) -> SwaggerProvenance:
    headers = resp.headers
    build_raw = _header_get(headers, "x-amz-meta-pubapi-build-version")
    build_version: int | None = None
    if build_raw is not None:
        try:
            build_version = int(build_raw)
        except ValueError:
            build_version = None
    return SwaggerProvenance(
        source_url=str(getattr(resp, "url", "") or ""),
        build_version=build_version,
        build_time=_header_get(headers, "x-amz-meta-pubapi-build-time"),
        deploy_time=_header_get(headers, "x-amz-meta-pubapi-deploy-time"),
        last_modified=_header_get(headers, "Last-Modified"),
    )


def provenance_as_dict(provenance: SwaggerProvenance) -> dict[str, Any]:
    data: dict[str, Any] = {"swagger_source_url": provenance.source_url}
    if provenance.build_version is not None:
        data["platform_api_build_version"] = provenance.build_version
    if provenance.build_time:
        data["platform_api_build_time"] = provenance.build_time
    if provenance.deploy_time:
        data["platform_api_deploy_time"] = provenance.deploy_time
    if provenance.last_modified:
        data["swagger_last_modified"] = provenance.last_modified
    return data


def _parse_build_version(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _health_field(payload: dict[str, Any], *candidates: str) -> Any:
    for key in candidates:
        if key in payload:
            return payload[key]
    normalized = {re.sub(r"[^a-z0-9]", "", k.lower()): v for k, v in payload.items()}
    for key in candidates:
        norm = re.sub(r"[^a-z0-9]", "", key.lower())
        if norm in normalized:
            return normalized[norm]
    return None


def fetch_platform_api_health(url: str) -> PlatformApiHealth:
    with urllib.request.urlopen(url, timeout=60) as resp:
        payload = json.loads(resp.read())
    if not isinstance(payload, dict):
        raise ValueError("health/check response is not a JSON object")
    return PlatformApiHealth(
        name=_health_field(payload, "name"),
        build_version=_parse_build_version(
            _health_field(payload, "Build-Version", "BuildVersion")
        ),
        build_time=_health_field(payload, "Build-Time", "BuildTime"),
        implementation_version=_health_field(
            payload, "Implementation-Version", "ImplementationVersion"
        ),
    )


def health_as_dict(health: PlatformApiHealth) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if health.name:
        data["platform_api_health_name"] = health.name
    if health.build_version is not None:
        data["platform_api_health_build_version"] = health.build_version
    if health.build_time:
        data["platform_api_health_build_time"] = health.build_time
    if health.implementation_version:
        data["platform_api_implementation_version"] = health.implementation_version
    return data


def platform_api_version_sources_agree(
    provenance: SwaggerProvenance, health: PlatformApiHealth
) -> bool | None:
    if provenance.build_version is None or health.build_version is None:
        return None
    return provenance.build_version == health.build_version


def version_source_warnings(
    provenance: SwaggerProvenance, health: PlatformApiHealth
) -> list[str]:
    warnings: list[str] = []
    agree = platform_api_version_sources_agree(provenance, health)
    if agree is False:
        warnings.append(
            "Platform API build version mismatch: "
            f"S3 swagger metadata reports {provenance.build_version}, "
            f"health/check reports {health.build_version}"
        )
    return warnings


def prior_platform_build(prior: dict[str, Any] | None) -> int | None:
    if not prior:
        return None
    return _parse_build_version(prior.get("platform_api_build_version"))


def s3_swagger_url_for_build(build: int) -> str:
    return S3_VERSIONED_SWAGGER_URL.format(build=build)


def build_transition_report_lines(
    prior: dict[str, Any] | None,
    provenance: SwaggerProvenance,
    health: PlatformApiHealth,
) -> list[str]:
    old_build = prior_platform_build(prior)
    new_build = provenance.build_version or health.build_version
    if old_build is None or new_build is None or old_build == new_build:
        return []

    lines: list[str] = [
        "",
        f"Platform API build transition: {old_build} → {new_build}",
        f"  Developer Center compare: {DEVELOPER_CENTER_VERSIONING_URL}",
        f"  Prior swagger object: {s3_swagger_url_for_build(old_build)}",
    ]
    expected_sha = str(prior.get("swagger_sha256", "") or "") if prior else ""
    try:
        old_bytes, _ = fetch_swagger_bytes_and_provenance(s3_swagger_url_for_build(old_build))
        old_sha = sha256_bytes(old_bytes)
        if expected_sha and old_sha == expected_sha:
            lines.append(
                f"  Verified S3 snapshot for build {old_build} matches last recorded swagger sha256."
            )
        elif expected_sha:
            lines.append(
                f"  Warning: S3 snapshot for build {old_build} sha256 differs from last monitor state "
                "(expected if baseline was refreshed without updating state, or canonicalization changed)."
            )
        else:
            lines.append(f"  Fetched S3 snapshot for build {old_build} (no prior sha256 in monitor state).")
    except OSError as err:
        lines.append(f"  Warning: could not fetch publicapi-v2-{old_build}.json: {err}")
    return lines


def fetch_swagger_bytes_and_provenance(url: str) -> tuple[bytes, SwaggerProvenance]:
    with urllib.request.urlopen(url, timeout=120) as resp:
        raw = resp.read()
        provenance = provenance_from_http_response(resp)
    # Canonical JSON so hashes are stable across whitespace / key order from the wire.
    parsed = json.loads(raw)
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return canonical, provenance


def fetch_swagger_bytes(url: str) -> bytes:
    body, _ = fetch_swagger_bytes_and_provenance(url)
    return body


def fetch_swagger(url: str) -> dict[str, Any]:
    return json.loads(fetch_swagger_bytes(url))


def write_swagger_zip(
    path: Path,
    swagger_bytes: bytes,
    *,
    captured_at: str,
    provenance: SwaggerProvenance | None = None,
    health: PlatformApiHealth | None = None,
    version_sources_agree: bool | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta_obj: dict[str, Any] = {
        "captured_at": captured_at,
        "sha256": sha256_bytes(swagger_bytes),
    }
    if provenance is not None:
        meta_obj.update(provenance_as_dict(provenance))
    if health is not None:
        meta_obj.update(health_as_dict(health))
    if version_sources_agree is not None:
        meta_obj["platform_api_version_sources_agree"] = version_sources_agree
    meta = json.dumps(meta_obj, indent=2, sort_keys=True).encode("utf-8")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("swagger.json", swagger_bytes)
        zf.writestr("metadata.json", meta)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint_provider_inventory(provider_root: Path) -> str:
    h = hashlib.sha256()
    for apis_md in sorted(provider_root.rglob("apis.md")):
        rel = apis_md.relative_to(provider_root).as_posix().encode("utf-8")
        h.update(rel)
        h.update(b"\0")
        h.update(apis_md.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def fingerprint_harvest(endpoints: list[Endpoint]) -> str:
    lines = "\n".join(ep.key() for ep in endpoints).encode("utf-8")
    return sha256_bytes(lines)


def endpoints_from_baseline_index(index: dict[str, Any]) -> list[Endpoint]:
    endpoints: list[Endpoint] = []
    for key in sorted(index.get("digests") or {}):
        method, _, path = key.partition(" ")
        if not path:
            continue
        endpoints.append(Endpoint(method=method, path=path))
    return endpoints


def load_monitor_state(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def save_monitor_state(path: Path, state: dict[str, Any]) -> None:
    write_json(path, state)


def harvest_endpoints_from_provider(provider_root: Path) -> list[Endpoint]:
    seen: set[tuple[str, str]] = set()
    endpoints: list[Endpoint] = []
    for apis_md in sorted(provider_root.rglob("apis.md")):
        text = apis_md.read_text(encoding="utf-8", errors="replace")
        for match in APIS_MD_RE.finditer(text):
            method = match.group(1).upper()
            path = match.group(2).strip()
            key = (method, path)
            if key in seen:
                continue
            seen.add(key)
            endpoints.append(Endpoint(method=method, path=path))
    endpoints.sort(key=lambda e: (e.path, e.method))
    return endpoints


def _strip_noise(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k.startswith("x-") and k not in ("x-inin-requires-permissions",):
                continue
            if isinstance(v, (dict, list)):
                out[k] = _strip_noise(v)
            else:
                out[k] = v
        return out
    if isinstance(obj, list):
        return [_strip_noise(x) for x in obj]
    return obj


def resolve_schema(
    node: Any,
    definitions: dict[str, Any],
    stack: frozenset[str] | None = None,
) -> Any:
    if stack is None:
        stack = frozenset()
    if not isinstance(node, dict):
        return node

    if "$ref" in node:
        ref = node["$ref"]
        if not ref.startswith("#/definitions/"):
            return {"$ref": ref}
        name = ref.split("/", 2)[-1]
        if name in stack:
            return {"$ref": ref}
        if name not in definitions:
            return {"$ref": ref, "missing": True}
        return resolve_schema(definitions[name], definitions, stack | {name})

    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in STRIP_SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            props = {
                k: resolve_schema(v, definitions, stack)
                for k, v in sorted(value.items())
            }
            out[key] = props
            continue
        if key in ("items", "additionalProperties") and isinstance(value, dict):
            out[key] = resolve_schema(value, definitions, stack)
            continue
        if key == "allOf" and isinstance(value, list):
            out[key] = [resolve_schema(x, definitions, stack) for x in value]
            continue
        if key == "anyOf" and isinstance(value, list):
            out[key] = [resolve_schema(x, definitions, stack) for x in value]
            continue
        if isinstance(value, (dict, list)):
            out[key] = resolve_schema(value, definitions, stack)
        else:
            out[key] = value
    return out


def normalize_parameters(params: list[dict[str, Any]], definitions: dict[str, Any]) -> list[Any]:
    normalized = []
    for p in sorted(params, key=lambda x: (x.get("in", ""), x.get("name", ""))):
        item = {k: v for k, v in p.items() if k not in STRIP_SCHEMA_KEYS}
        if "schema" in item:
            item["schema"] = resolve_schema(item["schema"], definitions)
        normalized.append(_strip_noise(item))
    return normalized


def normalize_operation(
    method: str,
    path: str,
    operation: dict[str, Any],
    definitions: dict[str, Any],
) -> dict[str, Any]:
    op = {k: v for k, v in operation.items() if k not in STRIP_OPERATION_KEYS}
    if "parameters" in op:
        op["parameters"] = normalize_parameters(op["parameters"], definitions)
    if "responses" in op:
        responses: dict[str, Any] = {}
        for code, spec in sorted(op["responses"].items(), key=lambda x: x[0]):
            if not isinstance(spec, dict):
                responses[code] = spec
                continue
            r = {k: v for k, v in spec.items() if k not in STRIP_SCHEMA_KEYS}
            if "schema" in r:
                r["schema"] = resolve_schema(r["schema"], definitions)
            responses[code] = _strip_noise(r)
        op["responses"] = responses
    contract = _strip_noise(op)
    contract["_endpoint"] = f"{method.upper()} {path}"
    return contract


def build_contracts(
    swagger: dict[str, Any], endpoints: list[Endpoint]
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    paths = swagger.get("paths") or {}
    definitions = swagger.get("definitions") or {}
    contracts: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    for ep in endpoints:
        path_item = paths.get(ep.path)
        if path_item is None:
            warnings.append(f"Consumed endpoint not in swagger: {ep.key()}")
            continue
        method_key = ep.method.lower()
        if method_key not in path_item:
            warnings.append(f"Method missing on swagger path: {ep.key()}")
            continue
        operation = path_item[method_key]
        if not isinstance(operation, dict):
            warnings.append(f"Invalid operation entry: {ep.key()}")
            continue
        contract = normalize_operation(method_key, ep.path, operation, definitions)
        contracts[ep.key()] = contract

    return contracts, warnings


def contract_digest(contract: dict[str, Any]) -> str:
    payload = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_baseline_index(
    contracts: dict[str, dict[str, Any]],
    *,
    swagger_url: str,
    provider_dir: str,
    warnings: list[str],
    provenance: SwaggerProvenance | None = None,
    health: PlatformApiHealth | None = None,
    version_sources_agree: bool | None = None,
) -> dict[str, Any]:
    index: dict[str, Any] = {
        "schema": "cxascode.platform_api_baseline.v2",
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "swagger_url": swagger_url,
        "provider_dir": provider_dir,
        "endpoint_count": len(contracts),
        "warnings": warnings,
        "contracts_archive": "platform_api_contracts.json.gz",
        "digests": {
            key: contract_digest(body) for key, body in sorted(contracts.items())
        },
    }
    if provenance is not None:
        index.update(provenance_as_dict(provenance))
    if health is not None:
        index.update(health_as_dict(health))
    if version_sources_agree is not None:
        index["platform_api_version_sources_agree"] = version_sources_agree
    return index


def load_contracts_archive(path: Path) -> dict[str, dict[str, Any]]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid contracts archive: {path}")
    return data


def write_contracts_archive(path: Path, contracts: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {key: contracts[key] for key in sorted(contracts)}
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=9) as fh:
        json.dump(payload, fh, separators=(",", ":"), sort_keys=True)


def _type_label(schema: Any) -> str:
    if not isinstance(schema, dict):
        return json.dumps(schema, sort_keys=True)
    if "$ref" in schema:
        return schema["$ref"]
    parts = []
    if "type" in schema:
        parts.append(str(schema["type"]))
    if "format" in schema:
        parts.append(f"format={schema['format']}")
    if "enum" in schema:
        parts.append("enum[...]")
    return " ".join(parts) if parts else "object"


def diff_contracts(
    old: dict[str, Any], new: dict[str, Any], prefix: str = ""
) -> list[str]:
    changes: list[str] = []
    if type(old) != type(new):
        changes.append(f"{prefix}: type changed {type(old).__name__} -> {type(new).__name__}")
        return changes

    if isinstance(old, dict):
        old_keys = set(old.keys())
        new_keys = set(new.keys())
        for k in sorted(old_keys - new_keys):
            if k == "_endpoint":
                continue
            changes.append(f"{prefix}.{k}: removed")
        for k in sorted(new_keys - old_keys):
            if k == "_endpoint":
                continue
            changes.append(f"{prefix}.{k}: added ({_type_label(new[k])})")
        for k in sorted(old_keys & new_keys):
            if k == "_endpoint":
                continue
            sub = f"{prefix}.{k}" if prefix else k
            if k == "required" and isinstance(old[k], list) and isinstance(new[k], list):
                o_set, n_set = set(old[k]), set(new[k])
                for name in sorted(o_set - n_set):
                    changes.append(f"{sub}: property {name!r} no longer required")
                for name in sorted(n_set - o_set):
                    changes.append(f"{sub}: property {name!r} now required")
                continue
            if k == "properties" and isinstance(old[k], dict) and isinstance(new[k], dict):
                o_props, n_props = old[k], new[k]
                for pname in sorted(set(o_props) - set(n_props)):
                    changes.append(f"{sub}.{pname}: property removed")
                for pname in sorted(set(n_props) - set(o_props)):
                    changes.append(
                        f"{sub}.{pname}: property added ({_type_label(n_props[pname])})"
                    )
                for pname in sorted(set(o_props) & set(n_props)):
                    if o_props[pname] != n_props[pname]:
                        changes.extend(
                            diff_contracts(
                                o_props[pname],
                                n_props[pname],
                                f"{sub}.{pname}",
                            )
                        )
                continue
            if old[k] != new[k]:
                if isinstance(old[k], (dict, list)):
                    changes.extend(diff_contracts(old[k], new[k], sub))
                else:
                    changes.append(f"{sub}: {old[k]!r} -> {new[k]!r}")
        return changes

    if isinstance(old, list):
        if old != new:
            changes.append(f"{prefix}: list changed")
        return changes

    if old != new:
        changes.append(f"{prefix}: {old!r} -> {new!r}")
    return changes


def compare_baselines(
    baseline_index: dict[str, Any],
    current_contracts: dict[str, dict[str, Any]],
    archived_contracts: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    drift_reports: list[str] = []
    removed_endpoints: list[str] = []

    base_digests: dict[str, str] = baseline_index.get("digests") or {}
    cur_digests = {key: contract_digest(body) for key, body in current_contracts.items()}

    for key in sorted(set(base_digests) - set(cur_digests)):
        removed_endpoints.append(key)

    for key in sorted(set(base_digests) & set(cur_digests)):
        if base_digests[key] == cur_digests[key]:
            continue
        old_body = archived_contracts.get(key)
        new_body = current_contracts[key]
        if old_body is None:
            drift_reports.append(f"=== {key} ===")
            drift_reports.append("  - contract changed (no archived baseline body)")
            continue
        changes = diff_contracts(old_body, new_body)
        if not changes:
            continue
        drift_reports.append(f"=== {key} ===")
        drift_reports.extend(f"  - {line}" for line in changes)

    return drift_reports, removed_endpoints, sorted(set(cur_digests) - set(base_digests))


def extend_baseline_for_endpoints(
    baseline_index: dict[str, Any],
    archived: dict[str, dict[str, Any]],
    contracts: dict[str, dict[str, Any]],
    new_keys: list[str],
) -> None:
    digests = baseline_index.setdefault("digests", {})
    for key in new_keys:
        body = contracts[key]
        digests[key] = contract_digest(body)
        archived[key] = body


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _swagger_unchanged(
    prior: dict[str, Any] | None, swagger_sha: str, provenance: SwaggerProvenance
) -> bool:
    if prior is None or prior.get("swagger_sha256") != swagger_sha:
        return False
    prior_build = prior.get("platform_api_build_version")
    if prior_build is None or provenance.build_version is None:
        return True
    try:
        return int(prior_build) == provenance.build_version
    except (TypeError, ValueError):
        return True


def _print_swagger_provenance(
    provenance: SwaggerProvenance, health: PlatformApiHealth | None = None
) -> None:
    if provenance.build_version is not None:
        deploy = provenance.deploy_time or provenance.last_modified or "unknown"
        print(
            f"Platform API build version: {provenance.build_version} "
            f"(deployed {deploy})"
        )
    elif provenance.source_url:
        print(f"Platform API swagger URL: {provenance.source_url}")
    else:
        print("Platform API build version: unavailable (no S3 metadata on response)")
    if health and health.build_version is not None:
        print(
            f"Health/check Build-Version: {health.build_version}"
            + (
                f" (implementation {health.implementation_version})"
                if health.implementation_version
                else ""
            )
        )


def run_monitor(args: argparse.Namespace) -> int:
    captured_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_path: Path = args.monitor_state
    prior = load_monitor_state(state_path)

    swagger_bytes, provenance = fetch_swagger_bytes_and_provenance(args.swagger_url)
    swagger_sha = sha256_bytes(swagger_bytes)
    health = fetch_platform_api_health(args.health_check_url)
    version_agree = platform_api_version_sources_agree(provenance, health)
    for warning in version_source_warnings(provenance, health):
        print(f"Warning: {warning}", file=sys.stderr)
    print(f"Platform API swagger sha256: {swagger_sha}")
    _print_swagger_provenance(provenance, health)

    if args.swagger_zip:
        write_swagger_zip(
            args.swagger_zip,
            swagger_bytes,
            captured_at=captured_at,
            provenance=provenance,
            health=health,
            version_sources_agree=version_agree,
        )
        print(f"Wrote swagger archive: {args.swagger_zip}")

    provider_release = args.provider_release or ""
    provider_inventory_sha = args.provider_inventory_sha256 or ""
    harvest_sha = prior.get("harvest_fingerprint", "") if prior else ""

    if args.provider_dir and args.provider_dir.is_dir():
        provider_inventory_sha = fingerprint_provider_inventory(args.provider_dir)
        endpoints = harvest_endpoints_from_provider(args.provider_dir)
        harvest_sha = fingerprint_harvest(endpoints)
        print(
            f"Provider {provider_release or '(no tag)'} inventory sha256: {provider_inventory_sha}"
        )
        print(f"Harvested {len(endpoints)} endpoints (fingerprint {harvest_sha[:12]}…)")
    elif prior:
        provider_release = provider_release or str(prior.get("provider_release_tag", ""))
        provider_inventory_sha = provider_inventory_sha or str(
            prior.get("provider_inventory_sha256", "")
        )
        harvest_sha = str(prior.get("harvest_fingerprint", harvest_sha))
        endpoints = None
        print("Provider source unchanged; reusing baseline endpoint inventory.")
    else:
        print("Provider directory required on first monitor run.", file=sys.stderr)
        return 2

    swagger_same = _swagger_unchanged(prior, swagger_sha, provenance)
    # Inventory + harvest fingerprints are the source of truth; the release tag can bump
    # without apis.md changes (or we may record a new tag after the first fetch).
    provider_same = (
        prior is not None
        and provider_inventory_sha
        and harvest_sha
        and prior.get("provider_inventory_sha256") == provider_inventory_sha
        and prior.get("harvest_fingerprint") == harvest_sha
    )

    if swagger_same and provider_same and not args.force_analysis:
        print("Swagger and provider release inventory unchanged — skipping contract analysis.")
        _write_monitor_state(
            state_path,
            swagger_sha=swagger_sha,
            swagger_checked_at=captured_at,
            provenance=provenance,
            health=health,
            version_sources_agree=version_agree,
            provider_release=provider_release,
            provider_inventory_sha=provider_inventory_sha,
            harvest_sha=harvest_sha,
        )
        return 0

    if not args.baseline.is_file() or not args.contracts_archive.is_file():
        print("Baseline missing; run --write-baseline first.", file=sys.stderr)
        return 2

    baseline_index = json.loads(args.baseline.read_text(encoding="utf-8"))
    archived = load_contracts_archive(args.contracts_archive)

    if endpoints is None:
        endpoints = endpoints_from_baseline_index(baseline_index)
        print(f"Using {len(endpoints)} endpoints from committed baseline index.")

    swagger = json.loads(swagger_bytes)
    contracts, warnings = build_contracts(swagger, endpoints)
    print(f"Built contracts for {len(contracts)} swagger operations")
    if warnings:
        print(f"Warnings ({len(warnings)}):")
        for w in warnings[:15]:
            print(f"  {w}")
        if len(warnings) > 15:
            print(f"  ... and {len(warnings) - 15} more")

    drift, removed, new_keys = compare_baselines(baseline_index, contracts, archived)
    baseline_touched = False

    if new_keys and args.auto_extend_harvest:
        extend_baseline_for_endpoints(baseline_index, archived, contracts, new_keys)
        baseline_touched = True
        print(f"Extended baseline for {len(new_keys)} newly harvested endpoint(s).")
        for key in new_keys[:20]:
            print(f"  + {key}")
        if len(new_keys) > 20:
            print(f"  ... and {len(new_keys) - 20} more")
    elif new_keys:
        for key in new_keys:
            drift.append(f"=== {key} ===")
            drift.append("  - endpoint newly present in harvest list (no baseline entry)")

    lines: list[str] = []
    lines.append("Platform API drift check (CX as Code consumed endpoints)")
    lines.append(f"Baseline captured: {baseline_index.get('captured_at', 'unknown')}")
    lines.append(f"Live check time:   {captured_at}")
    lines.append(f"Provider release:  {provider_release}")
    if provenance.build_version is not None:
        lines.append(f"Platform API build: {provenance.build_version}")
    if health.implementation_version:
        lines.append(
            f"Platform API implementation: {health.implementation_version}"
        )
    lines.extend(build_transition_report_lines(prior, provenance, health))
    for warning in version_source_warnings(provenance, health):
        lines.append(f"Version source warning: {warning}")
    lines.append(f"Endpoints watched: {len(baseline_index.get('digests', {}))}")
    if removed:
        lines.append("")
        lines.append("Removed from swagger (were in baseline):")
        for ep in removed:
            lines.append(f"  - {ep}")
    if drift:
        lines.append("")
        lines.append("Contract changes:")
        lines.extend(drift)
    else:
        lines.append("")
        lines.append("No contract drift detected for consumed endpoints.")

    report_text = "\n".join(lines) + "\n"
    print(report_text)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report_text, encoding="utf-8")

    if baseline_touched:
        baseline_index["captured_at"] = captured_at
        baseline_index["provider_release_tag"] = provider_release
        baseline_index["endpoint_count"] = len(baseline_index.get("digests", {}))
        write_json(args.baseline, baseline_index)
        write_contracts_archive(args.contracts_archive, archived)
        print("Updated baseline files after harvest extension.")

    _write_monitor_state(
        state_path,
        swagger_sha=swagger_sha,
        swagger_checked_at=captured_at,
        provenance=provenance,
        health=health,
        version_sources_agree=version_agree,
        provider_release=provider_release,
        provider_inventory_sha=provider_inventory_sha,
        harvest_sha=harvest_sha,
    )

    if drift or removed:
        return 1
    return 0


def _write_monitor_state(
    path: Path,
    *,
    swagger_sha: str,
    swagger_checked_at: str,
    provenance: SwaggerProvenance,
    health: PlatformApiHealth,
    version_sources_agree: bool | None,
    provider_release: str,
    provider_inventory_sha: str,
    harvest_sha: str,
) -> None:
    state: dict[str, Any] = {
        "schema": "cxascode.platform_api_monitor.v1",
        "swagger_sha256": swagger_sha,
        "swagger_checked_at": swagger_checked_at,
        "provider_release_tag": provider_release,
        "provider_inventory_sha256": provider_inventory_sha,
        "harvest_fingerprint": harvest_sha,
    }
    state.update(provenance_as_dict(provenance))
    state.update(health_as_dict(health))
    if version_sources_agree is not None:
        state["platform_api_version_sources_agree"] = version_sources_agree
    write_json(path, state)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--monitor",
        action="store_true",
        help="Daily gate: hash swagger + provider release, skip analysis when unchanged",
    )
    parser.add_argument(
        "--monitor-state",
        type=Path,
        default=Path("data/monitor_state.json"),
        help="Last accepted swagger/provider fingerprints",
    )
    parser.add_argument(
        "--provider-release",
        type=str,
        default="",
        help="Provider git tag for this run (latest release in CI)",
    )
    parser.add_argument(
        "--provider-inventory-sha256",
        type=str,
        default="",
        help="Precomputed apis.md inventory hash (optional)",
    )
    parser.add_argument(
        "--swagger-zip",
        type=Path,
        help="Write fetched swagger bytes to a zip (swagger.json + metadata.json)",
    )
    parser.add_argument(
        "--auto-extend-harvest",
        action="store_true",
        help="Add newly harvested endpoints to baseline without failing",
    )
    parser.add_argument(
        "--force-analysis",
        action="store_true",
        help="Run contract diff even when swagger/provider fingerprints are unchanged",
    )
    parser.add_argument(
        "--print-provider-fingerprint",
        action="store_true",
        help="Print apis.md inventory sha256 for --provider-dir and exit",
    )
    parser.add_argument(
        "--provider-dir",
        type=Path,
        help="Checkout of terraform-provider-genesyscloud (latest release tarball)",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=Path("data/platform_api_baseline.json"),
        help="Committed baseline index (digests + metadata)",
    )
    parser.add_argument(
        "--contracts-archive",
        type=Path,
        default=Path("data/platform_api_contracts.json.gz"),
        help="Gzip JSON map of normalized contracts for detailed diffs",
    )
    parser.add_argument(
        "--swagger-url",
        default=SWAGGER_URL,
        help="Platform API swagger URL",
    )
    parser.add_argument(
        "--health-check-url",
        default=HEALTH_CHECK_URL,
        help="Platform API health/check URL (Build-Version cross-check)",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="Write baseline from current swagger (initialize or refresh)",
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="Optional path for human-readable drift report",
    )
    args = parser.parse_args()

    if args.print_provider_fingerprint:
        if not args.provider_dir or not args.provider_dir.is_dir():
            print("--provider-dir is required.", file=sys.stderr)
            return 2
        print(fingerprint_provider_inventory(args.provider_dir))
        return 0

    if args.monitor:
        return run_monitor(args)

    if not args.provider_dir or not args.provider_dir.is_dir():
        print("--provider-dir is required unless --monitor is used.", file=sys.stderr)
        return 2

    endpoints = harvest_endpoints_from_provider(args.provider_dir)
    if not endpoints:
        print("No endpoints harvested from apis.md files.", file=sys.stderr)
        return 2

    print(f"Harvested {len(endpoints)} consumed endpoints from provider apis.md")
    swagger_bytes, provenance = fetch_swagger_bytes_and_provenance(args.swagger_url)
    health = fetch_platform_api_health(args.health_check_url)
    version_agree = platform_api_version_sources_agree(provenance, health)
    for warning in version_source_warnings(provenance, health):
        print(f"Warning: {warning}", file=sys.stderr)
    _print_swagger_provenance(provenance, health)
    swagger = json.loads(swagger_bytes)
    contracts, warnings = build_contracts(swagger, endpoints)
    print(f"Built contracts for {len(contracts)} swagger operations")
    if warnings:
        print(f"Warnings ({len(warnings)}):")
        for w in warnings[:20]:
            print(f"  {w}")
        if len(warnings) > 20:
            print(f"  ... and {len(warnings) - 20} more")

    index = build_baseline_index(
        contracts,
        swagger_url=args.swagger_url,
        provider_dir=str(args.provider_dir),
        warnings=warnings,
        provenance=provenance,
        health=health,
        version_sources_agree=version_agree,
    )

    if args.write_baseline:
        write_json(args.baseline, index)
        write_contracts_archive(args.contracts_archive, contracts)
        print(f"Wrote baseline index: {args.baseline}")
        print(f"Wrote contracts archive: {args.contracts_archive}")
        return 0

    if not args.baseline.is_file():
        print(
            f"Baseline missing at {args.baseline}. "
            "Run with --write-baseline once to create it.",
            file=sys.stderr,
        )
        return 2

    if not args.contracts_archive.is_file():
        print(
            f"Contracts archive missing at {args.contracts_archive}. "
            "Re-run --write-baseline to create it.",
            file=sys.stderr,
        )
        return 2

    baseline_index = json.loads(args.baseline.read_text(encoding="utf-8"))
    archived = load_contracts_archive(args.contracts_archive)
    drift, removed, new_keys = compare_baselines(baseline_index, contracts, archived)
    if new_keys:
        for key in new_keys:
            drift.append(f"=== {key} ===")
            drift.append("  - endpoint newly present in harvest list (no baseline entry)")

    lines: list[str] = []
    lines.append("Platform API drift check (CX as Code consumed endpoints)")
    lines.append(f"Baseline captured: {baseline_index.get('captured_at', 'unknown')}")
    lines.append(f"Live check time:   {index.get('captured_at')}")
    lines.append(f"Endpoints watched: {len(baseline_index.get('digests', {}))}")
    if removed:
        lines.append("")
        lines.append("Removed from swagger (were in baseline):")
        for ep in removed:
            lines.append(f"  - {ep}")
    if drift:
        lines.append("")
        lines.append("Contract changes:")
        lines.extend(drift)
    else:
        lines.append("")
        lines.append("No contract drift detected for consumed endpoints.")

    report_text = "\n".join(lines) + "\n"
    print(report_text)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(report_text, encoding="utf-8")

    if drift or removed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())