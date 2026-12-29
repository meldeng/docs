#!/usr/bin/env python3
"""Normalize Meld OpenAPI files for Mintlify versioned reference."""

import argparse
import copy
from html import unescape
from html.parser import HTMLParser
import json
import re
from pathlib import Path

SERVICE_ROUTE_SEGMENTS = {
    "crypto": "crypto",
    "banklinking": "bank-linking",
    "payments": "payments",
    "customer": "customer",
    "webhooks": "webhooks",
    "beta": "beta",
    "networkpartner": "network-partners",
}

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "options", "head", "trace"}

PATH_PRIORITY_BY_SERVICE = {
    "crypto": [
        "/payments/crypto/quote",
        "/crypto/session/widget",
        "/crypto/session/widget/transactions/{transactionId}",
        "/payments/transactions/{id}",
        "/payments/transactions",
        "/payments/transactions/sessions/{sessionId}",
    ],
}

OVERLAY_PATH = Path(__file__).with_name("openapi-error-overlay.json")


def apply_error_overlay(payload: dict, spec_path: Path) -> int:
    """Re-attach error responses the backend export does not declare.

    Several statuses (404/408/409/422) are documented per operation in this repo but are not
    emitted by springdoc, so a plain regeneration silently drops them — 33 responses across the
    current specs at the time of writing. The overlay records those bodies per
    spec/path/method/status; this puts them back after each sync, without touching anything the
    export does declare.

    Regenerate the overlay when the export starts declaring a status itself: the entry becomes a
    no-op, and deleting it keeps the export authoritative.
    """
    if not OVERLAY_PATH.exists():
        return 0
    overlay = json.loads(OVERLAY_PATH.read_text(encoding="utf-8"))
    spec = overlay.get(spec_path.stem)
    if not spec:
        return 0
    restored = 0
    for path, methods in spec.items():
        operations = payload.get("paths", {}).get(path)
        if not operations:
            continue
        for method, responses in methods.items():
            operation = operations.get(method)
            if not isinstance(operation, dict):
                continue
            existing = operation.setdefault("responses", {})
            for status, body in responses.items():
                if status not in existing:
                    existing[status] = body
                    restored += 1
                elif "content" not in existing[status] and "content" in body:
                    existing[status]["content"] = body["content"]
                    restored += 1
    return restored


# The offramp endpoint has one handler for every Meld-Version, but the backend export types
# `fiatPayoutMethod.details` as an open map, and its examples still use retired payout types.
# From this version on, publish the beneficiary keys partners send, the typed bank identifier
# and one example per corridor. Older versions keep what they show today.
OFFRAMP_DETAILS_FIRST_VERSION = "20260203"
OFFRAMP_PATH = "/crypto/order/headless/offramp"

PAYOUT_REQUIREMENTS_LOOKUP = (
    "Call `GET /network-partner/supported/payment-methods/requirements` for the keys a country and "
    "payment method need. Without a `serviceProvider` it returns every provider's requirements; "
    "filter by `serviceProvider` for one provider's."
)

BANK_IDENTIFIER_SCHEMA = {
    "type": "object",
    "description": (
        "Names the beneficiary's bank. `GET /network-partner/banks?countryCode=CO` lists the banks you "
        "can name in a country, each with its Meld `code` and, where the bank has them, its "
        "`nationalCode` and `swiftBic`. Send one of them.\n\n"
        "An unknown `type`, a blank `value`, or an identifier that names no bank the provider can pay "
        "out to returns `BANK_NOT_RESOLVED`, and no order is created. So does a payment method that "
        "needs a bank when `bankIdentifier` is missing, or a country the provider has no bank list for."
    ),
    "required": ["type", "value"],
    "properties": {
        "type": {
            "type": "string",
            "description": (
                "Which identifier `value` holds:\n\n"
                "- `BANK_DIRECTORY_CODE`: the bank's Meld `code`, such as `BANCOLOMBIA`.\n"
                "- `NATIONAL_BANK_CODE`: the bank's `nationalCode`, its code in the country's clearing "
                "scheme, such as Colombia's ACH code or the first three digits of a Peruvian CCI. "
                "Leading zeros are ignored.\n"
                "- `SWIFT_BIC`: the bank's `swiftBic`, 8 or 11 characters, for a bank in the order's "
                "country.\n\n"
                "A bank with no `nationalCode` or `swiftBic` can be named only by its `code`."
            ),
            "enum": ["BANK_DIRECTORY_CODE", "NATIONAL_BANK_CODE", "SWIFT_BIC"],
            "example": "BANK_DIRECTORY_CODE",
        },
        "value": {
            "type": "string",
            "description": "The bank's `code`, `nationalCode` or `swiftBic`, matching `type`.",
            "example": "BANCOLOMBIA",
        },
    },
}

