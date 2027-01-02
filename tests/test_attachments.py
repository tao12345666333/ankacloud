"""Image attachments: decoding, storage, vision note, API and sandbox delivery."""

import asyncio
import base64

import httpx
import pytest
from fastapi.testclient import TestClient

import ankacloud.attachments as attachments_mod
import ankacloud.main as main_mod
import ankacloud.threads as threads_mod
from conftest import FakeProviderService

from ankacloud.attachments import (
    AttachmentError,
    DecodedImage,
    DescriptionError,
    attachment_meta,
    build_image_note,
    decode_images,
    describe_image,
    sanitize_filename,
)
from ankacloud.runner import AgentRunner

# A real 1x1 PNG.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()


def _image(name="shot.png"):
    return DecodedImage(name=name, mime="image/png", size=len(PNG_BYTES), data=PNG_BYTES)


def _provider(**over):
    provider = {
        "api_type": "openai",
        "base_url": "https://gw.example/v1",
        "model": "group/vision-model",
        "api_key": "test-key",
    }
    provider.update(over)
    return provider


# -- decoding ---------------------------------------------------------------


def test_decode_images_accepts_a_data_url_and_sniffs_the_mime():
    [image] = decode_images([{"name": "shot.png", "data": PNG_DATA_URL}])
    assert image.name == "shot.png"
    assert image.mime == "image/png"
    assert image.size == len(PNG_BYTES)
    assert image.data == PNG_BYTES


def test_decode_images_uses_the_sniffed_type_not_the_declared_one():
    data_url = "data:text/html;base64," + base64.b64encode(PNG_BYTES).decode()
    [image] = decode_images([{"data": data_url}])
    assert image.mime == "image/png"
    assert image.name == "image.png"


def test_decode_images_empty_input_is_no_images():
    assert decode_images(None) == []
    assert decode_images([]) == []


@pytest.mark.parametrize("raw, message", [
    ("not-a-list", "images must be a list"),
    ([1, 2, 3, 4, 5], "at most 4 images"),
    ([{"data": "not-a-data-url"}], "base64 data URL"),
    ([{"data": "data:image/png;base64,!!!"}], "invalid base64"),
    ([{"data": "data:image/png;base64," + base64.b64encode(b"hello").decode()}],
     "not a supported image"),
])
def test_decode_images_rejects_bad_input(raw, message):
    with pytest.raises(AttachmentError, match=message):
        decode_images(raw)


def test_decode_images_rejects_an_oversized_image(monkeypatch):
    monkeypatch.setattr(attachments_mod, "MAX_IMAGE_BYTES", 10)
    with pytest.raises(AttachmentError, match="limit is 10"):
        decode_images([{"data": PNG_DATA_URL}])


def test_sanitize_filename_strips_paths_and_control_characters():
    assert sanitize_filename("../../etc/passwd.png", "image/png") == "passwd.png"
    assert sanitize_filename('a"b\x01.png', "image/png") == "ab.png"
    assert sanitize_filename("", "image/png") == "image.png"
    assert sanitize_filename("photo", "image/jpeg") == "photo.jpg"


# -- storage ----------------------------------------------------------------


def test_store_attachment_roundtrip(store):
    created = store.create_attachment(
        thread_id="t-1", name="shot.png", mime="image/png", data=PNG_BYTES,
    )
    assert created["id"].startswith("att-")
    assert created["size"] == len(PNG_BYTES)

    loaded = store.get_attachment(created["id"])
    assert loaded["data"] == PNG_BYTES
    assert loaded["mime"] == "image/png"
    assert loaded["thread_id"] == "t-1"

    listed = store.list_attachments("t-1")
    assert [row["id"] for row in listed] == [created["id"]]
    assert "data" not in listed[0]

    assert store.get_attachment("att-missing") is None


# -- prompt note ------------------------------------------------------------


async def test_build_image_note_includes_description_and_path(monkeypatch):
    async def fake_describe(provider, image):
        return "A red square."

    monkeypatch.setattr(attachments_mod, "describe_image", fake_describe)
    image = {"id": "att-1", "name": "shot.png", "mime": "image/png",
             "size": len(PNG_BYTES), "data": PNG_BYTES}
    note = await build_image_note(
        [image], provider=_provider(),
        paths={"att-1": "/home/user/.ankacloud/attachments/att-1-shot.png"},
    )
    assert note.startswith(
        f"[attached image 1/1: shot.png (image/png, {len(PNG_BYTES)} bytes)]"
    )
    assert "path: /home/user/.ankacloud/attachments/att-1-shot.png" in note
    assert "description:\nA red square." in note
    assert note.endswith("[/attached image]")


