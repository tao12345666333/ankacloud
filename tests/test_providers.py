"""Providers: web CRUD (masked keys, global default) and /models probing."""

import httpx
import pytest
from test_web_api import _client

from ankacloud.providers import ProviderError, ProviderService


def test_providers_crud_default_and_project_link(tmp_path, monkeypatch):
    client, reset = _client(tmp_path, monkeypatch)
    try:
        # Flat single-model fields still work (the form shape before providers
        # had several): they land as one default model row.
        r = client.post("/api/providers", json={
            "name": "openrouter", "base_url": "https://openrouter.ai/api/v1/chat/completions/",
            "model": "openai/gpt-4o", "api_key": "sk-or-secret", "context_window": "128000",
            "is_default": True,
        })
        assert r.status_code == 200, r.text
        a = r.json()
        assert a["api_key"] == {"len": 12} and "sk-or-secret" not in r.text
        assert a["base_url"] == "https://openrouter.ai/api/v1"
        assert a["is_default"] is True
        assert len(a["models"]) == 1
        m0 = a["models"][0]
        assert (m0["model"], m0["context_window"], m0["output_limit"], m0["is_default"]) == (
            "openai/gpt-4o", 128000, None, True)

        b = client.post("/api/providers", json={"name": "gw", "model": "m", "api_key": "k2",
                                                "is_default": True}).json()
        listed = {p["name"]: p for p in client.get("/api/providers").json()["providers"]}
        assert (listed["openrouter"]["is_default"], listed["gw"]["is_default"]) == (False, True)
        assert "sk-or-secret" not in client.get("/api/providers").text

        # A models list replaces the enabled set: the row keeping its id is
        # updated in place (thread selections survive), a new one is added.
        r = client.put(f"/api/providers/{a['id']}", json={"models": [
            {"id": m0["id"], "model": "openai/gpt-5", "output_limit": 4096},
            {"model": "openai/gpt-4o-mini", "context_window": 128000},
        ]})
        assert r.json()["api_key"] == {"len": 12}
        models = client.app.state.store.get_provider(a["id"])["models"]
        assert [m["model"] for m in models] == ["openai/gpt-5", "openai/gpt-4o-mini"]
        assert models[0]["id"] == m0["id"]
        assert (models[0]["context_window"], models[0]["output_limit"]) == (None, 4096)
        assert (models[0]["is_default"], models[1]["is_default"]) == (True, False)
        assert client.app.state.store.get_provider(a["id"])["api_key"] == "sk-or-secret"

        # Validation: limits, effort, duplicate names, at least one model.
        assert client.put(f"/api/providers/{a['id']}",
                          json={"models": [{"model": "m", "context_window": -1}]}).status_code == 400
        # reasoning_effort is validated here too: ankaloop raises on an
        # unknown level only when the client is built (a failing dream pass).
        assert client.put(f"/api/providers/{a['id']}",
                          json={"models": [{"model": "m", "reasoning_effort": "turbo"}]}).status_code == 400
        r = client.put(f"/api/providers/{a['id']}",
                       json={"models": [{"model": "m", "reasoning_effort": "Medium"}]})
        assert r.json()["models"][0]["reasoning_effort"] == "medium"
        assert client.put(f"/api/providers/{a['id']}",
                          json={"models": [{"model": "m"}, {"model": "m"}]}).status_code == 400
        assert client.put(f"/api/providers/{a['id']}", json={"models": []}).status_code == 400
        # The flat PUT shape still updates the (single) default row.
        r = client.put(f"/api/providers/{a['id']}", json={"model": "openai/gpt-5", "output_limit": 4096})
        assert (r.json()["models"][0]["model"], r.json()["models"][0]["output_limit"]) == ("openai/gpt-5", 4096)
        assert client.put(f"/api/providers/{a['id']}", json={"name": "gw"}).status_code == 409
        assert client.post("/api/providers", json={"name": "x"}).status_code == 400  # model required
        # api_type is validated here: the sandbox would only fail on it later.
        assert client.post("/api/providers", json={"name": "x", "model": "m",
                                                  "api_type": "opnai"}).status_code == 400
        assert client.post("/api/providers", json={"name": "x", "model": "m",
                                                  "api_type": "anthropic"}).status_code == 200

        # Project default provider: must exist; a used provider cannot be deleted.
        project = {"name": "p", "repo_url": "https://github.com/o/r"}
        r = client.post("/api/projects", json={**project, "default_provider_id": "pv-nope"})
        assert r.status_code == 400
        pid = client.post("/api/projects", json={**project, "default_provider_id": a["id"]}).json()["id"]
        assert client.get(f"/api/projects/{pid}").json()["default_provider_id"] == a["id"]
        assert client.delete(f"/api/providers/{a['id']}").status_code == 409
        client.put(f"/api/projects/{pid}", json={"default_provider_id": ""})
        assert client.get(f"/api/projects/{pid}").json()["default_provider_id"] is None
        assert client.delete(f"/api/providers/{a['id']}").status_code == 200
        assert client.get(f"/api/providers/{a['id']}").status_code == 404
        assert client.delete(f"/api/providers/{b['id']}").status_code == 200
    finally:
        reset()


