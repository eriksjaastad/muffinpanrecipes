"""Append-only control state for historical recipe-image revisions.

The weekly photo-control log freezes a hero after Sunday publication. Changing
an old hero is an editorial revision, not a late Wednesday review, so it uses a
separate log with the same create-if-absent compare-and-swap storage contract.
Generation, human approval and publication remain distinct states.
"""

from __future__ import annotations

import copy
import base64
import hashlib
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken

from backend.storage import PHOTO_CONTROL_MAX_VERSION, PhotoControlConflict, PhotoControlUnavailable

SCHEMA = 1
REQUESTED = "requested"
GENERATING = "generating"
READY = "ready"
APPROVED = "approved"
REJECTED = "rejected"
PUBLISHING = "publishing"
PUBLISHED = "published"
ROLLING_BACK = "rolling_back"
ROLLED_BACK = "rolled_back"
FINALIZED = "finalized"
FAILED = "failed"
STATES = {
    REQUESTED, GENERATING, READY, APPROVED, REJECTED, PUBLISHING,
    PUBLISHED, ROLLING_BACK, ROLLED_BACK, FINALIZED, FAILED,
}
BUSY = {GENERATING, PUBLISHING, ROLLING_BACK}
MAX_COMMENTS = 2_000
MAX_SEALED_TEXT = 4_096
MAX_CANDIDATES = 4
MAX_BLOCKERS = 16
_SEALED_PREFIX = "sealed:v2:"
_KEEP = object()


class ImageRevisionError(ValueError):
    """A requested transition is invalid or unsafe."""


class ImageRevisionConflict(RuntimeError):
    """Another actor changed the control before this transition."""


@dataclass(frozen=True)
class RevisionView:
    recipe_slug: str
    version: int
    state: str | None
    request: dict[str, Any] | None
    candidates: tuple[dict[str, Any], ...]
    decision: dict[str, Any] | None
    publication: dict[str, Any] | None
    notification: dict[str, Any] | None
    raw: dict[str, Any] | None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: object, *, limit: int = 4_000) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= limit and "\x00" not in value


def _url(value: object) -> bool:
    if not _text(value):
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if parsed.scheme == "https":
        return bool(parsed.hostname) and not parsed.username and not parsed.password
    return parsed.scheme == "" and not parsed.netloc and value.startswith("/") and not value.startswith("//")


def _encryption_keys() -> list[tuple[str, Fernet]]:
    """Return newest-first dedicated keys without coupling data to JWT rotation."""
    configured = [
        value.strip()
        for value in os.environ.get("IMAGE_REVISION_ENCRYPTION_KEYS", "").split(",")
        if value.strip()
    ]
    if not configured:
        from backend.config import config

        if config.is_vercel or not config.is_local_dev:
            raise RuntimeError("IMAGE_REVISION_ENCRYPTION_KEYS is required in production")
        material = hashlib.sha256(b"muffin-image-revision-local-dev-key-v2").digest()
        configured = [base64.urlsafe_b64encode(material).decode("ascii")]
    keys = []
    for encoded in configured:
        try:
            fernet = Fernet(encoded.encode("ascii"))
        except (ValueError, TypeError) as exc:
            raise RuntimeError("IMAGE_REVISION_ENCRYPTION_KEYS contains an invalid key") from exc
        key_id = hashlib.sha256(encoded.encode("ascii")).hexdigest()[:12]
        keys.append((key_id, fernet))
    if len({key_id for key_id, _ in keys}) != len(keys):
        raise RuntimeError("IMAGE_REVISION_ENCRYPTION_KEYS contains duplicate keys")
    return keys


def seal_private_text(value: str) -> str:
    """Encrypt editor text before it enters a publicly fetchable Blob control."""
    if not isinstance(value, str) or len(value) > MAX_COMMENTS or "\x00" in value:
        raise ImageRevisionError(f"comments must be at most {MAX_COMMENTS} characters")
    key_id, fernet = _encryption_keys()[0]
    token = f"{_SEALED_PREFIX}{key_id}:" + fernet.encrypt(value.encode("utf-8")).decode("ascii")
    if len(token) > MAX_SEALED_TEXT:
        raise ImageRevisionError("encrypted comments exceed the control limit")
    return token


