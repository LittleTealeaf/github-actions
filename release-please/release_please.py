#!/usr/bin/env python3
"""Helper CLI for the release-please composite GitHub Action."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Mapping, Sequence

VALID_MERGE_METHODS = ("squash", "merge", "rebase")
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


@dataclass(frozen=True)
class LockfileEcosystem:
    name: str
    manifest_name: str
    lockfile_name: str
    tool: str
    command: tuple[str, ...]


LOCKFILE_ECOSYSTEMS: dict[str, LockfileEcosystem] = {
    "cargo": LockfileEcosystem(
        name="cargo",
        manifest_name="Cargo.toml",
        lockfile_name="Cargo.lock",
        tool="cargo",
        command=("cargo", "update", "--workspace"),
    ),
    "uv": LockfileEcosystem(
        name="uv",
        manifest_name="pyproject.toml",
        lockfile_name="uv.lock",
        tool="uv",
        command=("uv", "lock"),
    ),
    "npm": LockfileEcosystem(
        name="npm",
        manifest_name="package.json",
        lockfile_name="package-lock.json",
        tool="npm",
        command=("npm", "install", "--package-lock-only", "--ignore-scripts"),
    ),
}


def validate_merge_method(method: str) -> str:
    """Validate that merge-method is one of squash, merge, or rebase."""
    normalized = (method or "").strip()
    if normalized not in VALID_MERGE_METHODS:
        expected = ", ".join(VALID_MERGE_METHODS)
        raise ValueError(f"Invalid merge-method: {method!r} (expected one of: {expected})")
    return normalized


def parse_bool_flag(raw: str, name: str) -> bool:
    """Parse a GitHub Actions boolean-style string input ('true', 'false', or empty)."""
    normalized = (raw or "").strip().lower()
    if normalized in ("", "false"):
        return False
    if normalized == "true":
        return True
    raise ValueError(f"Invalid {name}: {raw!r} (expected 'true' or 'false')")


def resolve_sync_ecosystems(
    sync_lockfiles: str = "",
    sync_cargo_lock: str = "false",
    sync_uv_lock: str = "false",
) -> list[str]:
    """Resolve enabled lockfile ecosystems in canonical order from action inputs."""
    selected: set[str] = set()
    raw_list = (sync_lockfiles or "").strip().lower()
    if raw_list in ("", "false", "none"):
        pass
    elif raw_list in ("auto", "all", "true"):
        selected.update(LOCKFILE_ECOSYSTEMS.keys())
    else:
        tokens = [tok for tok in re.split(r"[\s,]+", raw_list) if tok]
        if not tokens:
            expected = ", ".join(["auto", "none", *LOCKFILE_ECOSYSTEMS.keys()])
            raise ValueError(
                f"Invalid sync-lockfiles: {sync_lockfiles!r} (expected one of: {expected})"
            )
        for tok in tokens:
            if tok not in LOCKFILE_ECOSYSTEMS:
                expected = ", ".join(["auto", "none", *LOCKFILE_ECOSYSTEMS.keys()])
                raise ValueError(
                    f"Invalid sync-lockfiles ecosystem: {tok!r} (expected one of: {expected})"
                )
            selected.add(tok)

    if parse_bool_flag(sync_cargo_lock, "sync-cargo-lock"):
        selected.add("cargo")
    if parse_bool_flag(sync_uv_lock, "sync-uv-lock"):
        selected.add("uv")

    return [name for name in LOCKFILE_ECOSYSTEMS if name in selected]


def _parse_pr_number(raw_number: Any) -> int | None:
    if isinstance(raw_number, bool):
        return None
    if isinstance(raw_number, int):
        return raw_number if raw_number > 0 else None
    if isinstance(raw_number, str):
        stripped = raw_number.strip()
        if stripped.isdigit():
            val = int(stripped)
            return val if val > 0 else None
    return None


def _parse_pr_items(raw_json: str) -> list[dict[str, Any]]:
    if not raw_json or not raw_json.strip():
        return []
    try:
        data = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError):
        return []
    if data is None:
        return []
    if isinstance(data, dict):
        items: list[Any] = [data]
    elif isinstance(data, list):
        items = data
    else:
        return []

    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        number = _parse_pr_number(item.get("number"))
        if number is None:
            continue

        head_branch = item.get("headBranchName")
        if not isinstance(head_branch, str) or not head_branch:
            head_obj = item.get("head")
            if isinstance(head_obj, dict) and isinstance(head_obj.get("ref"), str):
                head_branch = head_obj["ref"]
            else:
                head_branch = ""

        base_branch = item.get("baseBranchName")
        if not isinstance(base_branch, str) or not base_branch:
            base_obj = item.get("base")
            if isinstance(base_obj, dict) and isinstance(base_obj.get("ref"), str):
                base_branch = base_obj["ref"]
            else:
                base_branch = ""

        parsed.append(
            {
                "number": number,
                "headBranchName": head_branch,
                "baseBranchName": base_branch,
            }
        )
    return parsed


def extract_release_prs(prs_json: str, pr_json: str) -> list[dict[str, Any]]:
    """Extract normalized release PR entries from release-please `prs` / `pr` outputs."""
    items = _parse_pr_items(prs_json)
    if not items:
        items = _parse_pr_items(pr_json)

    deduped: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    for item in items:
        num = item["number"]
        if num in seen_numbers:
            continue
        seen_numbers.add(num)
        deduped.append(item)
    return deduped


def pr_modifies_manifests(changed_files: Iterable[str], manifest_name: str) -> list[str]:
    """Return unique normalized paths whose filename matches `manifest_name`."""
    matched: list[str] = []
    seen: set[str] = set()
    for raw_path in changed_files:
        norm = raw_path.strip().replace("\\", "/")
        if not norm:
            continue
        posix = PurePosixPath(norm)
        if posix.name != manifest_name:
            continue
        canonical = posix.as_posix()
        if canonical not in seen:
            seen.add(canonical)
            matched.append(canonical)
    return matched


def pr_modifies_cargo_toml(changed_files: Iterable[str]) -> list[str]:
    """Return unique normalized paths whose filename is strictly `Cargo.toml`."""
    return pr_modifies_manifests(changed_files, "Cargo.toml")


def _get_tracked_files(repo_dir: Path) -> set[str]:
    raw_tracked = subprocess.check_output(
        ["git", "-C", str(repo_dir), "ls-files", "-z"],
    )
    return {
        entry.decode("utf-8")
        for entry in raw_tracked.split(b"\x00")
        if entry
    }


def find_lockfile_workspaces_to_sync(
    repo_dir: Path,
    modified_manifests: Iterable[str],
    ecosystem: LockfileEcosystem,
    tracked_files: set[str] | None = None,
) -> list[Path]:
    """Find workspace roots with a tracked lockfile for modified ecosystem manifests."""
    if tracked_files is None:
        tracked_files = _get_tracked_files(repo_dir)

    workspaces: list[Path] = []
    seen: set[Path] = set()
    for raw_manifest in modified_manifests:
        norm = raw_manifest.strip().replace("\\", "/")
        if not norm:
            continue
        manifest_posix = PurePosixPath(norm)
        if not (repo_dir / Path(manifest_posix.as_posix())).is_file():
            continue

        candidates = [manifest_posix.parent, *manifest_posix.parent.parents]
        for cand_dir in candidates:
            lock_posix = (
                ecosystem.lockfile_name
                if cand_dir == PurePosixPath(".")
                else f"{cand_dir.as_posix()}/{ecosystem.lockfile_name}"
            )
            manifest_disk = repo_dir / Path(cand_dir.as_posix()) / ecosystem.manifest_name
            if lock_posix in tracked_files and manifest_disk.is_file():
                ws_rel = Path(cand_dir.as_posix())
                if ws_rel not in seen:
                    seen.add(ws_rel)
                    workspaces.append(ws_rel)
                break

    return workspaces


def build_git_auth_env(
    token: str,
    server_url: str = "https://github.com",
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an environment dict injecting Git HTTP Basic auth without embedding secrets in URLs."""
    env = dict(os.environ if base_env is None else base_env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        normalized_url = (server_url or "https://github.com").rstrip("/")
        basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
        try:
            count = int(env.get("GIT_CONFIG_COUNT", "0"))
        except ValueError:
            count = 0
        if count < 0:
            count = 0
        env[f"GIT_CONFIG_KEY_{count}"] = f"http.{normalized_url}/.extraheader"
        env[f"GIT_CONFIG_VALUE_{count}"] = f"AUTHORIZATION: basic {basic}"
        env["GIT_CONFIG_COUNT"] = str(count + 1)
    return env


def fetch_pr_changed_files(repo: str, pr_number: int) -> list[str]:
    """Fetch changed file paths for a PR via GitHub REST API."""
    output = subprocess.check_output(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{repo}/pulls/{pr_number}/files",
            "--jq",
            ".[].filename",
        ],
        text=True,
    )
    return [line.strip() for line in output.splitlines() if line.strip()]