OFFRAMP_DETAILS_SCHEMA = {
    "type": "object",
    "description": (
        "Payout fields. The keys a payout needs depend on the country, the payment method and the "
        f"provider. {PAYOUT_REQUIREMENTS_LOOKUP} Send each published `key` that is not `derived`; "
        "Meld fills the derived ones. Required keys are checked before any provider call: a missing "
        "or invalid one returns `BENEFICIARY_DETAILS_INVALID`.\n\n"
        "When Meld holds a value for a key on your account, the requirements mark that key "
        "`derived`, and sending it returns `BENEFICIARY_DETAILS_INVALID`. Contact Meld support to "
        "change the value.\n\n"
        "The properties below are the keys bank payouts use most. Any other published key is "
        "accepted too.\n\n"
        "- When the requirements list `bankIdentifier`, name the bank with it. Never send "
        "`bankCode`: it is the provider's code, which Meld fills from the identifier. Sending it, "
        "alone or with `bankIdentifier`, returns `BENEFICIARY_DETAILS_INVALID`.\n"
        "- A nested field is published with a dotted key (`beneficiaryAddress.city`) and sent as a "
        "nested object. Sent under the dotted key itself, it returns `BENEFICIARY_DETAILS_INVALID`."
    ),
    "properties": {
        "bankIdentifier": {
            # Mintlify shows the property's description, not the referenced schema's.
            "description": BANK_IDENTIFIER_SCHEMA["description"],
            "allOf": [{"$ref": "#/components/schemas/BankIdentifier"}],
        },
        "accountNumber": {
            "type": "string",
            "description": "The bank account number, without spaces or dashes.",
            "example": "1234567890",
        },
        "bankAccountType": {
            "type": "string",
            "description": (
                "Whether the bank account is a checking or a savings account, such as `CHECKING` or "
                "`SAVINGS`. The requirements endpoint's `allowedValues` lists the types the country "
                "accepts."
            ),
            "example": "SAVINGS",
        },
        "documentType": {
            "type": "string",
            "description": (
                "The kind of identity document `documentId` comes from. Send Meld's value, such as "
                "`NATIONAL_ID`, `TAX_ID`, `PASSPORT` or `FOREIGN_RESIDENT_ID`, not the country's own "
                "code: Meld translates it for the provider. The requirements endpoint's "
                "`allowedValues` lists the types accepted for the country and holder type."
            ),
            "example": "NATIONAL_ID",
        },
        "documentId": {
            "type": "string",
            "description": "The number on the identity document that `documentType` names.",
            "example": "1020304050",
        },
        "purpose": {
            "type": "string",
            "description": (
                "Why the payment is being sent, such as `FAMILY_SUPPORT`, `EDUCATION` or `GOODS`. The "
                "requirements endpoint's `allowedValues` lists the values the corridor accepts. Send it "
                "when the requirements list it and don't mark it `derived`."
            ),
            "example": "FAMILY_SUPPORT",
        },
        "taxId": {
            "type": "string",
            "description": "Tax identification number, such as Colombia's NIT or Peru's RUC.",
        },
        "iban": {
            "type": "string",
            "description": "International Bank Account Number, without spaces.",
        },
        "phoneNumber": {
            "type": "string",
            "description": (
                "Phone number in E.164 format: a plus sign, the country code and the number, with no "
                "spaces."
            ),
            "example": "+573001234567",
        },
        "beneficiaryAddress": {
            "type": "object",
            "description": "The beneficiary's address.",
            "properties": {
                "streetLineOne": {"type": "string", "description": "First line of the street address."},
                "streetLineTwo": {
                    "type": "string",
                    "description": "Second line of the street address, such as an apartment or suite.",
                },
                "city": {"type": "string", "description": "City or town."},
                "state": {"type": "string", "description": "State, province or region."},
                "postalCode": {"type": "string", "description": "Postal or ZIP code."},
                "country": {
                    "type": "string",
                    "description": "Two-letter ISO 3166-1 country code, such as CO.",
                },
            },
        },
    },
    "additionalProperties": True,
    "example": {
        "bankIdentifier": {"type": "BANK_DIRECTORY_CODE", "value": "BANCOLOMBIA"},
        "accountNumber": "1234567890",
        "bankAccountType": "SAVINGS",
        "documentType": "NATIONAL_ID",
        "documentId": "1020304050",
        "purpose": "FAMILY_SUPPORT",
        "beneficiaryAddress": {"streetLineOne": "Calle 10 # 5-20"},
    },
}

