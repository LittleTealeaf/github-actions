import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ACTION_DIR = Path(__file__).resolve().parent
REPO_ROOT = ACTION_DIR.parent
FIXTURE_CRATE = REPO_ROOT / "fixtures" / "sample-crate"

sys.path.insert(0, str(ACTION_DIR))
import release_please  # noqa: E402


def _init_git_repo(path: Path, branch: str = "main") -> None:
    subprocess.run(["git", "init", "-b", branch, str(path)], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "commit.gpgsign", "false"], check=True)


def _commit_all(path: Path, message: str) -> str:
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", message], check=True, stdout=subprocess.DEVNULL)
    return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()


def _extract_run_blocks(yaml_text: str) -> list[str]:
    blocks: list[str] = []
    lines = yaml_text.splitlines()
    i = 0
    while i < len(lines):
        m = re.match(r"^(\s*)run:\s*\|\s*$", lines[i])
        if m:
            base_indent = len(m.group(1))
            i += 1
            block_lines: list[str] = []
            while i < len(lines):
                line = lines[i]
                if not line.strip():
                    block_lines.append("")
                    i += 1
                    continue
                indent = len(line) - len(line.lstrip(" "))
                if indent <= base_indent:
                    break
                block_lines.append(line)
                i += 1
            blocks.append("\n".join(block_lines))
            continue
        m_inline = re.match(r"^\s*run:\s*([^|>].*)$", lines[i])
        if m_inline:
            blocks.append(m_inline.group(1))
        i += 1
    return blocks


