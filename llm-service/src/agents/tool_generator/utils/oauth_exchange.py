"""Pure OAuth2 token-exchange request building.

Kept free of FastAPI / opentelemetry imports so the grant-honoring logic is
unit-testable in the CI gate without loading the whole ``service`` app (which
pulls heavy deps). ``service.py`` imports ``build_token_exchange_data`` from here.
"""
from __future__ import annotations

from typing import Any, Dict, Optional


def build_token_exchange_data(
    provider: Dict[str, Any],
    code: Optional[str],
    redirect_uri: Optional[str],
    client_id: str,
    client_secret: str,
    code_verifier: Optional[str] = None,
) -> Dict[str, str]:
    """Build the OAuth2 token-exchange form body honoring the provider grant type.

    A ``client_credentials`` provider is a 2-legged server-to-server flow: it must
    NOT send a ``code``/``redirect_uri`` (there is no user redirect), only the
    client credentials (and scope, if any). ``authorization_code`` — the default
    for providers that don't declare a grant_type, preserving legacy behavior —
    sends the code and redirect. Previously this was hardcoded to
    ``authorization_code``, so a client_credentials connector could never connect.
    """
    grant_type = (provider or {}).get("grant_type") or "authorization_code"
    data: Dict[str, str] = {
        "grant_type": grant_type,
        "client_id": client_id,
        "client_secret": client_secret,
    }
    if grant_type == "client_credentials":
        scope = (provider or {}).get("scopes") or ""
        if scope:
            data["scope"] = scope
        return data
    if code:
        data["code"] = code
    if redirect_uri:
        data["redirect_uri"] = redirect_uri
    if code_verifier:
        data["code_verifier"] = code_verifier
    return data
