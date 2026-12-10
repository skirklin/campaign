"""Signing in to the Claude API as the pod's ServiceAccount, each token once.

Deployed, the app has no API key: Kubernetes writes a token for the pod's
ServiceAccount to a file and renews it, and Anthropic trades it for an access
token (workload identity federation, docs/deploy.md). Anthropic takes each
Kubernetes token only once, so a second trade of the same one is refused
(`jti_reused`) and the API calls start failing.

The SDK on its own trades again whenever its access token nears expiry, so it
fails whenever the file hasn't been renewed since its last trade. `OncePerToken`
trades a token the first time it sees it, and then keeps serving what that
trade gave until it expires. That works as long as the file renews before the
access token runs out. The token lives as long as the projected token, when
the federation rule allows at least that long (deployment.yaml).
"""

from __future__ import annotations

import os
import threading
import time
from typing import Callable

from anthropic.lib.credentials import AccessToken, IdentityTokenFile, WorkloadIdentityCredentials

RULE = "ANTHROPIC_FEDERATION_RULE_ID"
ORGANIZATION = "ANTHROPIC_ORGANIZATION_ID"
WORKSPACE = "ANTHROPIC_WORKSPACE_ID"
TOKEN_FILE = "ANTHROPIC_IDENTITY_TOKEN_FILE"


class NotRenewed(Exception):
    """The Kubernetes token was already traded, and what that gave has run out."""


class OncePerToken:
    """An access-token provider for the SDK (`credentials=`) that trades each identity token once."""

    def __init__(self, read: Callable[[], str], trade: Callable[[str], AccessToken]):
        self._read = read
        self._trade = trade
        self._lock = threading.Lock()
        self._traded: str | None = None  # the identity token last traded
        self._held: AccessToken | None = None  # what it gave

    def __call__(self, *, force_refresh: bool = False) -> AccessToken:
        with self._lock:
            identity = self._read().strip()
            if identity != self._traded:
                held = self._trade(identity)
                self._traded, self._held = identity, held
                return held
            held = self._held
            if held is not None and not force_refresh and (held.expires_at is None or held.expires_at > time.time()):
                return held
            raise NotRenewed(
                "Signing in to the Claude API: Kubernetes hasn't renewed the pod's token since it was last "
                "traded, and Anthropic takes each one once. It renews every few minutes; try again shortly."
            )


def from_environment() -> OncePerToken | None:
    """The deployed sign-in, when the environment sets up federation; None otherwise (an API key, say)."""
    rule, organization, path = os.environ.get(RULE), os.environ.get(ORGANIZATION), os.environ.get(TOKEN_FILE)
    if not (rule and organization and path):
        return None
    presenting = {}
    exchange = WorkloadIdentityCredentials(
        identity_token_provider=lambda: presenting["jwt"],
        federation_rule_id=rule,
        organization_id=organization,
        workspace_id=os.environ.get(WORKSPACE) or None,
    )
    exchange.bind_base_url(os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com")

    def trade(jwt: str) -> AccessToken:
        presenting["jwt"] = jwt  # one trade at a time: OncePerToken holds its lock
        return exchange()

    return OncePerToken(IdentityTokenFile(path), trade)
