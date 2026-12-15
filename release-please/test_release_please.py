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

    def test_parse_bool_flag_and_resolve_sync_ecosystems(self) -> None:
        self.assertFalse(release_please.parse_bool_flag("", "sync-cargo-lock"))
        self.assertFalse(release_please.parse_bool_flag("false", "sync-cargo-lock"))
        self.assertFalse(release_please.parse_bool_flag(" FALSE ", "sync-cargo-lock"))
        self.assertTrue(release_please.parse_bool_flag("true", "sync-cargo-lock"))
        self.assertTrue(release_please.parse_bool_flag(" True ", "sync-cargo-lock"))
        with self.assertRaises(ValueError):
            release_please.parse_bool_flag("yes", "sync-cargo-lock")

        for off in ("", "   ", "false", "none", "FALSE"):
            self.assertEqual(release_please.resolve_sync_ecosystems(off, "false", "false"), [])

        for all_val in ("auto", "AUTO", "all", "true"):
            self.assertEqual(
                release_please.resolve_sync_ecosystems(all_val),
                ["cargo", "uv", "npm"],
            )

        self.assertEqual(release_please.resolve_sync_ecosystems("uv, cargo"), ["cargo", "uv"])
        self.assertEqual(release_please.resolve_sync_ecosystems("npm uv"), ["uv", "npm"])
        self.assertEqual(release_please.resolve_sync_ecosystems("", "true", "false"), ["cargo"])
        self.assertEqual(release_please.resolve_sync_ecosystems("", "false", "true"), ["uv"])
        self.assertEqual(
            release_please.resolve_sync_ecosystems("npm", "true", "true"),
            ["cargo", "uv", "npm"],
        )

        for bad in (", ,", "poetry", "cargo,yarn"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    release_please.resolve_sync_ecosystems(bad)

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

        single_pr = json.dumps({"number": "42", "headBranchName": "rp-branch", "baseBranchName": "main"})
        for bad_prs in ("", "  ", "[]", "null", "{not-json", "[null, {}]"):
            with self.subTest(bad_prs=bad_prs):
                self.assertEqual(
                    release_please.extract_release_prs(bad_prs, single_pr),
                    [{"number": 42, "headBranchName": "rp-branch", "baseBranchName": "main"}],
                )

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

    def test_pr_modifies_manifests(self) -> None:
        files = [
            "CHANGELOG.md",
            "Cargo.lock",
            "Cargo.toml",
            "core/Cargo.toml",
            "crates/nested/Cargo.toml",
            "crates\\win\\Cargo.toml",
            "my-Cargo.toml",
            "Cargo.toml.bak",
            "./Cargo.toml",
            "pyproject.toml",
            "packages/py/pyproject.toml",
            "pyproject.toml.bak",
            "package.json",
            "packages/web/package.json",
            "package-lock.json",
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
        self.assertEqual(
            release_please.pr_modifies_manifests(files, "pyproject.toml"),
            ["pyproject.toml", "packages/py/pyproject.toml"],
        )
        self.assertEqual(
            release_please.pr_modifies_manifests(files, "package.json"),
            ["package.json", "packages/web/package.json"],
        )

    def test_find_lockfile_workspaces_to_sync(self) -> None:
        cargo_eco = release_please.LOCKFILE_ECOSYSTEMS["cargo"]
        uv_eco = release_please.LOCKFILE_ECOSYSTEMS["uv"]
        npm_eco = release_please.LOCKFILE_ECOSYSTEMS["npm"]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Root Cargo crate + multi-crate workspace
            (root / "Cargo.toml").write_text('[package]\nname = "a"\nversion = "0.1.0"\n', encoding="utf-8")
            (root / "Cargo.lock").write_text("", encoding="utf-8")
            (root / "core").mkdir()
            (root / "app").mkdir()
            (root / "core" / "Cargo.toml").write_text('[package]\nname = "core"\n', encoding="utf-8")
            (root / "app" / "Cargo.toml").write_text('[package]\nname = "app"\n', encoding="utf-8")
            self.assertEqual(
                release_please.find_lockfile_workspaces_to_sync(
                    root,
                    ["core/Cargo.toml", "app/Cargo.toml"],
                    cargo_eco,
                    tracked_files={"Cargo.toml", "Cargo.lock", "core/Cargo.toml", "app/Cargo.toml"},
                ),
                [Path(".")],
            )

            # Untracked lockfile and deleted manifest return []
            self.assertEqual(
                release_please.find_lockfile_workspaces_to_sync(
                    root, ["core/Cargo.toml"], cargo_eco, tracked_files={"Cargo.toml", "core/Cargo.toml"}
                ),
                [],
            )
            self.assertEqual(
                release_please.find_lockfile_workspaces_to_sync(
                    root, ["deleted/Cargo.toml"], cargo_eco, tracked_files={"Cargo.toml", "Cargo.lock"}
                ),
                [],
            )

            # Multiple independent Cargo subdirectory workspaces
            for sub in ("crates/alpha", "crates/beta"):
                ws = root / sub
                (ws / "sub").mkdir(parents=True)
                (ws / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
                (ws / "Cargo.lock").write_text("", encoding="utf-8")
                (ws / "sub" / "Cargo.toml").write_text('[package]\nname = "sub"\n', encoding="utf-8")
            self.assertEqual(
                release_please.find_lockfile_workspaces_to_sync(
                    root,
                    ["crates/alpha/sub/Cargo.toml", "crates/beta/Cargo.toml"],
                    cargo_eco,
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

            # uv workspace at python/ with member python/pkg_a/pyproject.toml
            py_ws = root / "python"
            (py_ws / "pkg_a").mkdir(parents=True)
            (py_ws / "pyproject.toml").write_text('[project]\nname = "py"\n', encoding="utf-8")
            (py_ws / "uv.lock").write_text("", encoding="utf-8")
            (py_ws / "pkg_a" / "pyproject.toml").write_text('[project]\nname = "pkg-a"\n', encoding="utf-8")
            self.assertEqual(
                release_please.find_lockfile_workspaces_to_sync(
                    root,
                    ["python/pkg_a/pyproject.toml"],
                    uv_eco,
                    tracked_files={"python/pyproject.toml", "python/uv.lock", "python/pkg_a/pyproject.toml"},
                ),
                [Path("python")],
            )

            # npm workspace at js/ with member js/packages/ui/package.json
            js_ws = root / "js"
            (js_ws / "packages" / "ui").mkdir(parents=True)
            (js_ws / "package.json").write_text('{"name": "js"}\n', encoding="utf-8")
            (js_ws / "package-lock.json").write_text("{}\n", encoding="utf-8")
            (js_ws / "packages" / "ui" / "package.json").write_text('{"name": "@js/ui"}\n', encoding="utf-8")
            self.assertEqual(
                release_please.find_lockfile_workspaces_to_sync(
                    root,
                    ["js/packages/ui/package.json"],
                    npm_eco,
                    tracked_files={"js/package.json", "js/package-lock.json", "js/packages/ui/package.json"},
                ),
                [Path("js")],
            )

    def test_format_sync_commit_message(self) -> None:
        self.assertEqual(release_please.format_sync_commit_message(["Cargo.lock"]), "chore: sync Cargo.lock")
        self.assertEqual(
            release_please.format_sync_commit_message(["crates/a/Cargo.lock", "crates/b/Cargo.lock"]),
            "chore: sync Cargo.lock",
        )
        self.assertEqual(release_please.format_sync_commit_message(["uv.lock"]), "chore: sync uv.lock")
        self.assertEqual(
            release_please.format_sync_commit_message(["web/package-lock.json"]),
            "chore: sync package-lock.json",
        )
        self.assertEqual(
            release_please.format_sync_commit_message(["Cargo.lock", "uv.lock"]),
            "chore: sync lockfiles",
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
            "AUTHORIZATION: basic eC1hY2Nlc3MtdG9rZW46c2VjcmV0LXRvaw==",
        )

        env2 = release_please.build_git_auth_env(
            "tok2",
            server_url="https://ghe.example.com",
            base_env={"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "a", "GIT_CONFIG_VALUE_0": "b"},
        )
        self.assertEqual(env2["GIT_CONFIG_COUNT"], "3")
        self.assertEqual(env2["GIT_CONFIG_KEY_0"], "a")
        self.assertEqual(env2["GIT_CONFIG_KEY_2"], "http.https://ghe.example.com/.extraheader")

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

        with mock.patch("release_please.subprocess.check_output") as mock_view2:
            with self.assertRaises(ValueError):
                release_please.enable_auto_merge_for_prs(prs, "bogus", "owner/repo")
            mock_view2.assert_not_called()

    def test_plan_lockfile_sync_targets_and_cli_commands(self) -> None:
        prs = [{"number": 10}, {"number": 11}, {"number": 12}]

        def fake_files(_repo: str, num: int) -> list[str]:
            if num == 10:
                return ["CHANGELOG.md", ".github/release-manifest.json"]
            if num == 11:
                return ["core/Cargo.toml", "pyproject.toml", "core/CHANGELOG.md"]
            return ["package.json"]

        def fake_head(_repo: str, num: int) -> dict[str, object]:
            if num == 11:
                return {"headRefName": "release-please--branches--main", "isCrossRepository": False}
            return {"headRefName": "fork-branch", "isCrossRepository": True}

        targets = release_please.plan_lockfile_sync_targets(
            prs,
            "owner/repo",
            ["cargo", "uv", "npm"],
            fetch_files_fn=fake_files,
            fetch_head_fn=fake_head,
        )
        self.assertEqual(
            targets,
            [
                {
                    "number": 11,
                    "headBranchName": "release-please--branches--main",
                    "manifestsByEcosystem": {
                        "cargo": ["core/Cargo.toml"],
                        "uv": ["pyproject.toml"],
                    },
                }
            ],
        )

        with tempfile.TemporaryDirectory() as tmp:
            # 1. validate writes sync_enabled / sync_ecosystems
            gh_val = Path(tmp) / "out_val"
            with mock.patch.dict(
                os.environ,
                {
                    "GITHUB_OUTPUT": str(gh_val),
                    "MERGE_METHOD": "squash",
                    "SYNC_LOCKFILES": "uv, npm",
                    "SYNC_CARGO_LOCK": "false",
                    "SYNC_UV_LOCK": "false",
                },
                clear=False,
            ):
                self.assertEqual(release_please.main(["validate"]), 0)
            val_map = dict(line.split("=", 1) for line in gh_val.read_text(encoding="utf-8").splitlines())
            self.assertEqual(val_map, {"sync_enabled": "true", "sync_ecosystems": "uv,npm"})

            with mock.patch.dict(os.environ, {"MERGE_METHOD": "invalid"}, clear=False):
                self.assertEqual(release_please.main(["validate"]), 1)

            # 2. check-lockfile-sync computes needs_rust / needs_uv / needs_node
            gh_out = Path(tmp) / "out_check_missing"
            env_check = {
                "GITHUB_OUTPUT": str(gh_out),
                "GH_REPO": "owner/repo",
                "SYNC_ECOSYSTEMS": "cargo,uv,npm",
                "PRS_JSON": json.dumps([{"number": 11, "headBranchName": "release-please--branches--main"}]),
                "PR_JSON": "",
            }
            with (
                mock.patch.dict(os.environ, env_check, clear=False),
                mock.patch("release_please.fetch_pr_changed_files", side_effect=fake_files),
                mock.patch("release_please.fetch_pr_head_info", side_effect=fake_head),
                mock.patch("release_please.shutil.which", return_value=None),
            ):
                self.assertEqual(release_please.main(["check-lockfile-sync"]), 0)

            out_map = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
            self.assertEqual(out_map["has_sync_targets"], "true")
            self.assertEqual(out_map["needs_rust"], "true")
            self.assertEqual(out_map["needs_uv"], "true")
            self.assertEqual(out_map["needs_node"], "false")
            self.assertEqual(json.loads(out_map["sync_targets_json"]), targets)

            # When tools exist on PATH, needs_* are false
            gh_out2 = Path(tmp) / "out_check_present"
            with (
                mock.patch.dict(os.environ, {**env_check, "GITHUB_OUTPUT": str(gh_out2)}, clear=False),
                mock.patch("release_please.fetch_pr_changed_files", side_effect=fake_files),
                mock.patch("release_please.fetch_pr_head_info", side_effect=fake_head),
                mock.patch("release_please.shutil.which", return_value="/usr/bin/tool"),
            ):
                self.assertEqual(release_please.main(["check-lockfile-sync"]), 0)
            out_map2 = dict(line.split("=", 1) for line in gh_out2.read_text(encoding="utf-8").splitlines())
            self.assertEqual(out_map2["has_sync_targets"], "true")
            self.assertEqual(out_map2["needs_rust"], "false")
            self.assertEqual(out_map2["needs_uv"], "false")
            self.assertEqual(out_map2["needs_node"], "false")

            # 3. sync-lockfiles CLI delegates to sync_lockfiles_for_target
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
                mock.patch("release_please.sync_lockfiles_for_target", return_value=True) as mock_sync,
            ):
                self.assertEqual(release_please.main(["sync-lockfiles"]), 0)
            mock_sync.assert_called_once_with(
                targets[0],
                repo="owner/repo",
                token="tok",
                server_url="https://github.com",
            )

            # 4. auto-merge CLI delegates to enable_auto_merge_for_prs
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

            # Multiline write_github_output
            out_file = Path(tmp) / "gh_multi"
            release_please.write_github_output("multi", "line1\nline2", str(out_file))
            self.assertRegex(
                out_file.read_text(encoding="utf-8"),
                r"^multi<<__EOF_[0-9a-f]+__\nline1\nline2\n__EOF_[0-9a-f]+__\n$",
            )

    def test_action_yml_structure_and_security(self) -> None:
        action_yml = (ACTION_DIR / "action.yml").read_text(encoding="utf-8")

        for inp in (
            "token",
            "config-file",
            "manifest-file",
            "target-branch",
            "auto-merge",
            "merge-method",
            "sync-lockfiles",
            "sync-cargo-lock",
            "sync-uv-lock",
        ):
            self.assertRegex(action_yml, rf"(?m)^  {re.escape(inp)}:\s*$")

        for out in ("releases_created", "tag_name", "prs_created", "pr", "prs", "paths_released", "outputs_json"):
            self.assertRegex(action_yml, rf"(?m)^  {re.escape(out)}:\s*$")
        self.assertIn("${{ toJSON(steps.release.outputs) }}", action_yml)

        uses_lines = re.findall(r"uses:\s*([^\s#]+)", action_yml)
        self.assertEqual(len(uses_lines), 4)
        for target in uses_lines:
            self.assertRegex(target, r"^[^@]+@[0-9a-f]{40}$")

        run_blocks = _extract_run_blocks(action_yml)
        self.assertGreaterEqual(len(run_blocks), 3)
        for block in run_blocks:
            self.assertNotIn("${{", block)

        self.assertLess(
            action_yml.index("Sync Lockfiles on Release PR"),
            action_yml.index("Enable Auto-Merge on Release PR"),
        )
        self.assertIn("cache: 'false'", action_yml)
        self.assertIn("enable-cache: 'false'", action_yml)


class _GitIntegrationMixin:
    def _setup_bare_and_work(self, tmp: Path) -> tuple[Path, Path]:
        bare = tmp / "remote.git"
        work = tmp / "work"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, stdout=subprocess.DEVNULL)
        work.mkdir()
        _init_git_repo(work, branch="main")
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True)
        return bare, work


@unittest.skipUnless(shutil.which("cargo") is not None, "cargo toolchain required for integration tests")
class TestReleasePleaseCargoIntegration(unittest.TestCase, _GitIntegrationMixin):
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
            (work / "Cargo.toml").write_text(
                '[package]\nname = "sample-crate"\nversion = "0.1.0"\nedition = "2021"\n',
                encoding="utf-8",
            )
            subprocess.run(["cargo", "generate-lockfile"], cwd=work, check=True)
            _commit_all(work, "chore: initial crate")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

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
                "manifestsByEcosystem": {"cargo": ["Cargo.toml"]},
            }
            self.assertTrue(
                release_please.sync_lockfiles_for_target(target, repo="owner/repo", token="", remote_url=str(bare))
            )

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
            self.assertIn('name = "sample-crate"\nversion = "0.2.0"', (work / "Cargo.lock").read_text(encoding="utf-8"))

            sha_before = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
            self.assertFalse(
                release_please.sync_lockfiles_for_target(target, repo="owner/repo", token="", remote_url=str(bare))
            )
            sha_after = subprocess.check_output(
                ["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True
            ).strip()
            self.assertEqual(sha_after, sha_before)

    def test_workspace_multi_package_partial_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare, work = self._setup_bare_and_work(tmp)

            (work / "core" / "src").mkdir(parents=True)
            (work / "app" / "src").mkdir(parents=True)
            (work / "Cargo.toml").write_text('[workspace]\nmembers = ["core", "app"]\nresolver = "2"\n', encoding="utf-8")
            (work / "core" / "Cargo.toml").write_text('[package]\nname = "ws-core"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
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

            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "core" / "Cargo.toml").write_text('[package]\nname = "ws-core"\nversion = "0.1.1"\nedition = "2021"\n', encoding="utf-8")
            _commit_all(work, "chore: release main")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            self.assertTrue(
                release_please.sync_lockfiles_for_target(
                    {
                        "number": 280,
                        "headBranchName": branch,
                        "manifestsByEcosystem": {"cargo": ["core/Cargo.toml"]},
                    },
                    repo="owner/repo",
                    token="",
                    remote_url=str(bare),
                )
            )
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
            (work / "Cargo.toml").write_text('[package]\nname = "no-lock"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
            (work / "src" / "lib.rs").write_text("", encoding="utf-8")
            _commit_all(work, "chore: init without Cargo.lock")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "Cargo.toml").write_text('[package]\nname = "no-lock"\nversion = "0.2.0"\nedition = "2021"\n', encoding="utf-8")
            sha_before = _commit_all(work, "chore: release main")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            self.assertFalse(
                release_please.sync_lockfiles_for_target(
                    {"number": 5, "headBranchName": branch, "manifestsByEcosystem": {"cargo": ["Cargo.toml"]}},
                    repo="owner/repo",
                    token="",
                    remote_url=str(bare),
                )
            )
            sha_after = subprocess.check_output(
                ["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True
            ).strip()
            self.assertEqual(sha_after, sha_before)


@unittest.skipUnless(shutil.which("uv") is not None, "uv CLI required for integration tests")
class TestReleasePleaseUvIntegration(unittest.TestCase, _GitIntegrationMixin):
    def test_single_package_uv_sync_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare, work = self._setup_bare_and_work(tmp)

            (work / "src" / "sample_py").mkdir(parents=True)
            (work / "src" / "sample_py" / "__init__.py").write_text("", encoding="utf-8")
            (work / "pyproject.toml").write_text(
                '[project]\nname = "sample-py"\nversion = "0.1.0"\nrequires-python = ">=3.10"\ndependencies = []\n',
                encoding="utf-8",
            )
            subprocess.run(["uv", "lock"], cwd=work, check=True)
            _commit_all(work, "chore: init uv project")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "pyproject.toml").write_text(
                '[project]\nname = "sample-py"\nversion = "0.2.0"\nrequires-python = ">=3.10"\ndependencies = []\n',
                encoding="utf-8",
            )
            _commit_all(work, "chore: release main")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            target = {
                "number": 201,
                "headBranchName": branch,
                "manifestsByEcosystem": {"uv": ["pyproject.toml"]},
            }
            self.assertTrue(
                release_please.sync_lockfiles_for_target(target, repo="owner/repo", token="", remote_url=str(bare))
            )

            subprocess.run(["git", "-C", str(work), "fetch", "origin", branch], check=True)
            subprocess.run(["git", "-C", str(work), "reset", "--hard", f"origin/{branch}"], check=True)
            head_msg = subprocess.check_output(["git", "-C", str(work), "log", "-1", "--pretty=%s"], text=True).strip()
            self.assertEqual(head_msg, "chore: sync uv.lock")
            changed_in_commit = subprocess.check_output(
                ["git", "-C", str(work), "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
                text=True,
            ).splitlines()
            self.assertEqual(changed_in_commit, ["uv.lock"])
            self.assertIn('name = "sample-py"\nversion = "0.2.0"', (work / "uv.lock").read_text(encoding="utf-8"))

            sha_before = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
            self.assertFalse(
                release_please.sync_lockfiles_for_target(target, repo="owner/repo", token="", remote_url=str(bare))
            )
            sha_after = subprocess.check_output(
                ["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True
            ).strip()
            self.assertEqual(sha_after, sha_before)

    def test_uv_workspace_partial_bump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare, work = self._setup_bare_and_work(tmp)

            (work / "pkg_a" / "src" / "pkg_a").mkdir(parents=True)
            (work / "pkg_a" / "src" / "pkg_a" / "__init__.py").write_text("", encoding="utf-8")
            (work / "pyproject.toml").write_text(
                '[project]\nname = "root-app"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
                'dependencies = ["pkg-a"]\n\n'
                '[tool.uv.sources]\npkg-a = { workspace = true }\n\n'
                '[tool.uv.workspace]\nmembers = ["pkg_a"]\n',
                encoding="utf-8",
            )
            (work / "pkg_a" / "pyproject.toml").write_text(
                '[project]\nname = "pkg-a"\nversion = "0.1.0"\nrequires-python = ">=3.10"\ndependencies = []\n',
                encoding="utf-8",
            )
            subprocess.run(["uv", "lock"], cwd=work, check=True)
            _commit_all(work, "chore: init uv workspace")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "pkg_a" / "pyproject.toml").write_text(
                '[project]\nname = "pkg-a"\nversion = "0.2.0"\nrequires-python = ">=3.10"\ndependencies = []\n',
                encoding="utf-8",
            )
            _commit_all(work, "chore: release pkg-a")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            self.assertTrue(
                release_please.sync_lockfiles_for_target(
                    {
                        "number": 202,
                        "headBranchName": branch,
                        "manifestsByEcosystem": {"uv": ["pkg_a/pyproject.toml"]},
                    },
                    repo="owner/repo",
                    token="",
                    remote_url=str(bare),
                )
            )
            subprocess.run(["git", "-C", str(work), "fetch", "origin", branch], check=True)
            subprocess.run(["git", "-C", str(work), "reset", "--hard", f"origin/{branch}"], check=True)
            lock_content = (work / "uv.lock").read_text(encoding="utf-8")
            self.assertIn('name = "pkg-a"\nversion = "0.2.0"', lock_content)
            self.assertIn('name = "root-app"\nversion = "0.1.0"', lock_content)

    def test_untracked_uv_lock_does_not_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare, work = self._setup_bare_and_work(tmp)

            (work / "pyproject.toml").write_text(
                '[project]\nname = "no-lock-py"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n',
                encoding="utf-8",
            )
            _commit_all(work, "chore: init without uv.lock")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "pyproject.toml").write_text(
                '[project]\nname = "no-lock-py"\nversion = "0.2.0"\nrequires-python = ">=3.10"\n',
                encoding="utf-8",
            )
            sha_before = _commit_all(work, "chore: release main")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            self.assertFalse(
                release_please.sync_lockfiles_for_target(
                    {"number": 203, "headBranchName": branch, "manifestsByEcosystem": {"uv": ["pyproject.toml"]}},
                    repo="owner/repo",
                    token="",
                    remote_url=str(bare),
                )
            )
            sha_after = subprocess.check_output(
                ["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True
            ).strip()
            self.assertEqual(sha_after, sha_before)


@unittest.skipUnless(shutil.which("npm") is not None, "npm CLI required for integration tests")
class TestReleasePleaseNpmIntegration(unittest.TestCase, _GitIntegrationMixin):
    def test_npm_workspace_sync_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare, work = self._setup_bare_and_work(tmp)

            (work / "packages" / "core").mkdir(parents=True)
            (work / "package.json").write_text(
                '{"name": "root-npm", "version": "1.0.0", "private": true, "workspaces": ["packages/*"]}\n',
                encoding="utf-8",
            )
            (work / "packages" / "core" / "package.json").write_text(
                '{"name": "@demo/core", "version": "1.0.0"}\n',
                encoding="utf-8",
            )
            subprocess.run(
                ["npm", "install", "--package-lock-only", "--ignore-scripts"],
                cwd=work,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            _commit_all(work, "chore: init npm workspace")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "packages" / "core" / "package.json").write_text(
                '{"name": "@demo/core", "version": "1.1.0"}\n',
                encoding="utf-8",
            )
            _commit_all(work, "chore: release @demo/core")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            target = {
                "number": 301,
                "headBranchName": branch,
                "manifestsByEcosystem": {"npm": ["packages/core/package.json"]},
            }
            self.assertTrue(
                release_please.sync_lockfiles_for_target(target, repo="owner/repo", token="", remote_url=str(bare))
            )

            subprocess.run(["git", "-C", str(work), "fetch", "origin", branch], check=True)
            subprocess.run(["git", "-C", str(work), "reset", "--hard", f"origin/{branch}"], check=True)
            head_msg = subprocess.check_output(["git", "-C", str(work), "log", "-1", "--pretty=%s"], text=True).strip()
            self.assertEqual(head_msg, "chore: sync package-lock.json")
            changed_in_commit = subprocess.check_output(
                ["git", "-C", str(work), "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
                text=True,
            ).splitlines()
            self.assertEqual(changed_in_commit, ["package-lock.json"])
            lock_data = json.loads((work / "package-lock.json").read_text(encoding="utf-8"))
            self.assertEqual(lock_data["packages"]["packages/core"]["version"], "1.1.0")

            sha_before = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
            self.assertFalse(
                release_please.sync_lockfiles_for_target(target, repo="owner/repo", token="", remote_url=str(bare))
            )
            sha_after = subprocess.check_output(
                ["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True
            ).strip()
            self.assertEqual(sha_after, sha_before)


@unittest.skipUnless(
    shutil.which("cargo") is not None and shutil.which("uv") is not None,
    "cargo and uv required for mixed monorepo integration test",
)
class TestReleasePleaseMixedMonorepoIntegration(unittest.TestCase, _GitIntegrationMixin):
    def test_mixed_cargo_and_uv_syncs_in_single_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            bare, work = self._setup_bare_and_work(tmp)

            (work / "src").mkdir()
            (work / "src" / "lib.rs").write_text("pub fn ok() {}\n", encoding="utf-8")
            (work / "Cargo.toml").write_text(
                '[package]\nname = "mixed-rust"\nversion = "0.1.0"\nedition = "2021"\n',
                encoding="utf-8",
            )
            (work / "py_pkg" / "mixed_py").mkdir(parents=True)
            (work / "py_pkg" / "mixed_py" / "__init__.py").write_text("", encoding="utf-8")
            (work / "pyproject.toml").write_text(
                '[project]\nname = "mixed-py"\nversion = "0.1.0"\nrequires-python = ">=3.10"\ndependencies = []\n',
                encoding="utf-8",
            )
            subprocess.run(["cargo", "generate-lockfile"], cwd=work, check=True)
            subprocess.run(["uv", "lock"], cwd=work, check=True)
            _commit_all(work, "chore: init mixed monorepo")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True)

            branch = "release-please--branches--main"
            subprocess.run(["git", "-C", str(work), "checkout", "-b", branch], check=True)
            (work / "Cargo.toml").write_text(
                '[package]\nname = "mixed-rust"\nversion = "0.2.0"\nedition = "2021"\n',
                encoding="utf-8",
            )
            (work / "pyproject.toml").write_text(
                '[project]\nname = "mixed-py"\nversion = "0.2.0"\nrequires-python = ">=3.10"\ndependencies = []\n',
                encoding="utf-8",
            )
            _commit_all(work, "chore: release main")
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", branch], check=True)

            self.assertTrue(
                release_please.sync_lockfiles_for_target(
                    {
                        "number": 401,
                        "headBranchName": branch,
                        "manifestsByEcosystem": {
                            "cargo": ["Cargo.toml"],
                            "uv": ["pyproject.toml"],
                        },
                    },
                    repo="owner/repo",
                    token="",
                    remote_url=str(bare),
                )
            )
            subprocess.run(["git", "-C", str(work), "fetch", "origin", branch], check=True)
            subprocess.run(["git", "-C", str(work), "reset", "--hard", f"origin/{branch}"], check=True)

            head_msg = subprocess.check_output(["git", "-C", str(work), "log", "-1", "--pretty=%s"], text=True).strip()
            self.assertEqual(head_msg, "chore: sync lockfiles")
            changed_in_commit = subprocess.check_output(
                ["git", "-C", str(work), "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
                text=True,
            ).splitlines()
            self.assertEqual(changed_in_commit, ["Cargo.lock", "uv.lock"])


if __name__ == "__main__":
    unittest.main()
