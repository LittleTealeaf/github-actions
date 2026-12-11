import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import measure  # noqa: E402


def _artifact_line(
    *,
    name: str,
    kinds: list[str],
    executable: str | None,
    package_id: str = "path+file:///repo#my-pkg@0.1.0",
    is_test: bool = False,
) -> str:
    return json.dumps(
        {
            "reason": "compiler-artifact",
            "package_id": package_id,
            "target": {"name": name, "kind": kinds},
            "profile": {"test": is_test},
            "executable": executable,
        }
    )


class TestMeasure(unittest.TestCase):
    def test_fmt_size(self) -> None:
        self.assertEqual(measure.fmt_size(512), "512 B")
        self.assertEqual(measure.fmt_size(2048), "2.0 KB")
        self.assertEqual(measure.fmt_size(2 * 1024 * 1024), "2.00 MB")

    def test_fmt_delta(self) -> None:
        self.assertEqual(measure.fmt_delta(1000, 1000), "0 B (0.00%)")
        self.assertEqual(measure.fmt_delta(1100, 1000), "+100 B (+10.00%)")
        self.assertEqual(measure.fmt_delta(900, 1000), "-100 B (-10.00%)")
        self.assertEqual(measure.fmt_delta(2048, 1024), "+1.0 KB (+100.00%)")

    def test_discover_artifacts_supports_bin_and_example_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_exe = root / "app"
            ex_exe = root / "examples" / "demo"
            test_exe = root / "deps" / "app-test"
            bench_exe = root / "deps" / "my_bench"
            build_script = root / "build-script-build"
            ex_exe.parent.mkdir(parents=True)
            test_exe.parent.mkdir(parents=True)

            bin_exe.write_bytes(b"a" * 100)
            ex_exe.write_bytes(b"b" * 200)
            test_exe.write_bytes(b"c" * 300)
            bench_exe.write_bytes(b"d" * 400)
            build_script.write_bytes(b"e" * 500)

            lines = [
                "not json",
                json.dumps({"reason": "build-finished", "success": True}),
                _artifact_line(name="my_lib", kinds=["lib"], executable=None),
                _artifact_line(name="my_macro", kinds=["proc-macro"], executable=None),
                _artifact_line(name="build-script-build", kinds=["custom-build"], executable=str(build_script)),
                _artifact_line(name="integ", kinds=["test"], executable=str(test_exe)),
                _artifact_line(name="my_bench", kinds=["bench"], executable=str(bench_exe)),
                _artifact_line(name="app", kinds=["bin"], executable=str(test_exe), is_test=True),
                _artifact_line(name="demo", kinds=["example"], executable=str(test_exe), is_test=True),
                _artifact_line(name="cdylib_ex", kinds=["example"], executable=None),
                _artifact_line(name="app", kinds=["bin"], executable=str(bin_exe)),
                _artifact_line(name="demo", kinds=["example"], executable=str(ex_exe)),
                # Duplicate path should be deduplicated
                _artifact_line(name="demo", kinds=["example"], executable=str(ex_exe)),
            ]

            discovered = measure.discover_artifacts_from_messages(lines)
            sizes = measure.measure_discovered_binaries(discovered)
            self.assertEqual(set(sizes.keys()), {"app", "demo"})
            self.assertEqual(sizes["app"]["bytes"], 100)
            self.assertEqual(sizes["demo"]["bytes"], 200)

    def test_disambiguation_bin_and_example_same_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a_bin = root / "a_bin"
            a_ex = root / "a_ex"
            b_bin = root / "b_bin"
            a_bin.write_bytes(b"x" * 10)
            a_ex.write_bytes(b"y" * 20)
            b_bin.write_bytes(b"z" * 30)

            # Same package has both bin and example named "cli"
            same_pkg = measure.measure_discovered_binaries(
                [
                    {"name": "cli", "package": "pkg-a", "kind": "bin", "path": a_bin},
                    {"name": "cli", "package": "pkg-a", "kind": "example", "path": a_ex},
                ]
            )
            self.assertEqual(set(same_pkg.keys()), {"cli (bin)", "cli (example)"})
            self.assertEqual(same_pkg["cli (bin)"]["bytes"], 10)
            self.assertEqual(same_pkg["cli (example)"]["bytes"], 20)

            # Two packages with same name, one also having both bin and example
            multi_pkg = measure.measure_discovered_binaries(
                [
                    {"name": "cli", "package": "pkg-a", "kind": "bin", "path": a_bin},
                    {"name": "cli", "package": "pkg-a", "kind": "example", "path": a_ex},
                    {"name": "cli", "package": "pkg-b", "kind": "bin", "path": b_bin},
                ]
            )
            self.assertEqual(
                set(multi_pkg.keys()),
                {"pkg-a/cli (bin)", "pkg-a/cli (example)", "pkg-b/cli"},
            )

    def test_parse_cargo_args_invocations(self) -> None:
        self.assertEqual(measure.parse_cargo_args_invocations(""), [[]])
        self.assertEqual(measure.parse_cargo_args_invocations("   \n  # comment only\n\n"), [[]])
        self.assertEqual(
            measure.parse_cargo_args_invocations("--release --all"),
            [["--release", "--all"]],
        )
        multiline = """
            # Release binaries
            --release -p commander_tournament

            # Example binaries with quoted feature list
            --release -p commander_tournament_core --examples --features "a b"
        """
        self.assertEqual(
            measure.parse_cargo_args_invocations(multiline),
            [
                ["--release", "-p", "commander_tournament"],
                ["--release", "-p", "commander_tournament_core", "--examples", "--features", "a b"],
            ],
        )

    def test_build_and_discover_binaries_multiple_invocations_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_bin = root / "app"
            cli_bin = root / "cli"
            cli_ex = root / "examples" / "cli"
            demo_ex = root / "examples" / "demo"
            cli_ex.parent.mkdir(parents=True)

            app_bin.write_bytes(b"a" * 100)
            cli_bin.write_bytes(b"b" * 150)
            cli_ex.write_bytes(b"c" * 200)
            demo_ex.write_bytes(b"d" * 250)

            proc1 = mock.MagicMock()
            proc1.stdout = iter(
                [
                    _artifact_line(name="app", kinds=["bin"], executable=str(app_bin)),
                    _artifact_line(name="cli", kinds=["bin"], executable=str(cli_bin)),
                ]
            )
            proc1.wait.return_value = 0

            proc2 = mock.MagicMock()
            proc2.stdout = iter(
                [
                    # Duplicate executable path from first invocation (via non-normalized path)
                    _artifact_line(name="app", kinds=["bin"], executable=str(root / "." / "app")),
                    # Same target name as bin from invocation 1, but kind=example
                    _artifact_line(name="cli", kinds=["example"], executable=str(cli_ex)),
                    _artifact_line(name="demo", kinds=["example"], executable=str(demo_ex)),
                ]
            )
            proc2.wait.return_value = 0

            cargo_args = "\n# Build bins\n--release -p pkg-a\n\n--release -p pkg-b --examples\n"
            with mock.patch("measure.subprocess.Popen", side_effect=[proc1, proc2]) as popen_mock:
                sizes = measure.build_and_discover_binaries(root, cargo_args)

            self.assertEqual(popen_mock.call_count, 2)
            self.assertEqual(
                popen_mock.call_args_list[0].args[0],
                ["cargo", "build", "--release", "-p", "pkg-a", "--message-format=json-render-diagnostics"],
            )
            self.assertEqual(
                popen_mock.call_args_list[1].args[0],
                [
                    "cargo",
                    "build",
                    "--release",
                    "-p",
                    "pkg-b",
                    "--examples",
                    "--message-format=json-render-diagnostics",
                ],
            )
            self.assertEqual(
                set(sizes.keys()),
                {"app", "cli (bin)", "cli (example)", "demo"},
            )
            self.assertEqual(sizes["app"]["bytes"], 100)
            self.assertEqual(sizes["cli (bin)"]["bytes"], 150)
            self.assertEqual(sizes["cli (example)"]["bytes"], 200)
            self.assertEqual(sizes["demo"]["bytes"], 250)

    def test_build_and_discover_binaries_empty_cargo_args_runs_single_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_bin = root / "app"
            app_bin.write_bytes(b"a" * 42)

            proc = mock.MagicMock()
            proc.stdout = iter([_artifact_line(name="app", kinds=["bin"], executable=str(app_bin))])
            proc.wait.return_value = 0

            with mock.patch("measure.subprocess.Popen", return_value=proc) as popen_mock:
                sizes = measure.build_and_discover_binaries(root, "  \n# only a comment\n")

            self.assertEqual(popen_mock.call_count, 1)
            self.assertEqual(
                popen_mock.call_args_list[0].args[0],
                ["cargo", "build", "--message-format=json-render-diagnostics"],
            )
            self.assertEqual(sizes["app"]["bytes"], 42)

    def test_build_and_discover_binaries_multiline_error_and_empty_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_bin = root / "app"
            app_bin.write_bytes(b"a" * 64)

            # Second invocation fails after first succeeds -> fail overall (or {} if allow_failure)
            def _make_procs_second_fails() -> list[mock.MagicMock]:
                p1 = mock.MagicMock()
                p1.stdout = iter([_artifact_line(name="app", kinds=["bin"], executable=str(app_bin))])
                p1.wait.return_value = 0
                p2 = mock.MagicMock()
                p2.stdout = iter([])
                p2.wait.return_value = 101
                return [p1, p2]

            cargo_args = "--release -p a\n--release -p b"
            with mock.patch("measure.subprocess.Popen", side_effect=_make_procs_second_fails()):
                self.assertEqual(
                    measure.build_and_discover_binaries(
                        root, cargo_args, allow_empty=False, allow_failure=True
                    ),
                    {},
                )
            with mock.patch("measure.subprocess.Popen", side_effect=_make_procs_second_fails()):
                with self.assertRaises(SystemExit) as ctx:
                    measure.build_and_discover_binaries(
                        root, cargo_args, allow_empty=False, allow_failure=False
                    )
                self.assertEqual(ctx.exception.code, 101)

            # First invocation yields 0 artifacts, second yields 1 -> succeeds
            p_empty = mock.MagicMock()
            p_empty.stdout = iter([])
            p_empty.wait.return_value = 0
            p_one = mock.MagicMock()
            p_one.stdout = iter([_artifact_line(name="app", kinds=["bin"], executable=str(app_bin))])
            p_one.wait.return_value = 0
            with mock.patch("measure.subprocess.Popen", side_effect=[p_empty, p_one]):
                sizes = measure.build_and_discover_binaries(root, cargo_args)
            self.assertEqual(set(sizes.keys()), {"app"})

            # Zero artifacts across all invocations -> {} if allow_empty else SystemExit(1)
            def _make_empty_procs() -> list[mock.MagicMock]:
                procs = []
                for _ in range(2):
                    p = mock.MagicMock()
                    p.stdout = iter([])
                    p.wait.return_value = 0
                    procs.append(p)
                return procs

            with mock.patch("measure.subprocess.Popen", side_effect=_make_empty_procs()):
                self.assertEqual(
                    measure.build_and_discover_binaries(root, cargo_args, allow_empty=True),
                    {},
                )
            with mock.patch("measure.subprocess.Popen", side_effect=_make_empty_procs()):
                with self.assertRaises(SystemExit) as ctx:
                    measure.build_and_discover_binaries(root, cargo_args, allow_empty=False)
                self.assertEqual(ctx.exception.code, 1)

    def test_build_and_discover_binaries_allow_failure(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.stdout = iter([])
        fake_proc.wait.return_value = 101

        with mock.patch("measure.subprocess.Popen", return_value=fake_proc):
            self.assertEqual(
                measure.build_and_discover_binaries(
                    Path("."), "--release --examples", allow_empty=True, allow_failure=True
                ),
                {},
            )
            with self.assertRaises(SystemExit) as ctx:
                measure.build_and_discover_binaries(
                    Path("."), "--release --examples", allow_empty=True, allow_failure=False
                )
            self.assertEqual(ctx.exception.code, 101)

    def test_format_report_without_baseline(self) -> None:
        head = {
            "app": {"bytes": 2 * 1024 * 1024, "human_size": "2.00 MB", "path": "target/release/app"}
        }
        md = measure.format_report(head, None, marker="<!-- cargo-binary-size -->")
        self.assertIn("<!-- cargo-binary-size -->", md)
        self.assertIn("### Binary Size", md)
        self.assertIn("| Binary | Size |", md)
        self.assertIn("| `app` | 2.00 MB |", md)
        self.assertNotIn("**Total**", md)

    def test_format_report_with_baseline_multiple(self) -> None:
        head = {
            "app": {"bytes": 1024 * 1024 + 2048, "human_size": "1.00 MB", "path": "a"},
            "new-cli": {"bytes": 512 * 1024, "human_size": "512.0 KB", "path": "b"},
        }
        baseline = {
            "sha": "abcdef1234567890",
            "branch": "main",
            "binaries": {
                "app": {"bytes": 1024 * 1024},
                "old-cli": {"bytes": 256 * 1024},
            },
        }
        md = measure.format_report(
            head,
            baseline,
            marker="<!-- cargo-binary-size -->",
            target_label="linux-x86_64",
            base_ref="main",
            baseline_source="cache",
        )
        self.assertIn("### Binary Size (linux-x86_64)", md)
        self.assertIn("Base: `main` (`abcdef1`) · Source: cache", md)
        self.assertIn("| Binary | Base | PR | Delta |", md)
        self.assertIn("| `app` | 1.00 MB | 1.00 MB | +2.0 KB (+0.20%) |", md)
        self.assertIn("| `new-cli` | - | 512.0 KB | new |", md)
        self.assertIn("| `old-cli` | 256.0 KB | - | removed |", md)
        self.assertIn("| **Total** |", md)
        self.assertNotIn("<details>", md)

    def test_format_report_collapses_when_more_than_five(self) -> None:
        head = {
            f"bin-{i}": {"bytes": 1024 * i, "human_size": f"{i}.0 KB", "path": f"p{i}"}
            for i in range(1, 7)
        }
        baseline = {
            "sha": "abcdef1234567890",
            "branch": "main",
            "binaries": {f"bin-{i}": {"bytes": 1024 * i} for i in range(1, 7)},
        }
        md = measure.format_report(
            head, baseline, marker="<!-- cargo-binary-size -->", base_ref="main"
        )
        self.assertIn("| Summary | Base | PR | Delta |", md)
        self.assertIn("| **Total** (6 binaries) | 21.0 KB | 21.0 KB | 0 B (0.00%) |", md)
        self.assertIn("<details>", md)
        self.assertIn("<summary>Per-binary breakdown (6 binaries)</summary>", md)
        self.assertIn("</details>", md)
        self.assertLess(md.index("| **Total** (6 binaries)"), md.index("<details>"))

        md_no_base = measure.format_report(head, None, marker="<!-- cargo-binary-size -->")
        self.assertIn("| Summary | Size |", md_no_base)
        self.assertIn("| **Total** (6 binaries) | 21.0 KB |", md_no_base)
        self.assertIn("<details>", md_no_base)
        self.assertIn("<summary>Per-binary breakdown (6 binaries)</summary>", md_no_base)
        self.assertIn("</details>", md_no_base)


if __name__ == "__main__":
    unittest.main()
