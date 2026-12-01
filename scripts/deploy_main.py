#!/usr/bin/env python3
"""Stage and promote the fetched ``origin/main`` commit to production.

The command never deploys the caller's checkout. It fetches ``origin/main``,
creates a clean detached worktree at that commit, copies the validated source
project link into the ignored worktree, builds one unaliased production
deployment through the workspace Vercel-safe wrapper with ``gitSha`` and a
unique per-release marker,
runs the staged-deployment health check, promotes that exact deployment, runs
the production health check, and proves the production alias resolves to the
fetched SHA. Deployment
health gates are read-only: they pass ``--no-alert`` so an operator invocation
cannot overwrite the shared monitor state or require alert-transport secrets.

The build mutation uses ``~/.openclaw/workspace/ops/vercel-safe-command.sh`` so
raw CLI output cannot expose an operations token. Promotion uses Vercel's
no-rebuild REST endpoint, and deployment discovery/provenance uses allowlisted
REST fields; no REST response body is printed.
Staged and production metadata each get at most three retries with 10, 20,
and 40 second backoff (a bounded ~70 second observation window). After the
promotion,
the exact deployment ID and SHA are observed together before the production
health check and verified once more afterwards. The sole remote build uses the
protected forced-build ``vercel deploy --prod --skip-domain --yes --force`` path against fetched
``origin/main``; its health check always precedes Vercel's documented
no-rebuild Production promotion REST request. Branch
and work-in-progress commits must use local previews rather than remote Vercel
deployments.

Commands (run with Vercel/Doppler credentials already injected)::

    doppler run -- uv run python scripts/deploy_main.py
    doppler run -- uv run python scripts/deploy_main.py --check

``--check`` only compares production's Vercel ``gitSha`` metadata with the
freshly fetched ``origin/main`` SHA. It exits non-zero when metadata is absent
or different. The source checkout may be dirty; only the temporary detached
worktree is eligible for deployment.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_URL = "https://muffinpanrecipes.com"
GIT_SHA_META_KEY = "gitSha"
RELEASE_META_KEY = "sagaRelease"
VERCEL_API_BASE = "https://api.vercel.com"
VERCEL_SAFE_COMMAND = Path.home() / ".openclaw/workspace/ops/vercel-safe-command.sh"
PROVIDER_RETRY_DELAYS_SECONDS = (10, 20, 40)
MAX_PROVIDER_RETRIES = len(PROVIDER_RETRY_DELAYS_SECONDS)
GIT_TIMEOUT_SECONDS = 60
VERCEL_TIMEOUT_SECONDS = 300
HEALTH_TIMEOUT_SECONDS = 300
CLEANUP_TIMEOUT_SECONDS = 30
EXPECTED_PROJECT_LINK = {
    "projectId": "prj_zQgUD5QXAc1OHpgyzyTlbqxvN1Ww",
    "orgId": "team_PJUqNMkyhhctGVPOgpjU8F3L",
    "projectName": "muffinpanrecipes",
}


class DeployError(RuntimeError):
    """A deploy prerequisite or command failed."""


def _run(
    command: list[str], *, cwd: Path, timeout: int = GIT_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """Run one command and raise with its captured, non-secret output."""
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise DeployError(f"{' '.join(command)} timed out after {timeout}s") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout or "command failed").strip()
        raise DeployError(f"{' '.join(command)}: {detail}")
    return result


def _git(command: list[str], *, cwd: Path = ROOT) -> str:
    return _run(["git", *command], cwd=cwd, timeout=GIT_TIMEOUT_SECONDS).stdout.strip()


def _validate_environment_binding() -> None:
    """Reject partial or conflicting project-binding environment overrides."""
    project_id = os.environ.get("VERCEL_PROJECT_ID")
    org_id = os.environ.get("VERCEL_ORG_ID")
    if (project_id is None) != (org_id is None):
        raise DeployError("VERCEL_PROJECT_ID and VERCEL_ORG_ID must be provided together")
    if project_id is not None and (
        project_id != EXPECTED_PROJECT_LINK["projectId"]
        or org_id != EXPECTED_PROJECT_LINK["orgId"]
    ):
        raise DeployError("Vercel project-binding environment conflicts with muffinpanrecipes")


def _vercel(command: list[str], *, cwd: Path) -> None:
    """Run a Vercel mutation through the credential-safe workspace wrapper."""
    _validate_environment_binding()
    if not VERCEL_SAFE_COMMAND.is_file():
        raise DeployError(f"Vercel safe command wrapper is missing: {VERCEL_SAFE_COMMAND}")
    _run(
        [str(VERCEL_SAFE_COMMAND), *command],
        cwd=cwd,
        timeout=VERCEL_TIMEOUT_SECONDS,
    )


def _vercel_api_json(path: str, params: dict[str, str]) -> dict[str, Any]:
    """Read a Vercel REST response without exposing its credential or payload."""
    _validate_environment_binding()
    token = os.environ.get("VERCEL_API_TOKEN")
    if not token:
        raise DeployError("VERCEL_API_TOKEN is required for Vercel REST verification")
    url = f"{VERCEL_API_BASE}{path}?{urlencode(params)}"
    request = Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.load(response)
    except HTTPError as exc:
        raise DeployError(f"Vercel REST request failed with HTTP {exc.code}") from exc
    except (OSError, ValueError, TypeError) as exc:
        raise DeployError(f"Vercel REST request failed: {type(exc).__name__}") from exc
    if not isinstance(payload, dict):
        raise DeployError("Vercel REST response was not an object")
    return payload


def _vercel_api_post(path: str, params: dict[str, str]) -> None:
    """Run one credential-safe Vercel REST mutation without printing its body."""
    _validate_environment_binding()
    token = os.environ.get("VERCEL_API_TOKEN")
    if not token:
        raise DeployError("VERCEL_API_TOKEN is required for Vercel REST promotion")
    url = f"{VERCEL_API_BASE}{path}?{urlencode(params)}"
    request = Request(
        url,
        data=b"",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=20) as response:
            if response.status not in {201, 202}:
                raise DeployError(
                    f"Vercel REST promotion returned HTTP {response.status}"
                )
    except HTTPError as exc:
        raise DeployError(
            f"Vercel REST promotion failed with HTTP {exc.code}"
        ) from exc
    except OSError as exc:
        raise DeployError(
            f"Vercel REST promotion failed: {type(exc).__name__}"
        ) from exc


def _read_project_link(root: Path = ROOT) -> dict[str, str]:
    """Return the exact, expected Vercel project binding from ``root``."""
    project_path = root / ".vercel" / "project.json"
    if project_path.is_symlink() or not project_path.is_file():
        raise DeployError(f"validated Vercel project link is missing: {project_path}")
    try:
        payload = json.loads(project_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DeployError(f"Vercel project link is malformed: {project_path}") from exc
    if not isinstance(payload, dict) or any(
        payload.get(key) != value for key, value in EXPECTED_PROJECT_LINK.items()
    ):
        raise DeployError("Vercel project link does not match muffinpanrecipes")
    return EXPECTED_PROJECT_LINK.copy()


def _copy_project_link(
    worktree: Path, link: dict[str, str]
) -> None:
    """Write only the validated ignored project link into a fresh worktree."""
    if link != EXPECTED_PROJECT_LINK:
        raise DeployError("refusing to copy an unvalidated Vercel project link")
    target_dir = worktree / ".vercel"
    if target_dir.exists() or target_dir.is_symlink():
        raise DeployError("deploy worktree already contains a Vercel project link")
    target_dir.mkdir(mode=0o700)
    (target_dir / "project.json").write_text(
        json.dumps(link, sort_keys=True) + "\n", encoding="utf-8"
    )


def _fetch_origin_main() -> str:
    _git(["fetch", "origin", "main"])
    sha = _git(["rev-parse", "origin/main"])
    if not sha:
        raise DeployError("origin/main resolved to an empty SHA")
    return sha


def _assert_clean_detached(worktree: Path, expected_sha: str) -> None:
    actual_sha = _git(["rev-parse", "HEAD"], cwd=worktree)
    if actual_sha != expected_sha:
        raise DeployError(f"detached worktree is at {actual_sha}, expected {expected_sha}")
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=worktree)
    if branch != "HEAD":
        raise DeployError(f"deploy worktree is not detached (branch: {branch})")
    if _git(["status", "--porcelain"], cwd=worktree):
        raise DeployError("deploy worktree is not clean")


@contextmanager
def _detached_origin_main(sha: str) -> Iterator[Path]:
    """Yield a clean temporary worktree at ``sha`` and always unregister it."""
    project_link = _read_project_link()
    parent = Path(tempfile.mkdtemp(prefix="muffinpan-deploy-"))
    worktree = parent / "source"
    try:
        _git(["worktree", "add", "--detach", str(worktree), sha])
        _assert_clean_detached(worktree, sha)
        _copy_project_link(worktree, project_link)
        yield worktree
    finally:
        _cleanup_temp_worktree(worktree, parent)


def _cleanup_temp_worktree(worktree: Path, parent: Path) -> None:
    """Recoverably trash the temp tree, then prune its Git registration."""
    if parent.exists():
        try:
            result = subprocess.run(
                ["trash", str(parent)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
                timeout=CLEANUP_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired):
            print("WARNING: could not trash temporary deploy directory", file=sys.stderr)
        else:
            if result.returncode:
                print("WARNING: could not trash temporary deploy directory", file=sys.stderr)
    try:
        result = subprocess.run(
            ["git", "worktree", "prune"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=CLEANUP_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("WARNING: could not prune temporary deploy worktree registration", file=sys.stderr)
    else:
        if result.returncode:
            print("WARNING: could not prune temporary deploy worktree registration", file=sys.stderr)


def _absolute_url(value: str) -> str:
    value = value.strip()
    return value if value.startswith(("http://", "https://")) else f"https://{value}"


def _deployment_projection(value: Any) -> dict[str, Any] | None:
    """Keep only deployment identity, readiness, routing, and gitSha fields."""
    if not isinstance(value, dict):
        return None
    metadata = value.get("meta")
    git_sha = metadata.get(GIT_SHA_META_KEY) if isinstance(metadata, dict) else None
    release_id = metadata.get(RELEASE_META_KEY) if isinstance(metadata, dict) else None
    aliases = value.get("alias")
    if isinstance(aliases, str):
        aliases = [aliases]
    if not isinstance(aliases, list):
        aliases = []
    return {
        "uid": value.get("uid") if isinstance(value.get("uid"), str) else None,
        "url": value.get("url") if isinstance(value.get("url"), str) else None,
        "aliases": tuple(item for item in aliases if isinstance(item, str)),
        "target": value.get("target") if isinstance(value.get("target"), str) else None,
        "state": value.get("state") if isinstance(value.get("state"), str) else None,
        "gitSha": git_sha if isinstance(git_sha, str) else None,
        "releaseId": release_id if isinstance(release_id, str) else None,
    }


def _deployment_list(project_id: str) -> list[dict[str, Any]]:
    payload = _vercel_api_json(
        "/v6/deployments",
        {
            "projectId": project_id,
            "teamId": EXPECTED_PROJECT_LINK["orgId"],
            "limit": "100",
        },
    )
    deployments = payload.get("deployments")
    if not isinstance(deployments, list):
        raise DeployError("Vercel deployment list was malformed")
    return [projection for item in deployments if (projection := _deployment_projection(item))]


def _staged_production_deployment(
    project_id: str, sha: str, release_id: str, before_ids: set[str]
) -> dict[str, Any]:
    """Wait for this release's new READY production build."""
    last_state = "not visible"
    for attempt in range(MAX_PROVIDER_RETRIES + 1):
        if attempt:
            time.sleep(PROVIDER_RETRY_DELAYS_SECONDS[attempt - 1])
        for deployment in _deployment_list(project_id):
            deployment_id = deployment["uid"]
            if (
                deployment_id
                and deployment_id not in before_ids
                and deployment["gitSha"] == sha
                and deployment["releaseId"] == release_id
                and deployment["target"] == "production"
            ):
                last_state = deployment["state"] or "unknown"
                if deployment["state"] == "READY" and deployment["url"]:
                    return {**deployment, "url": _absolute_url(deployment["url"])}
    raise DeployError(
        "new staged Vercel production deployment for gitSha was not READY after "
        f"{MAX_PROVIDER_RETRIES} retries "
        f"(last state: {last_state})"
    )