OFFRAMP_FIAT_PAYOUT_METHOD_DESCRIPTION = (
    "Payout destination: the payout rail (`type`), the account holder (`owner`) and the payout "
    "fields (`details`). The keys inside `details` depend on the corridor. "
    + PAYOUT_REQUIREMENTS_LOOKUP
)


def _offramp_example(
    country: str, currency: str, owner: str, details: dict, purpose: str = "FAMILY_SUPPORT", holder_type: str = ""
) -> dict:
    # dLocal sells PYUSD only; every corridor example also sends the payout purpose it requires.
    return {
        "customerId": "WQ4Cp7mWmkQpjQjxxxxxx",
        "destinationCurrencyCode": currency,
        "countryCode": country,
        "serviceProvider": "DLOCAL",
        "sourceAmount": 100,
        "sourceCurrencyCode": "PYUSD_SOLANA",
        "fiatPayoutMethod": {
            "type": "PAYOUT_TO_BANK",
            **({"accountHolderType": holder_type} if holder_type else {}),
            "owner": owner,
            "details": {**details, "purpose": purpose},
        },
    }


OFFRAMP_CORRIDOR_EXAMPLES = {
    "colombiaOfframp": {
        "summary": "dLocal Colombia, bank named by its Meld code",
        "description": "colombiaOfframp",
        "value": _offramp_example(
            "CO",
            "COP",
            "Juan Perez",
            {
                "bankIdentifier": {"type": "BANK_DIRECTORY_CODE", "value": "BANCOLOMBIA"},
                "accountNumber": "1234567890",
                "bankAccountType": "SAVINGS",
                "documentType": "NATIONAL_ID",
                "documentId": "1020304050",
                "beneficiaryAddress": {"streetLineOne": "Calle 10 # 5-20"},
            },
        ),
    },
    "peruOfframp": {
        "summary": "dLocal Peru, bank named by its national (CCI) code",
        "description": "peruOfframp",
        "value": _offramp_example(
            "PE",
            "PEN",
            "Maria Quispe",
            {
                "bankIdentifier": {"type": "NATIONAL_BANK_CODE", "value": "002"},
                "accountNumber": "00219300123456789013",
                "bankAccountType": "SAVINGS",
                "documentType": "NATIONAL_ID",
                "documentId": "45678901",
            },
        ),
    },
    "dominicanRepublicOfframp": {
        "summary": "dLocal Dominican Republic, bank named by its SWIFT BIC",
        "description": "dominicanRepublicOfframp",
        "value": _offramp_example(
            "DO",
            "DOP",
            "Ana Martinez",
            {
                "bankIdentifier": {"type": "SWIFT_BIC", "value": "BPDODOSX"},
                "accountNumber": "12345678901",
                "bankAccountType": "SAVINGS",
                "documentType": "NATIONAL_ID",
                "documentId": "00112345673",
            },
        ),
    },
}

# Examples the export adds with a retired payout type or missing details. Corrected only when the
# export has them, so a spec synced before `accountHolderType` doesn't gain an example that uses it.
OFFRAMP_EXPORT_EXAMPLE_FIXES = {
    "colombiaBusinessOfframp": {
        "summary": "dLocal Colombia, to a business's bank account",
        "description": "colombiaBusinessOfframp",
        "value": _offramp_example(
            "CO",
            "COP",
            "Comercializadora Andina SAS",
            {
                "bankIdentifier": {"type": "BANK_DIRECTORY_CODE", "value": "BANCOLOMBIA"},
                "accountNumber": "1234567890",
                "bankAccountType": "CHECKING",
                "documentType": "TAX_ID",
                "documentId": "9001234567",
                "beneficiaryAddress": {"streetLineOne": "Calle 10 # 5-20"},
            },
            purpose="GOODS",
            holder_type="BUSINESS",
        ),
    },
}


def _set(container: dict, key: str, value) -> int:
    if container.get(key) == value:
        return 0
    # Later passes edit the payload in place: never hand them the module constants.
    container[key] = copy.deepcopy(value)
    return 1


