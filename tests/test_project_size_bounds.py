"""A project's RAM override is bounded by the size bounds its provider declares.

Tenki rejects an out-of-range memory size itself, inside ``client.create`` and
before any request is made, naming the SDK field. That error surfaced on the
thread (the sandbox failed to be created) rather than on the project setting
that caused it, so the save path rejects it first.
"""

import pytest

from ankacloud.projects import ProjectError, ProjectService
from ankacloud.sandbox.catalog import kind_spec

PROJECT = {"name": "ankacloud", "repo_url": "https://github.com/example/ankacloud"}


def _tenki_default(store):
    store.create_sandbox_provider(name="tenki", kind="tenki", is_default=True,
                                  provider_id="sp-tenki", settings={"api_key": "tk_x"})


def _e2b_default(store):
    store.create_sandbox_provider(name="e2b", kind="e2b", is_default=True,
                                  provider_id="sp-e2b", settings={"api_key": "ek_x"})


@pytest.mark.parametrize("ram_mb", [2, 0, -1, 127, 524289, 1048576])
def test_a_size_the_provider_would_reject_is_refused_at_save(store, ram_mb):
    _tenki_default(store)
    with pytest.raises(ProjectError) as err:
        ProjectService(store).create({**PROJECT, "ram_mb": ram_mb})
    assert err.value.status == 400
    detail = err.value.detail
    assert "ram_mb" in detail
    assert str(ram_mb) in detail
    assert "128" in detail and "524288" in detail


def test_the_gigabyte_in_a_megabyte_field_mistake_is_named(store):
    _tenki_default(store)
    with pytest.raises(ProjectError) as err:
        ProjectService(store).create({**PROJECT, "ram_mb": 2})
    assert "2 GB is 2048" in err.value.detail


@pytest.mark.parametrize("ram_mb", [128, 2048, 524288])
def test_a_size_inside_the_bound_is_stored(store, ram_mb):
    _tenki_default(store)
    project = ProjectService(store).create({**PROJECT, "ram_mb": ram_mb})
    assert project["ram_mb"] == ram_mb


@pytest.mark.parametrize("ram_mb", [None, ""])
def test_an_empty_size_keeps_using_the_default_fallback(store, ram_mb):
    _tenki_default(store)
    project = ProjectService(store).create({**PROJECT, "ram_mb": ram_mb})
    assert project["ram_mb"] is None


def test_an_omitted_size_is_not_required(store):
    _tenki_default(store)
    assert ProjectService(store).create(dict(PROJECT))["ram_mb"] is None


def test_a_provider_without_declared_bounds_accepts_anything(store):
    """E2B fixes the size in the template, so it declares no bounds."""
    _e2b_default(store)
    svc = ProjectService(store)
    for ram_mb in (2, 1, 1048576):
        project = svc.create({**PROJECT, "name": f"p{ram_mb}", "ram_mb": ram_mb})
        assert project["ram_mb"] == ram_mb


def test_the_update_path_is_bounded_too_and_keeps_a_valid_value(store):
    _tenki_default(store)
    svc = ProjectService(store)
    project = svc.create({**PROJECT, "ram_mb": 2048})
    with pytest.raises(ProjectError) as err:
        svc.update(project["id"], {"ram_mb": 4})
    assert err.value.status == 400
    assert store.get_project(project["id"])["ram_mb"] == 2048  # untouched
    assert svc.update(project["id"], {"ram_mb": 4096})["ram_mb"] == 4096


def test_a_project_on_an_e2b_row_is_not_bounded_even_with_a_tenki_default(store):
    """The bound follows the project's own provider, not the global default."""
    _tenki_default(store)
    e2b = store.create_sandbox_provider(name="e2b", kind="e2b", provider_id="sp-e2b",
                                        settings={"api_key": "ek_x"})
    project = ProjectService(store).create(
        {**PROJECT, "ram_mb": 2, "sandbox_provider_id": e2b["id"]})
    assert project["ram_mb"] == 2


def test_the_catalog_exposes_the_bounds_and_e2b_declares_none():
    assert kind_spec("tenki").to_dict()["size_bounds"] == {
        "ram_mb": {"min": 128, "max": 524288}}
    assert kind_spec("e2b").to_dict()["size_bounds"] == {}


def test_the_declared_bound_matches_the_sdk_it_copies():
    """Guards the copied numbers against the SDK moving them."""
    validation = pytest.importorskip("tenki_sandbox._resource_validation")
    bound = {b.field: b for b in kind_spec("tenki").size_bounds}["ram_mb"]
    assert (bound.minimum, bound.maximum) == (
        validation.MIN_CREATE_MEMORY_MB, validation.MAX_MEMORY_MB)


def test_clearing_the_provider_checks_the_global_default_it_falls_back_to(store):
    """A project row stores NULL for "global default"; "" in the body means it."""
    _tenki_default(store)
    e2b = store.create_sandbox_provider(name="e2b", kind="e2b", provider_id="sp-e2b",
                                        settings={"api_key": "ek_x"})
    svc = ProjectService(store)
    project = svc.create({**PROJECT, "ram_mb": 2, "sandbox_provider_id": e2b["id"]})
    with pytest.raises(ProjectError) as err:
        svc.update(project["id"], {"sandbox_provider_id": ""})
    assert err.value.status == 400
    assert "ram_mb" in err.value.detail
    assert store.get_project(project["id"])["sandbox_provider_id"] == e2b["id"]


def test_moving_a_project_to_a_bounded_provider_checks_the_size_it_keeps(store):
    """Changing only the provider: the new runtime is the one that will reject it."""
    e2b = store.create_sandbox_provider(name="e2b", kind="e2b", is_default=True,
                                        provider_id="sp-e2b", settings={"api_key": "ek_x"})
    svc = ProjectService(store)
    project = svc.create({**PROJECT, "ram_mb": 2, "sandbox_provider_id": e2b["id"]})
    tenki = store.create_sandbox_provider(name="tenki", kind="tenki", provider_id="sp-tenki",
                                          settings={"api_key": "tk_x"})
    with pytest.raises(ProjectError) as err:
        svc.update(project["id"], {"sandbox_provider_id": tenki["id"]})
    assert err.value.status == 400
    assert store.get_project(project["id"])["sandbox_provider_id"] == e2b["id"]
    assert svc.update(project["id"], {"sandbox_provider_id": tenki["id"],
                                      "ram_mb": 2048})["ram_mb"] == 2048
