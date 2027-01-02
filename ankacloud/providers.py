"""ProviderService: LLM providers (api type, base URL, key) and their models.

A provider row configures one endpoint once; ``provider_models`` rows are the
models it serves (each with its own context_window / output_limit /
reasoning_effort, and one flagged default). A thread's sandbox runs the
project's default provider's default model, else the global default provider's,
else the env-derived settings (``Config.env_provider``) — see
``resolve_provider``, which merges the default model row into the provider
shape every LLM caller consumes. A thread may also select one model row
directly (``threads.llm_model_id``), so a custom model name always travels
with its explicit limits instead of ankaloop's name heuristics.

``api_key`` is stored plaintext in SQLite (same trust boundary as project env,
docs/PROJECTS.md §2.3) and always returned masked; ``probe_models`` calls the
provider's ``/models`` from the control plane so the key never leaves it.

Limits are the control plane's only chance to size a model: the sandbox's
ankaloop has no models.dev database, so it falls back to name heuristics
(200k, or 64k for anything named "deepseek"). A model row that leaves
``context_window`` / ``output_limit`` empty therefore renders no
``model_config`` at all and keeps those heuristics.

``reasoning_effort`` is the effort level requested from the model. Empty keeps
the env fallback (``ANKA_REASONING_EFFORT``) — ``reasoning_effort_of`` is what
every LLM caller (sandbox config.toml, home agent, dreamer) uses.
"""

import uuid

import httpx

from .config import normalize_base_url
from .store import DuplicateProviderName, ProviderInUse, Store

# api types whose client speaks the OpenAI-compatible ``GET {base_url}/models``
# (Bearer auth, ``data[].id``). ankaloop reads OPENAI_API_KEY for exactly these
# three; every other provider SDK has its own auth scheme and endpoint, so the
# form asks for the limits by hand instead of guessing them from a 401.
PROBE_API_TYPES = frozenset({"openai", "openai_responses", "gmi"})


class ProviderError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def mask_provider(provider: dict) -> dict:
    """Return a copy with the api key replaced by its length."""
    out = dict(provider)
    out["api_key"] = {"len": len(provider.get("api_key") or "")}
    return out


def merge_model(provider: dict, model: dict | None) -> dict:
    """A provider row with one model row's LLM fields applied (``None`` keeps
    the row as-is)."""
    if model is None:
        return provider
    return {**provider, "model": model["model"], "context_window": model["context_window"],
            "output_limit": model["output_limit"], "reasoning_effort": model["reasoning_effort"],
            "supports_images": model.get("supports_images")}


def merge_default_model(provider: dict) -> dict:
    """A provider row with its default model's LLM fields applied.

    The shape every LLM caller consumes (``model``, ``context_window``,
    ``output_limit``, ``reasoning_effort``) lives on the provider's default
    ``provider_models`` row; the provider row itself only carries the endpoint
    (api type, base URL, key). A provider without model rows (not creatable
    anymore, but possible mid-migration) keeps whatever the row still says.
    """
    models = provider.get("models") or []
    m = next((x for x in models if x.get("is_default")), models[0] if models else None)
    return merge_model(provider, m)


def resolve_provider(store: Store, project: dict | None) -> dict | None:
    """Provider + default model for a sandbox: project default → global default
    → None (env), with the provider's default model merged in."""
    if project and project.get("default_provider_id"):
        provider = store.get_provider(project["default_provider_id"])
        if provider is not None:
            return merge_default_model(provider)
    default = store.get_default_provider()
    return merge_default_model(default) if default else None


def reasoning_effort_of(provider: dict, env_fallback: str) -> str | None:
    """The effort level to request: the provider's, else the env fallback.

    ``None`` means "send nothing" (ankaloop's own default). ``config.py``
    applies the same rule inline when rendering the sandbox config.toml: it
    cannot import this module, which imports it.
    """
    return (provider.get("reasoning_effort") or "").strip() or (env_fallback or "").strip() or None