def _service(store, handler):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    return ProviderService(store, httpx.AsyncClient(transport=httpx.MockTransport(record))), seen


async def test_probe_models_openrouter_limits_and_stored_key(store):
    payload = {"data": [
        {"id": "z/plain"},
        {"id": "openai/gpt-4o", "context_length": 128000,
         "top_provider": {"context_length": 128000, "max_completion_tokens": 16384}},
        # k8s-style OpenAI-compatible gateway: limits at the top level, no
        # top_provider block.
        {"id": "group/auto", "context_window": 1048576, "max_input_tokens": 1048576,
         "max_output_tokens": 384000},
        {"no": "id"},
    ]}
    svc, seen = _service(store, lambda req: httpx.Response(200, json=payload))
    p = svc.create({"name": "or", "base_url": "https://openrouter.ai/api/v1/", "model": "m",
                    "api_key": "sk-stored"})

    result = await svc.probe_models({}, p["id"])
    assert result["models"] == [
        {"id": "group/auto", "context_window": 1048576, "output_limit": 384000},
        {"id": "openai/gpt-4o", "context_window": 128000, "output_limit": 16384},
        {"id": "z/plain", "context_window": None, "output_limit": None},
    ]
    assert str(seen[-1].url) == "https://openrouter.ai/api/v1/models"
    assert seen[-1].headers["authorization"] == "Bearer sk-stored"

    # Unsaved form values (add flow) use the key from the body.
    await svc.probe_models({"base_url": "https://gw.example/v1/chat/completions", "api_key": "sk-new"})
    assert (str(seen[-1].url), seen[-1].headers["authorization"]) == (
        "https://gw.example/v1/models", "Bearer sk-new")

    # The stored key is never sent to a different base URL.
    await svc.probe_models({"base_url": "https://evil.example/v1"}, p["id"])
    assert "authorization" not in seen[-1].headers

    # Only OpenAI-compatible api types have that endpoint; the rest are typed in.
    with pytest.raises(ProviderError) as exc:
        await svc.probe_models({"api_type": "anthropic", "base_url": "https://gw.example/v1"}, p["id"])
    assert exc.value.status == 400 and "by hand" in exc.value.detail


async def test_probe_models_errors_do_not_leak_key(store):
    svc, _ = _service(store, lambda req: httpx.Response(401, json={"error": "bad key sk-stored"}))
    p = svc.create({"name": "gw", "base_url": "https://gw.example/v1", "model": "m", "api_key": "sk-stored"})
    with pytest.raises(ProviderError) as exc:
        await svc.probe_models({}, p["id"])
    assert exc.value.status == 502 and "401" in exc.value.detail and "sk-stored" not in exc.value.detail

    svc, _ = _service(store, lambda req: httpx.Response(200, json={"object": "list"}))
    with pytest.raises(ProviderError, match="unexpected response"):
        await svc.probe_models({}, p["id"])

    with pytest.raises(ProviderError) as exc:
        await svc.probe_models({"api_key": "k"})  # no base_url
    assert exc.value.status == 400


def test_provider_model_supports_images_roundtrip(tmp_path, monkeypatch):
    client, reset = _client(tmp_path, monkeypatch)
    try:
        r = client.post("/api/providers", json={
            "name": "vision", "api_key": "k",
            "models": [
                {"model": "vision-model", "supports_images": True, "is_default": True},
                {"model": "text-model", "supports_images": False},
                {"model": "auto-model"},
            ],
        })
        assert r.status_code == 200, r.text
        models = {m["model"]: m for m in r.json()["models"]}
        assert models["vision-model"]["supports_images"] is True
        assert models["text-model"]["supports_images"] is False
        assert models["auto-model"]["supports_images"] is None

        bad = client.post("/api/providers", json={
            "name": "bad", "api_key": "k",
            "models": [{"model": "m", "supports_images": "yes"}],
        })
        assert bad.status_code == 400

        pid = r.json()["id"]
        r = client.put(f"/api/providers/{pid}", json={"models": [
            {"model": "vision-model", "supports_images": False},
        ]})
        assert r.json()["models"][0]["supports_images"] is False
    finally:
        reset()