def fetch_pr_head_info(repo: str, pr_number: int) -> dict[str, Any]:
    """Fetch PR head branch name and cross-repository status via `gh pr view`."""
    output = subprocess.check_output(
        [
            "gh",
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "headRefName,isCrossRepository",
        ],
        text=True,
    )
    return json.loads(output)


def plan_lockfile_sync_targets(
    prs: list[dict[str, Any]],
    repo: str,
    ecosystems: Sequence[str],
    *,
    fetch_files_fn: Callable[[str, int], list[str]] | None = None,
    fetch_head_fn: Callable[[str, int], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Identify release PRs modifying tracked-ecosystem manifests on same-repo branches."""
    enabled = [name for name in LOCKFILE_ECOSYSTEMS if name in ecosystems]
    if not enabled:
        return []

    fetch_files = fetch_files_fn or fetch_pr_changed_files
    fetch_head = fetch_head_fn or fetch_pr_head_info
    targets: list[dict[str, Any]] = []
    for pr in prs:
        num = pr["number"]
        changed_files = fetch_files(repo, num)
        manifests_by_eco: dict[str, list[str]] = {}
        for eco_name in enabled:
            eco = LOCKFILE_ECOSYSTEMS[eco_name]
            matched = pr_modifies_manifests(changed_files, eco.manifest_name)
            if matched:
                manifests_by_eco[eco_name] = matched

        if not manifests_by_eco:
            expected_manifests = ", ".join(LOCKFILE_ECOSYSTEMS[n].manifest_name for n in enabled)
            print(
                f"PR #{num} does not modify any tracked manifests ({expected_manifests}); "
                "skipping lockfile sync."
            )
            continue

        head_info = fetch_head(repo, num)
        if head_info.get("isCrossRepository"):
            print(f"::warning::PR #{num} is from a fork repository; skipping lockfile sync.")
            continue

        head_branch = str(head_info.get("headRefName") or pr.get("headBranchName") or "").strip()
        if not head_branch:
            print(f"::warning::PR #{num} has no head branch name; skipping lockfile sync.")
            continue

        targets.append(
            {
                "number": num,
                "headBranchName": head_branch,
                "manifestsByEcosystem": manifests_by_eco,
            }
        )
    return targets


def format_sync_commit_message(changed_lockfiles: Sequence[str]) -> str:
    """Return a clean Conventional Commit message summarizing updated lockfiles."""
    basenames = {
        PurePosixPath(p.strip().replace("\\", "/")).name
        for p in changed_lockfiles
        if p.strip()
    }
    if len(basenames) == 1:
        return f"chore: sync {next(iter(basenames))}"
    return "chore: sync lockfiles"


def sync_lockfiles_for_target(
    target: dict[str, Any],
    *,
    repo: str,
    token: str,
    server_url: str = "https://github.com",
    remote_url: str | None = None,
) -> bool:
    """Clone release PR branch, refresh tracked lockfiles, and push updates if changed."""
    pr_number = target.get("number")
    head_branch = str(target["headBranchName"])
    manifests_by_eco = dict(target.get("manifestsByEcosystem") or {})

    clone_url = remote_url or f"{(server_url or 'https://github.com').rstrip('/')}/{repo}.git"
    git_env = build_git_auth_env(token, server_url)

    with tempfile.TemporaryDirectory(prefix="release-please-lockfile-sync-") as tmp_dir:
        clone_dir = Path(tmp_dir) / "repo"
        subprocess.run(
            [
                "git",
                "clone",
                "--depth=1",
                "--branch",
                head_branch,
                "--single-branch",
                clone_url,
                str(clone_dir),
            ],
            env=git_env,
            check=True,
        )

        tracked_files = _get_tracked_files(clone_dir)
        lock_paths: list[str] = []
        seen_locks: set[str] = set()

        for eco_name, eco in LOCKFILE_ECOSYSTEMS.items():
            modified_manifests = manifests_by_eco.get(eco_name) or []
            if not modified_manifests:
                continue

            workspaces = find_lockfile_workspaces_to_sync(
                clone_dir,
                modified_manifests,
                eco,
                tracked_files=tracked_files,
            )
            if not workspaces:
                print(
                    f"PR #{pr_number} ({head_branch}): no tracked {eco.lockfile_name} found for "
                    f"{modified_manifests}; skipping."
                )
                continue

            for ws_dir in workspaces:
                ws_path = clone_dir if ws_dir == Path(".") else clone_dir / ws_dir
                lock_rel = (
                    eco.lockfile_name
                    if ws_dir == Path(".")
                    else f"{ws_dir.as_posix()}/{eco.lockfile_name}"
                )
                if lock_rel not in seen_locks:
                    seen_locks.add(lock_rel)
                    lock_paths.append(lock_rel)
                print(
                    f"Running {' '.join(eco.command)} in {ws_dir.as_posix()} for PR #{pr_number}..."
                )
                # Intentionally use clean os.environ without git_env so a repo-scoped
                # GITHUB_TOKEN header does not interfere with fetching external git deps.
                subprocess.run(
                    list(eco.command),
                    cwd=ws_path,
                    env=dict(os.environ),
                    check=True,
                )

        if not lock_paths:
            return False

        subprocess.run(
            ["git", "-C", str(clone_dir), "add", "--", *lock_paths],
            check=True,
        )
        raw_changed = subprocess.check_output(
            ["git", "-C", str(clone_dir), "diff", "--cached", "--name-only", "-z", "--", *lock_paths],
        )
        changed_files = [entry.decode("utf-8") for entry in raw_changed.split(b"\x00") if entry]
        if not changed_files:
            print(f"Lockfiles on PR #{pr_number} ({head_branch}) are already up to date.")
            return False

        commit_message = format_sync_commit_message(changed_files)
        subprocess.run(
            [
                "git",
                "-C",
                str(clone_dir),
                "-c",
                f"user.name={BOT_NAME}",
                "-c",
                f"user.email={BOT_EMAIL}",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                commit_message,
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(clone_dir),
                "push",
                "origin",
                f"HEAD:refs/heads/{head_branch}",
            ],
            env=git_env,
            check=True,
        )
        print(
            f"Pushed {commit_message!r} ({', '.join(changed_files)}) to "
            f"{head_branch} for PR #{pr_number}."
        )
        return True


def enable_auto_merge_for_prs(
    prs: list[dict[str, Any]],
    merge_method: str,
    repo: str,
) -> list[int]:
    """Enable auto-merge idempotently on each PR using the validated merge method."""
    method = validate_merge_method(merge_method)
    enabled: list[int] = []
    for pr in prs:
        num = pr["number"]
        raw = subprocess.check_output(
            [
                "gh",
                "pr",
                "view",
                str(num),
                "--repo",
                repo,
                "--json",
                "autoMergeRequest",
            ],
            text=True,
        )
        data = json.loads(raw)
        if data.get("autoMergeRequest") is not None:
            print(f"Auto-merge is already enabled on PR #{num}.")
            continue

        print(f"Enabling auto-merge ({method}) on PR #{num}.")
        subprocess.run(
            ["gh", "pr", "merge", "--auto", f"--{method}", str(num), "--repo", repo],
            check=True,
        )
        enabled.append(num)
    return enabled


def write_github_output(name: str, value: str, output_path: str | None = None) -> None:
    """Write a key/value output pair to GITHUB_OUTPUT safely."""
    target = output_path if output_path is not None else os.environ.get("GITHUB_OUTPUT", "")
    if not target:
        return
    with open(target, "a", encoding="utf-8") as fh:
        if "\n" in value or "\r" in value:
            delimiter = f"__EOF_{uuid.uuid4().hex}__"
            fh.write(f"{name}<<{delimiter}\n{value}\n{delimiter}\n")
        else:
            fh.write(f"{name}={value}\n")


def cmd_validate(_args: argparse.Namespace) -> None:
    method = validate_merge_method(os.environ.get("MERGE_METHOD", "squash"))
    ecosystems = resolve_sync_ecosystems(
        os.environ.get("SYNC_LOCKFILES", ""),
        os.environ.get("SYNC_CARGO_LOCK", "false"),
        os.environ.get("SYNC_UV_LOCK", "false"),
    )
    sync_enabled = len(ecosystems) > 0
    write_github_output("sync_enabled", "true" if sync_enabled else "false")
    write_github_output("sync_ecosystems", ",".join(ecosystems))
    print(f"Validated merge-method={method}, sync-ecosystems={ecosystems or 'none'}")


def cmd_check_lockfile_sync(_args: argparse.Namespace) -> None:
    raw_ecosystems = os.environ.get("SYNC_ECOSYSTEMS", "").strip()
    if raw_ecosystems:
        ecosystems = resolve_sync_ecosystems(sync_lockfiles=raw_ecosystems)
    else:
        ecosystems = resolve_sync_ecosystems(
            os.environ.get("SYNC_LOCKFILES", ""),
            os.environ.get("SYNC_CARGO_LOCK", "false"),
            os.environ.get("SYNC_UV_LOCK", "false"),
        )

    prs = extract_release_prs(
        os.environ.get("PRS_JSON", ""),
        os.environ.get("PR_JSON", ""),
    )
    repo = os.environ["GH_REPO"]
    targets = plan_lockfile_sync_targets(prs, repo, ecosystems) if (prs and ecosystems) else []
    needed_ecosystems = {
        eco
        for target in targets
        for eco in target.get("manifestsByEcosystem", {})
    }

    has_sync_targets = len(targets) > 0
    needs_rust = "cargo" in needed_ecosystems and shutil.which("cargo") is None
    needs_uv = "uv" in needed_ecosystems and shutil.which("uv") is None
    needs_node = "npm" in needed_ecosystems and shutil.which("npm") is None

    write_github_output("has_sync_targets", "true" if has_sync_targets else "false")
    write_github_output("needs_rust", "true" if needs_rust else "false")
    write_github_output("needs_uv", "true" if needs_uv else "false")
    write_github_output("needs_node", "true" if needs_node else "false")
    write_github_output("sync_targets_json", json.dumps(targets, separators=(",", ":")))


def cmd_sync_lockfiles(_args: argparse.Namespace) -> None:
    repo = os.environ["GH_REPO"]
    token = os.environ.get("GH_TOKEN", "")
    server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    raw_targets = os.environ.get("SYNC_TARGETS_JSON", "").strip()
    if raw_targets:
        targets = json.loads(raw_targets)
    else:
        ecosystems = resolve_sync_ecosystems(
            os.environ.get("SYNC_LOCKFILES", ""),
            os.environ.get("SYNC_CARGO_LOCK", "false"),
            os.environ.get("SYNC_UV_LOCK", "false"),
        )
        prs = extract_release_prs(
            os.environ.get("PRS_JSON", ""),
            os.environ.get("PR_JSON", ""),
        )
        targets = plan_lockfile_sync_targets(prs, repo, ecosystems) if (prs and ecosystems) else []

    if not targets:
        print("No release PRs require lockfile sync.")
        return

    for target in targets:
        sync_lockfiles_for_target(
            target,
            repo=repo,
            token=token,
            server_url=server_url,
        )


def cmd_auto_merge(_args: argparse.Namespace) -> None:
    prs = extract_release_prs(
        os.environ.get("PRS_JSON", ""),
        os.environ.get("PR_JSON", ""),
    )
    if not prs:
        print("No release PR numbers found in release-please outputs.")
        return
    repo = os.environ["GH_REPO"]
    method = os.environ.get("MERGE_METHOD", "squash")
    enable_auto_merge_for_prs(prs, method, repo)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Release Please composite action helpers")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_validate = subparsers.add_parser("validate")
    p_validate.set_defaults(func=cmd_validate)

    p_check = subparsers.add_parser("check-lockfile-sync")
    p_check.set_defaults(func=cmd_check_lockfile_sync)

    p_sync = subparsers.add_parser("sync-lockfiles")
    p_sync.set_defaults(func=cmd_sync_lockfiles)

    p_merge = subparsers.add_parser("auto-merge")
    p_merge.set_defaults(func=cmd_auto_merge)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
