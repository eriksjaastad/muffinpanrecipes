# Deployment Guide — Muffin Pan Recipes

## Architecture

| Layer | Local Dev | Vercel Production |
|-------|-----------|-------------------|
| Pipeline trigger | `crontab` → `run_compressed_week.py` | Vercel Cron → `/api/cron/{stage}` |
| Secrets | `doppler run --` | Vercel Env Vars (auto-synced from Doppler) |
| Storage | Local filesystem (`data/`) | Vercel Blob (`BLOB_READ_WRITE_TOKEN`) |
| Dialogue model | `DIALOGUE_MODEL` (required; raises if unset) | same, from Doppler `prd` |
| Judge model | `JUDGE_MODEL` (defaults to `anthropic/claude-sonnet-4-6`) | same, from Doppler `prd` |
| Auth bypass | `LOCAL_DEV=true` | Never (always OAuth) |

---

## Blob-First Reader Routing

The Blob catalog and pages are authoritative for what readers see, so a hero
published to Blob (weekly cron or `scripts/publish_image_revision.py`) is live
without a source commit. Committed files under `src/` are only the fallback:

| Route | Served by | Fallback |
|-------|-----------|----------|
| `/` | `backend/admin/app.py`, rendered from `pages/recipes.json` (hero and grid baked in, so no JS is needed) | committed `src/index.html` when the catalog has no usable recipe |
| `/recipes/<slug>` | `backend/admin/app.py`, Blob `pages/recipes/<slug>/index.html` | committed `src/recipes/<slug>/index.html`, then the seed renderer, then 404 |
| `/this-week`, `/recipes`, `/recipes.json`, `/sitemap.xml` | `backend/admin/app.py` | — |
| `/about`, `/muffin-converter` | `src/*.html` (static, no dynamic equivalent) | — |

These routes are listed **before** `{"handle": "filesystem"}` in `vercel.json`
so a committed copy can never shadow Blob (`tests/test_vercel_routing.py`). The
earlier static-first `check: true` pair for `/recipes/<slug>` let a published
reshoot be recorded in Blob while readers kept the committed hero.

`vercel.json` still has a top-level `builds` array, so `buildCommand` is
ignored; routing lives entirely in `routes`. A hard `dest` that names an
artifact nothing builds returns Vercel's raw `NOT_FOUND`
(`test_every_static_dest_points_at_a_file_that_exists` guards this).

**Image publication order:** deploy this routing first. `publish_image_revision.py`
fetches the live `/` and `/recipes/<slug>` after writing Blob and refuses to mark
the revision PUBLISHED/ROLLED_BACK until both serve the intended hero; against an
older deployment it stays PUBLISHING/ROLLING_BACK and is resumable by re-running.