def _stage_production(worktree: Path, sha: str) -> dict[str, Any]:
    """Build fetched ``origin/main`` once without assigning production domains."""
    release_id = uuid.uuid4().hex
    before_ids = {
        deployment["uid"]
        for deployment in _deployment_list(EXPECTED_PROJECT_LINK["projectId"])
        if deployment["uid"]
    }
    _vercel(
        [
            "deploy",
            str(worktree),
            "--prod",
            "--skip-domain",
            "--yes",
            "--force",
            "--meta",
            f"{GIT_SHA_META_KEY}={sha}",
            "--meta",
            f"{RELEASE_META_KEY}={release_id}",
        ],
        cwd=worktree,
    )
    return _staged_production_deployment(
        EXPECTED_PROJECT_LINK["projectId"], sha, release_id, before_ids
    )


def _health_check(worktree: Path, *, base_url: str | None = None) -> None:
    # Deployments use the repository's dev Doppler environment for provider
    # credentials, while production alert transport lives in the prd config.
    # A deploy gate must validate the site without impersonating the dedicated
    # monitor or mutating its persisted recovery state.
    command = [sys.executable, "scripts/health_check.py", "--no-alert"]
    if base_url:
        command.extend(["--base-url", base_url])
    _run(command, cwd=worktree, timeout=HEALTH_TIMEOUT_SECONDS)