def open_private_text(value: object) -> str:
    """Decrypt editor text for authenticated UI and Mini-worker use only."""
    if not isinstance(value, str) or not value.startswith(_SEALED_PREFIX):
        raise ImageRevisionError("encrypted comments are missing or malformed")
    try:
        key_id, token = value.removeprefix(_SEALED_PREFIX).split(":", 1)
        fernet = next((item for item_id, item in _encryption_keys() if item_id == key_id), None)
        if fernet is None:
            raise InvalidToken
        return fernet.decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError) as exc:
        raise ImageRevisionError("encrypted comments could not be opened") from exc


def _sealed_text(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(_SEALED_PREFIX)
        and len(value) <= MAX_SEALED_TEXT
    )


def _request_valid(value: object, slug: str) -> bool:
    return bool(
        isinstance(value, dict)
        and value.get("recipe_slug") == slug
        and _text(value.get("recipe_title"), limit=300)
        and _text(value.get("episode_id"), limit=64)
        and _url(value.get("current_hero_url"))
        and _text(value.get("job_id"), limit=64)
        and _text(value.get("requested_at"), limit=64)
        and _text(value.get("requested_by"), limit=320)
        and _sealed_text(value.get("comments"))
    )


def _candidate_valid(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    blockers = value.get("blockers")
    return bool(
        _text(value.get("candidate_id"), limit=64)
        and _url(value.get("url"))
        and _text(value.get("path"), limit=512)
        and isinstance(value.get("sha256"), str)
        and len(value["sha256"]) == 64
        and all(c in "0123456789abcdef" for c in value["sha256"])
        and isinstance(value.get("width"), int)
        and not isinstance(value.get("width"), bool)
        and value["width"] >= 512
        and isinstance(value.get("height"), int)
        and not isinstance(value.get("height"), bool)
        and value["height"] >= 512
        and isinstance(blockers, list)
        and len(blockers) <= MAX_BLOCKERS
        and all(_text(item, limit=120) for item in blockers)
    )


def _view(slug: str, body: dict[str, Any] | None) -> RevisionView:
    if body is None:
        return RevisionView(slug, 0, None, None, (), None, None, None, None)
    if (
        not isinstance(body, dict)
        or body.get("schema") != SCHEMA
        or body.get("control_id") != slug
        or not isinstance(body.get("version"), int)
        or isinstance(body.get("version"), bool)
        or body["version"] < 1
        or body.get("state") not in STATES
        or not _request_valid(body.get("request"), slug)
    ):
        raise PhotoControlUnavailable(f"image revision control for {slug!r} is malformed")
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or len(candidates) > MAX_CANDIDATES:
        raise PhotoControlUnavailable(f"image revision candidates for {slug!r} are malformed")
    if not all(_candidate_valid(item) for item in candidates):
        raise PhotoControlUnavailable(f"image revision candidate for {slug!r} is malformed")
    ids = [item["candidate_id"] for item in candidates]
    if len(ids) != len(set(ids)):
        raise PhotoControlUnavailable(f"image revision candidates for {slug!r} are duplicated")
    state = body["state"]
    if state in {
        READY, APPROVED, REJECTED, PUBLISHING, PUBLISHED, ROLLING_BACK, ROLLED_BACK,
        FINALIZED,
    } and not candidates:
        raise PhotoControlUnavailable(f"image revision state {state!r} has no candidates")
    decision = body.get("decision")
    if state in {
        APPROVED, REJECTED, PUBLISHING, PUBLISHED, ROLLING_BACK, ROLLED_BACK,
        FINALIZED,
    } and not isinstance(decision, dict):
        raise PhotoControlUnavailable(f"image revision state {state!r} has no decision")
    if isinstance(decision, dict) and not (
        decision.get("action") in {"select", "reject"}
        and _text(decision.get("decided_by"), limit=320)
        and _text(decision.get("decided_at"), limit=64)
        and _sealed_text(decision.get("comments"))
    ):
        raise PhotoControlUnavailable(f"image revision decision for {slug!r} is malformed")
    if isinstance(decision, dict) and decision.get("action") == "select":
        selected = next((item for item in candidates if item["candidate_id"] == decision.get("candidate_id")), None)
        if selected is None or selected["blockers"]:
            raise PhotoControlUnavailable("approved image revision does not select a passing candidate")
    notification = body.get("notification")
    if notification is not None and not (
        isinstance(notification, dict)
        and notification.get("status") in {"pending", "failed", "sent"}
        and isinstance(notification.get("attempts"), int)
        and not isinstance(notification.get("attempts"), bool)
        and notification["attempts"] >= 0
        and (
            notification.get("last_attempt_at") is None
            or _text(notification["last_attempt_at"], limit=64)
        )
    ):
        raise PhotoControlUnavailable(f"image revision notification for {slug!r} is malformed")
    return RevisionView(
        slug,
        body["version"],
        state,
        copy.deepcopy(body["request"]),
        tuple(copy.deepcopy(candidates)),
        copy.deepcopy(decision) if isinstance(decision, dict) else None,
        copy.deepcopy(body.get("publication")) if isinstance(body.get("publication"), dict) else None,
        copy.deepcopy(notification) if isinstance(notification, dict) else None,
        copy.deepcopy(body),
    )


def read_view(store, recipe_slug: str) -> RevisionView:
    return _view(recipe_slug, store.read_image_revision_control(recipe_slug))


def _append(store, view: RevisionView, *, state: str, event: str, request: dict | None = None,
            candidates: list[dict] | tuple[dict, ...] | None = None,
            decision: dict | None = None, publication: dict | None = None,
            notification: dict | None | object = _KEEP) -> RevisionView:
    version = view.version + 1
    if version > PHOTO_CONTROL_MAX_VERSION:
        raise ImageRevisionError("image revision log is full")
    body = {
        "schema": SCHEMA,
        "control_id": view.recipe_slug,
        "version": version,
        "write_id": secrets.token_hex(8),
        "state": state,
        "request": copy.deepcopy(request if request is not None else view.request),
        "candidates": copy.deepcopy(list(candidates if candidates is not None else view.candidates)),
        "decision": copy.deepcopy(decision),
        "publication": copy.deepcopy(publication),
        "notification": copy.deepcopy(
            view.notification if notification is _KEEP else notification
        ),
        "event": event,
        "at": _now(),
    }
    proposed = _view(view.recipe_slug, body)
    try:
        store.create_image_revision_control_version(view.recipe_slug, version, body)
    except PhotoControlConflict as exc:
        raise ImageRevisionConflict("image revision changed; reload and try again") from exc
    except PhotoControlUnavailable:
        latest = store.read_image_revision_control(view.recipe_slug)
        if not (latest and latest.get("version") == version and latest.get("write_id") == body["write_id"]):
            raise
    return proposed


def request_revision(store, *, recipe_slug: str, recipe_title: str, episode_id: str,
                     current_hero_url: str, comments: str, requested_by: str) -> RevisionView:
    view = read_view(store, recipe_slug)
    if view.state in BUSY:
        raise ImageRevisionError(f"image revision is currently {view.state}")
    if view.state == PUBLISHED:
        raise ImageRevisionError(
            "restore the previous hero or explicitly keep the current hero before another reshoot"
        )
    if not isinstance(comments, str) or len(comments) > MAX_COMMENTS:
        raise ImageRevisionError(f"comments must be at most {MAX_COMMENTS} characters")
    request = {
        "recipe_slug": recipe_slug,
        "recipe_title": recipe_title.strip(),
        "episode_id": episode_id.strip(),
        "current_hero_url": current_hero_url.strip(),
        "comments": seal_private_text(comments.strip()),
        "requested_by": requested_by.strip(),
        "requested_at": _now(),
        "job_id": secrets.token_hex(12),
    }
    if not _request_valid(request, recipe_slug):
        raise ImageRevisionError("image revision request is incomplete")
    return _append(store, view, state=REQUESTED, event="revision_requested", request=request,
                   candidates=[], decision=None, publication=None, notification=None)


def claim_generation(store, recipe_slug: str, *, worker_id: str,
                     expected_job_id: str | None = None) -> RevisionView:
    view = read_view(store, recipe_slug)
    if view.state != REQUESTED or not _text(worker_id, limit=120):
        raise ImageRevisionError("image revision is not ready for generation")
    if expected_job_id is not None and view.request["job_id"] != expected_job_id:
        raise ImageRevisionConflict("a newer image revision request replaced this job")
    request = {**view.request, "worker_id": worker_id.strip(), "generation_claimed_at": _now()}
    return _append(store, view, state=GENERATING, event="generation_claimed", request=request,
                   candidates=[], decision=None, publication=None)


def record_candidates(store, recipe_slug: str, candidates: list[dict], *,
                      expected_job_id: str | None = None) -> RevisionView:
    view = read_view(store, recipe_slug)
    if view.state != GENERATING:
        raise ImageRevisionError("image revision is not being generated")
    if expected_job_id is not None and view.request["job_id"] != expected_job_id:
        raise ImageRevisionConflict("a newer image revision request replaced this job")
    if not candidates or len(candidates) > MAX_CANDIDATES or not all(_candidate_valid(c) for c in candidates):
        raise ImageRevisionError("generated candidates are incomplete or invalid")
    return _append(
        store,
        view,
        state=READY,
        event="candidates_ready",
        candidates=candidates,
        decision=None,
        publication=None,
        notification={"status": "pending", "attempts": 0, "last_attempt_at": None},
    )


def record_notification(store, recipe_slug: str, *, delivered: bool,
                        expected_job_id: str) -> RevisionView:
    """Persist review-alert delivery or debt without re-ingesting candidates."""
    view = read_view(store, recipe_slug)
    if view.state != READY or view.request["job_id"] != expected_job_id:
        raise ImageRevisionError("notification does not belong to the current ready job")
    prior = view.notification or {"attempts": 0}
    return _append(
        store,
        view,
        state=READY,
        event="notification_sent" if delivered else "notification_failed",
        candidates=list(view.candidates),
        decision=None,
        publication=None,
        notification={
            "status": "sent" if delivered else "failed",
            "attempts": int(prior.get("attempts", 0)) + 1,
            "last_attempt_at": _now(),
        },
    )


def record_failure(store, recipe_slug: str, *, expected_job_id: str, error_code: str) -> RevisionView:
    """Record a bounded operator-safe generation failure without raw provider output."""
    view = read_view(store, recipe_slug)
    if view.state != GENERATING or view.request["job_id"] != expected_job_id:
        raise ImageRevisionConflict("image revision job is no longer the active generation")
    if not _text(error_code, limit=120):
        raise ImageRevisionError("generation failure needs a bounded error code")
    request = {**view.request, "failure_code": error_code.strip(), "failed_at": _now()}
    return _append(store, view, state=FAILED, event="generation_failed", request=request,
                   candidates=[], decision=None, publication=None)


def decide(store, recipe_slug: str, *, action: str, actor: str,
           candidate_id: str | None = None, comments: str = "") -> RevisionView:
    view = read_view(store, recipe_slug)
    if view.state != READY:
        raise ImageRevisionError("image revision is not ready for review")
    if action not in {"select", "reject"} or not _text(actor, limit=320):
        raise ImageRevisionError("invalid image revision decision")
    if not isinstance(comments, str) or len(comments) > MAX_COMMENTS:
        raise ImageRevisionError(f"comments must be at most {MAX_COMMENTS} characters")
    if action == "select":
        selected = next((item for item in view.candidates if item["candidate_id"] == candidate_id), None)
        if selected is None:
            raise ImageRevisionError("selected candidate is not in the current set")
        if selected["blockers"]:
            raise ImageRevisionError("selected candidate failed correctness checks")
        state = APPROVED
    else:
        candidate_id = None
        state = REJECTED
    decision = {
        "action": action,
        "candidate_id": candidate_id,
        "comments": seal_private_text(comments.strip()),
        "decided_by": actor.strip(),
        "decided_at": _now(),
    }
    return _append(store, view, state=state, event=f"revision_{state}", decision=decision)


def selected_candidate(view: RevisionView) -> dict[str, Any]:
    """Return the approved candidate or fail closed on a malformed decision."""
    candidate_id = (view.decision or {}).get("candidate_id")
    selected = next(
        (candidate for candidate in view.candidates if candidate["candidate_id"] == candidate_id),
        None,
    )
    if selected is None or selected["blockers"]:
        raise ImageRevisionError("image revision has no approved passing candidate")
    return copy.deepcopy(selected)


def begin_publication(
    store,
    recipe_slug: str,
    *,
    actor: str,
    current_hero_url: str,
    target_catalog_url: str,
    previous_episode_hero_url: str | None,
    previous_catalog_entry: dict[str, Any],
) -> RevisionView:
    """Freeze the exact approved write before any mutable recipe source changes.

    The catalog preimage is retained in the append-only control so rollback does
    not depend on a checked-out repository or on reconstructing old dimensions.
    """
    view = read_view(store, recipe_slug)
    if view.state != APPROVED:
        raise ImageRevisionError("image revision is not approved for publication")
    if not _text(actor, limit=320):
        raise ImageRevisionError("publication actor is required")
    if current_hero_url != view.request["current_hero_url"]:
        raise ImageRevisionConflict("the live hero changed after this revision was requested")
    if not _url(target_catalog_url):
        raise ImageRevisionError("target catalog URL is invalid")
    if (
        not isinstance(previous_catalog_entry, dict)
        or previous_catalog_entry.get("slug") != recipe_slug
        or previous_catalog_entry.get("image") != current_hero_url
    ):
        raise ImageRevisionError("publication catalog preimage does not match the request")
    selected = selected_candidate(view)
    publication = {
        "job_id": view.request["job_id"],
        "candidate_id": selected["candidate_id"],
        "previous_hero_url": current_hero_url,
        "previous_episode_hero_url": previous_episode_hero_url,
        "target_hero_url": selected["url"],
        "target_catalog_url": target_catalog_url,
        "previous_catalog_entry": copy.deepcopy(previous_catalog_entry),
        "started_by": actor.strip(),
        "started_at": _now(),
    }
    return _append(
        store,
        view,
        state=PUBLISHING,
        event="publication_checkpointed",
        decision=view.decision,
        publication=publication,
    )


def mark_published(
    store,
    recipe_slug: str,
    *,
    expected_job_id: str,
    proof: dict[str, str],
) -> RevisionView:
    view = read_view(store, recipe_slug)
    if view.state != PUBLISHING or (view.publication or {}).get("job_id") != expected_job_id:
        raise ImageRevisionConflict("image revision publication is no longer current")
    required = {"catalog_sha256", "recipe_page_sha256"}
    if not isinstance(proof, dict) or not required.issubset(proof) or not all(
        _text(proof.get(key), limit=128) for key in required
    ):
        raise ImageRevisionError("publication proof is incomplete")
    publication = {
        **view.publication,
        "proof": copy.deepcopy(proof),
        "published_at": _now(),
    }
    return _append(
        store,
        view,
        state=PUBLISHED,
        event="revision_published",
        decision=view.decision,
        publication=publication,
    )


def begin_rollback(store, recipe_slug: str, *, actor: str, current_hero_url: str) -> RevisionView:
    """Checkpoint an operator-requested rollback of the last publication."""
    view = read_view(store, recipe_slug)
    if view.state != PUBLISHED:
        raise ImageRevisionError("only a published image revision can be rolled back")
    if not _text(actor, limit=320):
        raise ImageRevisionError("rollback actor is required")
    publication = view.publication or {}
    if current_hero_url != publication.get("target_catalog_url"):
        raise ImageRevisionConflict("the live hero changed after this revision was published")
    rollback = {**publication, "rollback_started_by": actor.strip(), "rollback_started_at": _now()}
    return _append(
        store,
        view,
        state=ROLLING_BACK,
        event="rollback_checkpointed",
        decision=view.decision,
        publication=rollback,
    )


def finalize_publication(
    store, recipe_slug: str, *, actor: str, current_hero_url: str,
) -> RevisionView:
    """Explicitly retire the last rollback checkpoint while keeping its hero live."""
    view = read_view(store, recipe_slug)
    if view.state != PUBLISHED:
        raise ImageRevisionError("only a published image revision can be finalized")
    if not _text(actor, limit=320):
        raise ImageRevisionError("finalization actor is required")
    if current_hero_url != (view.publication or {}).get("target_catalog_url"):
        raise ImageRevisionConflict("the live hero changed after this revision was published")
    publication = {
        **(view.publication or {}),
        "finalized_by": actor.strip(),
        "finalized_at": _now(),
    }
    return _append(
        store,
        view,
        state=FINALIZED,
        event="publication_finalized",
        decision=view.decision,
        publication=publication,
    )


def mark_rolled_back(
    store,
    recipe_slug: str,
    *,
    expected_job_id: str,
    proof: dict[str, str],
) -> RevisionView:
    view = read_view(store, recipe_slug)
    if view.state != ROLLING_BACK or (view.publication or {}).get("job_id") != expected_job_id:
        raise ImageRevisionConflict("image revision rollback is no longer current")
    required = {"catalog_sha256", "recipe_page_sha256"}
    if not isinstance(proof, dict) or not required.issubset(proof):
        raise ImageRevisionError("rollback proof is incomplete")
    publication = {
        **view.publication,
        "rollback_proof": copy.deepcopy(proof),
        "rolled_back_at": _now(),
    }
    return _append(
        store,
        view,
        state=ROLLED_BACK,
        event="revision_rolled_back",
        decision=view.decision,
        publication=publication,
    )


def candidate_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()