def _api_type(body: dict) -> str:
    """A stored ``api_type``: any any-llm provider ID, plus openai_responses.

    Validated here because the sandbox only reports a wrong one as a
    MissingApiKeyError or an unknown-provider traceback inside the agent.
    """
    value = (body.get("api_type") or "").strip() or "openai"
    from any_llm import LLMProvider  # ankaloop's dependency; imported lazily

    if value != "openai_responses" and value not in {p.value for p in LLMProvider}:
        raise ProviderError(400, f"unknown api_type {value!r}")
    return value


def _limit(body: dict, key: str) -> int | None:
    value = body.get(key)
    if value in (None, ""):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = 0
    if n <= 0 or isinstance(value, bool):
        raise ProviderError(400, f"{key} must be a positive integer")
    return n


def _effort(body: dict) -> str | None:
    """A provider row's ``reasoning_effort``: empty clears it, else a level."""
    value = (body.get("reasoning_effort") or "").strip().lower()
    if not value:
        return None
    from ankaloop.llm import normalize_reasoning_effort  # ankaloop's dependency; imported lazily

    try:
        return normalize_reasoning_effort(value)
    except ValueError as exc:
        raise ProviderError(400, str(exc)) from None


def _required(body: dict, key: str) -> str:
    value = (body.get(key) or "").strip()
    if not value:
        raise ProviderError(400, f"{key} is required")
    return value


def _first_int(*values) -> int | None:
    """The first positive integer among ``values`` (gateways disagree on names)."""
    for value in values:
        if isinstance(value, bool):
            continue
        try:
            n = int(value)
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    return None