def _promote_staged_production(deployment_id: str) -> None:
    """Assign production domains through Vercel's no-rebuild REST endpoint."""
    _vercel_api_post(
        f"/v10/projects/{EXPECTED_PROJECT_LINK['projectId']}/promote/{deployment_id}",
        {"teamId": EXPECTED_PROJECT_LINK["orgId"]},
    )


def _host(value: str) -> str | None:
    parsed = urlparse(_absolute_url(value))
    return parsed.hostname


def _production_alias_deployment_id(
    production_host: str, project_link: dict[str, str]
) -> str:
    """Resolve a production hostname to its deployment ID without broad output."""
    payload = _vercel_api_json(
        f"/v4/aliases/{production_host}",
        {"teamId": project_link["orgId"]},
    )
    if payload.get("projectId") != project_link["projectId"]:
        raise DeployError("Vercel production alias project does not match muffinpanrecipes")
    deployment_id = payload.get("deploymentId")
    if not isinstance(deployment_id, str):
        deployment = payload.get("deployment")
        deployment_id = deployment.get("id") if isinstance(deployment, dict) else None
    if not isinstance(deployment_id, str) or not deployment_id:
        raise DeployError("Vercel production alias response was malformed")
    return deployment_id


def _production_git_sha(production_url: str) -> str | None:
    project_link = _read_project_link()
    production_host = _host(production_url)
    if not production_host:
        raise DeployError("production URL has no hostname")
    deployment_id = _production_alias_deployment_id(production_host, project_link)
    payload = _vercel_api_json(
        "/v6/deployments",
        {
            "projectId": project_link["projectId"],
            "teamId": project_link["orgId"],
            "target": "production",
            "limit": "100",
        },
    )
    deployments = payload.get("deployments")
    if not isinstance(deployments, list):
        raise DeployError("Vercel deployment list was malformed")
    for item in deployments:
        projection = _deployment_projection(item)
        if not projection or projection["uid"] != deployment_id:
            continue
        return projection["gitSha"]
    return None