def apply_offramp_details_schema(payload: dict, spec_name: str) -> int:
    """Publish the beneficiary `details` keys, the typed bank identifier and the corridor examples.

    Overrides what the export emits for these parts of the offramp request. Delete a piece once the
    export carries it, so the backend stays authoritative. Warns, rather than failing the sync, when
    the export no longer has a piece this override targets.
    """
    schemas = payload.get("components", {}).get("schemas", {})
    fiat_payout_method = schemas.get("FiatPayoutMethod")
    request = schemas.get("HeadlessOrderOfframpRequest")
    operation = payload.get("paths", {}).get(OFFRAMP_PATH, {}).get("post")
    content = (operation or {}).get("requestBody", {}).get("content", {}).get("application/json")
    payout_property = (request or {}).get("properties", {}).get("fiatPayoutMethod")

    missing = [
        name
        for name, found in (
            ("schema FiatPayoutMethod", fiat_payout_method),
            ("schema HeadlessOrderOfframpRequest", request),
            ("property HeadlessOrderOfframpRequest.fiatPayoutMethod", payout_property),
            (f"request body of POST {OFFRAMP_PATH}", content),
        )
        if not isinstance(found, dict)
    ]
    for name in missing:
        print(f"  WARNING {spec_name}: offramp details override skipped {name}: not in the export")

    updated = 0
    if isinstance(fiat_payout_method, dict):
        updated += _set(schemas, "BankIdentifier", BANK_IDENTIFIER_SCHEMA)
        updated += _set(fiat_payout_method.setdefault("properties", {}), "details", OFFRAMP_DETAILS_SCHEMA)
    if isinstance(payout_property, dict):
        updated += _set(payout_property, "description", OFFRAMP_FIAT_PAYOUT_METHOD_DESCRIPTION)
    if isinstance(content, dict):
        examples = content.setdefault("examples", {})
        for name, example in OFFRAMP_CORRIDOR_EXAMPLES.items():
            updated += _set(examples, name, example)
        for name, example in OFFRAMP_EXPORT_EXAMPLE_FIXES.items():
            if name in examples:
                updated += _set(examples, name, example)
    return updated


# Wording the export still carries that the details schema above contradicts. Each pair is a no-op
# once the export stops emitting the old text.
CRYPTO_DESCRIPTION_REWRITES = (
    (
        "`GET /supported/payment-methods/requirements`",
        "`GET /network-partner/supported/payment-methods/requirements`",
    ),
    (
        "Nested fields are nested objects (Network Partner `parentKey`).",
        "A field published with a dotted key (`beneficiaryAddress.city`) is a nested object.",
    ),
)

# The export calls the provider mappings Meld's internal shape. Partners can request them, so say what they return.
NETWORK_PARTNER_DESCRIPTION_REWRITES = (
    (
        "the response is Meld's internal mapping shape: each field adds `providerPath` and `providerValues`, "
        "and the provider's `bankCode` is listed as derived.",
        "the response adds `providerPath` and `providerValues` to the fields that have them, "
        "and lists the provider's `bankCode` as derived.",
    ),
    (
        "Return Meld's internal mapping shape: providerPath, providerValues and the derived bankCode.",
        "Also return `providerPath` and `providerValues` on the fields that have them, and the derived `bankCode`.",
    ),
    ("Internal mapping shape (serviceProvider", "Provider mappings (serviceProvider"),
)


def rewrite_descriptions(node, rewrites) -> int:
    updated = 0
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("description", "summary") and isinstance(value, str):
                rewritten = value
                for old, new in rewrites:
                    rewritten = rewritten.replace(old, new)
                if rewritten != value:
                    node[key] = rewritten
                    updated += 1
            else:
                updated += rewrite_descriptions(value, rewrites)
    elif isinstance(node, list):
        for value in node:
            updated += rewrite_descriptions(value, rewrites)
    return updated


def slugify(text: str) -> str:
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def version_key_from_spec_path(spec_path: Path) -> str | None:
    _, version_key = spec_path.stem.rsplit("-", 1)
    if len(version_key) != 8 or not version_key.isdigit():
        return None
    return version_key


def version_display(version_key: str) -> str:
    return f"{version_key[:4]}-{version_key[4:6]}-{version_key[6:8]}"