async def test_build_image_note_degrades_without_a_vision_provider(monkeypatch):
    async def fail(*_a, **_k):  # pragma: no cover - must not be called
        raise AssertionError("describe_image should not run")

    monkeypatch.setattr(attachments_mod, "describe_image", fail)
    image = {"id": "att-1", "name": "shot.png", "mime": "image/png",
             "size": len(PNG_BYTES), "data": PNG_BYTES}
    note = await build_image_note(
        [image], provider=_provider(api_key=""),
        paths={"att-1": "/home/user/.ankacloud/attachments/att-1-shot.png"},
    )
    assert "description unavailable: the LLM provider has no API key" in note
    assert "path: /home/user/.ankacloud/attachments/att-1-shot.png" in note


async def test_build_image_note_degrades_when_the_description_call_fails(monkeypatch):
    async def broken(provider, image):
        raise DescriptionError("provider returned HTTP 400: image input not supported")

    monkeypatch.setattr(attachments_mod, "describe_image", broken)
    image = {"id": "att-1", "name": "shot.png", "mime": "image/png",
             "size": len(PNG_BYTES), "data": PNG_BYTES}
    note = await build_image_note([image], provider=_provider())
    assert "description unavailable: provider returned HTTP 400" in note
    assert "path:" not in note


async def test_describe_image_sends_an_openai_image_block():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = httpx.Response(200, content=request.content).json()
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "A red square."}}],
        })

    text = await describe_image(
        _provider(), {"mime": "image/png", "data": PNG_BYTES},
        transport=httpx.MockTransport(handler),
    )
    assert text == "A red square."
    assert seen["url"] == "https://gw.example/v1/chat/completions"
    assert seen["auth"] == "Bearer test-key"
    assert seen["body"]["model"] == "group/vision-model"
    blocks = seen["body"]["messages"][0]["content"]
    assert blocks[0]["type"] == "text"
    assert blocks[1]["type"] == "image_url"
    assert blocks[1]["image_url"]["url"].startswith("data:image/png;base64,")


async def test_describe_image_raises_on_a_provider_error():
    def handler(request):
        return httpx.Response(400, json={"error": {"message": "image input not supported"}})

    with pytest.raises(DescriptionError, match="HTTP 400"):
        await describe_image(
            _provider(), {"mime": "image/png", "data": PNG_BYTES},
            transport=httpx.MockTransport(handler),
        )


# -- thread turn ------------------------------------------------------------


async def test_thread_send_with_image_stores_attachment_and_prompts(service, store, monkeypatch):
    svc = service
    svc.runner.scripts.append([
        {"type": "start", "turn_id": "turn-1"},
        {"type": "chunk", "content": "it is a red square"},
        {"type": "complete", "turn_id": "turn-1", "status": "completed"},
    ])

    async def fake_describe(provider, image):
        return "A red square."

    monkeypatch.setattr(attachments_mod, "describe_image", fake_describe)
    monkeypatch.setattr(threads_mod, "thread_llm_provider", lambda *_a: _provider())

    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "what is in this image?", images=[_image()])
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)

    events = store.get_events(thread["id"])
    user_event = next(e for e in events if e["type"] == "user.message")
    [meta] = user_event["payload"]["attachments"]
    assert meta["name"] == "shot.png"
    assert meta["mime"] == "image/png"
    assert meta["size"] == len(PNG_BYTES)
    assert "data" not in meta
    assert "data:image" not in str(user_event["payload"])
    assert store.get_attachment(meta["id"])["data"] == PNG_BYTES

    thread_id, written, paths = svc.runner.attachment_writes[0]
    assert thread_id == thread["id"]
    assert written == [meta]
    path = paths[meta["id"]]
    assert path == f"/home/user/.ankacloud/attachments/{meta['id']}-shot.png"

    _thread, prompt = svc.runner.prompt_calls[-1]
    assert prompt.startswith(f"[attached image 1/1: shot.png (image/png, {len(PNG_BYTES)} bytes)]")
    assert f"path: {path}" in prompt
    assert "description:\nA red square." in prompt
    assert prompt.endswith("what is in this image?")


