"""Control-plane instance identity.

A control plane tags every sandbox it creates with a stable instance id and
its orphan sweep only considers sandboxes carrying that id. Several control
planes can share one provider account (an InstaBox API key, a Tensorlake
project, a GMI account, a Luxor workspace, a Docker daemon): a temporary
control plane must never sweep another instance's sandboxes.

The id is generated once and persisted in the SQLite ``settings`` table so it
survives restarts. ``ANKACLOUD_INSTANCE_ID`` overrides it (e.g. to adopt the
identity of an existing instance).
"""

from __future__ import annotations

import hashlib
import uuid

from .store import Store

#: Setting key in the SQLite ``settings`` table.
INSTANCE_ID_SETTING = "instance_id"

#: Metadata key providers carry the instance id under.
INSTANCE_TAG = "ankacloud_instance"


def resolve_instance_id(store: Store, override: str | None = None) -> str:
    """The stable instance id for this control plane.

    An explicit override wins; otherwise the id is generated once and kept in
    SQLite so a restart keeps the identity and still recognises its sandboxes.
    """
    value = (override or "").strip()
    if value:
        return value
    return store.ensure_setting(INSTANCE_ID_SETTING, lambda: uuid.uuid4().hex)


def owner_metadata(instance_id: str) -> dict[str, str]:
    """Provider metadata that marks a sandbox as created by this instance."""
    metadata = {"ankacloud": "1"}
    if instance_id:
        metadata[INSTANCE_TAG] = instance_id
    return metadata


def is_owner(metadata, instance_id: str) -> bool:
    """Whether provider-reported metadata belongs to ``instance_id``.

    Fail closed: an empty instance id, missing metadata or a sandbox without
    the tag (created before instance scoping) is never considered ours, so a
    legacy sandbox is not swept automatically.
    """
    if not instance_id or metadata is None:
        return False
    try:
        value = metadata.get(INSTANCE_TAG)
    except AttributeError:
        return False
    return str(value or "") == instance_id


def name_tag(instance_id: str) -> str:
    """A fixed-length, DNS-safe name segment for providers tagged by name."""
    if not instance_id:
        return ""
    return hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:32]