def sync_openapi_info_version(payload: dict, version: str) -> int:
    """Backend exports info.version as 'unversioned'; align with the dated API version."""
    updated = 0
    info = payload.setdefault("info", {})
    if info.get("version") != version:
        info["version"] = version
        updated += 1

    readme = payload.setdefault("x-readme", {})
    headers = readme.setdefault("headers", [])
    for header in headers:
        if isinstance(header, dict) and header.get("key") == "Meld-Version":
            if header.get("value") != version:
                header["value"] = version
                updated += 1
            return updated

    headers.append({"key": "Meld-Version", "value": version})
    return updated + 1


MELD_VERSION_HEADER_DESCRIPTION = "Dated API version to use for this request, e.g. `2026-02-03`."


def inject_meld_version_header(payload: dict, version: str) -> int:
    """Mintlify renders OpenAPI header parameters, not the Readme-only x-readme.headers
    extension; without a real parameter the Meld-Version header disappears from the
    generated API reference pages. Add it to every operation (same version already
    synced into x-readme.headers by sync_openapi_info_version)."""
    updated = 0
    for operations in payload.get("paths", {}).values():
        if not isinstance(operations, dict):
            continue
        for method, operation in operations.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            parameters = operation.setdefault("parameters", [])
            existing = next(
                (
                    param for param in parameters
                    if isinstance(param, dict) and param.get("name") == "Meld-Version" and param.get("in") == "header"
                ),
                None,
            )
            if existing is None:
                parameters.insert(0, {
                    "name": "Meld-Version",
                    "in": "header",
                    "description": MELD_VERSION_HEADER_DESCRIPTION,
                    "required": False,
                    "schema": {"type": "string", "example": version},
                })
                updated += 1
            else:
                changed = False
                if existing.get("schema", {}).get("example") != version:
                    existing.setdefault("schema", {})["example"] = version
                    changed = True
                if existing.get("description") != MELD_VERSION_HEADER_DESCRIPTION:
                    existing["description"] = MELD_VERSION_HEADER_DESCRIPTION
                    changed = True
                if changed:
                    updated += 1
    return updated


def fallback_operation_slug(method: str, path: str) -> str:
    path_slug = slugify(path.replace("{", "").replace("}", ""))
    return f"{method}-{path_slug}"


class MarkdownHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.link_stack = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {"br", "p", "div", "li"}:
            self.parts.append("\n\n")
        elif tag in {"b", "strong"}:
            self.parts.append("**")
        elif tag in {"i", "em"}:
            self.parts.append("*")
        elif tag == "a":
            self.link_stack.append({"href": attrs.get("href", ""), "text": []})

    def handle_endtag(self, tag):
        if tag in {"p", "div", "li"}:
            self.parts.append("\n\n")
        elif tag in {"b", "strong"}:
            self.parts.append("**")
        elif tag in {"i", "em"}:
            self.parts.append("*")
        elif tag == "a" and self.link_stack:
            link = self.link_stack.pop()
            text = "".join(link["text"]).strip()
            href = link["href"]
            if text and href:
                self.parts.append(f"[{text}]({href})")
            elif text:
                self.parts.append(text)

    def handle_data(self, data):
        if self.link_stack:
            self.link_stack[-1]["text"].append(data)
        else:
            self.parts.append(data)

    def handle_entityref(self, name):
        self.handle_data(unescape(f"&{name};"))

    def handle_charref(self, name):
        self.handle_data(unescape(f"&#{name};"))

    def markdown(self) -> str:
        text = "".join(self.parts)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
        return text.strip()


# Only these tags trigger HTML->markdown conversion. Meld descriptions use angle-bracket
# placeholders like `<id>`, `<payment method>`, `<numeric amount>` that HTMLParser would
# otherwise parse as tags and silently strip. Convert only when a real HTML tag is present.
HTML_TAG_RE = re.compile(
    r"</?(?:br|p|div|li|ul|ol|b|strong|i|em|a|span|code|pre|h[1-6]|table|thead|tbody|tr|td|th|blockquote)\b[^>]*>",
    re.IGNORECASE,
)


def html_to_markdown(text: str) -> str:
    if not isinstance(text, str) or "<" not in text:
        return text
    if not HTML_TAG_RE.search(text):
        return text
    parser = MarkdownHTMLParser()
    parser.feed(text)
    parser.close()
    return parser.markdown()


