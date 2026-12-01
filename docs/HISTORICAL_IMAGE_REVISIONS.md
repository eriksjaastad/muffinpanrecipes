# Historical recipe image revisions

The authenticated production admin at `/admin/recipes` is the control surface.
The Mac Mini is the OAuth image worker. A raw Mini port is deliberately not
exposed to the MacBook or Internet.

## State and authority

1. Erik opens a published recipe and records free-text reshoot direction.
   The admin encrypts that direction before it enters the publicly fetchable
   immutable control log; only the authenticated admin and configured Mini
   worker decrypt it.
2. The Mini claims the exact job ID and generates candidates through OpenClaw's
   configured Codex OAuth image tool.
3. Each candidate is ingested under an immutable, job-scoped Blob path. Visual
   blockers such as `implausible_air_cavity` or `food_not_seated_in_well` make
   it ineligible for approval.
4. Erik approves one passing candidate or rejects the set in the admin.
5. Only an approved control is eligible for the publication worker. Approval
   itself never changes a live recipe.
6. Publication checkpoints the catalog preimage before changing episode JSON,
   the catalog, recipe page, homepage, or library page. Interrupted publication
   remains resumable in `publishing` state.
7. A published revision exposes a rollback action. Rollback restores the exact
   prior catalog row and episode hero from the immutable checkpoint.
8. Another shoot cannot replace a published revision's rollback checkpoint.
   Erik must explicitly restore the prior hero or keep the current hero and
   close that rollback before queuing the next shoot.

Editorial comments use the dedicated, versioned
`IMAGE_REVISION_ENCRYPTION_KEYS` keyring rather than the admin JWT secret. Put
the newest Fernet key first and retain older keys for decryption during key
rotation; rotating `JWT_SECRET` never affects stored comments.

## Mini worker commands

Run with the `muffinpanrecipes` Doppler project and explicit `prd` config. Do
not print secret values.

```bash
# Generation queue
uv run python scripts/image_revision_queue.py next
uv run python scripts/image_revision_queue.py prompt --slug SLUG --job-id JOB_ID
uv run python scripts/image_revision_queue.py claim --slug SLUG --job-id JOB_ID
uv run python scripts/image_revision_queue.py ingest --slug SLUG --job-id JOB_ID --manifest MANIFEST.json
uv run python scripts/image_revision_queue.py notify --slug SLUG --job-id JOB_ID
uv run python scripts/image_revision_queue.py fail --slug SLUG --job-id JOB_ID --error-code provider_timeout

# Approved publication / requested rollback queue
uv run python scripts/publish_image_revision.py next
uv run python scripts/publish_image_revision.py run-next

# Recovery only: after investigating an abandoned claim for at least one hour,
# name the exact operation shown in the catalog publication control log.
uv run python scripts/publish_image_revision.py release-stale-claim \
  --operation-id 'historical:JOB_ID:publish' --actor saga-mini
```

The OpenClaw automation owns provider invocation and visual inspection. The
repository scripts own durable queue transitions, uploads, publication, and
rollback. A manifest contains local candidate file paths plus a bounded list
of blocker codes; it never contains provider credentials or raw provider logs.

## Batch, cost, and production verification

- **Batch size:** one recipe job at a time. The publication command takes a
  non-blocking Mini-wide file lock and an append-only cross-runtime catalog
  claim shared with Sunday publication. A concurrent Mini worker fails before
  any write, while a Sunday/historical collision leaves the losing operation
  visibly pending for deterministic retry. `next` returns one job and the
  publication worker completes or visibly blocks it before taking another.
  One job may contain at most four candidates. There is no bulk/backfill mode.
- **Cost ceiling:** the default worker uses the configured Codex OAuth image
  route and has a paid-API ceiling of **$0**. A paid provider, credit purchase,
  or per-run spend requires a separately recorded Erik approval before the
  call. The previous $2 benchmark authorization does not carry forward.
- **Production proof:** after `published`, fetch the cache-busted public recipe
  page, `/recipes.json`, homepage, and library. Require HTTP 200 and require all
  four to reference the selected candidate identity. For an episode recipe,
  also reload the authoritative episode and require its pinned hero to match.
  Record the job ID, control version, public URLs, hashes/statuses, and time on
  the card.
- **Failure response:** any missing/mismatched public surface is an incident.
  Stop the queue, leave the checkpoint visible, retry only the same idempotent
  job once propagation is understood, or use the admin rollback to restore the
  frozen preimage. Do not start another recipe while verification is owed.

## Fail-closed rules

- A request is bound to the hero that was live when Erik asked for the reshoot.
- A worker completion is bound to the exact current job ID.
- The complete candidate manifest and active job are validated before the first
  image upload; a malformed or stale ingest creates no orphan candidate.
- A failed ready notification is recorded as alert debt and retried with the
  `notify` command without uploading the candidates again.
- A blocked candidate cannot be approved.
- Catalog or episode hero drift aborts publication and rollback.
- A drift/error can leave the shared catalog claim held for same-operation
  resume. The operator recovery command releases only the exact named claim,
  only after one hour, and never releases an un-timestamped legacy claim.
- A partial publication is never guessed successful; its checkpoint stays
  visible and the same deterministic write is retried.
- No candidate is published without Erik's explicit selection.
- Existing weekly photo controls remain untouched; historical revisions use a
  separate append-only log.
