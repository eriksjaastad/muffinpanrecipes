"""Cross-runtime compare-and-swap claims for whole-catalog publication.

Both Sunday publication and historical-image replacement rewrite the catalog
as a whole.  The append-only claim prevents either runtime from publishing a
snapshot read before the other writer's change. A pre-write failure aborts its
exact claim. An ambiguous write stays visible until authoritative landed-write
proof completes it or an operator releases it after the age gate.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from backend.storage import PhotoControlConflict, PhotoControlUnavailable


class CatalogPublicationConflict(RuntimeError):
    """A different catalog mutation is already in progress."""


STALE_CLAIM_AGE = timedelta(hours=1)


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


def claim(store, operation_id: str, *, resume_serialized: bool = False) -> Claim:
    """Claim the next mutation; resume only behind an external process lock."""
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise ValueError("catalog publication operation_id is required")
    operation_id = operation_id.strip()
    for _ in range(2):
        current = _valid(store.read_catalog_publication_control())
        if current and current["state"] == "claimed" and not (
            resume_serialized and current["operation_id"] == operation_id
        ):
            raise CatalogPublicationConflict(
                f"catalog publication {current['operation_id']!r} is still in progress"
            )
        # Same-operation resume is unsafe by default: two Sunday workers can
        # overlap even with one deterministic operation ID. The historical
        # Mini worker may opt in only while holding its cross-process flock;
        # that lock makes its resumable writer unique before this fresh lease.
        version = (current["version"] if current else 0) + 1
        body = {
            "control_id": "catalog",
            "version": version,
            "state": "claimed",
            "operation_id": operation_id,
            "claimed_at": datetime.now(timezone.utc).isoformat(),
            "write_id": uuid.uuid4().hex,
        }
        try:
            store.create_catalog_publication_control_version(version, body)
            return Claim(version, operation_id)
        except PhotoControlConflict:
            continue
    raise CatalogPublicationConflict("another catalog publisher won the claim")


def release_stale(
    store,
    operation_id: str,
    *,
    actor: str,
    now: datetime | None = None,
) -> None:
    """Release one exact abandoned claim after a fixed safety window.

    The operator must name the operation visible in the control log. A fresh
    claim, a changed claim, and a legacy claim without a trustworthy timestamp
    all fail closed. Resumable workers therefore retain exclusive ownership
    for at least an hour after their most recent claim.
    """
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise ValueError("catalog publication operation_id is required")
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("catalog publication release actor is required")
    operation_id = operation_id.strip()
    current = _valid(store.read_catalog_publication_control())
    if not current or current["state"] != "claimed":
        raise CatalogPublicationConflict("catalog publication claim is no longer active")
    if current["operation_id"] != operation_id:
        raise CatalogPublicationConflict("catalog publication claim changed before release")
    try:
        claimed_at = datetime.fromisoformat(str(current["claimed_at"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise CatalogPublicationConflict(
            "catalog publication claim has no trustworthy age; refusing release"
        ) from exc
    if claimed_at.tzinfo is None:
        raise CatalogPublicationConflict(
            "catalog publication claim has no trustworthy age; refusing release"
        )
    checked_at = now or datetime.now(timezone.utc)
    if checked_at.tzinfo is None:
        raise ValueError("catalog publication release time must be timezone-aware")
    if checked_at - claimed_at < STALE_CLAIM_AGE:
        raise CatalogPublicationConflict("catalog publication claim is not stale enough to release")
    body = {
        "control_id": "catalog",
        "version": current["version"] + 1,
        "state": "completed",
        "operation_id": operation_id,
        "resolution": "released_stale",
        "released_at": checked_at.isoformat(),
        "released_by": actor.strip(),
        "write_id": uuid.uuid4().hex,
    }
    try:
        store.create_catalog_publication_control_version(current["version"] + 1, body)
    except PhotoControlConflict as exc:
        raise CatalogPublicationConflict("catalog publication claim changed before release") from exc


def active_claim(store, operation_id: str) -> Claim:
    """Return the exact active claim for landed-write recovery only."""
    current = _valid(store.read_catalog_publication_control())
    if (
        not current
        or current["state"] != "claimed"
        or current["operation_id"] != operation_id
    ):
        raise CatalogPublicationConflict("catalog publication claim changed before recovery")
    return Claim(current["version"], operation_id)


def complete_if_active(store, operation_id: str) -> bool:
    """Complete this operation only when it is the currently active claim."""
    current = _valid(store.read_catalog_publication_control())
    if (
        not current
        or current["state"] != "claimed"
        or current["operation_id"] != operation_id
    ):
        return False
    complete(store, Claim(current["version"], operation_id))
    return True


def abort(store, held: Claim, *, reason: str) -> None:
    """Release an exact claim when its owner proves no catalog write began."""
    current = _valid(store.read_catalog_publication_control())
    if (
        not current
        or current["state"] != "claimed"
        or current["version"] != held.version
        or current["operation_id"] != held.operation_id
    ):
        raise CatalogPublicationConflict("catalog publication claim changed before abort")
    body = {
        "control_id": "catalog",
        "version": held.version + 1,
        "state": "completed",
        "operation_id": held.operation_id,
        "resolution": "aborted_before_write",
        "reason": str(reason)[:200],
        "write_id": uuid.uuid4().hex,
    }
    try:
        store.create_catalog_publication_control_version(held.version + 1, body)
    except PhotoControlConflict as exc:
        raise CatalogPublicationConflict("catalog publication claim changed before abort") from exc


def _is_normal_completion(current: dict[str, Any] | None, held: Claim) -> bool:
    return bool(
        current
        and current["state"] == "completed"
        and current["operation_id"] == held.operation_id
        and current["version"] == held.version + 1
        and "resolution" not in current
    )


def complete(store, held: Claim) -> None:
    """Complete exactly the currently held claim."""
    current = _valid(store.read_catalog_publication_control())
    if _is_normal_completion(current, held):
        return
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
        if _is_normal_completion(latest, held):
            return
        raise CatalogPublicationConflict("catalog publication completion lost its claim") from exc