def normalize_descriptions(value) -> int:
    updated = 0
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"description", "summary"} and isinstance(child, str):
                normalized = html_to_markdown(child)
                if normalized != child:
                    value[key] = normalized
                    updated += 1
            else:
                updated += normalize_descriptions(child)
    elif isinstance(value, list):
        for child in value:
            updated += normalize_descriptions(child)
    return updated


def is_empty_placeholder(value) -> bool:
    """Only null/empty-string defaults and empty-string examples are generator noise.

    Keep every other non-empty annotation example exactly as the backend emitted it
    (including imperfect values like "USD or BTC" or "CHECKING, SAVINGS").
    """
    return value is None or value == ""


def has_nonempty_example_value(value) -> bool:
    """True when a requestBody example contains at least one non-empty leaf value."""
    if isinstance(value, dict):
        return any(has_nonempty_example_value(child) for child in value.values())
    if isinstance(value, list):
        return any(has_nonempty_example_value(child) for child in value)
    return value is not None and value != ""


def resolve_ref(ref: str, schemas: dict) -> dict | None:
    if not ref.startswith("#/components/schemas/"):
        return None
    name = ref.removeprefix("#/components/schemas/")
    target = schemas.get(name)
    return target if isinstance(target, dict) else None


def strip_empty_placeholders(node) -> int:
    """Remove only default:null, default:"", and example:"" from schema trees."""
    updated = 0
    if isinstance(node, dict):
        if "default" in node and is_empty_placeholder(node["default"]):
            del node["default"]
            updated += 1
        if "example" in node and node["example"] == "":
            del node["example"]
            updated += 1

        properties = node.get("properties")
        if isinstance(properties, dict):
            required = set(node.get("required") or [])
            # SpringDoc occasionally emits a spurious `example` property on request objects.
            if "example" in properties and "example" not in required:
                del properties["example"]
                updated += 1

        for value in node.values():
            updated += strip_empty_placeholders(value)
    elif isinstance(node, list):
        for value in node:
            updated += strip_empty_placeholders(value)
    return updated


def sanitize_component_schemas(payload: dict) -> int:
    schemas = payload.get("components", {}).get("schemas", {})
    if not isinstance(schemas, dict):
        return 0

    return strip_empty_placeholders(schemas)


def build_property_example_value(prop: dict, schemas: dict, visited: set[str]):
    default = prop.get("default")
    if default is not None and not is_empty_placeholder(default):
        return default
    example = prop.get("example")
    if example is not None and example != "":
        return example
    enum_values = prop.get("enum")
    if isinstance(enum_values, list) and enum_values:
        return enum_values[0]

    if "$ref" in prop:
        nested = build_required_example({"$ref": prop["$ref"]}, schemas, visited)
        return nested

    # allOf-wrapped refs (common for polymorphic nested objects)
    for part in prop.get("allOf") or []:
        if isinstance(part, dict) and "$ref" in part:
            nested = build_required_example({"$ref": part["$ref"]}, schemas, visited)
            if nested is not None:
                return nested

    prop_type = prop.get("type")
    if prop_type == "object" or isinstance(prop.get("properties"), dict):
        return build_required_example(prop, schemas, visited)
    if prop_type == "array":
        return []
    if prop_type == "boolean":
        return False
    if prop_type in {"number", "integer"}:
        return 0
    # A required scalar with no example/default/enum still has to appear in the
    # sample, otherwise the generated request body silently omits a required
    # field. Fall back to a type placeholder (matching Mintlify's own prefill)
    # so the field is always present for the caller to fill in.
    if prop_type == "string":
        return "<string>"
    return None


def build_required_example(schema: dict, schemas: dict, visited: set[str] | None = None) -> dict | None:
    if not isinstance(schema, dict):
        return None

    visited = set(visited or ())
    working_schema = schema

    ref = schema.get("$ref")
    if isinstance(ref, str):
        ref_name = ref.removeprefix("#/components/schemas/")
        if ref_name in visited:
            return None
        target = resolve_ref(ref, schemas)
        if target is None:
            return None
        visited.add(ref_name)
        working_schema = target

    if working_schema.get("type") != "object" and not isinstance(working_schema.get("properties"), dict):
        return None

    properties = working_schema.get("properties") or {}
    required = working_schema.get("required") or []
    if not required:
        return None

    example = {}
    for name in required:
        prop = properties.get(name)
        if not isinstance(prop, dict):
            continue
        value = build_property_example_value(prop, schemas, visited)
        if value is not None:
            example[name] = value
    return example or None