def _wait_for_production_sha(production_url: str, expected_sha: str) -> None:
    """Wait for production's alias to resolve to the fetched SHA."""
    observed = None
    for attempt in range(MAX_PROVIDER_RETRIES + 1):
        if attempt:
            time.sleep(PROVIDER_RETRY_DELAYS_SECONDS[attempt - 1])
        observed = _production_git_sha(production_url)
        if observed == expected_sha:
            return
    raise DeployError(
        f"production did not converge to gitSha {expected_sha} after "
        f"{MAX_PROVIDER_RETRIES} retries (found {observed or 'missing'})"
    )


def _wait_for_production_deployment(
    production_url: str, expected_deployment_id: str
) -> None:
    """Wait until the production hostname points to the exact promoted build."""
    production_host = _host(production_url)
    if not production_host:
        raise DeployError("production URL has no hostname")
    project_link = _read_project_link()
    observed = None
    for attempt in range(MAX_PROVIDER_RETRIES + 1):
        if attempt:
            time.sleep(PROVIDER_RETRY_DELAYS_SECONDS[attempt - 1])
        observed = _production_alias_deployment_id(production_host, project_link)
        if observed == expected_deployment_id:
            return
    raise DeployError(
        f"production did not point to promoted deployment {expected_deployment_id} after "
        f"{MAX_PROVIDER_RETRIES} retries (found {observed or 'missing'})"
    )