class TestReleasePleaseUnit(unittest.TestCase):
    def test_validate_merge_method(self) -> None:
        for method in ("squash", "merge", "rebase"):
            self.assertEqual(release_please.validate_merge_method(method), method)
        self.assertEqual(release_please.validate_merge_method("  squash \n"), "squash")

        for invalid in ("", "   ", "fast-forward", "SQUASH", "ff-only"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    release_please.validate_merge_method(invalid)

    def test_extract_release_prs(self) -> None:
        prs = release_please.extract_release_prs(
            json.dumps(
                [
                    {"number": 10, "headBranchName": "release-please--branches--main", "baseBranchName": "main"},
                    {"number": 11, "head": {"ref": "release-please--branches--v2"}, "base": {"ref": "v2"}},
                ]
            ),
            "",
        )
        self.assertEqual(
            prs,
            [
                {"number": 10, "headBranchName": "release-please--branches--main", "baseBranchName": "main"},
                {"number": 11, "headBranchName": "release-please--branches--v2", "baseBranchName": "v2"},
            ],
        )

        # Fallback to single `pr` object when `prs` is empty / [] / null / invalid / [null]
        single_pr = json.dumps({"number": "42", "headBranchName": "rp-branch", "baseBranchName": "main"})
        for bad_prs in ("", "  ", "[]", "null", "{not-json", "[null, {}]"):
            with self.subTest(bad_prs=bad_prs):
                self.assertEqual(
                    release_please.extract_release_prs(bad_prs, single_pr),
                    [{"number": 42, "headBranchName": "rp-branch", "baseBranchName": "main"}],
                )

        # Deduplicates by PR number and ignores invalid/boolean entries
        deduped = release_please.extract_release_prs(
            json.dumps(
                [
                    None,
                    "bad",
                    {"number": True},
                    {"number": 0},
                    {"number": -5},
                    {"number": 7, "headBranchName": "branch-a"},
                    {"number": 7, "headBranchName": "branch-a-dup"},
                ]
            ),
            "",
        )
        self.assertEqual(
            deduped,
            [{"number": 7, "headBranchName": "branch-a", "baseBranchName": ""}],
        )

        self.assertEqual(release_please.extract_release_prs("", ""), [])

    def test_pr_modifies_cargo_toml(self) -> None:
        files = [
            "CHANGELOG.md",
            "Cargo.lock",
            "Cargo.toml",
            "core/Cargo.toml",
            "crates/nested/Cargo.toml",
            "crates\\win\\Cargo.toml",
            "my-Cargo.toml",
            "Cargo.toml.bak",
            ".github/release-manifest.json",
            "./Cargo.toml",
        ]
        self.assertEqual(
            release_please.pr_modifies_cargo_toml(files),
            [
                "Cargo.toml",
                "core/Cargo.toml",
                "crates/nested/Cargo.toml",
                "crates/win/Cargo.toml",
            ],
        )

    def test_find_cargo_workspaces_to_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Single-crate repo at root
            (root / "Cargo.toml").write_text('[package]\nname = "a"\nversion = "0.1.0"\n', encoding="utf-8")
            (root / "Cargo.lock").write_text("", encoding="utf-8")
            self.assertEqual(
                release_please.find_cargo_workspaces_to_sync(
                    root, ["Cargo.toml"], tracked_files={"Cargo.toml", "Cargo.lock"}
                ),
                [Path(".")],
            )

            # Multi-crate workspace at root -> deduplicates to Path(".")
            (root / "core").mkdir()
            (root / "app").mkdir()
            (root / "core" / "Cargo.toml").write_text('[package]\nname = "core"\n', encoding="utf-8")
            (root / "app" / "Cargo.toml").write_text('[package]\nname = "app"\n', encoding="utf-8")
            self.assertEqual(
                release_please.find_cargo_workspaces_to_sync(
                    root,
                    ["core/Cargo.toml", "app/Cargo.toml"],
                    tracked_files={"Cargo.toml", "Cargo.lock", "core/Cargo.toml", "app/Cargo.toml"},
                ),
                [Path(".")],
            )

            # Untracked Cargo.lock -> returns []
            self.assertEqual(
                release_please.find_cargo_workspaces_to_sync(
                    root,
                    ["core/Cargo.toml"],
                    tracked_files={"Cargo.toml", "core/Cargo.toml"},
                ),
                [],
            )

            # Deleted Cargo.toml -> skipped cleanly
            self.assertEqual(
                release_please.find_cargo_workspaces_to_sync(
                    root,
                    ["deleted/Cargo.toml"],
                    tracked_files={"Cargo.toml", "Cargo.lock"},
                ),
                [],
            )

            # Multiple independent subdirectory workspaces
            for sub in ("crates/alpha", "crates/beta"):
                ws = root / sub
                (ws / "sub").mkdir(parents=True)
                (ws / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
                (ws / "Cargo.lock").write_text("", encoding="utf-8")
                (ws / "sub" / "Cargo.toml").write_text('[package]\nname = "sub"\n', encoding="utf-8")

            self.assertEqual(
                release_please.find_cargo_workspaces_to_sync(
                    root,
                    ["crates/alpha/sub/Cargo.toml", "crates/beta/Cargo.toml"],
                    tracked_files={
                        "Cargo.toml",
                        "crates/alpha/Cargo.toml",
                        "crates/alpha/Cargo.lock",
                        "crates/alpha/sub/Cargo.toml",
                        "crates/beta/Cargo.toml",
                        "crates/beta/Cargo.lock",
                    },
                ),
                [Path("crates/alpha"), Path("crates/beta")],
            )

    def test_build_git_auth_env(self) -> None:
        env = release_please.build_git_auth_env(
            "secret-tok",
            server_url="https://github.com/",
            base_env={"PATH": "/usr/bin"},
        )
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
        self.assertEqual(
            env["GIT_CONFIG_VALUE_0"],
            "AUTHORIZATION: basic c2VjcmV0LXRvaw==".replace(
                "c2VjcmV0LXRvaw==",
                "eC1hY2Nlc3MtdG9rZW46c2VjcmV0LXRvaw==",
            ),
        )

        # Preserves existing GIT_CONFIG_COUNT entries
        env2 = release_please.build_git_auth_env(
            "tok2",
            server_url="https://ghe.example.com",
            base_env={"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "a", "GIT_CONFIG_VALUE_0": "b"},
        )
        self.assertEqual(env2["GIT_CONFIG_COUNT"], "3")
        self.assertEqual(env2["GIT_CONFIG_KEY_0"], "a")
        self.assertEqual(env2["GIT_CONFIG_KEY_2"], "http.https://ghe.example.com/.extraheader")

        # Empty token adds only GIT_TERMINAL_PROMPT
        env_empty = release_please.build_git_auth_env("", base_env={"PATH": "/usr/bin"})
        self.assertEqual(env_empty, {"PATH": "/usr/bin", "GIT_TERMINAL_PROMPT": "0"})

    def test_enable_auto_merge_for_prs(self) -> None:
        prs = [{"number": 10}, {"number": 11}]
        with (
            mock.patch(
                "release_please.subprocess.check_output",
                side_effect=[
                    json.dumps({"autoMergeRequest": {"enabledAt": "2026-12-15T00:00:00Z"}}),
                    json.dumps({"autoMergeRequest": None}),
                ],
            ) as mock_view,
            mock.patch("release_please.subprocess.run") as mock_merge,
        ):
            enabled = release_please.enable_auto_merge_for_prs(prs, "rebase", "owner/repo")

        self.assertEqual(enabled, [11])
        self.assertEqual(mock_view.call_count, 2)
        mock_merge.assert_called_once_with(
            ["gh", "pr", "merge", "--auto", "--rebase", "11", "--repo", "owner/repo"],
            check=True,
        )

        # Invalid merge method fails before calling gh
        with mock.patch("release_please.subprocess.check_output") as mock_view2:
            with self.assertRaises(ValueError):
                release_please.enable_auto_merge_for_prs(prs, "bogus", "owner/repo")
            mock_view2.assert_not_called()

    def test_plan_cargo_sync_targets_and_cli_check_cargo_sync(self) -> None:
        prs = [{"number": 10}, {"number": 11}, {"number": 12}]

        def fake_files(_repo: str, num: int) -> list[str]:
            if num == 10:
                return ["CHANGELOG.md", ".github/release-manifest.json"]
            if num == 11:
                return ["core/Cargo.toml", "core/CHANGELOG.md"]
            return ["Cargo.toml"]

        def fake_head(_repo: str, num: int) -> dict[str, object]:
            if num == 11:
                return {"headRefName": "release-please--branches--main", "isCrossRepository": False}
            return {"headRefName": "fork-branch", "isCrossRepository": True}

        targets = release_please.plan_cargo_sync_targets(
            prs,
            "owner/repo",
            fetch_files_fn=fake_files,
            fetch_head_fn=fake_head,
        )
        self.assertEqual(
            targets,
            [
                {
                    "number": 11,
                    "headBranchName": "release-please--branches--main",
                    "modifiedCargoTomls": ["core/Cargo.toml"],
                }
            ],
        )

        # CLI check-cargo-sync writes expected single-line GITHUB_OUTPUT entries
        with tempfile.TemporaryDirectory() as tmp:
            gh_out = Path(tmp) / "github_output"
            env_overrides = {
                "GITHUB_OUTPUT": str(gh_out),
                "GH_REPO": "owner/repo",
                "PRS_JSON": json.dumps([{"number": 11, "headBranchName": "release-please--branches--main"}]),
                "PR_JSON": "",
            }
            with (
                mock.patch.dict(os.environ, env_overrides, clear=False),
                mock.patch("release_please.fetch_pr_changed_files", side_effect=fake_files),
                mock.patch("release_please.fetch_pr_head_info", side_effect=fake_head),
                mock.patch("release_please.shutil.which", return_value=None),
            ):
                rc = release_please.main(["check-cargo-sync"])

            self.assertEqual(rc, 0)
            lines = gh_out.read_text(encoding="utf-8").splitlines()
            parsed_out = dict(line.split("=", 1) for line in lines)
            self.assertEqual(parsed_out["has_cargo_prs"], "true")
            self.assertEqual(parsed_out["needs_rust"], "true")
            self.assertEqual(json.loads(parsed_out["sync_targets_json"]), targets)

            # When cargo exists on PATH, needs_rust must be false
            gh_out2 = Path(tmp) / "github_output_2"
            with (
                mock.patch.dict(os.environ, {**env_overrides, "GITHUB_OUTPUT": str(gh_out2)}, clear=False),
                mock.patch("release_please.fetch_pr_changed_files", side_effect=fake_files),
                mock.patch("release_please.fetch_pr_head_info", side_effect=fake_head),
                mock.patch("release_please.shutil.which", return_value="/usr/bin/cargo"),
            ):
                rc2 = release_please.main(["check-cargo-sync"])
            self.assertEqual(rc2, 0)
            parsed_out2 = dict(
                line.split("=", 1) for line in gh_out2.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(parsed_out2["has_cargo_prs"], "true")
            self.assertEqual(parsed_out2["needs_rust"], "false")

    def test_cli_validate(self) -> None:
        with mock.patch.dict(os.environ, {"MERGE_METHOD": "squash"}, clear=False):
            self.assertEqual(release_please.main(["validate"]), 0)
        with mock.patch.dict(os.environ, {"MERGE_METHOD": "invalid"}, clear=False):
            self.assertEqual(release_please.main(["validate"]), 1)

    def test_cli_sync_cargo_lock_and_auto_merge(self) -> None:
        targets = [{"number": 9, "headBranchName": "release-please--branches--main", "modifiedCargoTomls": ["Cargo.toml"]}]
        with (
            mock.patch.dict(
                os.environ,
                {
                    "GH_REPO": "owner/repo",
                    "GH_TOKEN": "tok",
                    "GITHUB_SERVER_URL": "https://github.com",
                    "SYNC_TARGETS_JSON": json.dumps(targets),
                },
                clear=False,
            ),
            mock.patch("release_please.sync_cargo_lock_for_target", return_value=True) as mock_sync,
        ):
            self.assertEqual(release_please.main(["sync-cargo-lock"]), 0)
        mock_sync.assert_called_once_with(
            targets[0],
            repo="owner/repo",
            token="tok",
            server_url="https://github.com",
        )

        # Empty targets short-circuits cleanly
        with (
            mock.patch.dict(
                os.environ,
                {"GH_REPO": "owner/repo", "SYNC_TARGETS_JSON": "[]"},
                clear=False,
            ),
            mock.patch("release_please.sync_cargo_lock_for_target") as mock_sync_empty,
        ):
            self.assertEqual(release_please.main(["sync-cargo-lock"]), 0)
        mock_sync_empty.assert_not_called()

        # auto-merge CLI delegates to enable_auto_merge_for_prs and skips empty PRs
        with (
            mock.patch.dict(
                os.environ,
                {
                    "GH_REPO": "owner/repo",
                    "MERGE_METHOD": "merge",
                    "PRS_JSON": json.dumps([{"number": 21}]),
                    "PR_JSON": "",
                },
                clear=False,
            ),
            mock.patch("release_please.enable_auto_merge_for_prs", return_value=[21]) as mock_am,
        ):
            self.assertEqual(release_please.main(["auto-merge"]), 0)
        mock_am.assert_called_once_with(
            [{"number": 21, "headBranchName": "", "baseBranchName": ""}],
            "merge",
            "owner/repo",
        )

        with (
            mock.patch.dict(
                os.environ,
                {"GH_REPO": "owner/repo", "PRS_JSON": "", "PR_JSON": ""},
                clear=False,
            ),
            mock.patch("release_please.enable_auto_merge_for_prs") as mock_am_empty,
        ):
            self.assertEqual(release_please.main(["auto-merge"]), 0)
        mock_am_empty.assert_not_called()

        # Multiline write_github_output uses heredoc delimiter
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "gh_out"
            release_please.write_github_output("multi", "line1\nline2", str(out_file))
            content = out_file.read_text(encoding="utf-8")
            self.assertRegex(content, r"^multi<<__EOF_[0-9a-f]+__\nline1\nline2\n__EOF_[0-9a-f]+__\n$")

    def test_action_yml_structure_and_security(self) -> None:
        action_yml = (ACTION_DIR / "action.yml").read_text(encoding="utf-8")

        for inp in ("token", "config-file", "manifest-file", "auto-merge", "merge-method", "sync-cargo-lock"):
            self.assertRegex(action_yml, rf"(?m)^  {re.escape(inp)}:\s*$")

        for out in ("releases_created", "tag_name", "prs_created", "pr", "prs", "paths_released", "outputs_json"):
            self.assertRegex(action_yml, rf"(?m)^  {re.escape(out)}:\s*$")
        self.assertIn("${{ toJSON(steps.release.outputs) }}", action_yml)

        # Every `uses:` must be pinned by a 40-char commit SHA
        uses_lines = re.findall(r"uses:\s*([^\s#]+)", action_yml)
        self.assertGreaterEqual(len(uses_lines), 2)
        for target in uses_lines:
            self.assertRegex(target, r"^[^@]+@[0-9a-f]{40}$")

        # Zero `${{ ... }}` interpolation inside any `run:` block
        run_blocks = _extract_run_blocks(action_yml)
        self.assertGreaterEqual(len(run_blocks), 3)
        for block in run_blocks:
            self.assertNotIn("${{", block)

        # Sync step precedes auto-merge step, and Rust fallback disables cache
        self.assertLess(
            action_yml.index("Sync Cargo.lock on Release PR"),
            action_yml.index("Enable Auto-Merge on Release PR"),
        )
        self.assertIn("cache: 'false'", action_yml)


@unittest.skipUnless(shutil.which("cargo") is not None, "cargo toolchain required for integration tests")
class TestReleasePleaseCargoIntegration(unittest.TestCase):
    def _setup_bare_and_work(self, tmp: Path) -> tuple[Path, Path]:
        bare = tmp / "remote.git"
        work = tmp / "work"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, stdout=subprocess.DEVNULL)
        work.mkdir()
        _init_git_repo(work, branch="main")
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True)
        return bare, work

    def test_single_crate_sync_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare, work = self._setup_bare_and_work(tmp)

            for item in FIXTURE_CRATE.iterdir():
                dest = work / item.name
                if item.is_dir():
                    shutil.copytree(item, dest)
                else:
                    shutil.copy2(item, dest)
            # Strip unneeded bench section so cargo lockfile update stays self-contained
            (work / "Cargo.toml").write_text(
                '[package]\nname = "sample-crate"\nversion = "0.1.0"\nedition = "2021"\n',
                encoding="utf-8",
            )
            subprocess.run(["cargo", "generate-lockfile"], cwd=work, check=True)
            _commit_all(work, "chore: initial crate")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

            # Simulate release-please PR branch bumping Cargo.toml 0.1.0 -> 0.2.0
            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "Cargo.toml").write_text(
                '[package]\nname = "sample-crate"\nversion = "0.2.0"\nedition = "2021"\n',
                encoding="utf-8",
            )
            _commit_all(work, "chore: release main")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            target = {
                "number": 101,
                "headBranchName": branch,
                "modifiedCargoTomls": ["Cargo.toml"],
            }
            changed = release_please.sync_cargo_lock_for_target(
                target, repo="owner/repo", token="", remote_url=str(bare)
            )
            self.assertTrue(changed)

            subprocess.run(["git", "-C", str(work), "fetch", "origin", branch], check=True)
            subprocess.run(["git", "-C", str(work), "reset", "--hard", f"origin/{branch}"], check=True)

            head_msg = subprocess.check_output(
                ["git", "-C", str(work), "log", "-1", "--pretty=%s"], text=True
            ).strip()
            self.assertEqual(head_msg, "chore: sync Cargo.lock")

            changed_in_commit = subprocess.check_output(
                ["git", "-C", str(work), "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
                text=True,
            ).splitlines()
            self.assertEqual(changed_in_commit, ["Cargo.lock"])

            lock_content = (work / "Cargo.lock").read_text(encoding="utf-8")
            self.assertIn('name = "sample-crate"\nversion = "0.2.0"', lock_content)

            sha_before = subprocess.check_output(
                ["git", "-C", str(work), "rev-parse", "HEAD"], text=True
            ).strip()

            # Second run must be a no-op
            changed_again = release_please.sync_cargo_lock_for_target(
                target, repo="owner/repo", token="", remote_url=str(bare)
            )
            self.assertFalse(changed_again)
            subprocess.run(["git", "-C", str(work), "fetch", "origin", branch], check=True)
            sha_after = subprocess.check_output(
                ["git", "-C", str(work), "rev-parse", f"origin/{branch}"], text=True
            ).strip()
            self.assertEqual(sha_after, sha_before)

    def test_workspace_multi_package_partial_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare, work = self._setup_bare_and_work(tmp)

            (work / "core" / "src").mkdir(parents=True)
            (work / "app" / "src").mkdir(parents=True)
            (work / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["core", "app"]\nresolver = "2"\n',
                encoding="utf-8",
            )
            (work / "core" / "Cargo.toml").write_text(
                '[package]\nname = "ws-core"\nversion = "0.1.0"\nedition = "2021"\n',
                encoding="utf-8",
            )
            (work / "core" / "src" / "lib.rs").write_text("pub fn v() -> u32 { 1 }\n", encoding="utf-8")
            (work / "app" / "Cargo.toml").write_text(
                '[package]\nname = "ws-app"\nversion = "0.1.0"\nedition = "2021"\n\n'
                '[dependencies]\nws-core = { path = "../core" }\n',
                encoding="utf-8",
            )
            (work / "app" / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")

            subprocess.run(["cargo", "generate-lockfile"], cwd=work, check=True)
            _commit_all(work, "chore: init workspace")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

            # Mimic commander-tournament#280: bump only core 0.1.0 -> 0.1.1
            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "core" / "Cargo.toml").write_text(
                '[package]\nname = "ws-core"\nversion = "0.1.1"\nedition = "2021"\n',
                encoding="utf-8",
            )
            _commit_all(work, "chore: release main")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            changed = release_please.sync_cargo_lock_for_target(
                {
                    "number": 280,
                    "headBranchName": branch,
                    "modifiedCargoTomls": ["core/Cargo.toml"],
                },
                repo="owner/repo",
                token="",
                remote_url=str(bare),
            )
            self.assertTrue(changed)

            subprocess.run(["git", "-C", str(work), "fetch", "origin", branch], check=True)
            subprocess.run(["git", "-C", str(work), "reset", "--hard", f"origin/{branch}"], check=True)

            changed_in_commit = subprocess.check_output(
                ["git", "-C", str(work), "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
                text=True,
            ).splitlines()
            self.assertEqual(changed_in_commit, ["Cargo.lock"])

            lock_content = (work / "Cargo.lock").read_text(encoding="utf-8")
            self.assertIn('name = "ws-core"\nversion = "0.1.1"', lock_content)
            self.assertIn('name = "ws-app"\nversion = "0.1.0"', lock_content)

    def test_untracked_cargo_lock_does_not_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare, work = self._setup_bare_and_work(tmp)

            (work / "src").mkdir()
            (work / "Cargo.toml").write_text(
                '[package]\nname = "no-lock"\nversion = "0.1.0"\nedition = "2021"\n',
                encoding="utf-8",
            )
            (work / "src" / "lib.rs").write_text("", encoding="utf-8")
            _commit_all(work, "chore: init without Cargo.lock")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "Cargo.toml").write_text(
                '[package]\nname = "no-lock"\nversion = "0.2.0"\nedition = "2021"\n',
                encoding="utf-8",
            )
            sha_before = _commit_all(work, "chore: release main")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            changed = release_please.sync_cargo_lock_for_target(
                {"number": 5, "headBranchName": branch, "modifiedCargoTomls": ["Cargo.toml"]},
                repo="owner/repo",
                token="",
                remote_url=str(bare),
            )
            self.assertFalse(changed)
            sha_after = subprocess.check_output(
                ["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True
            ).strip()
            self.assertEqual(sha_after, sha_before)


if __name__ == "__main__":
    unittest.main()
