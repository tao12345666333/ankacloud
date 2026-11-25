"""E2B Secrets channel: per-thread GitHub credential injection (§4.1).

Two secrets per thread; the token value itself never enters the sandbox —
the egress proxy replaces the Authorization header on matching hosts:

  ``ankacloud-gh-<tid>-basic``   base64("x-access-token:<token>")  -> github.com
  ``ankacloud-gh-<tid>-bearer``  the raw token                    -> api.github.com
                                                                  uploads.github.com

GitHub's git smart HTTP rejects ``Authorization: Bearer``; ``api.github.com``
accepts it. Verified in P0 (docs/PROJECTS.md §4.1).
"""

import base64
import logging
from typing import Protocol

from e2b import AsyncSecret, Secret

from ..sandbox.base import SandboxProvider

logger = logging.getLogger(__name__)

BASIC_SUFFIX = "-basic"
BEARER_SUFFIX = "-bearer"


def secret_prefix(thread_id: str) -> str:
    return f"ankacloud-gh-{thread_id}"


def e2b_opts(provider: SandboxProvider, config) -> dict | None:
    """The E2B API options for ``provider``, or None when it is not E2B.

    The channel writes E2B Secrets, so it must target the same E2B backend
    (and key) the thread's sandbox runs on — a stored provider row, else the
    ``E2B_API_KEY`` / ``E2B_DOMAIN`` environment. A provider based on another
    runtime has no E2B Secrets to write to: returning None makes the caller
    skip the injection instead of writing into an unrelated E2B account.
    """
    if provider.kind != "e2b":
        return None
    settings = getattr(provider, "settings", None) or {}
    api_key = (settings.get("api_key") or "").strip() or config.e2b_api_key
    domain = (settings.get("domain") or "").strip() or config.e2b_domain or None
    return {"api_key": api_key, "domain": domain}


def secrets_channel(provider: SandboxProvider, config) -> "E2BSecretsChannel | None":
    """A channel for the thread's provider; None when it does not run on E2B."""
    opts = e2b_opts(provider, config)
    return None if opts is None else E2BSecretsChannel(**opts)


class SecretsChannel(Protocol):
    """Provider-side credential injection: per-thread secrets + network rules.

    A provider without network rules gets the token in the sandbox
    environment instead (``AgentRunner._create``); it has no channel.
    """

    async def ensure(self, thread_id: str, token: str) -> str: ...

    def rules(self, prefix: str) -> dict: ...

    async def update(self, prefix: str, token: str) -> None: ...

    async def destroy(self, prefix: str) -> None: ...


class E2BSecretsChannel:
    def __init__(self, api_key: str, domain: str | None = None) -> None:
        self._api_key = api_key
        self._domain = domain

    def _opts(self) -> dict:
        opts: dict = {"api_key": self._api_key}
        if self._domain:
            opts["domain"] = self._domain
        return opts

    async def ensure(self, thread_id: str, token: str) -> str:
        """Create or update both secrets for a thread; returns the prefix."""
        prefix = secret_prefix(thread_id)
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        await self._upsert(f"{prefix}{BASIC_SUFFIX}", basic)
        await self._upsert(f"{prefix}{BEARER_SUFFIX}", token)
        return prefix

    async def _upsert(self, name: str, value: str) -> None:
        opts = self._opts()
        if await AsyncSecret.exists(name, **opts):
            await AsyncSecret.update(name, value, **opts)
        else:
            await AsyncSecret.create(name, value, **opts)

    async def update(self, prefix: str, token: str) -> None:
        """Rotate both secrets for a thread prefix (P2 rotation reuses this)."""
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        await AsyncSecret.update(f"{prefix}{BASIC_SUFFIX}", basic, **self._opts())
        await AsyncSecret.update(f"{prefix}{BEARER_SUFFIX}", token, **self._opts())

    def rules(self, prefix: str) -> dict:
        """``network`` opts for ``AsyncSandbox.create`` (§4.1): per-host
        transform rules nested under ``network.rules`` as the SDK expects."""
        basic, bearer = Secret.fill(f"{prefix}{BASIC_SUFFIX}"), Secret.fill(f"{prefix}{BEARER_SUFFIX}")
        return {
            "rules": {
                "github.com": [{"transform": {"headers": {"Authorization": f"Basic {basic}"}}}],
                "api.github.com": [{"transform": {"headers": {"Authorization": f"Bearer {bearer}"}}}],
                "uploads.github.com": [{"transform": {"headers": {"Authorization": f"Bearer {bearer}"}}}],
            },
        }

    async def destroy(self, prefix: str) -> None:
        for suffix in (BASIC_SUFFIX, BEARER_SUFFIX):
            try:
                await AsyncSecret.destroy(f"{prefix}{suffix}", **self._opts())
            except Exception:
                logger.debug("secret %s%s destroy failed (already gone?)", prefix, suffix,
                             exc_info=True)