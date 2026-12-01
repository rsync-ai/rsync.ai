"""
Shared, dependency-light helpers for the tool-generator agents.

Extracted to eliminate three duplicated snippets (copy-paste drift risk):
- ``is_direct_spec_url``  — was inline in discoverer.py / researcher.py / orchestrator.py
- ``get_str``            — was a private ``_get_str`` in architect_rest.py + architect_graphql.py
- ``preset_to_header``   — was a private ``_preset_to_header`` in the same two files

Pure functions only (no agent/runtime imports) so any agent module can import
these without creating an import cycle.

VERSION: 1.0.0
"""

from __future__ import annotations

from typing import Optional

from schemas.contract import Dimension, GenerationContract


def is_direct_spec_url(url: Optional[str]) -> bool:
    """True if *url* points directly at a machine-readable spec file.

    Strips query/fragment, lower-cases, and checks for a ``.json`` / ``.yaml`` /
    ``.yml`` suffix, OR an OData ``$metadata`` service-document endpoint (CSDL/
    EDMX, which is extensionless — e.g.
    ``https://org.crm.dynamics.com/api/data/v9.2/$metadata``). Used to decide
    whether a user-supplied docs URL is a spec to fetch+parse rather than HTML
    docs to scrape.
    """
    if not url:
        return False
    low = url.lower().split("?", 1)[0].split("#", 1)[0]
    if low.endswith(".json") or low.endswith(".yaml") or low.endswith(".yml"):
        return True
    return low.endswith("/$metadata") or low.endswith("$metadata")


def get_str(contract: GenerationContract, dim: Dimension) -> Optional[str]:
    """Return the string value of a present contract fact, else ``None``."""
    f = contract.get(dim)
    if f is None or not f.is_present:
        return None
    return str(f.value or "") or None


def preset_to_header(preset: str) -> str:
    """Map known auth presets to their canonical header names."""
    return {
        "shopify": "X-Shopify-Access-Token",
        "shopify-storefront": "X-Shopify-Storefront-Access-Token",
        "github": "Authorization",
        "linear": "Authorization",
        "stripe": "Authorization",
        "hubspot": "Authorization",
        "slack": "Authorization",
        "notion": "Authorization",
    }.get(preset, "Authorization")