async def test_thread_send_with_image_notes_that_the_provider_is_missing(service, store, monkeypatch):
    svc = service
    svc.runner.scripts.append([
        {"type": "start", "turn_id": "turn-1"},
        {"type": "chunk", "content": "ok"},
        {"type": "complete", "turn_id": "turn-1", "status": "completed"},
    ])
    thread = svc.create_thread(title="t")
    await svc.send(thread["id"], "look", images=[_image()])
    await asyncio.wait_for(svc._turn_tasks[thread["id"]], timeout=2)
    _thread, prompt = svc.runner.prompt_calls[-1]
    assert "description unavailable: the LLM provider has no API key" in prompt
    assert prompt.endswith("look")


# -- sandbox delivery -------------------------------------------------------


async def test_runner_prepare_attachments_writes_bytes_into_the_sandbox(
    config, store, monkeypatch,
):
    providers = FakeProviderService()
    runner = AgentRunner(config, providers, store=store)
    sandbox = providers.provider.sandbox

    async def ready(thread):
        return sandbox, "key"

    monkeypatch.setattr(runner, "ensure_ready", ready)
    store.create_thread(thread_id="t-att", title="att", origin="web")
    att = store.create_attachment(
        thread_id="t-att", name="shot.png", mime="image/png", data=PNG_BYTES,
    )

    paths = await runner.prepare_attachments(
        store.get_thread("t-att"), [attachment_meta(att)]
    )
    path = f"/home/user/.ankacloud/attachments/{att['id']}-shot.png"
    assert paths == {att["id"]: path}
    assert sandbox.files[path] == PNG_BYTES


# -- web API ----------------------------------------------------------------


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("OR_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()
    return TestClient(main_mod.build_app())


def test_message_api_accepts_images_and_serves_attachments(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    tid = client.post("/api/threads", json={"title": "img"}).json()["id"]
    sent = []

    async def fake_send(thread_id, text, *, images=None):
        sent.append((thread_id, text, images))
        return {"id": thread_id, "title": "img"}

    monkeypatch.setattr(client.app.state.threads, "send", fake_send)

    r = client.post(f"/api/threads/{tid}/messages",
                    json={"content": "", "images": [{"name": "shot.png", "data": PNG_DATA_URL}]})
    assert r.status_code == 200
    assert len(sent) == 1
    thread_id, text, images = sent[0]
    assert thread_id == tid and text == ""
    assert len(images) == 1
    assert images[0].name == "shot.png" and images[0].data == PNG_BYTES

    # Empty messages and bad images stay 400s.
    assert client.post(f"/api/threads/{tid}/messages", json={"content": "  "}).status_code == 400
    bad = client.post(f"/api/threads/{tid}/messages",
                      json={"content": "x", "images": [{"data": "data:image/png;base64,aGVsbG8="}]})
    assert bad.status_code == 400
    too_many = client.post(f"/api/threads/{tid}/messages", json={
        "content": "x", "images": [{"data": PNG_DATA_URL}] * 5,
    })
    assert too_many.status_code == 400

    # Attachment bytes are served with the sniffed content type.
    att = client.app.state.store.create_attachment(
        thread_id=tid, name="shot.png", mime="image/png", data=PNG_BYTES,
    )
    got = client.get(f"/api/attachments/{att['id']}")
    assert got.status_code == 200
    assert got.headers["content-type"] == "image/png"
    assert got.content == PNG_BYTES
    assert client.get("/api/attachments/att-missing").status_code == 404


def test_home_message_api_accepts_images(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    sent = []

    async def fake_home_send(text, *, images=None):
        sent.append((text, images))
        return {"id": "home"}

    monkeypatch.setattr(client.app.state.home, "send", fake_home_send)
    r = client.post("/api/threads/home/messages",
                    json={"content": "what is this", "images": [{"name": "shot.png", "data": PNG_DATA_URL}]})
    assert r.status_code == 200
    assert len(sent) == 1
    text, images = sent[0]
    assert text == "what is this" and images and images[0].data == PNG_BYTES


def test_attachment_endpoint_accepts_the_query_token(tmp_path, monkeypatch):
    monkeypatch.setenv("ANKACLOUD_WEB_TOKEN", "secret-token")
    client = _client(tmp_path, monkeypatch)
    att = client.app.state.store.create_attachment(
        thread_id="home", name="shot.png", mime="image/png", data=PNG_BYTES,
    )
    assert client.get(f"/api/attachments/{att['id']}").status_code == 401
    assert client.get(f"/api/attachments/{att['id']}?t=secret-token").status_code == 200
