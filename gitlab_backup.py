#!/usr/bin/env python3
"""
GitLab Backup Script

Back up all GitLab projects you can access, or all projects under a specified group,
by creating/refreshing local bare mirror clones (.git) for each project.

Features:
- Authenticate with Personal Access Token (PAT)
- Scope to a specific group by ID or full path (include subgroups)
- Pagination handling (auto fetch all pages)
- Skip archived projects by default (configurable)
- Update existing mirrors instead of recloning
- Parallel downloads with --jobs
- Dry-run mode

Requirements:
- Python 3.8+
- git executable available in PATH
- requests (pip install -r requirements.txt)

Usage examples:
- Backup every project you have membership for:
  python gitlab_backup.py --gitlab-url https://gitlab.example.com --token $GITLAB_TOKEN --backup-dir ./backups

- Backup all projects under a specific group (by full path):
  python gitlab_backup.py --gitlab-url https://gitlab.example.com --token $GITLAB_TOKEN \
      --group-path my-org/platform --backup-dir ./backups

- Backup by group ID, include archived, and run 6 parallel jobs:
  python gitlab_backup.py --gitlab-url https://gitlab.example.com --token $GITLAB_TOKEN \
      --group-id 1234 --include-archived --jobs 6 --backup-dir ./backups

Note:
- The script performs mirror clones (git clone --mirror). Each repo is stored in a path matching its
  path_with_namespace with a .git suffix under the backup directory. Re-running the script will update
  each mirror with 'git remote update --prune'.
- Token is used in HTTPS URL as oauth2:<token> to allow cloning private repos.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Dict, Generator, Iterable, List, Optional

import requests

DEFAULT_PER_PAGE = 100
API_VERSION = "/api/v4"


class GitLabAPI:
    def __init__(self, base_url: str, token: str, timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "PRIVATE-TOKEN": token,
            "User-Agent": "gitlab-backup-script/1.0",
            "Accept": "application/json",
        })
        self.timeout = timeout

    def _get(self, path: str, params: Optional[dict] = None) -> requests.Response:
        url = f"{self.base_url}{API_VERSION}{path}"
        resp = self.session.get(url, params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp

    def _paginate(self, path: str, params: Optional[dict] = None) -> Generator[dict, None, None]:
        page = 1
        while True:
            p = dict(params or {})
            p.setdefault("per_page", DEFAULT_PER_PAGE)
            p["page"] = page
            resp = self._get(path, p)
            data = resp.json()
            if not isinstance(data, list):
                raise RuntimeError(f"Expected list from {path}, got: {type(data)}")
            for item in data:
                yield item
            # pagination via headers
            total_pages = int(resp.headers.get("X-Total-Pages", "0") or "0")
            if total_pages and page < total_pages:
                page += 1
                continue
            # fallback if X-Total-Pages missing: stop if fewer than per_page returned
            if len(data) < p["per_page"]:
                break
            page += 1

    def current_user(self) -> dict:
        return self._get("/user").json()

    def get_group_by_path(self, full_path: str) -> Optional[dict]:
        # Use /groups to search by full path exactly
        params = {"search": full_path, "per_page": 50}
        for g in self._paginate("/groups", params=params):
            if g.get("full_path") == full_path:
                return g
        return None

    def list_group_projects(self, group_id: int, include_archived: bool = False) -> Generator[dict, None, None]:
        params = {
            "include_subgroups": True,
            "with_shared": False,
            "archived": include_archived,
            "simple": True,
            "per_page": DEFAULT_PER_PAGE,
        }
        yield from self._paginate(f"/groups/{group_id}/projects", params=params)

    def list_accessible_projects(self, include_archived: bool = False) -> Generator[dict, None, None]:
        params = {
            # membership=true limits to projects the token user is a member of (more reliable for many instances)
            "membership": True,
            "archived": include_archived,
            "simple": True,
            "per_page": DEFAULT_PER_PAGE,
            # visibility can be filtered here if needed
        }
        yield from self._paginate("/projects", params=params)


def build_clone_url(http_url_to_repo: str, token: str) -> str:
    # Insert oauth2:<token>@ into the https URL so git can authenticate.
    # Example: https://gitlab.example.com/group/project.git -> https://oauth2:TOKEN@gitlab.example.com/group/project.git
    if not http_url_to_repo.startswith("http"):
        return http_url_to_repo
    try:
        prefix, rest = http_url_to_repo.split("://", 1)
    except ValueError:
        return http_url_to_repo
    return f"{prefix}://oauth2:{token}@{rest}"


def ensure_dir(path: pathlib.Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def run_git(args: List[str], cwd: Optional[pathlib.Path] = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd) if cwd else None, check=False, capture_output=True, text=True)


def mirror_clone_or_update(project: dict, backup_root: pathlib.Path, token: str, retries: int = 2, dry_run: bool = False) -> Dict[str, str]:
    name = project.get("path_with_namespace") or project.get("path") or project.get("name") or str(project.get("id"))
    http_url = project.get("http_url_to_repo")
    clone_url = build_clone_url(http_url, token)

    repo_path = backup_root / f"{name}.git"
    ensure_dir(repo_path.parent)

    result: Dict[str, str] = {"project": name, "status": "skipped", "path": str(repo_path)}

    if dry_run:
        result["status"] = "dry-run"
        return result

    if repo_path.exists() and (repo_path / "config").exists():
        # Update existing mirror
        for attempt in range(retries + 1):
            cp = run_git(["remote", "update", "--prune"], cwd=repo_path)
            if cp.returncode == 0:
                result["status"] = "updated"
                return result
            time.sleep(2 * attempt + 1)
        result["status"] = f"update-failed: {cp.stderr.strip()}"
        return result

    # Fresh mirror clone
    for attempt in range(retries + 1):
        parent = repo_path.parent
        ensure_dir(parent)
        cp = run_git(["clone", "--mirror", clone_url, str(repo_path)])
        if cp.returncode == 0:
            result["status"] = "cloned"
            return result
        time.sleep(2 * attempt + 1)
    result["status"] = f"clone-failed: {cp.stderr.strip()}"
    return result


def collect_projects(api: GitLabAPI, group_id: Optional[int], group_path: Optional[str], include_archived: bool) -> List[dict]:
    projects: List[dict] = []
    if group_id is not None:
        for p in api.list_group_projects(group_id, include_archived=include_archived):
            projects.append(p)
        return projects
    if group_path:
        g = api.get_group_by_path(group_path)
        if not g:
            raise SystemExit(f"Group with full path '{group_path}' not found")
        for p in api.list_group_projects(g["id"], include_archived=include_archived):
            projects.append(p)
        return projects
    # default: all accessible (membership)
    for p in api.list_accessible_projects(include_archived=include_archived):
        projects.append(p)
    return projects


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Backup GitLab projects via mirror clone")
    parser.add_argument("--gitlab-url", required=True, help="Base URL of GitLab (e.g., https://gitlab.com or https://gitlab.example.com)")
    parser.add_argument("--token", required=True, help="Personal Access Token with read_api and read_repository")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--group-id", type=int, help="Numeric ID of the group to back up (includes subgroups)")
    group.add_argument("--group-path", help="Full path of the group to back up (e.g., my-org/platform)")
    parser.add_argument("--backup-dir", default="./gitlab-backups", help="Directory to store mirror repositories")
    parser.add_argument("--include-archived", action="store_true", help="Include archived projects")
    parser.add_argument("--jobs", type=int, default=min(4, (os.cpu_count() or 2)), help="Number of parallel clone/update jobs")
    parser.add_argument("--dry-run", action="store_true", help="List projects without cloning")
    parser.add_argument("--json", action="store_true", help="Output JSON summary at the end")
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = parse_args(argv)
    backup_root = pathlib.Path(args.backup_dir).resolve()
    ensure_dir(backup_root)

    api = GitLabAPI(args.gitlab_url, args.token)

    try:
        me = api.current_user()
        username = me.get("username", "<unknown>")
        print(f"Authenticated as: {username}")
    except Exception as e:
        print(f"Failed to authenticate with provided token: {e}", file=sys.stderr)
        return 2

    print("Collecting projects ...")
    try:
        projects = collect_projects(api, args.group_id, args.group_path, args.include_archived)
    except SystemExit as e:
        print(str(e), file=sys.stderr)
        return 3
    except Exception as e:
        print(f"Failed to list projects: {e}", file=sys.stderr)
        return 3

    if not projects:
        print("No projects found for the given criteria.")
        return 0

    print(f"Found {len(projects)} projects. Starting backup to {backup_root} with {args.jobs} jobs...")

    results: List[Dict[str, str]] = []
    if args.jobs and args.jobs > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as executor:
            futures = [executor.submit(mirror_clone_or_update, p, backup_root, args.token, 2, args.dry_run) for p in projects]
            for fut in concurrent.futures.as_completed(futures):
                r = fut.result()
                results.append(r)
                print(f"[{r['status']}] {r['project']} -> {r['path']}")
    else:
        for p in projects:
            r = mirror_clone_or_update(p, backup_root, args.token, 2, args.dry_run)
            results.append(r)
            print(f"[{r['status']}] {r['project']} -> {r['path']}")

    # Summary
    status_counts: Dict[str, int] = {}
    for r in results:
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1

    print("\nSummary:")
    for k, v in sorted(status_counts.items()):
        print(f"  {k}: {v}")

    if args.json:
        print(json.dumps({"results": results, "status_counts": status_counts}, indent=2))

    # exit code: 0 on success, 1 if any clone/update failed
    any_fail = any(s.startswith("clone-failed") or s.startswith("update-failed") for s in status_counts.keys())
    return 1 if any_fail else 0


if __name__ == "__main__":
    sys.exit(main())
