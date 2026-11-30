"""Cross-runtime compare-and-swap claims for whole-catalog publication.

Both Sunday publication and historical-image replacement rewrite the catalog
as a whole.  The append-only claim prevents either runtime from publishing a
snapshot read before the other writer's change.  A crashed claim stays visible
and only the same deterministic operation may resume it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from backend.storage import PhotoControlConflict, PhotoControlUnavailable


class CatalogPublicationConflict(RuntimeError):
    """A different catalog mutation is already in progress."""


@dataclass(frozen=True)
class Claim:
    version: int
    operation_id: str


def _valid(body: object) -> dict[str, Any] | None:
    if body is None:
        return None
    if (
        not isinstance(body, dict)
        or body.get("control_id") != "catalog"
        or not isinstance(body.get("version"), int)
        or body.get("state") not in {"claimed", "completed"}
        or not isinstance(body.get("operation_id"), str)
        or not body["operation_id"]
    ):
        raise PhotoControlUnavailable("catalog publication control is malformed")
    return body


def claim(store, operation_id: str) -> Claim:
    """Claim the next catalog mutation or resume this operation's claim."""
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise ValueError("catalog publication operation_id is required")
    operation_id = operation_id.strip()
    for _ in range(2):
        current = _valid(store.read_catalog_publication_control())
        if current and current["state"] == "claimed":
            if current["operation_id"] == operation_id:
                return Claim(current["version"], operation_id)
            raise CatalogPublicationConflict(
                f"catalog publication {current['operation_id']!r} is still in progress"
            )
        version = (current["version"] if current else 0) + 1
        body = {
            "control_id": "catalog",
            "version": version,
            "state": "claimed",
            "operation_id": operation_id,
            "write_id": uuid.uuid4().hex,
        }
        try:
            store.create_catalog_publication_control_version(version, body)
            return Claim(version, operation_id)
        except PhotoControlConflict:
            continue
    raise CatalogPublicationConflict("another catalog publisher won the claim")


def complete(store, held: Claim) -> None:
    """Complete exactly the currently held claim."""
    current = _valid(store.read_catalog_publication_control())
    if not current or current["state"] != "claimed":
        raise CatalogPublicationConflict("catalog publication claim is no longer active")
    if current["version"] != held.version or current["operation_id"] != held.operation_id:
        raise CatalogPublicationConflict("catalog publication claim changed before completion")
    body = {
        "control_id": "catalog",
        "version": held.version + 1,
        "state": "completed",
        "operation_id": held.operation_id,
        "write_id": uuid.uuid4().hex,
    }
    try:
        store.create_catalog_publication_control_version(held.version + 1, body)
    except PhotoControlConflict as exc:
        latest = _valid(store.read_catalog_publication_control())
        if latest and latest["state"] == "completed" and latest["operation_id"] == held.operation_id:
            return
        raise CatalogPublicationConflict("catalog publication completion lost its claim") from exc
