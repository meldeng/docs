#!/usr/bin/env python3
"""Generate Mintlify docs.json for Meld's versioned API reference."""

import argparse
import copy
import json
from pathlib import Path

PUBLIC_VERSION_ORDER = [
    "20260203",
    "20250304",
    "20231219",
]

PUBLIC_SERVICES = [
    "crypto",
    "networkpartner",
    "banklinking",
    "payments",
    "customer",
    "webhooks",
    "beta",
]

SERVICES_BY_VERSION = {
    "20260203": PUBLIC_SERVICES,
    "20250304": [s for s in PUBLIC_SERVICES if s != "networkpartner"],
    "20231219": [s for s in PUBLIC_SERVICES if s != "networkpartner"],
}

SECTIONS_BY_VERSION = SERVICES_BY_VERSION

TAB_LABELS = {
    "crypto": "Crypto",
    "banklinking": "Bank Linking",
    "payments": "Payments",
    "customer": "Customer",
    "webhooks": "Webhooks",
    "beta": "Beta",
    "networkpartner": "Network Partners",
}

SERVICE_ROUTE_SEGMENTS = {
    "crypto": "crypto",
    "banklinking": "bank-linking",
    "payments": "payments",
    "customer": "customer",
    "webhooks": "webhooks",
    "beta": "beta",
    "networkpartner": "network-partners",
}


def version_display(vkey: str) -> str:
    return f"{vkey[:4]}-{vkey[4:6]}-{vkey[6:8]}"


def extract_docs_tab(template_docs: dict) -> dict:
    nav = template_docs.get("navigation", {})
    for tab in nav.get("tabs", []):
        if tab.get("tab") == "Documentation":
            return copy.deepcopy(tab)
    for version in nav.get("versions", []):
        for tab in version.get("tabs", []):
            if tab.get("tab") == "Documentation":
                return copy.deepcopy(tab)
    raise ValueError("Could not find a Documentation tab in the template.")


def openapi_config(service: str, version_key: str) -> dict:
    route = SERVICE_ROUTE_SEGMENTS[service]
    # Same directory for every API version so endpoint URLs stay stable when switching versions.
    return {
        "source": f"openapi/{service}-{version_key}.json",
        "directory": f"api-reference/{route}",
    }


def api_groups_for_version(version_key: str) -> list:
    return [
        {
            "group": TAB_LABELS[service],
            "openapi": openapi_config(service, version_key),
        }
        for service in SECTIONS_BY_VERSION[version_key]
    ]


def api_reference_tab_for_version(version_key: str) -> dict:
    return {
        "tab": "API Reference",
        "groups": api_groups_for_version(version_key),
    }


def build_version_entry(version_key: str, docs_tab: dict, is_default: bool) -> dict:
    entry = {
        "version": version_display(version_key),
        "tabs": [
            copy.deepcopy(docs_tab),
            api_reference_tab_for_version(version_key),
        ],
    }
    if is_default:
        entry["default"] = True
        entry["tag"] = "Latest"
    return entry


def merge_redirects(template_redirects: list, current_redirects: list) -> list:
    """Keep redirects added straight to docs.json, which the template does not have yet."""
    known = {redirect["source"] for redirect in template_redirects}
    extra = [redirect for redirect in current_redirects if redirect["source"] not in known]
    for redirect in extra:
        print(f"  WARNING docs.json redirect {redirect['source']} is not in the template: kept")
    return template_redirects + extra


def validate_openapi_sources(repo_root: Path):
    missing = []
    for version_key in PUBLIC_VERSION_ORDER:
        for service in SECTIONS_BY_VERSION[version_key]:
            path = repo_root / f"openapi/{service}-{version_key}.json"
            if not path.exists():
                missing.append(path)
    if missing:
        joined = "\n".join(str(path) for path in missing)
        raise FileNotFoundError(f"Missing OpenAPI files:\n{joined}")


def main():
    parser = argparse.ArgumentParser(description="Generate docs.json for Mintlify versioned API reference")
    parser.add_argument("--docs", default="docs.json", help="Path to docs.json output")
    parser.add_argument("--template", default="docs.template.json", help="Path to docs template")
    parser.add_argument("--version", default="all", help="Retained for workflow compatibility; docs.json is rebuilt in full")
    parser.add_argument("--service", default="all", help="Retained for workflow compatibility; docs.json is rebuilt in full")
    args = parser.parse_args()

    docs_path = Path(args.docs)
    template_path = Path(args.template)
    repo_root = docs_path.parent.resolve()

    template_docs = json.loads(template_path.read_text(encoding="utf-8"))
    docs_tab = extract_docs_tab(template_docs)
    validate_openapi_sources(repo_root)

    generated = {key: value for key, value in template_docs.items() if key != "navigation"}
    if docs_path.exists():
        current_docs = json.loads(docs_path.read_text(encoding="utf-8"))
        redirects = merge_redirects(generated.get("redirects", []), current_docs.get("redirects", []))
        if redirects:
            generated["redirects"] = redirects
    generated["navigation"] = {
        "versions": [
            build_version_entry(version_key, docs_tab, is_default=(index == 0))
            for index, version_key in enumerate(PUBLIC_VERSION_ORDER)
        ]
    }

    docs_path.write_text(json.dumps(generated, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {docs_path} with {len(PUBLIC_VERSION_ORDER)} public versions")


if __name__ == "__main__":
    main()