class ProviderService:
    def __init__(self, store: Store, http_client: httpx.AsyncClient | None = None) -> None:
        self.store = store
        self.http_client = http_client

    def _model_entry(self, entry: dict) -> dict:
        """One validated ``provider_models`` entry from a request body."""
        if not isinstance(entry, dict):
            raise ProviderError(400, "each model must be an object")
        model = (entry.get("model") or "").strip()
        if not model:
            raise ProviderError(400, "model is required")
        supports_images = entry.get("supports_images")
        if supports_images is not None and not isinstance(supports_images, bool):
            raise ProviderError(400, "supports_images must be a boolean")
        out = {
            "model": model,
            "context_window": _limit(entry, "context_window"),
            "output_limit": _limit(entry, "output_limit"),
            "reasoning_effort": _effort(entry),
            "supports_images": supports_images,
            "is_default": bool(entry.get("is_default")),
        }
        if entry.get("id"):
            out["id"] = str(entry["id"])
        return out

    def _models(self, body: dict) -> list[dict]:
        """The request's enabled models: a ``models`` list, else the flat
        single-model fields the form sent before providers had several."""
        if "models" in body:
            raw = body["models"]
            if not isinstance(raw, list) or not raw:
                raise ProviderError(400, "at least one model is required")
            entries = [self._model_entry(e) for e in raw]
        else:
            entries = [{
                "model": _required(body, "model"),
                "context_window": _limit(body, "context_window"),
                "output_limit": _limit(body, "output_limit"),
                "reasoning_effort": _effort(body),
                "is_default": True,
            }]
        names = [e["model"] for e in entries]
        if len(names) != len(set(names)):
            raise ProviderError(400, "each model may only be listed once")
        return entries

    def create(self, body: dict) -> dict:
        name = _required(body, "name")
        api_type = _api_type(body)
        models = self._models(body)
        try:
            return self.store.create_provider(
                name=name,
                api_type=api_type,
                base_url=normalize_base_url((body.get("base_url") or "").strip()),
                api_key=body.get("api_key") or "",
                is_default=bool(body.get("is_default")),
                models=models,
                provider_id="pv-" + uuid.uuid4().hex[:12],
            )
        except DuplicateProviderName:
            raise ProviderError(409, f"provider name {name!r} already exists") from None

    def get(self, provider_id: str) -> dict:
        p = self.store.get_provider(provider_id)
        if p is None:
            raise ProviderError(404, "provider not found")
        return p

    def list(self) -> list[dict]:
        return self.store.list_providers()

    def update(self, provider_id: str, body: dict) -> dict:
        """Partial update; an absent ``api_key`` keeps the stored key, an absent
        ``models`` list keeps the enabled models."""
        self.get(provider_id)  # 404 when missing
        fields: dict = {}
        if "name" in body:
            fields["name"] = _required(body, "name")
        if "api_type" in body:
            fields["api_type"] = _api_type(body)
        if "base_url" in body:
            fields["base_url"] = normalize_base_url((body.get("base_url") or "").strip())
        if "api_key" in body:
            fields["api_key"] = body.get("api_key") or ""
        if "is_default" in body:
            fields["is_default"] = bool(body["is_default"])
        # A "models" list replaces the enabled set; the flat single-model fields
        # (the form shape before providers had several) replace it with one row.
        models = self._models(body) if ("models" in body or "model" in body) else None
        try:
            return self.store.update_provider(provider_id, models=models, **fields)
        except DuplicateProviderName:
            raise ProviderError(409, f"provider name {fields.get('name')!r} already exists") from None

    def delete(self, provider_id: str) -> None:
        self.get(provider_id)  # 404 when missing
        try:
            self.store.delete_provider(provider_id)
        except ProviderInUse as exc:
            raise ProviderError(409, str(exc)) from None

    async def probe_models(self, body: dict, provider_id: str | None = None) -> dict:
        """List models from ``{base_url}/models`` using the provider's key.

        Only ``PROBE_API_TYPES`` expose that endpoint (Bearer auth, ``data``
        list); every other ``api_type`` has its own auth scheme and path, so
        the form asks the user for the limits instead of returning a 401.

        ``body`` may carry ``api_type`` / ``base_url`` / ``api_key`` (unsaved
        form values); with ``provider_id``, missing ones come from the stored
        provider — the stored key only when probing the stored base URL.

        Gateways name the limits differently: OpenRouter returns
        ``context_length`` and ``top_provider.max_completion_tokens``,
        OpenAI-compatible k8s gateways ``context_window`` /
        ``max_output_tokens``. Plain gateways only return IDs, leaving the
        limits to the user.
        """
        stored = self.get(provider_id) if provider_id else {}
        api_type = (body.get("api_type") or "").strip() or stored.get("api_type") or "openai"
        if api_type not in PROBE_API_TYPES:
            raise ProviderError(
                400, f"api_type {api_type!r} has no OpenAI-compatible /models endpoint: "
                     "enter the context window and max output tokens by hand"
            )
        base_url = normalize_base_url((body.get("base_url") or stored.get("base_url") or "").strip())
        api_key = body.get("api_key") or ""
        if not api_key and base_url == stored.get("base_url"):
            # The stored key only ever goes to the stored base URL.
            api_key = stored.get("api_key") or ""
        if not base_url:
            raise ProviderError(400, "base_url is required to probe models")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        client = self.http_client or httpx.AsyncClient(timeout=20)
        try:
            resp = await client.get(f"{base_url}/models", headers=headers)
        except httpx.HTTPError as exc:
            raise ProviderError(502, f"GET {base_url}/models failed: {type(exc).__name__}") from None
        finally:
            if client is not self.http_client:
                await client.aclose()
        if resp.status_code != 200:
            raise ProviderError(502, f"GET {base_url}/models returned HTTP {resp.status_code}")
        try:
            data = resp.json().get("data")
        except (ValueError, AttributeError):
            data = None
        if not isinstance(data, list):
            raise ProviderError(502, f"GET {base_url}/models: unexpected response (no data list)")
        models = []
        for item in data:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            top = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
            models.append({
                "id": str(item["id"]),
                "context_window": _first_int(item.get("context_length"), item.get("context_window"),
                                             item.get("max_input_tokens"), top.get("context_length")),
                "output_limit": _first_int(item.get("max_output_tokens"), item.get("max_completion_tokens"),
                                           top.get("max_completion_tokens")),
            })
        models.sort(key=lambda m: m["id"])
        return {"models": models}
