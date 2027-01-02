"""Image attachments: decoding, storage, API, and image blocks to ankaloop."""

import asyncio
import base64

import pytest
from fastapi.testclient import TestClient

import ankacloud.attachments as attachments_mod
import ankacloud.main as main_mod
import ankacloud.runner as runner_mod
from ankacloud.attachments import (
    AttachmentError,
    DecodedImage,
    attachment_meta,
    decode_images,
    sanitize_filename,
)
from ankacloud.runner import AgentRunner

# A real 1x1 PNG.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()
PNG_B64 = base64.b64encode(PNG_BYTES).decode()


def _image(name="shot.png"):
    return DecodedImage(name=name, mime="image/png", size=len(PNG_BYTES), data=PNG_BYTES)


# -- decoding ---------------------------------------------------------------


def test_decode_images_accepts_a_data_url_and_sniffs_the_mime():
    [image] = decode_images([{"name": "shot.png", "data": PNG_DATA_URL}])
    assert image.name == "shot.png"
    assert image.mime == "image/png"
    assert image.size == len(PNG_BYTES)
    assert image.data == PNG_BYTES


def test_decode_images_uses_the_sniffed_type_not_the_declared_one():
    data_url = "data:text/html;base64," + PNG_B64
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


# -- thread turn ------------------------------------------------------------


async def test_thread_send_with_image_stores_attachment_and_passes_it_to_the_runner(
    service, store,
):
    svc = service
    svc.runner.scripts.append([
        {"type": "start", "turn_id": "turn-1"},
        {"type": "chunk", "content": "it is a red square"},
        {"type": "complete", "turn_id": "turn-1", "status": "completed"},
    ])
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

    thread_id, attachments = svc.runner.prompt_attachments[-1]
    assert thread_id == thread["id"]
    assert attachments == [meta]

    _thread, prompt = svc.runner.prompt_calls[-1]
    # No synthetic caption or note: the text is the user's message as typed;
    # the image travels separately as a content block.
    assert prompt == "what is in this image?"


async def test_runner_prompt_sends_image_blocks_to_ankaloop(config, store, monkeypatch):
    sent: list[dict] = []

    class FakeChunk:
        metadata = {"type": "complete", "turn_id": "turn-1", "status": "completed"}
        content = ""

    class RecordingSession:
        async def prompt_stream(self, text, images=None):
            sent.append({"text": text, "images": images})
            yield FakeChunk()

    class FakeClient:
        def __init__(self, *a, **k): ...
        @classmethod
        def remote(cls, *a, **k): return cls()
        async def __aenter__(self): return self
        async def __aexit__(self, *e): return False
        async def get_session(self, session_id): return RecordingSession()

    monkeypatch.setattr(runner_mod, "AnkaloopClient", FakeClient)
    runner = AgentRunner(config, provider=None, store=store)
    sandbox = type("Sandbox", (), {"traffic_headers": {}, "agent_url": "https://fake.example", "sandbox_id": "sbx-1"})()

    async def ready(thread):
        return sandbox, "key"

    monkeypatch.setattr(runner, "ensure_ready", ready)
    thread = store.create_thread(thread_id="t-img", title="img", origin="web")
    att = store.create_attachment(
        thread_id="t-img", name="shot.png", mime="image/png", data=PNG_BYTES,
    )

    frames = [f async for f in runner.prompt(thread, "look", attachments=[attachment_meta(att)])]
    assert frames and frames[-1]["type"] == "complete"
    assert sent == [{
        "text": "look",
        "images": [{"type": "image", "data": PNG_B64, "mime_type": "image/png"}],
    }]


async def test_runner_prompt_without_attachments_does_not_pass_images(config, store, monkeypatch):
    calls: list[tuple] = []

    class RecordingSession:
        async def prompt_stream(self, text, images=None):
            calls.append((text, images))
            class Chunk:
                metadata = {"type": "complete"}
                content = ""
            yield Chunk()

    class FakeClient:
        def __init__(self, *a, **k): ...
        @classmethod
        def remote(cls, *a, **k): return cls()
        async def __aenter__(self): return self
        async def __aexit__(self, *e): return False
        async def get_session(self, session_id): return RecordingSession()

    monkeypatch.setattr(runner_mod, "AnkaloopClient", FakeClient)
    runner = AgentRunner(config, provider=None, store=store)
    sandbox = type("Sandbox", (), {"traffic_headers": {}, "agent_url": "https://fake.example", "sandbox_id": "sbx-1"})()

    async def ready(thread):
        return sandbox, "key"

    monkeypatch.setattr(runner, "ensure_ready", ready)
    thread = store.create_thread(thread_id="t-txt", title="txt", origin="web")

    _ = [f async for f in runner.prompt(thread, "hi")]
    assert calls == [("hi", None)]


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