def _wait_for_production_identity(
    production_url: str, expected_deployment_id: str, expected_sha: str
) -> None:
    """Prove the alias and exact deployment metadata agree in one observation."""
    production_host = _host(production_url)
    if not production_host:
        raise DeployError("production URL has no hostname")
    project_link = _read_project_link()
    observed_id = None
    observed_sha = None
    for attempt in range(MAX_PROVIDER_RETRIES + 1):
        if attempt:
            time.sleep(PROVIDER_RETRY_DELAYS_SECONDS[attempt - 1])
        observed_id = _production_alias_deployment_id(production_host, project_link)
        observed_sha = None
        if observed_id == expected_deployment_id:
            for deployment in _deployment_list(project_link["projectId"]):
                if deployment["uid"] == expected_deployment_id:
                    observed_sha = deployment["gitSha"]
                    break
            if (
                observed_sha == expected_sha
                and _production_alias_deployment_id(production_host, project_link)
                == expected_deployment_id
            ):
                return
    raise DeployError(
        "production identity did not converge to deployment "
        f"{expected_deployment_id} at gitSha {expected_sha} after "
        f"{MAX_PROVIDER_RETRIES} retries "
        f"(found deployment {observed_id or 'missing'}, gitSha {observed_sha or 'missing'})"
    )


def _check(production_url: str) -> int:
    _validate_environment_binding()
    expected = _fetch_origin_main()
    observed = _production_git_sha(production_url)
    if observed != expected:
        shown = observed or "missing"
        print(f"Production gitSha mismatch: expected {expected}, found {shown}", file=sys.stderr)
        return 1
    print(f"Production matches origin/main at gitSha {expected}")
    return 0


def _deploy() -> int:
    _validate_environment_binding()
    sha = _fetch_origin_main()
    with _detached_origin_main(sha) as worktree:
        project_link = _read_project_link()
        production_host = _host(PRODUCTION_URL)
        if not production_host:
            raise DeployError("production URL has no hostname")
        prior_deployment_id = _production_alias_deployment_id(
            production_host, project_link
        )
        staged = _stage_production(worktree, sha)
        staged_url = staged["url"]
        staged_deployment_id = staged["uid"]
        if not isinstance(staged_url, str) or not isinstance(staged_deployment_id, str):
            raise DeployError("staged deployment identity was incomplete")
        if (
            _production_alias_deployment_id(production_host, project_link)
            != prior_deployment_id
        ):
            raise DeployError("staged build changed production before verification")
        print(f"Production build staged from origin/main {sha}: {staged_url}")
        _health_check(worktree, base_url=staged_url)
        print("Staged production health check passed")
        _promote_staged_production(staged_deployment_id)
        print("Verified staged deployment promoted")
        _wait_for_production_identity(PRODUCTION_URL, staged_deployment_id, sha)
        _health_check(worktree)
        print("Production health check passed")
        _wait_for_production_identity(PRODUCTION_URL, staged_deployment_id, sha)
        print(f"production is main: gitSha {sha}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Compare production gitSha metadata with freshly fetched origin/main; do not deploy.",
    )
    parser.add_argument(
        "--production-url",
        default=PRODUCTION_URL,
        help=f"Production deployment URL to inspect (default: {PRODUCTION_URL}).",
    )
    args = parser.parse_args(argv)
    try:
        return _check(args.production_url) if args.check else _deploy()
    except DeployError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