**CSP note:** `style-src`/`font-src` allow only `'self'` (plus
`'unsafe-inline'` for styles). Every font is self-hosted under
`/assets/fonts/` — the public site through `site.css` (#6433), the admin
templates through `/admin/static/admin-fonts.css` (#6892) — so the Google
Fonts hosts were dropped from `vercel.json`, the app's local CSP and
`health_check.py`'s expected policy together. If a new template ever loads
a third-party font, all three must change again in the same PR.

---

## Weekly Build & Deploy Ritual (#6684, #6687, #6688)

Building published pages as committed static files means a deploy step is now
required before a week's static page exists — the Lambda fallback covers the
gap until then, but it is a fallback, not the steady state.

```bash
# 1. Incremental build — adds new pages and refreshes the catalog listings and
#    related links; fails before writing if any other part of an existing
#    page would change. This is the routine weekly step.
uv run python -m scripts.build_site

# 2. Commit the changed src/** artifacts (new recipes/<slug>/index.html pages,
#    related-link updates, index.html, recipes/index.html, recipes.json,
#    sitemap.xml) on a feature branch and merge the reviewed change to main.

# 3. Run the supported deployment entry point after the reviewed merge.
doppler run -- uv run python scripts/deploy_main.py

# 4. Run the read-only production drift check when needed.
doppler run -- uv run python scripts/deploy_main.py --check
```

`deploy_main.py` is the only supported production deployment entry point. It
binds deployment to reviewed `origin/main`, creates one unaliased production
build, verifies it, and promotes that exact deployment without a second build.
It then requires live production health plus provenance. Its staged and live
health gates use `--no-alert`, so deploys cannot
overwrite the dedicated monitor's recovery state or depend on production
alert-transport credentials.
See `uv run python scripts/deploy_main.py --help` and its module docstring for
the operator commands and gates.

### Deployment contract

Do not deploy from a dirty or unreviewed checkout or use direct Vercel commands.
Remote branch previews are prohibited: use local previews during development,
then let the wrapper build only the final reviewed `origin/main` commit. A
deployment is complete only after staged-production and live-production
verification pass.

Full rebuild (`uv run python -m scripts.build_site --full-rebuild`) is an
explicit, separate operator action — it is the only supported way to roll out
a renderer/design change across every existing page, and it may replace
existing committed output. Never run it as part of the routine weekly step.

**Blob-shared hazard (RUNBOOK Incident 1):** preview and prod share the same
Vercel Blob store. The static builder **never writes to Blob** — its output
is an ordinary directory (`src/`), which is what makes preview builds safe by
construction: a preview build cannot overwrite production reader pages the
way a preview cron run against prod Blob can (`storage.prefix_scope()` is the
guard for that separate hazard — see RUNBOOK.md Incident 1). A preview
*build* is still reading from whichever storage prefix is configured, so use
`--storage-prefix test/` (or `--preview`, which writes to
`.scratch/site-preview` instead of `src/`) when testing against isolated
data rather than the live catalog.

---

## Required Secrets

All secrets live in **Doppler** (`project: muffinpanrecipes`). They auto-sync to
Vercel via the Doppler → Vercel integration (set up once).

| Secret | Purpose | Doppler config |
|--------|---------|----------------|
| `OPENROUTER_API_KEY` | Every model and image call (`backend/utils/model_router.py`, `backend/utils/image_generation.py`), #8343 | `prd`, `stg` |
| `GOOGLE_CLIENT_ID` | OAuth login | `prd`, `stg` |
| `GOOGLE_CLIENT_SECRET` | OAuth login | `prd`, `stg` |
| `GOOGLE_AUTHORIZED_EMAILS` | Admin allow-list (comma-sep) | `prd`, `stg` |
| `MUFFINPAN_DISCORD_WEBHOOK` | Pipeline Discord notifications | `prd`, `stg` |
| `CRON_SECRET` | Vercel cron auth token | `prd`, `stg` |

To add a new secret:
```bash
doppler secrets set MY_SECRET  # adds to current config (prd by default)
# Doppler → Vercel integration syncs it within seconds
```

---

## Setup: New Developer

### 1. Install tools
```bash
brew install doppler
npm install -g vercel
```

### 2. Authenticate
```bash
doppler login
doppler setup   # in repo root — selects muffinpanrecipes project
vercel link     # link to Vercel project
```

### 3. Run locally
```bash
LOCAL_DEV=true PYTHONPATH=. doppler run -- uv run uvicorn \
  backend.admin.app:create_admin_app --factory --reload --port 8000
```

---

## Vercel Cron Schedule

Defined in `vercel.json` at repo root. All times UTC.

| Stage | Route | Schedule (UTC) | Local time (PT) |
|-------|-------|----------------|-----------------|
| Monday — Brainstorm | `/api/cron/monday` | `30 14 * * 1` | 7:30 AM Mon |
| Tuesday — Recipe Dev | `/api/cron/tuesday` | `30 14 * * 2` | 7:30 AM Tue |
| Wednesday — Photography | `/api/cron/wednesday` | `30 14 * * 3` | 7:30 AM Wed |
| Thursday — Copywriting | `/api/cron/thursday` | `30 14 * * 4` | 7:30 AM Thu |
| Friday — Final Review | `/api/cron/friday` | `30 14 * * 5` | 7:30 AM Fri |
| Saturday — Deployment | `/api/cron/saturday` | `30 14 * * 6` | 7:30 AM Sat |
| Sunday — Publish | `/api/cron/sunday` | `0 0 * * 0` | 5:00 PM Sun |

### Manual trigger (dev)
```bash
# Trigger a stage manually (local dev — no CRON_SECRET needed)
curl -X POST http://localhost:8000/api/cron/monday \
  -H "Content-Type: application/json" \
  -d '{"episode_id": "2026-W09", "concept": "Mini Tiramisu Cups"}'

# Trigger on production (requires CRON_SECRET)
curl -X POST https://muffinpanrecipes.com/api/cron/monday \
  -H "Authorization: Bearer $CRON_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"episode_id": "2026-W09", "concept": "Mini Tiramisu Cups"}'
```

---

## Local Dev Cron (Mac Mini)

For testing the full pipeline locally with compressed timing:

```bash
# Install test cron (all 7 stages, 8 min apart, every day at noon)
bash scripts/cron_stage_schedules.sh install-test

# Check status
bash scripts/cron_stage_schedules.sh status

# View live log
tail -f logs/cron_compressed.log

# Remove cron
bash scripts/cron_stage_schedules.sh remove
```

---

## Doppler → Vercel Sync

Doppler is the single source of truth. The integration syncs automatically.

- Dashboard: [dashboard.doppler.com](https://dashboard.doppler.com)
- Project: `muffinpanrecipes`
- Configs: `prd` → Vercel Production, `stg` → Vercel Preview
- Integration: Settings → Integrations → Vercel

> **Never set Vercel env vars manually** — they'll be overwritten by Doppler sync.

---

## Environment Detection (`backend/config.py`)

```python
from backend.config import config

config.is_local_dev     # True if LOCAL_DEV=true
config.is_vercel        # True if VERCEL_ENV is set
config.environment      # "local" | "development" | "preview" | "production"
config.storage_backend  # "filesystem" | "cloud"
config.dialogue_model   # DIALOGUE_MODEL; raises if unset (no default)
config.auth_bypass      # True in local dev — skips OAuth
```

---

## Storage (`backend/storage.py`)

```python
from backend.storage import storage

storage.load_episode("2026-W09")
storage.save_episode("2026-W09", data)
storage.list_episodes()
storage.save_image("data/images/abc/shot.png", bytes)
storage.get_image_url("data/images/abc/shot.png")
```

In `LOCAL_DEV`, data writes to `data/episodes/`, `data/images/` etc.
On Vercel, everything lives in Vercel Blob (`BLOB_READ_WRITE_TOKEN`). The cron
stages read episodes with `load_episode_strict`, so a failed read stops the
stage instead of looking like a missing episode (#8145).
