"""Skills (docs/SKILLS.md): file-backed store, web API, thread binding, prompt prefix."""

import json

import pytest
from fastapi.testclient import TestClient

import ankacloud.main as main_mod
from ankacloud.runner import with_thread_skills
from ankacloud.skills import SkillError, SkillService, mounted_names

SKILL_MD = """---
name: release-notes
description: Write release notes from the commits since the last tag. Use when the user asks for a changelog or release notes.
---

# Release notes

1. List commits since the previous tag.
"""


@pytest.fixture
def skills(tmp_path):
    return SkillService(str(tmp_path / "cfg"))


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "test")
    monkeypatch.setenv("ANKACLOUD_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ANKACLOUD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("DREAM_INTERVAL_MINUTES", "0")
    from ankaloop.memory import reset_memory_manager

    reset_memory_manager()
    app = main_mod.build_app()
    yield TestClient(app)
    app.state.store.close()
    reset_memory_manager()


# -- the file-backed store ----------------------------------------------------


def test_save_get_delete_roundtrip(skills):
    saved = skills.save("release-notes", {"SKILL.md": SKILL_MD, "scripts/run.sh": "echo hi\n"})
    assert saved["name"] == "release-notes" and "release notes" in saved["description"]
    assert saved["files"] == ["SKILL.md", "scripts/run.sh"]
    assert (skills.root / "release-notes" / "scripts" / "run.sh").read_text() == "echo hi\n"
    assert skills.names() == {"release-notes"}

    # A second save without overwrite is refused; the first version survives.
    with pytest.raises(SkillError) as exc:
        skills.save("release-notes", {"SKILL.md": SKILL_MD})
    assert exc.value.status == 409
    skills.save("release-notes", {"SKILL.md": SKILL_MD.replace("1. List", "1. Read")}, overwrite=True)
    assert "1. Read" in skills.body("release-notes")

    skills.delete("release-notes")
    assert skills.list() == []


@pytest.mark.parametrize("name", ["../escape", "Upper", "two--hyphens", "with space", ""])
def test_invalid_names_are_rejected(skills, name):
    with pytest.raises(SkillError) as exc:
        skills.save(name, {"SKILL.md": SKILL_MD})
    assert exc.value.status == 400


@pytest.mark.parametrize("path", ["../SKILL.md", "/etc/SKILL.md", "scripts/../../x.md"])
def test_invalid_paths_are_rejected(skills, path):
    with pytest.raises(SkillError) as exc:
        skills.save("safe", {path: "x"})
    assert exc.value.status == 400


def test_missing_skill_md_and_invalid_frontmatter_are_rejected(skills):
    with pytest.raises(SkillError, match="include SKILL.md"):
        skills.save("no-md", {"notes.md": "x"})
    with pytest.raises(SkillError, match="invalid skill"):
        skills.save("bad", {"SKILL.md": "no frontmatter here"})
    # A rejected save leaves nothing behind, not even a staging dir.
    assert list(skills.root.iterdir()) == []


def test_save_rejects_frontmatter_that_ankaloop_cannot_parse(skills):
    """ankaloop's validate_skill is line-based and misses a bad YAML value.

    ``description: check: reply ...`` passes validate_skill and then fails
    yaml.safe_load, so the skill would be written, listed as invalid, and
    never offered to any agent. The save must be refused instead.
    """
    bad = ("---\nname: colon-probe\ndescription: Probe for the resume check: reply with one line.\n---\n\nbody\n")
    with pytest.raises(SkillError) as exc:
        skills.save("colon-probe", {"SKILL.md": bad})
    assert exc.value.status == 400 and "YAML" in exc.value.detail
    assert not (skills.root / "colon-probe").exists()

    quoted = bad.replace("description: Probe", 'description: "Probe').replace("one line.\n", 'one line."\n')
    assert skills.save("colon-probe", {"SKILL.md": quoted})["name"] == "colon-probe"


def test_save_rejects_oversized_content(skills):
    with pytest.raises(SkillError, match="exceeds"):
        skills.save("big", {"SKILL.md": SKILL_MD + "x" * (300 * 1024)})


def test_symlinked_skill_entry_is_refused_not_followed(skills):
    """A symlink under skills/ must not crash save/delete with a raw OSError."""
    skills.save("release-notes", {"SKILL.md": SKILL_MD})
    (skills.root / "release-notes").rename(skills.root / "moved")
    (skills.root / "release-notes").symlink_to(skills.root / "moved")

    with pytest.raises(SkillError) as exc:
        skills.save("release-notes", {"SKILL.md": SKILL_MD}, overwrite=True)
    assert exc.value.status == 400
    with pytest.raises(SkillError) as exc:
        skills.delete("release-notes")
    assert exc.value.status == 400
    assert (skills.root / "moved" / "SKILL.md").exists()
    # Listing skips the link rather than following it: a followed link would be
    # published as a skill under the link's own name.
    assert skills.root.joinpath("release-notes").is_symlink()
    assert [s["name"] for s in skills.list()] == ["release-notes"]


def test_list_reports_broken_skills_instead_of_hiding_them(skills):
    (skills.root / "broken").mkdir(parents=True)
    (skills.root / "broken" / "SKILL.md").write_text("not a skill")
    assert skills.list()[0]["error"]
    assert skills.names() == set()  # not bindable


# -- thread binding + prompt prefix -------------------------------------------


def test_prefix_names_and_leaves_commands_alone():
    assert with_thread_skills("do it", ["release-notes"]) == "[skills: release-notes]\ndo it"
    assert with_thread_skills("do it", ["a", "b"]) == "[skills: a, b]\ndo it"
    assert with_thread_skills("do it", []) == "do it"
    assert with_thread_skills("do it", None) == "do it"
    # ankaloop routes slash commands on the raw text: a prefix would break them.
    assert with_thread_skills("/skill:release-notes", ["release-notes"]) == "/skill:release-notes"
    assert with_thread_skills("  /skills list", ["release-notes"]) == "  /skills list"


def test_mounted_names_is_the_single_rule_for_prefix_and_sandbox():
    """docs/SKILLS.md §5.6: one set decides both the prefix and the tar."""
    avail = ["a", "b", "c"]
    # explicit binding wins, order kept, stale names dropped, limit irrelevant
    assert mounted_names(avail, ["c", "gone"], 1) == ["c"]
    # unbound and the catalog fits: everything
    assert mounted_names(avail, [], 3) == avail
    assert mounted_names(avail, None, 3) == avail
    # unbound and the catalog does not fit: nothing, never the first N
    assert mounted_names(avail, [], 2) == []
    # a non-positive limit disables the implicit mount entirely
    assert mounted_names(avail, [], 0) == []
    assert mounted_names([], [], 20) == []


def test_thread_skills_persist_and_are_validated(client):
    assert client.put("/api/skills/release-notes", json={"files": {"SKILL.md": SKILL_MD}}).status_code == 200

    created = client.post("/api/threads", json={"title": "notes", "skills": ["release-notes"]})
    assert created.status_code == 200
    thread = created.json()
    assert thread["skills"] == ["release-notes"]
    # also in the list view, which selects its own column set
    listed = client.get("/api/threads").json()["threads"]
    assert listed[0]["skills"] == ["release-notes"]

    assert client.post("/api/threads", json={"title": "x", "skills": ["nope"]}).status_code == 400

    patched = client.patch(f"/api/threads/{thread['id']}", json={"skills": []})
    assert patched.status_code == 200 and patched.json()["skills"] == []


def test_skills_api_crud(client):
    empty = client.get("/api/skills").json()
    assert empty["skills"] == []
    assert empty["binding"]["default_bind"] is True  # few skills: unbound threads use all

    bad = client.put("/api/skills/Bad_Name", json={"files": {"SKILL.md": SKILL_MD}})
    assert bad.status_code == 400
    invalid = client.put("/api/skills/release-notes", json={"files": {"SKILL.md": "x"}})
    assert invalid.status_code == 400 and "invalid skill" in invalid.json()["detail"]

    ok = client.put("/api/skills/release-notes", json={"files": {"SKILL.md": SKILL_MD}})
    assert ok.status_code == 200
    assert client.get("/api/skills/release-notes").json()["files"] == ["SKILL.md"]
    body = client.get("/api/skills/release-notes/body").json()
    assert body["body"] == SKILL_MD
    assert [s["name"] for s in client.get("/api/skills").json()["skills"]] == ["release-notes"]
    assert client.put("/api/skills/release-notes",
                      json={"files": {"SKILL.md": SKILL_MD}}).status_code == 409

    assert client.delete("/api/skills/release-notes").json() == {"ok": True}
    assert client.get("/api/skills/release-notes").status_code == 404


def test_store_migrates_old_threads_table(tmp_path):
    """A DB created before the skills column opens with an empty binding."""
    import sqlite3

    from ankacloud.store import Store

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT NOT NULL, origin TEXT NOT NULL,"
        " template TEXT, repo_url TEXT, created_at REAL NOT NULL, last_active_at REAL NOT NULL,"
        " archived_at REAL)"
    )
    conn.execute("INSERT INTO threads VALUES ('t-old', 'old', 'web', NULL, NULL, 1.0, 1.0, NULL)")
    conn.commit()
    conn.close()

    store = Store(str(path))
    try:
        thread = store.create_thread(thread_id="t-new", title="new", origin="web")
        assert store.get_thread("t-old")["skills"] == []
        assert thread["skills"] == []
        store.update_thread("t-new", skills_json=json.dumps(["a"]))
        assert store.get_thread("t-new")["skills"] == ["a"]
    finally:
        store.close()
