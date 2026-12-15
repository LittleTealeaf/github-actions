import json
import os
import re
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "dependabot-auto-merge.yml"

SHA_PATCH = "764e1f572d751d74773b91d01e29b821bc8828ca"
SHA_MINOR = "354c8953946de6bd41e62bb41bebedc1bf953358"
SHA_OTHER = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def _extract_step_blocks(workflow_text: str) -> dict[str, str]:
    blocks: dict[str, str] = {}
    lines = workflow_text.splitlines()
    current_step = ""
    i = 0
    while i < len(lines):
        step_match = re.match(r"^\s*-\s+name:\s*(.+?)\s*$", lines[i])
        if step_match:
            current_step = step_match.group(1)
            i += 1
            continue
        run_match = re.match(r"^(\s*)run:\s*\|\s*$", lines[i])
        if run_match and current_step:
            base_indent = len(run_match.group(1))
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
            blocks[current_step] = textwrap.dedent("\n".join(block_lines))
            continue
        i += 1
    return blocks


def _load_inline_python_module() -> dict:
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    blocks = _extract_step_blocks(workflow_text)
    run_block = blocks["Resolve Effective Update Type"]
    py_match = re.search(r"python3 - <<'PY'\n(.*)\nPY\s*$", run_block, re.DOTALL)
    if not py_match:
        raise AssertionError("Failed to locate inline Python heredoc in workflow")
    code = textwrap.dedent(py_match.group(1))
    namespace: dict = {"__name__": "dependabot_update_type"}
    exec(compile(code, str(WORKFLOW_PATH), "exec"), namespace)
    return namespace


def _make_gh_stub(tmp_dir: Path, *, commit_msg: str = "", auto_merge_enabled: bool = False) -> tuple[Path, Path]:
    bin_dir = tmp_dir / "bin"
    bin_dir.mkdir(parents=True)
    log_file = tmp_dir / "gh_calls.log"
    gh_path = bin_dir / "gh"
    msg_file = tmp_dir / "commit_msg.txt"
    msg_file.write_text(commit_msg, encoding="utf-8")
    auto_merge_json = json.dumps(
        {"autoMergeRequest": {"enabledAt": "2026-12-15T00:00:00Z"} if auto_merge_enabled else None}
    )

    gh_path.write_text(
        f"""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

args = sys.argv[1:]
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args and args[0] == "api":
    sys.stdout.write(Path({str(msg_file)!r}).read_text(encoding="utf-8"))
    sys.exit(0)

if args[:2] == ["pr", "view"]:
    if "--jq" in args and ".autoMergeRequest != null" in args:
        sys.stdout.write({"true" if auto_merge_enabled else "false"!r} + "\\n")
    else:
        sys.stdout.write({auto_merge_json!r} + "\\n")
    sys.exit(0)

if args[:2] == ["pr", "merge"]:
    sys.exit(0)

sys.stderr.write(f"Unexpected gh invocation: {{args}}\\n")
sys.exit(2)
""",
        encoding="utf-8",
    )
    gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR)
    return bin_dir, log_file


