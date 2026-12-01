# Vendor Registry — Maintenance Guide

The vendor registry is what lets the discovery flow pre-fill 5 facts
deterministically (vendor / variant / protocol / base_url / auth) instead
of asking the LLM to guess. This file describes how to add or update an
entry.

## When to add a vendor here

Add a vendor to `vendor_apis.yaml` when **all** of these are true:

1. The API is publicly documented and stable
2. We expect to generate connectors for it more than once
3. Its endpoint URL or auth header isn't perfectly inferred by the
   detector / LLM (i.e. the user has been seeing the wrong defaults)

Don't add vendors with fewer than ~10 expected users — they belong in the
learned tier (`data/learned_apis.jsonl`), which the registry reads when the
file is present.

## Schema

```yaml
<vendor_id>:                     # snake_case key, lowercased
  display_name: <str>            # human-readable name shown in the picker
  category: <str>                # e.g. ecommerce, crm, payments, developer_tools
  apis:
    - id: <kebab-or-snake>       # unique within this vendor
      name: <str>                # human-readable; shown on variant card
      protocol: rest|graphql|openapi
      endpoint_template: <str>   # may include {placeholders} for tenant values
      docs_url: <str>            # link back to public docs page
      auth_preset: <str>         # key into auth_rules.yaml (e.g. "shopify")
      recommended: true|false    # one variant per vendor should be true
      reason: <str>              # shown when recommended=true ("Modern; ...")
      runtime_config_fields:     # ConfigFields the connector declares
        - name: <str>            # snake_case
          required: true|false
          secret: true|false     # password-style input
          default: <any>         # optional default value
          description: <str>     # shown in the connection-time UI
          validation_regex: <str># optional client-side validation
```

## Adding a vendor — checklist

1. Pick a stable `vendor_id` (matches what users will type)
2. Identify every public API the vendor offers and decide which to support
3. For each API:
   - Confirm the endpoint template (placeholders for tenant subdomain/region)
   - Identify the auth header + token format → add an entry to
     [`auth_rules.yaml`](./auth_rules.yaml) if the preset doesn't exist
   - List the runtime ConfigFields the connector should declare. These
     are filled by the user **at connection time, not generation time**
4. Mark exactly one API as `recommended: true` (the one we want users to
   pick by default)
5. Run the verify CI script (when added) to confirm endpoint reachability
6. Open a PR — the registry is hand-reviewed since it determines what we
   tell every user about a vendor's API shape

## Common pitfalls

**Don't put credentials in `endpoint_template`.** Use placeholders like
`{shop}`, `{site}`, `{instance}`. The connector substitutes these at request
time from `config[]` values the user fills at connection time.

**Don't list operations here.** Operations come from introspection /
docs / explicit user input — not the curated registry. The vendor entry
is just connection-shape metadata.

**Date-versioned APIs (Shopify, Notion) need `version` as a runtime field.**
Don't bake the date into `endpoint_template`. Default to the latest stable
version and let users override.

**Dual-API vendors (Shopify Admin GraphQL vs Admin REST) get two entries
under the same vendor.** The picker shows both; the recommended flag
guides the default.

## Tier 2 — learned APIs

`data/learned_apis.jsonl` holds vendor facts outside this file, one JSON
record per line, and the registry merges it in when it is present.
`record_learned_api()` appends a record, but no generation calls it yet and
no job proposes promoting a learned vendor to Tier 1 — a promotion is a
hand-written PR to this file.

Before promoting a vendor, check:
- Verify the auth preset is correct (run `test_connection` against a real
  account if possible)
- Confirm the endpoint template generalises (no leaked tenant values)
- Decide if the vendor warrants curation, or if Tier 2 is sufficient

## Testing changes

```bash
# Unit tests for the registry loader
.test-venv/bin/python -m pytest src/agents/tool_generator/tests/test_vendor_registry_phase_0b.py

# Quick CLI smoke test
docker compose exec tool-generator python -c "
from utils.vendor_registry import list_vendors
for v in list_vendors():
    print(f'{v.id}: {len(v.apis)} APIs')
"
```