def first_named_example_value(examples) -> dict | None:
    """Extract the first non-empty OpenAPI `examples.*.value` object."""
    if not isinstance(examples, dict):
        return None
    for example in examples.values():
        if not isinstance(example, dict):
            continue
        value = example.get("value")
        if isinstance(value, dict) and has_nonempty_example_value(value):
            return value
    return None


def inject_required_only_request_examples(payload: dict) -> int:
    """Mintlify prefill uses requestBody examples; without one it fabricates <string> for optional fields."""
    schemas = payload.get("components", {}).get("schemas", {})
    if not isinstance(schemas, dict):
        return 0

    updated = 0
    for operations in payload.get("paths", {}).values():
        if not isinstance(operations, dict):
            continue
        for method, operation in operations.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            request_body = operation.get("requestBody")
            if not isinstance(request_body, dict):
                continue
            for media_type, content in (request_body.get("content") or {}).items():
                if not isinstance(content, dict) or "json" not in media_type:
                    continue
                schema = content.get("schema")
                if not isinstance(schema, dict):
                    continue

                # Preserve author/backend-provided examples. Springdoc emits named
                # `examples` from `@ExampleObject`; Mintlify also reads singular
                # `example`. Prefer those over synthesized required-only samples.
                existing = content.get("example")
                if isinstance(existing, dict) and has_nonempty_example_value(existing):
                    continue

                named_example = first_named_example_value(content.get("examples"))
                if named_example is not None:
                    if content.get("example") != named_example:
                        content["example"] = named_example
                        updated += 1
                    continue

                example = build_required_example(schema, schemas)
                if example is None:
                    if "example" in content:
                        del content["example"]
                        updated += 1
                    continue

                if content.get("example") != example:
                    content["example"] = example
                    updated += 1
    return updated


def wrap_ref_siblings(value) -> int:
    """Mintlify drops schema properties shaped as ``{$ref, ...siblings}`` (e.g. a $ref next to
    a description). OpenAPI 3.1 allows the siblings, but the renderer ignores the property.
    Rewrite such nodes into the ``allOf`` form Mintlify does render, scoped to schema refs so
    path-level response/parameter refs are left untouched."""
    updated = 0
    if isinstance(value, dict):
        ref = value.get("$ref")
        siblings = [key for key in value if key != "$ref"]
        if (
            isinstance(ref, str)
            and ref.startswith("#/components/schemas/")
            and siblings
        ):
            del value["$ref"]
            all_of = value.get("allOf")
            if isinstance(all_of, list):
                all_of.append({"$ref": ref})
            else:
                value["allOf"] = [{"$ref": ref}]
            updated += 1
        for child in value.values():
            updated += wrap_ref_siblings(child)
    elif isinstance(value, list):
        for child in value:
            updated += wrap_ref_siblings(child)
    return updated


def branch_schema_name(branch: dict) -> str | None:
    """Return the component schema name a oneOf/anyOf branch points at, if any."""
    if not isinstance(branch, dict):
        return None
    ref = branch.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        return ref.removeprefix("#/components/schemas/")
    all_of = branch.get("allOf")
    if isinstance(all_of, list) and len(all_of) == 1 and isinstance(all_of[0], dict):
        inner = all_of[0].get("$ref")
        if isinstance(inner, str) and inner.startswith("#/components/schemas/"):
            return inner.removeprefix("#/components/schemas/")
    return None


def annotate_polymorphic_titles(value) -> int:
    """Mintlify labels oneOf/anyOf tabs by each branch's `title`; without one it shows
    "Option 1/2/3", hiding which subtype (and therefore which discriminator value) each tab
    represents. Bare `{$ref}` branches have nowhere to carry a title, so tag each branch with
    its referenced schema name. Runs before wrap_ref_siblings, which folds the `{title, $ref}`
    pair into the `{title, allOf:[{$ref}]}` subschema form Mintlify renders as the tab label."""
    updated = 0
    if isinstance(value, dict):
        for key in ("oneOf", "anyOf"):
            branches = value.get(key)
            if not isinstance(branches, list):
                continue
            for branch in branches:
                if not isinstance(branch, dict) or "title" in branch:
                    continue
                name = branch_schema_name(branch)
                if name:
                    branch["title"] = name
                    updated += 1
        for child in value.values():
            updated += annotate_polymorphic_titles(child)
    elif isinstance(value, list):
        for child in value:
            updated += annotate_polymorphic_titles(child)
    return updated