class TestDependabotAutoMerge(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        cls.blocks = _extract_step_blocks(cls.workflow_text)
        cls.mod = _load_inline_python_module()

    def test_workflow_structure_and_security(self) -> None:
        self.assertIn("merge-method:", self.workflow_text)
        self.assertIn('default: "squash"', self.workflow_text)
        self.assertIn("allow-major:", self.workflow_text)
        self.assertIn("default: false", self.workflow_text)

        uses_lines = re.findall(r"uses:\s*([^\s#]+)", self.workflow_text)
        self.assertGreaterEqual(len(uses_lines), 1)
        for target in uses_lines:
            self.assertRegex(target, r"^[^@]+@[0-9a-f]{40}$")

        self.assertEqual(set(self.blocks.keys()), {"Resolve Effective Update Type", "Enable Auto-Merge"})
        for name, block in self.blocks.items():
            with self.subTest(step=name):
                self.assertNotIn("${{", block)

        self.assertIn("steps.update-type.outputs.update-type == 'version-update:semver-patch'", self.workflow_text)
        self.assertIn("steps.update-type.outputs.update-type == 'version-update:semver-minor'", self.workflow_text)
        self.assertIn("inputs.allow-major == true && steps.update-type.outputs.update-type == 'version-update:semver-major'", self.workflow_text)

    def test_parse_and_classify_semver(self) -> None:
        parse_semver = self.mod["parse_semver"]
        classify_semver = self.mod["classify_semver"]

        self.assertEqual(parse_semver("v4.6.3"), (4, 6, 3))
        self.assertEqual(parse_semver("2.1"), (2, 1, 0))
        self.assertEqual(parse_semver("v0.0.1"), (0, 0, 1))
        for invalid in ("", "v2.1.0-alpha.1", "v2.1.0+build.1", "v02.1.0", "nightly", SHA_PATCH):
            self.assertIsNone(parse_semver(invalid))

        self.assertEqual(classify_semver("v4.6.3", "v4.6.4"), "version-update:semver-patch")
        self.assertEqual(classify_semver("v2.0.1", "v2.1.0"), "version-update:semver-minor")
        self.assertEqual(classify_semver("v2.1.0", "v3.0.0"), "version-update:semver-major")
        self.assertEqual(classify_semver("v2.0", "v2.1"), "version-update:semver-minor")
        self.assertEqual(classify_semver("v0.1.0", "v0.2.0"), "version-update:semver-minor")

        # Fail closed on prereleases, build metadata, downgrades, equal, non-semver
        for prev, nxt in [
            ("v2.1.0", "v2.2.0-rc.1"),
            ("v2.1.0", "v2.1.1+meta"),
            ("v2.1.0", "v2.0.9"),
            ("v2.1.0", "v2.1.0"),
            ("v2.1.0", "nightly"),
            (SHA_PATCH, SHA_MINOR),
        ]:
            with self.subTest(prev=prev, nxt=nxt):
                self.assertIsNone(classify_semver(prev, nxt))

    def test_fast_path_skips_api_call(self) -> None:
        resolve = self.mod["resolve_effective_update_type"]

        def fail_if_called(_repo: str, _pr: str) -> str:
            raise AssertionError("fetch_commit_msg_fn must not be called on non-SHA fast path")

        self.assertEqual(
            resolve("version-update:semver-patch", [], "owner/repo", "1", fail_if_called),
            "version-update:semver-patch",
        )
        self.assertEqual(
            resolve(
                "version-update:semver-minor",
                [{"dependencyName": "serde", "newVersion": "1.0.228", "updateType": "version-update:semver-minor"}],
                "owner/repo",
                "1",
                fail_if_called,
            ),
            "version-update:semver-minor",
        )
        # 39-char hex is not a 40-char git SHA -> fast path
        self.assertEqual(
            resolve(
                "version-update:semver-major",
                [{"dependencyName": "x", "newVersion": "a" * 39, "updateType": "version-update:semver-major"}],
                "owner/repo",
                "1",
                fail_if_called,
            ),
            "version-update:semver-major",
        )

    def test_real_dependabot_git_tag_reclassification(self) -> None:
        resolve = self.mod["resolve_effective_update_type"]

        # Real commander-tournament#286 payload (patch bump misclassified as major by fetch-metadata)
        msg_286 = textwrap.dedent(
            """\
            chore(deps): Bump backwards-compat from v4.6.3 to v4.6.4

            Bumps [backwards-compat](https://github.com/LittleTealeaf/backwards-compat) from v4.6.3 to v4.6.4.
            """
        )
        deps_286 = [
            {
                "dependencyName": "backwards-compat",
                "prevVersion": "v4.6.3",
                "newVersion": SHA_PATCH,
                "updateType": "version-update:semver-major",
            }
        ]
        self.assertEqual(
            resolve("version-update:semver-major", deps_286, "o/r", "286", lambda _r, _p: msg_286),
            "version-update:semver-patch",
        )

        # Real commander-tournament#284 payload (minor bump misclassified as major by fetch-metadata)
        msg_284 = textwrap.dedent(
            """\
            chore(deps): Bump iced-tea from v2.0.1 to v2.1.0

            Bumps [iced-tea](https://github.com/LittleTealeaf/iced-tea) from v2.0.1 to v2.1.0.
            """
        )
        deps_284 = [
            {
                "dependencyName": "iced-tea",
                "prevVersion": "v2.0.1",
                "newVersion": SHA_MINOR,
                "updateType": "",
            }
        ]
        self.assertEqual(
            resolve("", deps_284, "o/r", "284", lambda _r, _p: msg_284),
            "version-update:semver-minor",
        )

        # Genuine major bump -> version-update:semver-major (so allow-major still works)
        msg_major = "Bumps [iced-tea](https://example.com) from v2.1.0 to v3.0.0.\n"
        self.assertEqual(
            resolve("version-update:semver-major", deps_284, "o/r", "300", lambda _r, _p: msg_major),
            "version-update:semver-major",
        )

    def test_fail_closed_on_unsafe_or_unparseable_git_tag_bumps(self) -> None:
        resolve = self.mod["resolve_effective_update_type"]
        base_dep = [
            {
                "dependencyName": "iced-tea",
                "prevVersion": "v2.1.0",
                "newVersion": SHA_MINOR,
                # Even if fetch-metadata originally marked it semver-major, unsafe bumps must fail closed!
                "updateType": "version-update:semver-major",
            }
        ]

        unsafe_messages = [
            "Bumps [iced-tea](https://example.com) from v2.1.0 to v2.2.0-rc.1.\n",
            "Bumps [iced-tea](https://example.com) from v2.1.0 to v2.0.9.\n",
            "Bumps [iced-tea](https://example.com) from v2.1.0 to v2.1.0.\n",
            "Bumps [iced-tea](https://example.com) from v2.1.0 to nightly.\n",
            f"Bumps [iced-tea](https://example.com) from {SHA_PATCH} to {SHA_MINOR}.\n",
            "chore(deps): unparseable commit message\n",
        ]
        for msg in unsafe_messages:
            with self.subTest(msg=msg.strip()):
                self.assertEqual(
                    resolve("version-update:semver-major", base_dep, "o/r", "99", lambda _r, _p: msg),
                    "",
                )

    def test_grouped_updates_and_fallback_prev_version(self) -> None:
        resolve = self.mod["resolve_effective_update_type"]

        # Grouped SHA patch + SHA minor (missing `from` in one Updates line falls back to prevVersion)
        msg_group = textwrap.dedent(
            """\
            Bumps the rust-git group with 2 updates.

            Updates `backwards-compat` from v4.6.3 to v4.6.4
            Updates `iced-tea` to v2.1.0
            """
        )
        deps_group = [
            {"dependencyName": "backwards-compat", "prevVersion": "v4.6.3", "newVersion": SHA_PATCH, "updateType": "version-update:semver-major"},
            {"dependencyName": "iced-tea", "prevVersion": "v2.0.1", "newVersion": SHA_MINOR, "updateType": "version-update:semver-major"},
        ]
        self.assertEqual(
            resolve("version-update:semver-major", deps_group, "o/r", "10", lambda _r, _p: msg_group),
            "version-update:semver-minor",
        )

        # Grouped SHA patch + non-SHA major -> highest severity is major
        deps_mixed = [
            {"dependencyName": "backwards-compat", "prevVersion": "v4.6.3", "newVersion": SHA_PATCH, "updateType": "version-update:semver-major"},
            {"dependencyName": "tokio", "prevVersion": "1.54.1", "newVersion": "2.0.0", "updateType": "version-update:semver-major"},
        ]
        msg_mixed = "Updates `backwards-compat` from v4.6.3 to v4.6.4\nUpdates `tokio` from 1.54.1 to 2.0.0\n"
        self.assertEqual(
            resolve("version-update:semver-major", deps_mixed, "o/r", "11", lambda _r, _p: msg_mixed),
            "version-update:semver-major",
        )

        # Grouped SHA patch + SHA prerelease -> fails closed
        msg_unsafe_group = "Updates `backwards-compat` from v4.6.3 to v4.6.4\nUpdates `iced-tea` from v2.1.0 to v2.2.0-rc.1\n"
        self.assertEqual(
            resolve("version-update:semver-major", deps_group, "o/r", "12", lambda _r, _p: msg_unsafe_group),
            "",
        )

        # Duplicate dependency names matched by occurrence order
        msg_dups = "Updates `my-dep` from v1.0.0 to v1.0.1\nUpdates `my-dep` from v1.0.1 to v1.1.0\n"
        deps_dups = [
            {"dependencyName": "my-dep", "prevVersion": "v1.0.0", "newVersion": SHA_PATCH, "updateType": "version-update:semver-major"},
            {"dependencyName": "my-dep", "prevVersion": "v1.0.1", "newVersion": SHA_MINOR, "updateType": "version-update:semver-major"},
        ]
        self.assertEqual(
            resolve("version-update:semver-major", deps_dups, "o/r", "13", lambda _r, _p: msg_dups),
            "version-update:semver-minor",
        )

        # Multi-dep group with an unmatched SHA dependency must NOT fall back to Bumps line -> fail closed
        msg_unmatched = "Bumps x from v1.0.0 to v1.0.1.\nUpdates `backwards-compat` from v4.6.3 to v4.6.4\n"
        deps_unmatched = [
            {"dependencyName": "backwards-compat", "prevVersion": "v4.6.3", "newVersion": SHA_PATCH, "updateType": "version-update:semver-major"},
            {"dependencyName": "other-git-dep", "prevVersion": "v1.0.0", "newVersion": SHA_OTHER, "updateType": "version-update:semver-major"},
        ]
        self.assertEqual(
            resolve("version-update:semver-major", deps_unmatched, "o/r", "14", lambda _r, _p: msg_unmatched),
            "",
        )

    def test_workflow_bash_steps_end_to_end(self) -> None:
        resolve_script = self.blocks["Resolve Effective Update Type"]
        merge_script = self.blocks["Enable Auto-Merge"]

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            commit_msg = "chore(deps): Bump backwards-compat from v4.6.3 to v4.6.4\n\nBumps [backwards-compat](https://github.com/LittleTealeaf/backwards-compat) from v4.6.3 to v4.6.4.\n"
            bin_dir, log_file = _make_gh_stub(tmp, commit_msg=commit_msg, auto_merge_enabled=False)
            base_env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}

            # 1. Fast path does NOT call gh
            gh_out_fast = tmp / "out_fast"
            subprocess.run(
                ["bash", "-c", resolve_script],
                env={
                    **base_env,
                    "GITHUB_OUTPUT": str(gh_out_fast),
                    "METADATA_UPDATE_TYPE": "version-update:semver-minor",
                    "UPDATED_DEPENDENCIES_JSON": json.dumps(
                        [{"dependencyName": "tokio", "newVersion": "1.55.0", "updateType": "version-update:semver-minor"}]
                    ),
                    "GH_TOKEN": "tok",
                    "GH_REPO": "LittleTealeaf/iced-tea",
                    "PR_NUMBER": "42",
                },
                check=True,
            )
            self.assertEqual(gh_out_fast.read_text(encoding="utf-8").strip(), "update-type=version-update:semver-minor")
            self.assertFalse(log_file.exists())

            # 2. SHA path calls gh api pulls/<n>/commits?per_page=1 and writes reclassified output
            gh_out_sha = tmp / "out_sha"
            subprocess.run(
                ["bash", "-c", resolve_script],
                env={
                    **base_env,
                    "GITHUB_OUTPUT": str(gh_out_sha),
                    "METADATA_UPDATE_TYPE": "version-update:semver-major",
                    "UPDATED_DEPENDENCIES_JSON": json.dumps(
                        [{"dependencyName": "backwards-compat", "prevVersion": "v4.6.3", "newVersion": SHA_PATCH, "updateType": "version-update:semver-major"}]
                    ),
                    "GH_TOKEN": "tok",
                    "GH_REPO": "LittleTealeaf/commander-tournament",
                    "PR_NUMBER": "286",
                },
                check=True,
            )
            self.assertEqual(gh_out_sha.read_text(encoding="utf-8").strip(), "update-type=version-update:semver-patch")
            calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                calls,
                [["api", "repos/LittleTealeaf/commander-tournament/pulls/286/commits?per_page=1", "--jq", ".[0].commit.message"]],
            )

            # 3. Enable Auto-Merge runs gh pr merge --auto --<method> when autoMergeRequest is null
            for method in ("squash", "merge", "rebase"):
                log_file.unlink(missing_ok=True)
                subprocess.run(
                    ["bash", "-c", merge_script],
                    env={
                        **base_env,
                        "PR_URL": "https://github.com/LittleTealeaf/iced-tea/pull/5",
                        "GH_TOKEN": "tok",
                        "MERGE_METHOD": method,
                    },
                    check=True,
                )
                merge_calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(
                    merge_calls,
                    [
                        ["pr", "view", "https://github.com/LittleTealeaf/iced-tea/pull/5", "--json", "autoMergeRequest", "--jq", ".autoMergeRequest != null"],
                        ["pr", "merge", "--auto", f"--{method}", "https://github.com/LittleTealeaf/iced-tea/pull/5"],
                    ],
                )

            # 4. Enable Auto-Merge skips gh pr merge when autoMergeRequest != null
            bin_dir_idemp, log_file_idemp = _make_gh_stub(tmp / "idemp", auto_merge_enabled=True)
            subprocess.run(
                ["bash", "-c", merge_script],
                env={
                    **os.environ,
                    "PATH": f"{bin_dir_idemp}:{os.environ['PATH']}",
                    "PR_URL": "https://github.com/LittleTealeaf/iced-tea/pull/5",
                    "GH_TOKEN": "tok",
                    "MERGE_METHOD": "squash",
                },
                check=True,
            )
            idemp_calls = [json.loads(line) for line in log_file_idemp.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                idemp_calls,
                [["pr", "view", "https://github.com/LittleTealeaf/iced-tea/pull/5", "--json", "autoMergeRequest", "--jq", ".autoMergeRequest != null"]],
            )

            # 5. Invalid merge-method exits non-zero without invoking gh
            log_file.unlink(missing_ok=True)
            res = subprocess.run(
                ["bash", "-c", merge_script],
                env={
                    **base_env,
                    "PR_URL": "https://github.com/LittleTealeaf/iced-tea/pull/5",
                    "GH_TOKEN": "tok",
                    "MERGE_METHOD": "invalid",
                },
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(log_file.exists())


if __name__ == "__main__":
    unittest.main()