def reorder_paths(payload: dict, service: str) -> int:
    path_priority = PATH_PRIORITY_BY_SERVICE.get(service)
    paths = payload.get("paths")
    if not path_priority or not isinstance(paths, dict):
        return 0

    priority = {path: index for index, path in enumerate(path_priority)}
    reordered_items = sorted(
        paths.items(),
        key=lambda item: (priority.get(item[0], len(priority)), list(paths).index(item[0])),
    )
    reordered_paths = dict(reordered_items)
    if list(reordered_paths) == list(paths):
        return 0

    payload["paths"] = reordered_paths
    return 1


def normalize_spec(spec_path: Path, is_latest: bool = True) -> int:
    service = spec_path.stem.rsplit("-", 1)[0]
    service_route = SERVICE_ROUTE_SEGMENTS.get(service)
    if not service_route:
        return 0

    payload = json.loads(spec_path.read_text(encoding="utf-8"))
    updated = 0
    version_key = version_key_from_spec_path(spec_path)
    if version_key:
        updated += sync_openapi_info_version(payload, version_display(version_key))
        updated += inject_meld_version_header(payload, version_display(version_key))
    if service == "crypto" and version_key and version_key >= OFFRAMP_DETAILS_FIRST_VERSION:
        updated += apply_offramp_details_schema(payload, spec_path.name)
        updated += rewrite_descriptions(payload, CRYPTO_DESCRIPTION_REWRITES)
    if service == "networkpartner":
        updated += rewrite_descriptions(payload, NETWORK_PARTNER_DESCRIPTION_REWRITES)
    updated += normalize_descriptions(payload)
    updated += sanitize_component_schemas(payload)
    updated += inject_required_only_request_examples(payload)
    updated += annotate_polymorphic_titles(payload)
    updated += wrap_ref_siblings(payload)
    updated += reorder_paths(payload, service)

    for path_name, operations in payload.get("paths", {}).items():
        for method, operation in operations.items():
            if method.lower() not in HTTP_METHODS or not isinstance(operation, dict):
                continue
            tag = (operation.get("tags") or [service_route])[0]
            tag_slug = slugify(tag)
            operation_slug = (operation.get("operationId") or "").strip("/")
            if not operation_slug:
                operation_slug = fallback_operation_slug(method.lower(), path_name)
            # UpdateReadMeOAS strips the date suffix from operationIds, so every version's
            # operation collapses to the same slug. Without disambiguation each version's
            # operation pins the same absolute href and they collide — Mintlify then serves a
            # single (often older) spec at that URL, dropping fields added in newer versions.
            # The latest/default version keeps the canonical clean URL; older versions get a
            # version-scoped route so the canonical URL is owned solely by the latest spec.
            if is_latest or not version_key:
                href = f"/api-reference/{service_route}/{tag_slug}/{operation_slug}"
            else:
                href = f"/api-reference/{service_route}/{version_display(version_key)}/{tag_slug}/{operation_slug}"
            mint_config = operation.setdefault("x-mint", {})
            if mint_config.get("href") != href:
                mint_config["href"] = href
                updated += 1

    restored = apply_error_overlay(payload, spec_path)
    if restored:
        print(f"  {spec_path.name}: restored {restored} error responses from the overlay")

    spec_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return updated


def main():
    parser = argparse.ArgumentParser(description="Normalize Mintlify hrefs inside OpenAPI specs")
    parser.add_argument("directory", nargs="?", default="openapi", help="Directory containing OpenAPI JSON files")
    args = parser.parse_args()

    root = Path(args.directory)

    # Determine the latest version per service so only it owns the canonical clean href.
    latest_version_by_service: dict[str, str] = {}
    for spec_path in root.glob("*.json"):
        service = spec_path.stem.rsplit("-", 1)[0]
        version_key = version_key_from_spec_path(spec_path)
        if version_key and version_key > latest_version_by_service.get(service, ""):
            latest_version_by_service[service] = version_key

    total = 0
    for spec_path in sorted(root.glob("*.json")):
        service = spec_path.stem.rsplit("-", 1)[0]
        version_key = version_key_from_spec_path(spec_path)
        is_latest = version_key is None or version_key == latest_version_by_service.get(service)
        total += normalize_spec(spec_path, is_latest=is_latest)
    print(f"Updated {total} OpenAPI operations in {root}")


if __name__ == "__main__":
    main()
